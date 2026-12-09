# Update 2 (Extend): E1 dependencies, E6 `get_invoice` MCP tool, D2 quality gates

Run: `cd update2_extend && python -m pytest -q` (stdlib + `pytest` + `pydantic` only; 129 tests).

Files: [e1_dependencies.py](./e1_dependencies.py), [e6_mcp_get_invoice.py](./e6_mcp_get_invoice.py), [d2_quality_gates.py](./d2_quality_gates.py), [test_update2.py](./test_update2.py). The first line of each code file names the AWS file it plugs into.

## What I found in the real repos (and how it changed the design)

- **`depends_on` already exists on `TaskRecord`** (`cdk/src/handlers/shared/types.ts`), but it holds *Linear sub-issue ids* for orchestrations, with `OrchestrationTable` as the source of truth. Reusing the name for task ids would be ambiguous. I kept `depends_on` as asked. In the real change use `depends_on_task_ids`, or reuse the field only if the orchestration reconciler is meant to own it.
- No `PENDING_DEPENDENCY` state and no `base_branch` today. `branch_name` is server-generated at create time (`create-task-core.ts`, step 4) and is `''` or `pending:pr_resolution` for repo-less and PR tasks, so a dependency's branch must be validated before use.
- `transitionTask` in `orchestrator.ts` already does `ConditionExpression: '#status = :fromStatus'`. E1's release is the same pattern plus a version check.
- The existing Linear reconciler releases a child when a predecessor is `COMPLETED` with `build_passed !== false`. `tests_green` is the default for the same reason; mine is stricter (`build_passed === true`).
- MCP servers live in `src/agentic_platform/mcp_server/<name>/server.py` (FastMCP), not in `tool/` or `service/`. `tool/` holds plain functions for agents.
- `UserAuth` has no `tenant_id` field. Verified JWT claims land in `UserAuth.metadata` (`token_auth_converter.py` passes the token payload), so the customer comes from claims there. `get_caller_user_id()` in `caller_identity.py` is the fail-closed pattern I copied.
- The agent's pre-PR checks already exist as `verify_build` / `verify_lint` in `agent/src/post_hooks.py`, with the verdict in `agent/src/pipeline.py`. Pre-merge checks are `.github/workflows/security-pr.yml` and the `security:*` mise tasks.

## E1: Task B depends on Task A, starts from A's branch

**Plugs in**

- `cdk/src/constructs/task-status.ts`: add `PENDING_DEPENDENCY` (pre-active, like `PENDING_UPLOADS`: no compute, no concurrency slot) and its `VALID_TRANSITIONS` row (`SUBMITTED | QUEUED | FAILED | CANCELLED`).
- `cdk/src/handlers/shared/create-task-core.ts`: validate before the `PutCommand` (cycle, ownership, same repo, branch is a safe ref, dependency not already dead), then store as `PENDING_DEPENDENCY` and call `advance()` once.
- `cdk/src/handlers/shared/orchestrator.ts`: call `reevaluate_dependents(A)` after `finalizeTaskOutcome`, `failTask`, and `cancel-task.ts`. The `on_released` callback is the existing orchestrator `InvokeCommand`.
- Mirror new API fields in `cli/src/types.ts` and `web/src/core/api/types.ts` (`mise run check:types-sync` fails otherwise).

**Shape changes**

- Request: `depends_on[]` (max 5), `base_branch?`, `release_policy` (`pr_opened | tests_green | merged`, default `tests_green`), `max_wait_s`.
- Record: those, plus `dependency_deadline`, `released_at`, `failure_reason` (`dependency_failed | dependency_timeout`), `version`.
- B's `base_branch` is A's `branch_name` (single dependency), or must be explicitly one of the dependencies' branches when there are several. Under `merged` it resolves to the default branch at release, because A's branch may be deleted after merge.

**Tradeoffs**

- *`depends_on` on the task record vs a separate table*: the record is the source of truth for B (one read). DynamoDB can't index a list attribute, so A -> dependents needs reverse edges. Use a small `TaskDependencyTable` (PK `dependency_id`, SK `dependent_id`), written in the same transaction as B. An in-record-only design forces a scan.
- *`pr_opened` vs `tests_green` vs `merged`*: `pr_opened` is fastest, but B may build on red or soon-to-be-rewritten code. `tests_green` is safe without a human in the loop. `merged` gives the cleanest base but blocks on review latency (hence the deadline).
- *`FAILED` + `failure_reason` vs a new `BLOCKED` state*: I used `FAILED`, so no new terminal state touches the scoreboard, TTL and CLI. A distinct `BLOCKED` is nicer to read but is a wider change.

