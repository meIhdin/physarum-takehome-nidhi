# Plugs into (sample-autonomous-cloud-coding-agents):
#   cdk/src/handlers/shared/types.ts            TaskRecord / CreateTaskRequest: new fields
#   cdk/src/handlers/shared/create-task-core.ts submit-time validation + PutCommand (steps 4-6)
#   cdk/src/handlers/shared/orchestrator.ts     transitionTask / failTask / finalizeTask: call the hooks below
#   cdk/src/constructs/task-status.ts           add PENDING_DEPENDENCY + VALID_TRANSITIONS entries
"""E1: Task B depends on Task A and starts from A's branch.

Standalone model of the logic, written so each function maps onto one place in
the TypeScript code base. The store protocol mirrors the DynamoDB calls the
real handlers already make (PutCommand with attribute_not_exists, UpdateCommand
with a ConditionExpression).
"""

from __future__ import annotations

import graphlib
import re
import threading
import uuid
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Literal, Optional, Protocol

from pydantic import BaseModel, Field, field_validator

MAX_DEPENDENCIES = 5
MAX_ANCESTORS = 50
MAX_BATCH_SIZE = 20
DEFAULT_MAX_WAIT_S = 24 * 3600

_TASK_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
_REPO_RE = re.compile(r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}")
# Conservative git ref check: no leading '-' (option injection), no '..', no ':' or whitespace.
_REF_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}")


def is_safe_git_ref(ref: str) -> bool:
    return bool(_REF_RE.fullmatch(ref)) and ".." not in ref and "//" not in ref and not ref.endswith(("/", ".lock"))


# --------------------------------------------------------------------------- models


class TaskStatus(str, Enum):
    PENDING_DEPENDENCY = "PENDING_DEPENDENCY"  # new: no compute, no concurrency slot (like PENDING_UPLOADS)
    QUEUED = "QUEUED"
    SUBMITTED = "SUBMITTED"
    HYDRATING = "HYDRATING"
    RUNNING = "RUNNING"
    FINALIZING = "FINALIZING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
    TIMED_OUT = "TIMED_OUT"


TERMINAL_STATUSES = frozenset(
    {TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED, TaskStatus.TIMED_OUT}
)

# Only the new entry is shown; the existing rows of VALID_TRANSITIONS are unchanged.
VALID_TRANSITIONS: dict[TaskStatus, frozenset[TaskStatus]] = {
    TaskStatus.PENDING_DEPENDENCY: frozenset(
        {TaskStatus.SUBMITTED, TaskStatus.QUEUED, TaskStatus.FAILED, TaskStatus.CANCELLED}
    ),
}


class ReleasePolicy(str, Enum):
    PR_OPENED = "pr_opened"  # A has a PR; B branches from A's branch
    TESTS_GREEN = "tests_green"  # A COMPLETED with build_passed (default; matches the Linear reconciler gate)
    MERGED = "merged"  # A's PR merged; B branches from the default branch


