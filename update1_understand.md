# Update 1 – Understanding the two repos

Repos read (real files, not guessed):

- **ABCA** = `sample-autonomous-cloud-coding-agents` (checked-out HEAD `681770d`)
- **Platform** = `sample-agentic-platform` (HEAD `d94cc2f`, matches the commit you gave)

Paths below are relative to each repo root.

---

## U1 – ABCA: `bgagent submit --repo X --task "fix the typo in the README"` → PR

### Step by step

1. **CLI** – `cli/src/commands/submit.ts` → `makeSubmitCommand()`
   - Checks flags locally (max-turns 1–500, budget range, etc.).
   - `--repo` given and no `--workflow` → sends `workflow_ref = coding/new-task-v1` explicitly (so it opens a PR).
   - Calls `ApiClient.createTask()` (`cli/src/api-client.ts`) = `POST /tasks`.
2. **API edge** – `cdk/src/constructs/task-api.ts`
   - WAF web ACL, API throttle 60 rps / burst 100, Cognito authorizer.
3. **Create handler** – `cdk/src/handlers/create-task.ts` → `handler()`
   - Gets `userId` from the JWT (`extractUserId`), parses the body, reads `Idempotency-Key`.
   - Calls `createTaskCore()` in `cdk/src/handlers/shared/create-task-core.ts`.
4. **`createTaskCore()` checks, in this order (all before any compute):**
   - Workflow ref is valid and its model is on the allow-list.
   - Repo format is `owner/repo`.
   - **Repo is onboarded** – `lookupRepo()` (`shared/repo-config.ts`) reads RepoTable. Not onboarded → 422.
   - Input validation (description, issue/PR numbers, attachments, approval settings).
   - **Idempotency** replay check (same user + key → return the old task).
   - **Budget admission** – `checkBudgetAdmission()` (`shared/budgets.ts`). Monthly hard stop for user or team → 429. Fails closed (503).
   - **Bedrock Guardrail** on the task text (`ApplyGuardrailCommand`). Blocked → 400. Guardrail error → 503 (fail closed).
5. **Task record written** – `PutCommand` to TaskTable (status `SUBMITTED`, `attribute_not_exists(task_id)`), plus a best-effort `task_created` event in TaskEventsTable.
6. **Orchestrator invoked async** – `InvokeCommand` (`Event`) on `ORCHESTRATOR_FUNCTION_ARN`. API returns 201.
7. **Orchestrator** – `cdk/src/handlers/orchestrate-task.ts` (Lambda Durable Execution, each `context.step` is checkpointed):
   1. `load-task`, `load-blueprint` (per-repo config).
   2. `admission-control` → `admissionControl()` (`shared/orchestrator.ts`). Atomic counter in UserConcurrencyTable. Over the cap → task goes `QUEUED`, not failed.
   3. `pre-flight` → `runPreflightChecks()` (`shared/preflight.ts`). Resolves GitHub token, checks GitHub reachable, repo access / push permission. Fail → `failTask` + `preflight_failed` event.
   4. `hydrate-context` → `hydrateAndTransition()`. `SUBMITTED → HYDRATING`. Calls `hydrateContext()` (`shared/context-hydration.ts`), screens it with the guardrail, builds the payload.
   5. `start-session` → `resolveComputeStrategy()`, then `AgentCoreComputeStrategy.startSession()` (`shared/strategies/agentcore-strategy.ts`) = `InvokeAgentRuntime`. Then `HYDRATING → RUNNING`. (ECS and Lambda-MicroVM strategies sit beside it.)
8. **Agent container** – `agent/src/server.py`
   - `POST /invocations` (`invoke_agent`) returns "accepted" right away and starts a background thread (`_run_task_background`).
   - A heartbeat thread writes `agent_heartbeat_at` every 45 s (`_heartbeat_worker`).
