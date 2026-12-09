# Plugs into (sample-autonomous-cloud-coding-agents):
#   Pre-PR (agent) gates:  agent/src/post_hooks.py (verify_build / verify_lint, run before ensure_pr) and the
#                          verdict logic in agent/src/pipeline.py (the gate_status block around ensure_pr)
#   Pre-merge gates:       .github/workflows/build.yml + .github/workflows/security-pr.yml (required checks)
#                          and the `security:*` / `test:integration` tasks in mise.toml
"""D2: one gate policy for human and agent code, split into two stages.

  PRE_PR     cheap, fast, run by the author (agent container, or a human's pre-push) BEFORE a PR exists.
  PRE_MERGE  slower or independent checks that must hold before merge, run by CI and the reviewers.

The runner is pure orchestration: commands go through an injectable runner, PR/review data comes in as
plain objects, so every gate is unit-testable without git, GitHub or a shell.
"""

from __future__ import annotations

import fnmatch
import posixpath
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from enum import Enum
from typing import Optional, Protocol

# --------------------------------------------------------------------------- inputs


class Stage(str, Enum):
    PRE_PR = "pre_pr"
    PRE_MERGE = "pre_merge"


class AuthorKind(str, Enum):
    AGENT = "agent"
    HUMAN = "human"


@dataclass(frozen=True)
class ChangedFile:
    path: str  # for a rename, list both the old and the new path
    additions: int = 0
    deletions: int = 0


@dataclass(frozen=True)
class PullRequest:
    author: str
    head_sha: str


@dataclass(frozen=True)
class Review:
    reviewer: str
    state: str  # APPROVED | CHANGES_REQUESTED | COMMENTED
    commit_sha: str
    is_bot: bool = False


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    output: str = ""
    timed_out: bool = False


CommandRunner = Callable[[Sequence[str], float, Optional[str]], CommandResult]


def subprocess_runner(argv: Sequence[str], timeout_s: float, cwd: Optional[str]) -> CommandResult:
    """Run argv without a shell. A missing tool is a failure (127), a timeout is reported as such."""
    try:
        proc = subprocess.run(list(argv), cwd=cwd, capture_output=True, text=True, timeout=timeout_s, check=False)
    except FileNotFoundError as exc:
        return CommandResult(127, f"command not found: {exc.filename}")
    except subprocess.TimeoutExpired:
        return CommandResult(124, "", timed_out=True)
    return CommandResult(proc.returncode, (proc.stdout + proc.stderr)[-2000:])


@dataclass
class GateContext:
    author_kind: AuthorKind
    changed_files: Sequence[ChangedFile] = ()
    repo_dir: Optional[str] = None
    pull_request: Optional[PullRequest] = None
    reviews: Sequence[Review] = ()
    runner: CommandRunner = subprocess_runner


# --------------------------------------------------------------------------- results


@dataclass(frozen=True)
class GateResult:
    name: str
    passed: bool
    detail: str = ""
    skipped: bool = False  # not applicable or not run; counts as not blocking


@dataclass(frozen=True)
class StageReport:
    stage: Stage
    results: tuple[GateResult, ...]

    @property
    def passed(self) -> bool:
        return all(r.passed or r.skipped for r in self.results)

    @property
    def failures(self) -> list[GateResult]:
        return [r for r in self.results if not r.passed and not r.skipped]

    def summary(self) -> str:
        lines = [f"{self.stage.value}: {'PASS' if self.passed else 'FAIL'}"]
        for r in self.results:
            mark = "skip" if r.skipped else ("ok" if r.passed else "FAIL")
            lines.append(f"  [{mark}] {r.name}" + (f": {r.detail}" if r.detail else ""))
        return "\n".join(lines)


# --------------------------------------------------------------------------- gates


class Gate(Protocol):
    name: str

    def evaluate(self, ctx: GateContext) -> GateResult: ...