**Atomic release**: `advance()` does a conditional write on `(status == PENDING_DEPENDENCY, version == v)`. Only the winner runs `on_released`. Losers get `LOST_RACE` or `SKIPPED`. Real form: `UpdateItem` with `ConditionExpression: '#status = :pending AND #version = :v'` and `SET #version = #version + :one`.

**Can go wrong**

- Crash between the winning write and the orchestrator invoke leaves B stuck in `SUBMITTED`. The existing `reconcile-stranded-tasks` is the backstop. Document that it must cover this.
- A missed event leaves B pending. `reconcile_pending()` (scheduled) and `max_wait_s` guarantee it ends.
- `pr_opened`/`tests_green` B is already running when A later fails. It is not killed; this is documented behavior.
- Cycles can't arise from server-generated ids. They appear only with batch submit by local key, or if dependencies become editable. Both go through `check_acyclic`.
- Multi-parent branches: only one parent branch is the base (no octopus merge).
- Don't leak existence: another user's task id returns the same "not found" as a missing one.
- Batch writes should use `TransactWriteItems`. The sample writes sequentially after full validation.

**Tests**: normal release from A's branch, three policies, immediate release, 2- and 3-cycle plus self-loop plus loop through stored tasks (no writes), FAILED/CANCELLED/TIMED_OUT propagation, chain cascade, closed-unmerged PR, deadline timeout, dead dependency rejected, 16-thread double-release (exactly one start), stale-reader and stale-version rejection, ownership/repo/branch validation.

## E6: read-only MCP `get_invoice(invoice_id)`

**Plugs in**: new `src/agentic_platform/mcp_server/billing_mcp_server/server.py` (FastMCP, same layout as `bedrock_kb_mcp_server`; `register_tools()` is the glue). Identity comes from `core/context/request_context.py` (`get_auth_context`, `get_auth_token`). Replace the stand-in auth classes with the real imports. Add env `BILLING_API_BASE_URL`.

**API shape**

- Tool input: `invoice_id` only. There is no customer argument for the model to fill in.
- Upstream: `GET {base}/v1/customers/{customer_id}/invoices/{invoice_id}` with the caller's bearer token forwarded so the billing API enforces authz too.
- Output: `{invoice: {allow-listed fields, line_items, line_items_total}, truncated, notice?}`.

**Controls**

- Fail closed without a verified `user` auth and exactly one customer claim (conflicting claims are rejected). The upstream response's `customer_id` is re-checked before returning; a mismatch or missing value raises `PermissionError`.
- `invoice_id` must `fullmatch` `[A-Za-z0-9][A-Za-z0-9_-]{2,63}` (`fullmatch`, because `$` accepts a trailing newline) and is also URL-quoted. Blocks `../`, `?`, `#`, `%2F`, schemes, whitespace.
- GET-only transport interface (no method argument), redirects disabled, base URL must be plain http(s).
- 3 attempts, per-attempt timeout, a 10s total budget, exponential backoff with jitter, retry only on timeouts/connection errors/408/425/429/5xx. Never retry 4xx.
- Output shaping: field allow-list (drops card/payment fields), string clipping, line items shrink until the JSON fits 6000 chars, and a body over 2 MiB is refused.

**Tradeoffs / can go wrong**

- If the API returns a distinct 403 for other customers' invoices, that confirms the id exists. Scoping the URL by customer lets a well-behaved API answer 404 instead; the response re-check is the backstop.
- Invoice free text is attacker-influenced data entering the model context (prompt injection). It is clipped, but the tool description should also say the content is data.
- The allow-list silently drops new upstream fields; that is the safe default, but someone must add fields deliberately.
- Retries of a GET are safe; this must not be copied to any write tool.

**Tests**: owner read (URL, auth header, dropped fields), customer from JWT not input, claim-name variants, cross-customer/absent customer in response, 401/403/404, missing/service/conflicting/malformed identity (upstream never called), 16 bad invoice ids, retry on timeout and 503/429 with backoff, bounded give-up, no retry on 4xx, total deadline, bad JSON, huge payload truncation, byte-cap refusal, GET-only against a real local HTTP server including an unfollowed redirect, MCP registration.