9. **Pipeline** – `agent/src/pipeline.py` → `run_task()`
   - `task_state.write_running()` → `setup_repo()` (`agent/src/repo.py`: clone, branch, baseline build).
   - `_execute_agent_step()` → workflow runner → `run_agent()` (`agent/src/runner.py`, Claude Agent SDK over Bedrock).
   - The agent edits the README.
   - **Post-hooks** (`agent/src/post_hooks.py`): `ensure_committed` → `verify_build` → `verify_lint` → `ensure_pr()` (pushes and opens the PR with `gh`).
   - `_apply_delivery_gate()` → `task_state.write_terminal(COMPLETED, pr_url…)`.
10. **Orchestrator finishes** – `pollTaskStatus()` reads DynamoDB every 30 s until terminal, then `finalizeTask()` (`shared/orchestrator.ts`) emits events and calls `decrementConcurrency()`. Payload is deleted from S3 for ECS/MicroVM.
11. **Budget bookkeeping** – TaskTable stream → `cdk/src/handlers/budget-rollup.ts` adds `cost_usd` to BudgetTable.

### Where task state lives

- **TaskTable** (DynamoDB) is the source of truth. State machine = `VALID_TRANSITIONS` in `cdk/src/constructs/task-status.ts`. Writers use conditional updates (`transitionTask`).
- **TaskEventsTable** = audit trail / progress events.
- **UserConcurrencyTable** = active-task counter. **BudgetTable** = spend rollups. **RepoTable** = onboarding + blueprint config.
- The agent writes to the same TaskTable (`agent/src/task_state.py`: `write_running`, `write_heartbeat`, `write_terminal`).
- The orchestrator is just a poller of that row. It does not talk to the container directly.

### If the runtime crashes halfway