@dataclass
class CommandGate:
    """Unit tests, lint, typecheck, SAST, integration tests: anything that is 'exit 0 means pass'."""

    name: str
    argv: Sequence[str]
    timeout_s: float = 600.0

    def evaluate(self, ctx: GateContext) -> GateResult:
        result = ctx.runner(self.argv, self.timeout_s, ctx.repo_dir)
        if result.timed_out:
            # A timeout is not a test failure; say so, so nobody debugs the wrong thing.
            return GateResult(self.name, False, f"timed out after {self.timeout_s:.0f}s (did not finish)")
        if result.returncode != 0:
            tail = result.output.strip().splitlines()[-1:] or [""]
            return GateResult(self.name, False, f"exit {result.returncode}: {tail[0][:200]}")
        return GateResult(self.name, True)


DEFAULT_FORBIDDEN_PATTERNS: tuple[str, ...] = (
    ".github/workflows/*",
    ".github/CODEOWNERS",
    "CODEOWNERS",
    ".env",
    ".env.*",
    "*/.env",
    "*/.env.*",
    "*.pem",
    "*.key",
    "*.p12",
    "*id_rsa*",
    "*id_ed25519*",
    "secrets/*",
    "*/secrets/*",
    ".aws/*",
    ".git/*",
)


def normalize_repo_path(path: str) -> Optional[str]:
    """Canonical repo-relative POSIX path, or None when it tries to escape the repo."""
    cleaned = posixpath.normpath(path.replace("\\", "/")).lstrip("/")
    if cleaned == ".." or cleaned.startswith("../"):
        return None
    return cleaned


@dataclass
class ForbiddenPathGate:
    """Blocks edits to CI definitions, ownership rules and secret material.

    Enforced for agent-authored changes only; human changes to the same paths are governed by
    CODEOWNERS review instead of being blocked outright.
    """

    patterns: Sequence[str] = DEFAULT_FORBIDDEN_PATTERNS
    applies_to: frozenset[AuthorKind] = frozenset({AuthorKind.AGENT})
    name: str = "forbidden_paths"

    def evaluate(self, ctx: GateContext) -> GateResult:
        if ctx.author_kind not in self.applies_to:
            return GateResult(self.name, True, "not enforced for this author", skipped=True)
        offenders: list[str] = []
        for changed in ctx.changed_files:
            path = normalize_repo_path(changed.path)
            lowered = (path or "").lower()
            if path is None or any(fnmatch.fnmatchcase(lowered, p.lower()) for p in self.patterns):
                offenders.append(changed.path)
        if offenders:
            return GateResult(self.name, False, "forbidden paths touched: " + ", ".join(sorted(offenders)[:10]))
        return GateResult(self.name, True)


@dataclass
class DiffSizeGate:
    max_files: int = 50
    max_changed_lines: int = 1000
    name: str = "diff_size"

    def evaluate(self, ctx: GateContext) -> GateResult:
        files = len(ctx.changed_files)
        lines = sum(f.additions + f.deletions for f in ctx.changed_files)
        if files > self.max_files or lines > self.max_changed_lines:
            return GateResult(
                self.name,
                False,
                f"{files} files / {lines} changed lines exceeds {self.max_files} / {self.max_changed_lines}",
            )
        return GateResult(self.name, True, f"{files} files / {lines} lines")


@dataclass
class HumanApprovalGate:
    """Needs `required` approvals from distinct humans who are not the author, on the current head commit.

    The agent opens the PR, so an agent (or bot) approval can never satisfy this, and an approval given
    before the last push is stale. Any reviewer's latest CHANGES_REQUESTED blocks.
    """

    required: int = 1
    name: str = "human_approval"

    def evaluate(self, ctx: GateContext) -> GateResult:
        pr = ctx.pull_request
        if pr is None:
            return GateResult(self.name, False, "no pull request context")
        latest: dict[str, Review] = {}
        for review in ctx.reviews:  # reviews are in chronological order; keep each reviewer's last verdict
            if review.state in ("APPROVED", "CHANGES_REQUESTED"):
                latest[review.reviewer] = review
        if any(r.state == "CHANGES_REQUESTED" for r in latest.values()):
            return GateResult(self.name, False, "changes requested by a reviewer")
        valid = {
            r.reviewer
            for r in latest.values()
            if r.state == "APPROVED" and not r.is_bot and r.reviewer != pr.author and r.commit_sha == pr.head_sha
        }
        if len(valid) < self.required:
            return GateResult(self.name, False, f"{len(valid)} of {self.required} required human approvals on the head commit")
        return GateResult(self.name, True, f"{len(valid)} approval(s)")


