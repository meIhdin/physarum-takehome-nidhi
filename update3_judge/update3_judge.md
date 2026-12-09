# Update 3 (Judge): review of two AI-written designs

Run: `cd update3_judge && ../.venv/bin/python -m pytest -q` (stdlib + `pytest` + `pydantic`; 78 tests, all pass).

Files: [test_j1_dependencies.py](./test_j1_dependencies.py) (reuses [../update2_extend/e1_dependencies.py](../update2_extend/e1_dependencies.py) via [conftest.py](./conftest.py)), [j2_secure_tool.py](./j2_secure_tool.py), [test_j2_secure_tool.py](./test_j2_secure_tool.py).

I also checked the tests can fail. I broke one safeguard at a time in a temp copy (no conditional write, no cycle check, raw header logging, no owner check, no `resource_id` validation) and each break turned tests red.

---

## J1: "Add `depends_on`, run a function every minute, start tasks whose dependencies are COMPLETED"

**Right**

- `depends_on` on the task is the right data model. B reads one record.
- A periodic sweep is a good *backstop*. It catches missed events and expired waits.

**Risky**

| Problem                              | Why it matters                                                                                                                                                                                                                                                  |
| ------------------------------------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Full-table scan every minute         | Cost and latency grow with all tasks, not with waiting tasks. DynamoDB scans eat read capacity. Up to 60 s of idle time after A finishes. Fix: only look at `PENDING_DEPENDENCY` tasks (a sparse GSI, or a reverse-edge table) and trigger on A's completion. |
| Check-then-act race                  | Two overlapping scans (or a scan plus a manual trigger) both see A done and both start B. That means two agents, two PRs, double spend.                                                                                                                         |
| "COMPLETED" is ambiguous             | PR opened, tests green and PR merged are three different moments. B can build on red or soon-to-be-rewritten code. E1 makes it an explicit `release_policy` (`pr_opened` / `tests_green` / `merged`).                                                   |
| Nothing says what happens on failure | A failed, was cancelled or timed out, or its PR was closed unmerged: B waits forever.                                                                                                                                                                           |
| Cycles                               | A -> B -> A means nobody ever starts. It must be caught at submit time.                                                                                                                                                                                         |

**The 3 tests to demand** (all in `test_j1_dependencies.py`)

1. `test_j1_1_two_concurrent_scans_start_b_exactly_once`. A barrier forces both scans to read B as pending before either writes. Expect exactly one start (`RELEASED` + `LOST_RACE`). A control test shows the naive check-then-act version starts B twice, so the harness can detect the bug.
2. `test_j1_2_dead_upstream_never_starts_b_and_b_does_not_hang`. Cases: failed, cancelled, timed out, PR closed unmerged (task done, or still running). B and a downstream C both end `FAILED` with `failure_reason=dependency_failed` and a message. Nothing is left pending, and later scans don't touch them.
3. `test_j1_3_cycles_are_rejected_before_saving`. Cases: A->B->A, A->B->C->A, self-loop, and a cycle through an already-stored task. All raise `CycleError` and leave the store unchanged.

**Keep vs change**

- Keep: `depends_on`, a periodic sweep.
- Change: make completion **event-driven** (A's terminal-state hook, PR webhook calls `reevaluate_dependents(A)`) and make the sweep the backstop only.
- Change: start B with **one conditional write** (`status == PENDING_DEPENDENCY AND version == v`, then bump the version). Only the winner invokes the orchestrator.
- Change: store the policy that defines "done", plus a deadline (`max_wait_s`).
- Change: fail dependents on a dead upstream and cascade down the chain.
- Still open: a crash between the winning write and the orchestrator invoke leaves B in `SUBMITTED`. ABCA's `reconcile-stranded-tasks` must cover that.

---

## J2: "URL built from a model value, shared admin key in a repo `.env`, user token in the task record, headers logged on failure"

| # | Problem                                  | Severity           | Why dangerous                                                                                                                                                                             | Fix in `j2_secure_tool.py`                                                                                                                                                                                |
| - | ---------------------------------------- | ------------------ | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 1 | URL built from a model-supplied value    | **Critical** | Prompt injection turns into SSRF (cloud metadata at `169.254.169.254`, internal admin services). `../` or `@host` reaches other endpoints, and the caller's auth header goes along. | Base URL is validated config: HTTPS, DNS name, no credentials or query. The model supplies only `resource_id` (`fullmatch` regex), quoted into one path segment. Redirects are off.                     |
| 2 | Shared admin key in `.env` in the repo | **Critical** | A committed secret lives in git history and every clone. One key for everyone means no per-user audit and a huge blast radius. Rotation means a redeploy.                                 | `SecretProvider` injected (`AwsSecretsManagerProvider`), short TTL cache so rotation works, fails closed. The module never reads env or files (test checks imports). Least-privilege key.               |
| 3 | User token stored in the task record     | **High**     | Long-lived credential at rest in DB, backups, exports and logs. Anyone who can read tasks can impersonate the user. Stale after the token expires or is revoked.                          | Token and tenant come from the request context (verified JWT), used for that call only. `TaskRecord` has no credential field (test checks). `CallerContext.token` is hidden from `repr()`.            |
| 4 | Headers logged on failure                | **High**     | Failures are exactly when logs get shipped, searched and pasted into tickets. `Authorization`, `Cookie` and API keys end up in log storage.                                           | `redact_headers` blanks any header whose name matches auth/cookie/token/secret/api-key (any casing). It scrubs bearer and JWT-shaped strings in other values. The error returned to the model is generic. |

**How access and data scope should work instead**

- Identity comes from the verified JWT, never from tool arguments. The tenant segment in the URL is the caller's, not the model's.
- The caller must **own the task and share its tenant**. "Missing" and "not yours" return the same `Task not found`.
- The service key proves *which service* is calling. The user token proves *on whose behalf*. The downstream API still enforces authorization.
- The tenant on the response is checked again. Output is allow-listed. Missing caller context, claims or secret all fail closed.
- Not covered here: egress allow-listing (network layer), rate limits, secret-store audit, TLS pinning.

---

## Reflection

- `agentic_chat` was not wired to the memory gateway at `d94cc2f`, so I verify behaviour in the code path, not in the docs or the README.
- `depends_on` already existed for Linear sub-issues in `types.ts`, so I check for name collisions before designing new fields.
- Existing code already had the right patterns (`transitionTask` conditional writes, `get_caller_user_id` failing closed). I reused them instead of inventing new ones.
- I now ask three questions of every AI suggestion: what runs twice, what never finishes, and what gets stored or logged.

---

## What I verified myself

- Ran the full test suite (`pytest -v`) locally in `.venv` (Python 3.13) — **207 / 207 tests passed in 0.73s** (129 tests in Update 2 + 78 tests in Update 3).
- Verified the J1 control test (`test_j1_control_naive_check_then_act_scheduler_double_starts`) confirms the naive check-then-act scheduler double-starts Task B, while the conditional-write implementation starts it once.
- Checked `j2_secure_tool.py` tests cover SSRF (`169.254.169.254`, `../`), injected secret provider without `.env`/`os`, no credential fields on `TaskRecord`, and case-insensitive header redaction on failure.