- **Python error inside the pipeline** → `run_task`'s `except` writes `FAILED` (`pipeline.py` ~L1982). `server.py::_run_task_background` has a backup `FAILED` write.
- **Hard crash / OOM (no Python code runs)** → heartbeat goes stale. `evaluateAgentHeartbeat()` (`shared/agent-heartbeat.ts`): 120 s grace, 240 s stale. `pollTaskStatus` sets `sessionUnhealthy` → `finalizeTask` marks `FAILED` "Agent session lost".
- **ECS only**: `orchestrate-task.ts` also polls the ECS task and fails the task if ECS says failed, or "exited 0 but DDB never went terminal".
- **Backstops**: `reconcile-stranded-tasks.ts` (no heartbeat after 1200 s; 7200 s when waiting on approval), `reconcile-stranded-orchestrations.ts`, `reconcile-concurrency.ts` (recomputes the counter from real tasks so slots don't leak).
- No resume of the coding work. Task ends `FAILED`; any pushed commits stay on the branch. Only the *session start* is auto-retried once (`startSessionWithRetry`).

### Where each control is enforced

| Control                     | Where                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| --------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Budgets (fleet)**   | Admission: `createTaskCore` → `checkBudgetAdmission` (`shared/budgets.ts`). Rollup/alerts: `handlers/budget-rollup.ts`                                                                                                                                                                                                                                                                                                                                                  |
| **Budget (per task)** | `max_budget_usd` = task value, else blueprint (`hydrateAndTransition`) → `ClaudeAgentOptions.max_budget_usd` (`runner.py` ~L603). `max_turns` same way (default → blueprint → task)                                                                                                                                                                                                                                                                                 |
| **Concurrency**       | `admissionControl()` (`MAX_CONCURRENT_TASKS_PER_USER`; code default 3, CDK default 10 in `constructs/task-orchestrator.ts`). Over cap → `QUEUED`, picked up by `reconcile-admission-queue.ts`. API throttle in `task-api.ts`                                                                                                                                                                                                                                        |
| **Policy rules**      | Cedar engine: `agent/src/policy.py` (`PolicyEngine`), wired in `runner.py::_initialize_policy_engine_and_hooks` → `agent/src/hooks.py` (PreToolUse). Rules: `agent/policies/hard_deny.cedar` (absolute), `soft_deny.cedar` (human approval via `bgagent approve/deny`). Blueprint `cedar_policies` ride in the payload. Tool lockdown: `_DISALLOWED_TOOLS` / `_resolve_allowed_tools` in `runner.py`. Input side: Bedrock Guardrail at submit + hydration |
| **Isolation**         | One AgentCore runtime session per task (random `runtimeSessionId`). Per-task **SessionRole** with `{user_id, repo, task_id}` tags for DDB/S3 (`agent/src/aws_session.py`, fails closed). VPC with HTTPS-only egress (`constructs/agent-vpc.ts`) + DNS firewall (`constructs/dns-firewall.ts`). Env scrubbed before the SDK runs (`_setup_agent_env`). Repo-committed Linear MCP stripped                                                                       |

---

## U2 – Agentic platform: "Summarise what we discussed yesterday"

### Reality check first (important)

At this commit, **`agentic_chat` does not read or write chat history at all.** It cannot answer "what we discussed yesterday". Evidence:

- `agent/agentic_chat/agent/agentic_chat_agent.py` only sends `request.message` text to Strands. No history, no memory call.
- Its only tool is `calculator`.
- `prompt/agentic_chat_prompt.py` (`SYSTEM_PROMPT`) is never imported by the agent.
- No agent in `src/` calls `MemoryGatewayClient`. `langgraph_chat/chat_controller.py` still has `# TODO: Implement memory retrieval`.
- The memory gateway exists and works (below). It's just not wired in.

### The path as it exists today

1. **Client → ALB** (internal ALB, group `platform`, path `/agentic-chat`; `k8s/helm/values/applications/agentic-chat-values.yaml`, chart `k8s/helm/charts/agentic-service`). Request = `POST …/api/agentic-chat/stream` with `Authorization: Bearer <Cognito JWT>`.
2. **Thin server** – `agent/agentic_chat/server.py`
   - FastAPI. `/stream` turns `StreamEvent`s into SSE lines. `/invoke` and `/invocations` are non-streaming. `/health` and `/ping` for probes.
   - Calls `configuration_server_middleware(app, "/api/agentic-chat")`.
3. **Middleware** – `core/middleware/configure_middleware.py` (execution order: CORS → `PathTransformMiddleware` → `AuthMiddleware` → `RequestContextMiddleware`)
   - **JWT identity enters here:** `core/middleware/auth/auth_middleware.py::AuthMiddleware.dispatch`
     - `token_verifier.py::CognitoTokenVerifier` checks the signature (RS256, Cognito JWKS; `verify_aud=False`).
     - `token_auth_converter.py::CognitoTokenAuthConverter` turns claims into `AgenticPlatformAuth` (`sub` → `user_id`, user client vs M2M client).
     - Skipped when `ENVIRONMENT=agentcore` (AgentCore does auth) and mocked as `test-user-123` when `ENVIRONMENT=local`.
   - `request_context_middleware.py` stores the auth object and raw token in contextvars (`core/context/request_context.py`: `get_auth_context`, `get_auth_token`).
4. **Business logic (thin)** – `agent/agentic_chat/controller/agentic_chat_controller.py`: `invoke()` / `create_stream()` just call the agent. Module-level `StrandsAgenticChatAgent()`. Nothing else.
5. **Agent** – `agent/agentic_chat/agent/agentic_chat_agent.py::StrandsAgenticChatAgent`
   - Builds a Strands `Agent` with `OpenAIModel` pointed at the LiteLLM proxy (`LLMGatewayClient.get_client_info()`).
   - `invoke_stream()` → `agent.stream_async(text)` → `streaming/strands_converter.py::StrandsStreamingConverter` → platform `StreamEvent`s → SSE.
6. **LLM gateway** – LiteLLM proxy (`service/litellm_gateway/litellm_config.yaml`, helm chart `k8s/helm/charts/litellm`) → Bedrock. Model = `SONNET_LITELLM_MODEL_ID` (`core/models/model_config.py`).
7. **Answer streams back**: Bedrock → LiteLLM → Strands → `StrandsStreamingConverter` → `server.py::event_generator` → SSE (`start`, `text_delta`, `tool_call`, `done`, `error`…) → ALB → client.

### What goes to the model today

- Only the single latest user message text (`request.message.get_text_content().text`). No system prompt, no history, no memory, no retrieval.
- `session_id` is only echoed into stream events. Nothing is loaded by it.
- The caller's JWT is **not** forwarded to LiteLLM. `litellm_gateway_client.py::_get_headers` uses the static `LITELLM_KEY` (from Secrets Manager via ExternalSecret).

### Where chat history lives (built, but unused)

- **Read**: `core/client/memory_gateway/memory_gateway_client.py::get_session_context` → `POST /get-session-context` on `service/memory_gateway/server.py`.
- **Write**: `upsert_session_context` → `/upsert-session-context`.
- The client forwards the caller's JWT. The memory gateway has its own `AuthMiddleware`, and `service/memory_gateway/api/caller_identity.py::get_caller_user_id` overrides any `user_id` in the body. Fails closed with 403. Upsert only lets the owner overwrite a session (`pg_memory_client.py`).
- Backends: `MemoryClient` picks by `MEMORY_PROVIDER`: Postgres (`pg_memory_client.py`, tables `session_context`, `memory` with pgvector) or Bedrock AgentCore Memory (`bedrock_agentcore_memory_client.py`; default in the helm values).
- **To make "yesterday" work you would need to**:
  - In the controller: call `get_session_context` before the model and `upsert_session_context` after.
  - Add a time filter. `GetSessionContextRequest` only has `user_id` and `session_id`. `SessionContext` has no timestamps, though the PG table has `created_at`/`updated_at`.
  - Feed the history (or `get_memories` summaries) into the Strands agent and actually use `SYSTEM_PROMPT`.

### Why agents call gateways instead of holding AWS creds

Evidence: agent IRSA role (`infrastructure/modules/irsa/agent.tf`) = only `secretsmanager:GetSecretValue` on the agent secret. Bedrock permissions are only on the LiteLLM role (`irsa/litellm.tf`). DB/AgentCore memory permissions are only on the memory-gateway role (`irsa/memory_gateway.tf`).

**Pros**

- Agent pod compromise or prompt injection can't call Bedrock or the DB directly.
- One place for model routing, keys, rate limits and spend (LiteLLM).
- Swap backends (Postgres ↔ AgentCore Memory, Bedrock ↔ other model) without touching agents.
- Agents are small and substrate-portable (EKS / ECS / AgentCore).

**Cons**

- Extra network hop and latency. Gateways become shared failure points. Memory client timeout is 7 s.
- The agent still holds a static, shared LiteLLM key, so LiteLLM sees "the agent", not the end user. No per-user spend, though the memory gateway does scope by user.
- Identity propagation is inconsistent: JWT is forwarded to memory but not to LLM.
- More services to deploy, secure and monitor.

### Small things noticed (not fixed)

- `AuthMiddleware` excludes `/health` but not `/ping`, so a `/ping` probe without a token gets 401.
- `convert_token()` returns `None` for an unknown `client_id`; then `store_auth_result` would crash (500, not 401).

---

## U3 – One company running coding agents + chat agents

### Diagram

```
                     ┌───────────────────────── SHARED PLATFORM ─────────────────────────┐
 Users / Devs ──────►│ Identity (one Cognito/IdP → user_id, groups)                      │
 (CLI, chat UI)      │ Model gateway (allow-list, routing, rate limits, guardrails)      │
                     │ Cost & budgets (per user/team rollup, alerts)                     │
                     │ Audit + observability (task_id/session_id/user_id on every log)   │
                     │ Read-only tool gateway (MCP): repo config, internal docs, search  │
                     │ Org knowledge (retrieval) – READ for both                         │
                     └───────────────┬───────────────────────────────┬───────────────────┘
                                     │                               │
            ┌────────────────────────▼───────────┐      ┌────────────▼───────────────────────┐
            │ CODING PLANE (ABCA) – keep separate│      │ CHAT PLANE (Platform) – keep sep.  │
            │ • Durable orchestrator + TaskTable │      │ • Stateless pods, short requests   │
            │ • Long VM/session per task (hours) │      │ • Session memory per user          │
            │ • Shell + git + cloned repo        │      │ • No shell, no repo, no git egress │
            │ • GitHub tokens, per-task          │      │ • Gateway key only, no AWS perms   │
            │   SessionRole, DNS-firewalled VPC  │      │ • Content guardrails, streaming SSE│
            │ • Cedar hard/soft deny + approvals │      │ • Memory writes (user-scoped)      │
            └────────────────────────────────────┘      └────────────────────────────────────┘
```

**Share:** identity, model access, budgets/cost, audit, read-only tools and knowledge.
**Keep separate:** compute and network, credentials, policy model, task state, anything that writes to memory or code.

### What the coding agent gains from the gateways

- **Already started in ABCA**: `agent/src/gateway_tools.py` + `cdk/src/constructs/tool-gateway.ts` expose one tool (`abca_repo_config`) through an AgentCore Gateway (SigV4). Same pattern, more tools.
- **Model gateway**: one place for model allow-list, fallback, throttling, company-wide spend. Today ABCA calls Bedrock directly from the task (`CLAUDE_CODE_USE_BEDROCK` in `runner.py::_setup_agent_env`).
- **Retrieval gateway**: coding agent can look up internal docs, ADRs and runbooks without extra creds.
- **Memory gateway**: remember user and repo preferences across tasks. (ABCA has its own `agent/src/memory.py`, which would be replaced or bridged.)
- **Shared MCP tools** (Jira, Athena, code-graph…) with one permission model instead of per-repo `.mcp.json`.

### What gets hard

- **Identity mismatch**: ABCA passes `user_id` via task payload and STS session tags. Platform passes a JWT (or a static gateway key). Need one identity that works in both.
- **Cost attribution**: ABCA tags spend per `{user, repo, task}` via STS session tags. LiteLLM uses its own keys. Must map them or lose per-task chargeback.
- **Long-running sessions through a proxy**: Claude Code sessions run for hours, stream, and use SDK timeouts (`API_TIMEOUT_MS`). A proxy adds failure modes and the heartbeat logic can misread them.
- **Two policy systems**: Cedar tool gating (coding) vs guardrails/prompt rules (chat). Tool results flowing between them need consistent trust labels.
- **Tenant data scoping**: memory today is scoped by `user_id` only. Coding needs repo/team scope too.
- **Coupled deploys and outages**: a gateway outage now stops both products.

### Two biggest risks of sharing

1. **Confused deputy and cross-agent data leak.** The coding agent runs shell with untrusted repo content and `bypassPermissions`. If it can reach shared memory, retrieval, or a shared gateway key, a prompt injection in a repo can read or write other users' chat memory or company knowledge, and chat can be poisoned with coding output. Mitigate: per-agent-type identity and scopes, read-only for coding by default, user-scoped tokens (not static keys), no memory writes from coding tasks.
2. **Noisy neighbour and cost/availability coupling.** Long, heavy coding runs share LiteLLM/Bedrock quota, gateway capacity and budgets with latency-sensitive chat. One runaway task can throttle chat, or exhaust a shared budget so chat stops. Mitigate: separate rate limits, separate budget scopes per agent type, and per-plane fallbacks (coding can still call Bedrock directly if the gateway is down).



---

## What I verified myself

- Opened `sample-agentic-platform/src/agentic_platform/agent/agentic_chat/agent/agentic_chat_agent.py` myself to double-check the surprising finding that chat history isn't wired in yet—confirmed it only passes the latest message text and only has the `calculator` tool, and checked `langgraph_chat/chat_controller.py` where `# TODO: Implement memory retrieval` is still there.
- Checked `sample-autonomous-cloud-coding-agents/cdk/src/handlers/shared/create-task-core.ts` and `agent/src/pipeline.py` to confirm the real admission checks before compute starts and the pipeline stages through PR creation.
- Verified `sample-agentic-platform` is checked out at the exact pinned commit `d94cc2f`.