# --------------------------------------------------------------------------- policy + runner


@dataclass
class GatePolicy:
    """Commands default to generic Python tooling; ABCA_COMMANDS below shows the mise equivalents."""

    unit_tests: Sequence[str] = ("python", "-m", "pytest", "-q")
    lint: Sequence[str] = ("ruff", "check", ".")
    typecheck: Sequence[str] = ("mypy", ".")
    sast: Sequence[str] = ("semgrep", "scan", "--config", "auto", "--error", ".")
    integration_tests: Sequence[str] = ("python", "-m", "pytest", "-q", "tests/integration")
    max_files: int = 50
    max_changed_lines: int = 1000
    required_approvals: int = 1
    forbidden_patterns: Sequence[str] = DEFAULT_FORBIDDEN_PATTERNS
    command_timeout_s: float = 900.0
    extra_pre_pr: list[Gate] = field(default_factory=list)
    extra_pre_merge: list[Gate] = field(default_factory=list)


ABCA_COMMANDS = {
    "unit_tests": ("mise", "run", "build"),  # build includes the unit tests in this monorepo
    "lint": ("mise", "run", "lint"),  # lint + type checks
    "sast": ("mise", "run", "security:sast:range"),  # needs SEMGREP_SAST_BASELINE=origin/main
    "integration_tests": ("mise", "run", "test:integration"),
}


def pre_pr_gates(policy: GatePolicy) -> list[Gate]:
    """Cheapest first so a doomed change is rejected before the slow suites run."""
    t = policy.command_timeout_s
    return [
        ForbiddenPathGate(policy.forbidden_patterns),
        DiffSizeGate(policy.max_files, policy.max_changed_lines),
        CommandGate("lint", policy.lint, t),
        CommandGate("typecheck", policy.typecheck, t),
        CommandGate("unit_tests", policy.unit_tests, t),
        *policy.extra_pre_pr,
    ]


def pre_merge_gates(policy: GatePolicy) -> list[Gate]:
    t = policy.command_timeout_s
    return [
        # Re-checked here because an agent can push without going through the pre-PR hook.
        ForbiddenPathGate(policy.forbidden_patterns),
        CommandGate("sast", policy.sast, t),
        CommandGate("integration_tests", policy.integration_tests, t),
        HumanApprovalGate(policy.required_approvals),
        *policy.extra_pre_merge,
    ]


class GateRunner:
    def __init__(self, policy: Optional[GatePolicy] = None) -> None:
        self.policy = policy or GatePolicy()
        self._stages: dict[Stage, list[Gate]] = {
            Stage.PRE_PR: pre_pr_gates(self.policy),
            Stage.PRE_MERGE: pre_merge_gates(self.policy),
        }

    def run(self, stage: Stage, ctx: GateContext, *, fail_fast: bool = False) -> StageReport:
        """Run every gate of `stage`. A gate that raises fails closed.

        fail_fast=False gives the agent the full list of problems in one pass; fail_fast=True skips
        the remaining (slower) gates after the first failure.
        """
        results: list[GateResult] = []
        failed = False
        for gate in self._stages[stage]:
            if failed and fail_fast:
                results.append(GateResult(gate.name, True, "not run (earlier gate failed)", skipped=True))
                continue
            try:
                result = gate.evaluate(ctx)
            except Exception as exc:  # noqa: BLE001 - a broken gate must never read as a pass
                result = GateResult(gate.name, False, f"gate error: {type(exc).__name__}: {exc}"[:300])
            failed = failed or not (result.passed or result.skipped)
            results.append(result)
        return StageReport(stage, tuple(results))