## D2: quality gates for human and agent code

**Plugs in**

- Pre-PR: `agent/src/post_hooks.py` (next to `verify_build`/`verify_lint`) and `agent/src/pipeline.py` (verdict before `ensure_pr`).
- Pre-merge: required checks in `.github/workflows/build.yml` and `security-pr.yml`, plus CODEOWNERS/branch protection for approval. `ABCA_COMMANDS` in the file maps the gates to `mise run build|lint|security:sast:range|test:integration`.

**Stages**

- *Pre-PR (author-side, cheap first)*: forbidden paths, diff size, lint, typecheck, unit tests. Forbidden paths: `.github/workflows/*`, CODEOWNERS, `.env*`, keys/certs, `secrets/`, `.aws/`, `.git/`, and any path escaping the repo. Matching is normalized and case-insensitive, and renames list both paths.
- *Pre-merge*: forbidden paths again (an agent can push without the hook), SAST, integration tests, human approval. Approval counts only from a distinct human who is not the PR author, not a bot, on the current head commit. Any outstanding changes-requested blocks.
- Forbidden paths are enforced for agent changes only. Humans changing workflows go through CODEOWNERS review, not a hard block.

**Tradeoffs / can go wrong**

- `fail_fast=False` gives the agent every failure in one pass. `fail_fast=True` saves compute.
- A gate that raises fails closed. A timeout is reported as "did not finish", not as a test failure (matches the existing 30-min verify ceiling note in `post_hooks.py`).
- Path blocklists are incomplete by nature. Pair with CODEOWNERS and `security:secrets` (gitleaks) for content.
- Agents can edit gate config (`mise.toml`, hook configs); consider adding those to `forbidden_patterns`.
- Don't make approvals count from the agent's own identity; that is the check the author rule enforces.

**Tests**: clean pass, each command gate failing, timeout wording, 13 forbidden-path variants (traversal, case, rename), size limits, fail-fast vs collect-all, gate exception fails closed, human exemption, missing tool, SAST/integration failures, approval edge cases (author, bot, stale sha, changes-requested, superseding review, two required), pre-merge re-check, stage independence.

## AGENTS.md: what goes in, what stays out

**`sample-autonomous-cloud-coding-agents/AGENTS.md`**

- In: one row in "Where to make changes" for task dependencies (primary: `cdk/src/handlers/shared/` + `task-status.ts`; also update the `cli`/`web` type mirrors and the transition table in `docs/design/ORCHESTRATOR.md`). One "Common mistakes" line: *PENDING_DEPENDENCY -> SUBMITTED must go through the conditional release path; never start B from a trigger directly.* Add "new task state" to the existing "Ask first" list. Quality gate rule: agents run `mise run lint` and `mise run build` before finishing, and never edit `.github/workflows/` (already under "Ask first").
- Out: policy semantics (`pr_opened` vs `merged`), diff thresholds, forbidden-path list. These belong in `docs/design/` and in code/CI, which enforce them. Prose in `AGENTS.md` is advisory and an agent can ignore it.

**`sample-agentic-platform/src/agentic_platform/AGENTS.md`** (MCP Servers section)

- In: add `billing_mcp_server` to the structure listing. Two rules: *MCP tools derive identity from `get_auth_context()`, never from tool arguments*, and *read-only tools use GET only*. Tests go under `tests/unit/`, with a new `mcp_server/` folder (none exists yet).
- Out: invoice schema, billing URLs, env values and retry numbers. They go stale and live in the server's README and code.

---

## What I verified myself

- Ran `pytest -v` locally in a clean `.venv` (Python 3.13) — **129 / 129 tests passed in 0.96s** across E1 (concurrency, cycles, failure propagation), E6 (JWT tenant isolation, injection, retries, truncation), and D2 (pre-PR vs pre-merge quality gates).
- Opened `sample-autonomous-cloud-coding-agents/cdk/src/handlers/shared/types.ts` and confirmed `depends_on` already exists for Linear sub-issues, and verified `src/agentic_platform/mcp_server/` is where FastMCP servers actually live in Repo 2.