class SubmitRequest(BaseModel):
    """New optional fields on CreateTaskRequest are `depends_on`, `base_branch`, `release_policy`, `max_wait_s`."""

    repo: str
    task_description: str = Field(min_length=1, max_length=10_000)
    depends_on: list[str] = Field(default_factory=list, max_length=MAX_DEPENDENCIES)
    base_branch: Optional[str] = None
    release_policy: ReleasePolicy = ReleasePolicy.TESTS_GREEN
    max_wait_s: int = Field(default=DEFAULT_MAX_WAIT_S, ge=60, le=7 * 24 * 3600)

    @field_validator("repo")
    @classmethod
    def _repo(cls, v: str) -> str:
        if not _REPO_RE.fullmatch(v):
            raise ValueError("repo must look like owner/repo")
        return v

    @field_validator("depends_on")
    @classmethod
    def _deps(cls, v: list[str]) -> list[str]:
        if len(set(v)) != len(v):
            raise ValueError("depends_on contains duplicates")
        return v

    @field_validator("base_branch")
    @classmethod
    def _base(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and not is_safe_git_ref(v):
            raise ValueError("base_branch is not a valid git ref")
        return v


class TaskRecord(BaseModel):
    task_id: str
    user_id: str
    repo: str
    task_description: str
    status: TaskStatus
    branch_name: str = ""
    # --- new fields ---
    depends_on: list[str] = Field(default_factory=list)
    base_branch: Optional[str] = None
    release_policy: ReleasePolicy = ReleasePolicy.TESTS_GREEN
    dependency_deadline: Optional[datetime] = None
    released_at: Optional[datetime] = None
    failure_reason: Optional[Literal["dependency_failed", "dependency_timeout"]] = None
    version: int = 0  # optimistic-lock counter, bumped by every conditional update
    # --- existing fields the policies read ---
    pr_url: Optional[str] = None
    pr_state: Optional[Literal["open", "merged", "closed", "not_found"]] = None
    build_passed: Optional[bool] = None
    error_message: Optional[str] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None


class DependencyValidationError(ValueError):
    """Maps to a 400/409 from createTaskCore."""


class CycleError(DependencyValidationError):
    pass


class TaskAlreadyExists(Exception):
    pass


# --------------------------------------------------------------------------- store


class TaskStore(Protocol):
    def get(self, task_id: str) -> Optional[TaskRecord]: ...

    def put_new(self, task: TaskRecord) -> None:
        """PutCommand with attribute_not_exists(task_id)."""

    def conditional_update(
        self,
        task_id: str,
        *,
        expected_status: TaskStatus,
        expected_version: int,
        updates: Mapping[str, object],
    ) -> Optional[TaskRecord]:
        """UpdateCommand with ConditionExpression '#status = :from AND #version = :v'.

        Returns the new record, or None when the condition failed (ConditionalCheckFailedException).
        """

    def list_dependents(self, dependency_id: str) -> list[TaskRecord]:
        """Real table: query a TaskDependencyTable edge item (PK dependency_id, SK dependent_id)."""

    def list_pending(self) -> list[TaskRecord]:
        """Real table: query the existing status_created_at GSI for the PENDING_DEPENDENCY# prefix."""


class InMemoryTaskStore:
    """Thread-safe reference store; the lock plays the role of DynamoDB's conditional write."""

    def __init__(self) -> None:
        self._items: dict[str, TaskRecord] = {}
        self._lock = threading.Lock()

    def get(self, task_id: str) -> Optional[TaskRecord]:
        with self._lock:
            item = self._items.get(task_id)
            return item.model_copy(deep=True) if item else None

    def put_new(self, task: TaskRecord) -> None:
        with self._lock:
            if task.task_id in self._items:
                raise TaskAlreadyExists(task.task_id)
            self._items[task.task_id] = task.model_copy(deep=True)

    def conditional_update(
        self,
        task_id: str,
        *,
        expected_status: TaskStatus,
        expected_version: int,
        updates: Mapping[str, object],
    ) -> Optional[TaskRecord]:
        with self._lock:
            current = self._items.get(task_id)
            if current is None or current.status != expected_status or current.version != expected_version:
                return None
            new_status = updates.get("status")
            if new_status is not None and new_status not in VALID_TRANSITIONS.get(expected_status, frozenset()):
                raise ValueError(f"Invalid transition: {expected_status} -> {new_status}")
            updated = current.model_copy(update={**updates, "version": current.version + 1})
            self._items[task_id] = updated
            return updated.model_copy(deep=True)

    def list_dependents(self, dependency_id: str) -> list[TaskRecord]:
        with self._lock:
            return [t.model_copy(deep=True) for t in self._items.values() if dependency_id in t.depends_on]

    def list_pending(self) -> list[TaskRecord]:
        with self._lock:
            return [
                t.model_copy(deep=True)
                for t in self._items.values()
                if t.status == TaskStatus.PENDING_DEPENDENCY
            ]

    def force_update(self, task_id: str, **fields: object) -> None:
        """Dev/test helper standing in for the orchestrator and agent writing A's progress."""
        with self._lock:
            current = self._items[task_id]
            self._items[task_id] = current.model_copy(update={**fields, "version": current.version + 1})


# --------------------------------------------------------------------------- dependency policy


class DepState(str, Enum):
    SATISFIED = "satisfied"
    PENDING = "pending"
    UNSATISFIABLE = "unsatisfiable"


def dependency_state(dep: TaskRecord, policy: ReleasePolicy) -> tuple[DepState, str]:
    """Is dependency `dep` good enough for a dependent with `policy`? Returns (state, reason)."""
    if dep.status in TERMINAL_STATUSES and dep.status != TaskStatus.COMPLETED:
        return DepState.UNSATISFIABLE, f"ended as {dep.status.value}"

    terminal = dep.status in TERMINAL_STATUSES
    if policy == ReleasePolicy.PR_OPENED:
        if dep.pr_url:
            return DepState.SATISFIED, ""
        if terminal:
            return DepState.UNSATISFIABLE, "completed without opening a pull request"
    elif policy == ReleasePolicy.TESTS_GREEN:
        if dep.status == TaskStatus.COMPLETED and dep.build_passed is True:
            return DepState.SATISFIED, ""
        if terminal:
            return DepState.UNSATISFIABLE, "completed without a passing build"
    else:  # MERGED
        if dep.pr_state == "merged":
            return DepState.SATISFIED, ""
        if dep.pr_state in ("closed", "not_found"):
            return DepState.UNSATISFIABLE, f"pull request is {dep.pr_state}, not merged"
        if terminal and not dep.pr_url:
            return DepState.UNSATISFIABLE, "completed without opening a pull request"
    return DepState.PENDING, ""


# --------------------------------------------------------------------------- submission


def new_task_id() -> str:
    return uuid.uuid4().hex


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def check_acyclic(graph: Mapping[str, list[str]]) -> None:
    """Raise CycleError if `graph` (node -> its dependencies) contains a cycle, self-loops included."""
    try:
        tuple(graphlib.TopologicalSorter(graph).static_order())
    except graphlib.CycleError as exc:
        cycle = " -> ".join(reversed(exc.args[1]))  # "->" reads "depends on"
        raise CycleError(f"Dependency cycle: {cycle}") from exc


def _check_cycle_with_ancestors(store: TaskStore, task_id: str, depends_on: list[str]) -> None:
    graph: dict[str, list[str]] = {task_id: list(depends_on)}
    frontier = deque(depends_on)
    while frontier:
        node = frontier.popleft()
        if node in graph:
            continue
        if len(graph) > MAX_ANCESTORS:
            raise DependencyValidationError(f"Dependency chain is longer than {MAX_ANCESTORS} tasks")
        record = store.get(node)
        graph[node] = list(record.depends_on) if record else []
        frontier.extend(graph[node])
    check_acyclic(graph)


def _load_dependencies(store: TaskStore, req: SubmitRequest, user_id: str) -> list[TaskRecord]:
    deps: list[TaskRecord] = []
    for dep_id in req.depends_on:
        if not _TASK_ID_RE.fullmatch(dep_id):
            raise DependencyValidationError(f"Invalid dependency id {dep_id!r}")
        dep = store.get(dep_id)
        # Same message for "missing" and "someone else's" so task ids cannot be probed.
        if dep is None or dep.user_id != user_id:
            raise DependencyValidationError(f"Dependency {dep_id} not found")
        if dep.repo != req.repo:
            raise DependencyValidationError(f"Dependency {dep_id} targets a different repository")
        state, reason = dependency_state(dep, req.release_policy)
        if state == DepState.UNSATISFIABLE:
            raise DependencyValidationError(f"Dependency {dep_id} {reason}; it can never satisfy this task")
        deps.append(dep)
    return deps


def _resolve_base_branch(req: SubmitRequest, deps: list[TaskRecord]) -> Optional[str]:
    if not deps:
        if req.base_branch:
            raise DependencyValidationError("base_branch requires depends_on")
        return None
    if req.release_policy == ReleasePolicy.MERGED:
        if req.base_branch:
            raise DependencyValidationError("base_branch is not allowed with the merged policy")
        return None  # resolved to the default branch at release
    branches = {d.branch_name for d in deps}
    bad = [b for b in branches if not is_safe_git_ref(b)]
    if bad:
        raise DependencyValidationError(f"Dependency has no usable branch: {sorted(bad)}")
    if req.base_branch:
        if req.base_branch not in branches:
            raise DependencyValidationError("base_branch must be the branch of one of the dependencies")
        return req.base_branch
    if len(deps) > 1:
        raise DependencyValidationError("base_branch is required when depends_on has more than one task")
    return deps[0].branch_name


def submit_task(
    store: TaskStore,
    req: SubmitRequest,
    *,
    user_id: str,
    task_id: Optional[str] = None,
    now: Optional[datetime] = None,
    default_branch: str = "main",
    on_released: Optional[Callable[[TaskRecord], None]] = None,
) -> TaskRecord:
    """Validate, persist, then run one release attempt (A may already be done)."""
    now = now or _utcnow()
    task_id = task_id or new_task_id()
    _check_cycle_with_ancestors(store, task_id, req.depends_on)
    deps = _load_dependencies(store, req, user_id)
    base_branch = _resolve_base_branch(req, deps)

    record = TaskRecord(
        task_id=task_id,
        user_id=user_id,
        repo=req.repo,
        task_description=req.task_description,
        status=TaskStatus.PENDING_DEPENDENCY if deps else TaskStatus.SUBMITTED,
        branch_name=f"bgagent/{task_id}",
        depends_on=list(req.depends_on),
        base_branch=base_branch,
        release_policy=req.release_policy,
        dependency_deadline=now + timedelta(seconds=req.max_wait_s) if deps else None,
        created_at=now,
        updated_at=now,
    )
    store.put_new(record)
    if deps:
        # Always persist first, then release through the single atomic path: no window where A
        # finishes between our check and our write.
        advance(store, task_id, now=now, default_branch=default_branch, on_released=on_released)
    return store.get(task_id) or record


def submit_batch(
    store: TaskStore,
    requests: Mapping[str, SubmitRequest],
    *,
    user_id: str,
    now: Optional[datetime] = None,
    on_released: Optional[Callable[[TaskRecord], None]] = None,
) -> dict[str, TaskRecord]:
    """Submit several tasks that reference each other by local key (the only way a cycle can be typed in).

    The graph is validated before anything is written. Production should write the items with
    TransactWriteItems so a mid-batch validation failure cannot leave a partial set behind.
    """
    if len(requests) > MAX_BATCH_SIZE:
        raise DependencyValidationError(f"At most {MAX_BATCH_SIZE} tasks per batch")
    key_graph = {k: [d for d in r.depends_on if d in requests] for k, r in requests.items()}
    check_acyclic(key_graph)

    ids = {key: new_task_id() for key in requests}
    created: dict[str, TaskRecord] = {}
    for key in graphlib.TopologicalSorter(key_graph).static_order():
        req = requests[key]
        rewritten = req.model_copy(update={"depends_on": [ids.get(d, d) for d in req.depends_on]})
        created[key] = submit_task(
            store, rewritten, user_id=user_id, task_id=ids[key], now=now, on_released=on_released
        )
    return created


# --------------------------------------------------------------------------- release / failure propagation


class Outcome(str, Enum):
    RELEASED = "released"
    WAITING = "waiting"
    FAILED = "failed"
    SKIPPED = "skipped"  # task missing or no longer PENDING_DEPENDENCY: idempotent no-op
    LOST_RACE = "lost_race"  # another trigger won the conditional write


@dataclass(frozen=True)
class AdvanceResult:
    outcome: Outcome
    task: Optional[TaskRecord] = None
    reason: str = ""


def _decide(task: TaskRecord, store: TaskStore, now: datetime) -> tuple[str, str, str]:
    """Returns (verdict, failure_reason, message); verdict is release | wait | fail."""
    states: list[DepState] = []
    for dep_id in task.depends_on:
        dep = store.get(dep_id)
        if dep is None:
            return "fail", "dependency_failed", f"Dependency {dep_id} no longer exists"
        state, why = dependency_state(dep, task.release_policy)
        if state == DepState.UNSATISFIABLE:
            return "fail", "dependency_failed", f"Dependency {dep_id} {why}"
        states.append(state)
    if all(s == DepState.SATISFIED for s in states):
        return "release", "", ""
    if task.dependency_deadline and now >= task.dependency_deadline:
        return "fail", "dependency_timeout", "Timed out waiting for dependencies"
    return "wait", "", ""


def advance(
    store: TaskStore,
    task_id: str,
    *,
    now: Optional[datetime] = None,
    target: TaskStatus = TaskStatus.SUBMITTED,
    default_branch: str = "main",
    on_released: Optional[Callable[[TaskRecord], None]] = None,
) -> AdvanceResult:
    """Evaluate one PENDING_DEPENDENCY task and release or fail it, at most once.

    Safe to call from any number of triggers (A's terminal hook, PR webhook, periodic sweep).
    The conditional write on (status, version) lets exactly one caller win; only the winner runs
    `on_released`, which is where the orchestrator Lambda is invoked, so B can never start twice.
    """
    if target not in (TaskStatus.SUBMITTED, TaskStatus.QUEUED):
        raise ValueError("target must be SUBMITTED or QUEUED")
    now = now or _utcnow()
    task = store.get(task_id)
    if task is None or task.status != TaskStatus.PENDING_DEPENDENCY:
        return AdvanceResult(Outcome.SKIPPED, task)

    verdict, failure_reason, message = _decide(task, store, now)
    if verdict == "wait":
        return AdvanceResult(Outcome.WAITING, task)

    if verdict == "release":
        base = default_branch if task.release_policy == ReleasePolicy.MERGED else task.base_branch
        updated = store.conditional_update(
            task_id,
            expected_status=TaskStatus.PENDING_DEPENDENCY,
            expected_version=task.version,
            updates={"status": target, "base_branch": base, "released_at": now, "updated_at": now},
        )
        if updated is None:
            return AdvanceResult(Outcome.LOST_RACE, task)
        if on_released is not None:
            on_released(updated)
        return AdvanceResult(Outcome.RELEASED, updated)

    updated = store.conditional_update(
        task_id,
        expected_status=TaskStatus.PENDING_DEPENDENCY,
        expected_version=task.version,
        updates={
            "status": TaskStatus.FAILED,
            "failure_reason": failure_reason,
            "error_message": message,
            "completed_at": now,
            "updated_at": now,
        },
    )
    if updated is None:
        return AdvanceResult(Outcome.LOST_RACE, task)
    return AdvanceResult(Outcome.FAILED, updated, message)


def reevaluate_dependents(
    store: TaskStore,
    changed_task_id: str,
    *,
    now: Optional[datetime] = None,
    default_branch: str = "main",
    on_released: Optional[Callable[[TaskRecord], None]] = None,
) -> list[AdvanceResult]:
    """Hook for "A changed": call after A reaches a terminal state, opens a PR, or its PR merges.

    A dependent that fails here is itself a changed task, so failure cascades down the chain
    (C depends on B depends on A: A fails -> B fails -> C fails) instead of hanging.
    """
    results: list[AdvanceResult] = []
    queue: deque[str] = deque([changed_task_id])
    seen = {changed_task_id}
    while queue:
        current = queue.popleft()
        for dependent in store.list_dependents(current):
            result = advance(
                store, dependent.task_id, now=now, default_branch=default_branch, on_released=on_released
            )
            results.append(result)
            if result.outcome == Outcome.FAILED and dependent.task_id not in seen:
                seen.add(dependent.task_id)
                queue.append(dependent.task_id)
    return results


def reconcile_pending(
    store: TaskStore,
    *,
    now: Optional[datetime] = None,
    default_branch: str = "main",
    on_released: Optional[Callable[[TaskRecord], None]] = None,
) -> list[AdvanceResult]:
    """Periodic backstop (like reconcile-stranded-tasks): catches missed events and expired deadlines."""
    results: list[AdvanceResult] = []
    for pending in store.list_pending():
        result = advance(store, pending.task_id, now=now, default_branch=default_branch, on_released=on_released)
        results.append(result)
        if result.outcome == Outcome.FAILED:
            results.extend(
                reevaluate_dependents(
                    store, pending.task_id, now=now, default_branch=default_branch, on_released=on_released
                )
            )
    return results
