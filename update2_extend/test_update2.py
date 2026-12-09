"""Unit tests for update 2: E1 (dependencies), E6 (get_invoice MCP tool), D2 (quality gates)."""

from __future__ import annotations

import inspect
import json
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from pydantic import ValidationError

import d2_quality_gates as d2
import e1_dependencies as e1
import e6_mcp_get_invoice as e6

NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)

# =========================================================================== E1


def make_a(store: e1.InMemoryTaskStore, task_id: str = "A", **fields) -> e1.TaskRecord:
    record = e1.TaskRecord(
        task_id=task_id,
        user_id="u1",
        repo="acme/app",
        task_description="task A",
        status=fields.pop("status", e1.TaskStatus.RUNNING),
        branch_name=fields.pop("branch_name", f"bgagent/{task_id}"),
        created_at=NOW,
        **fields,
    )
    store.put_new(record)
    return record


def request(**overrides) -> e1.SubmitRequest:
    base = {"repo": "acme/app", "task_description": "task B", "depends_on": ["A"]}
    return e1.SubmitRequest(**{**base, **overrides})


def finish_a(store: e1.InMemoryTaskStore, task_id: str = "A", **fields) -> None:
    store.force_update(task_id, status=fields.pop("status", e1.TaskStatus.COMPLETED), **fields)


class TestE1Release:
    def test_b_waits_then_starts_from_a_branch(self):
        store, released = e1.InMemoryTaskStore(), []
        make_a(store, branch_name="bgagent/A/add-api")
        b = e1.submit_task(store, request(), user_id="u1", task_id="B", now=NOW, on_released=released.append)
        assert b.status == e1.TaskStatus.PENDING_DEPENDENCY
        assert b.base_branch == "bgagent/A/add-api"

        finish_a(store, build_passed=True)
        results = e1.reevaluate_dependents(store, "A", now=NOW, on_released=released.append)

        assert [r.outcome for r in results] == [e1.Outcome.RELEASED]
        b = store.get("B")
        assert b.status == e1.TaskStatus.SUBMITTED
        assert b.base_branch == "bgagent/A/add-api"
        assert b.released_at == NOW
        assert [t.task_id for t in released] == ["B"]

    def test_tests_green_fails_when_a_completes_without_a_green_build(self):
        store = e1.InMemoryTaskStore()
        make_a(store)
        e1.submit_task(store, request(), user_id="u1", task_id="B", now=NOW)
        finish_a(store, build_passed=None)  # COMPLETED but no green build recorded: can never satisfy tests_green
        e1.reevaluate_dependents(store, "A", now=NOW)
        assert store.get("B").status == e1.TaskStatus.FAILED

    def test_pr_opened_releases_while_a_is_still_running(self):
        store = e1.InMemoryTaskStore()
        make_a(store)
        e1.submit_task(store, request(release_policy="pr_opened"), user_id="u1", task_id="B", now=NOW)
        store.force_update("A", pr_url="https://github.com/acme/app/pull/1")
        e1.reevaluate_dependents(store, "A", now=NOW)
        b = store.get("B")
        assert b.status == e1.TaskStatus.SUBMITTED
        assert b.base_branch == "bgagent/A"

    def test_merged_waits_for_merge_and_starts_from_default_branch(self):
        store = e1.InMemoryTaskStore()
        make_a(store)
        e1.submit_task(store, request(release_policy="merged"), user_id="u1", task_id="B", now=NOW)
        finish_a(store, build_passed=True, pr_url="https://github.com/acme/app/pull/1", pr_state="open")
        e1.reevaluate_dependents(store, "A", now=NOW)
        assert store.get("B").status == e1.TaskStatus.PENDING_DEPENDENCY

        store.force_update("A", pr_state="merged")
        e1.reevaluate_dependents(store, "A", now=NOW, default_branch="main")
        b = store.get("B")
        assert (b.status, b.base_branch) == (e1.TaskStatus.SUBMITTED, "main")

    def test_already_satisfied_dependency_releases_at_submission(self):
        store = e1.InMemoryTaskStore()
        make_a(store, status=e1.TaskStatus.COMPLETED, build_passed=True)
        b = e1.submit_task(store, request(), user_id="u1", task_id="B", now=NOW)
        assert b.status == e1.TaskStatus.SUBMITTED

    def test_queued_target(self):
        store = e1.InMemoryTaskStore()
        make_a(store)
        e1.submit_task(store, request(), user_id="u1", task_id="B", now=NOW)
        finish_a(store, build_passed=True)
        result = e1.advance(store, "B", now=NOW, target=e1.TaskStatus.QUEUED)
        assert result.task.status == e1.TaskStatus.QUEUED
        with pytest.raises(ValueError):
            e1.advance(store, "B", target=e1.TaskStatus.RUNNING)


class TestE1Cycles:
    def test_two_task_cycle_rejected_before_any_write(self):
        store = e1.InMemoryTaskStore()
        batch = {"A": request(depends_on=["B"]), "B": request(depends_on=["A"])}
        with pytest.raises(e1.CycleError, match="cycle"):
            e1.submit_batch(store, batch, user_id="u1")
        assert store.list_pending() == []

    def test_three_task_cycle_rejected(self):
        batch = {
            "A": request(depends_on=["C"]),
            "B": request(depends_on=["A"]),
            "C": request(depends_on=["B"]),
        }
        with pytest.raises(e1.CycleError):
            e1.submit_batch(e1.InMemoryTaskStore(), batch, user_id="u1")

    def test_self_dependency_rejected(self):
        with pytest.raises(e1.CycleError):
            e1.submit_task(e1.InMemoryTaskStore(), request(depends_on=["X"]), user_id="u1", task_id="X")

    def test_new_task_cannot_close_a_loop_through_stored_tasks(self):
        store = e1.InMemoryTaskStore()
        make_a(store, "A", depends_on=["Z"])  # stored A already points at Z
        with pytest.raises(e1.CycleError):
            e1.submit_task(store, request(depends_on=["A"]), user_id="u1", task_id="Z")

    def test_valid_batch_chain_is_created_in_dependency_order(self):
        store = e1.InMemoryTaskStore()
        make_a(store, "ROOT", status=e1.TaskStatus.COMPLETED, build_passed=True)
        batch = {
            "second": request(depends_on=["first"], task_description="second"),
            "first": request(depends_on=["ROOT"], task_description="first"),
        }
        created = e1.submit_batch(store, batch, user_id="u1", now=NOW)
        assert created["first"].status == e1.TaskStatus.SUBMITTED  # ROOT already green
        assert created["second"].status == e1.TaskStatus.PENDING_DEPENDENCY
        assert created["second"].depends_on == [created["first"].task_id]
        assert created["second"].base_branch == created["first"].branch_name


class TestE1FailurePropagation:
    @pytest.mark.parametrize("status", [e1.TaskStatus.FAILED, e1.TaskStatus.CANCELLED, e1.TaskStatus.TIMED_OUT])
    def test_dependency_ending_badly_fails_b(self, status):
        store = e1.InMemoryTaskStore()
        make_a(store)
        e1.submit_task(store, request(), user_id="u1", task_id="B", now=NOW)
        finish_a(store, status=status)
        results = e1.reevaluate_dependents(store, "A", now=NOW)
        b = store.get("B")
        assert [r.outcome for r in results] == [e1.Outcome.FAILED]
        assert b.status == e1.TaskStatus.FAILED
        assert b.failure_reason == "dependency_failed"
        assert status.value in b.error_message
        assert b.completed_at == NOW

    def test_failure_cascades_down_a_chain(self):
        store = e1.InMemoryTaskStore()
        make_a(store)
        e1.submit_task(store, request(), user_id="u1", task_id="B", now=NOW)
        e1.submit_task(store, request(depends_on=["B"]), user_id="u1", task_id="C", now=NOW)
        finish_a(store, status=e1.TaskStatus.FAILED)
        e1.reevaluate_dependents(store, "A", now=NOW)
        assert store.get("B").status == e1.TaskStatus.FAILED
        assert store.get("C").status == e1.TaskStatus.FAILED

    def test_merged_policy_fails_when_pr_closed_unmerged(self):
        store = e1.InMemoryTaskStore()
        make_a(store)
        e1.submit_task(store, request(release_policy="merged"), user_id="u1", task_id="B", now=NOW)
        store.force_update("A", pr_url="u", pr_state="closed")
        e1.reevaluate_dependents(store, "A", now=NOW)
        assert store.get("B").status == e1.TaskStatus.FAILED

    def test_sweep_times_out_a_dependent_that_waits_too_long(self):
        store = e1.InMemoryTaskStore()
        make_a(store)
        e1.submit_task(store, request(max_wait_s=3600), user_id="u1", task_id="B", now=NOW)
        assert [r.outcome for r in e1.reconcile_pending(store, now=NOW + timedelta(minutes=30))] == [
            e1.Outcome.WAITING
        ]
        e1.reconcile_pending(store, now=NOW + timedelta(hours=2))
        b = store.get("B")
        assert (b.status, b.failure_reason) == (e1.TaskStatus.FAILED, "dependency_timeout")

    def test_submitting_against_a_dead_dependency_is_rejected(self):
        store = e1.InMemoryTaskStore()
        make_a(store, status=e1.TaskStatus.FAILED)
        with pytest.raises(e1.DependencyValidationError, match="never satisfy"):
            e1.submit_task(store, request(), user_id="u1", task_id="B")

    def test_cancelled_b_is_not_released(self):
        store, released = e1.InMemoryTaskStore(), []
        make_a(store)
        e1.submit_task(store, request(), user_id="u1", task_id="B", now=NOW)
        store.force_update("B", status=e1.TaskStatus.CANCELLED)
        finish_a(store, build_passed=True)
        results = e1.reevaluate_dependents(store, "A", now=NOW, on_released=released.append)
        assert [r.outcome for r in results] == [e1.Outcome.SKIPPED]
        assert released == []


class TestE1Idempotency:
    def test_concurrent_triggers_start_b_exactly_once(self):
        store, released = e1.InMemoryTaskStore(), []
        lock = threading.Lock()

        def on_released(task):
            with lock:
                released.append(task.task_id)

        make_a(store)
        e1.submit_task(store, request(), user_id="u1", task_id="B", now=NOW)
        finish_a(store, build_passed=True)

        barrier, outcomes = threading.Barrier(16), []

        def trigger():
            barrier.wait()
            result = e1.advance(store, "B", now=NOW, on_released=on_released)
            with lock:
                outcomes.append(result.outcome)

        threads = [threading.Thread(target=trigger) for _ in range(16)]
        [t.start() for t in threads]
        [t.join() for t in threads]

        assert released == ["B"]
        assert outcomes.count(e1.Outcome.RELEASED) == 1
        assert set(outcomes) <= {e1.Outcome.RELEASED, e1.Outcome.SKIPPED, e1.Outcome.LOST_RACE}
        assert store.get("B").version == 1

    def test_stale_reader_loses_the_version_check(self):
        class StaleStore(e1.InMemoryTaskStore):
            stale = None

            def get(self, task_id):
                return self.stale.model_copy(deep=True) if self.stale and task_id == self.stale.task_id else super().get(task_id)

        store, released = StaleStore(), []
        make_a(store)
        e1.submit_task(store, request(), user_id="u1", task_id="B", now=NOW)
        finish_a(store, build_passed=True)
        snapshot = store.get("B")  # a second trigger read B while it was still pending

        assert e1.advance(store, "B", now=NOW, on_released=released.append).outcome == e1.Outcome.RELEASED
        store.stale = snapshot
        second = e1.advance(store, "B", now=NOW, on_released=released.append)

        assert second.outcome == e1.Outcome.LOST_RACE
        assert len(released) == 1

    def test_version_check_rejects_a_release_decided_on_an_outdated_record(self):
        store, released = e1.InMemoryTaskStore(), []
        make_a(store)
        e1.submit_task(store, request(), user_id="u1", task_id="B", now=NOW)
        finish_a(store, build_passed=True)
        stale = store.get("B")
        # B is edited (still PENDING_DEPENDENCY) after the trigger read it: same status, new version.
        store.force_update("B", release_policy=e1.ReleasePolicy.MERGED)
        won = store.conditional_update(
            "B",
            expected_status=e1.TaskStatus.PENDING_DEPENDENCY,
            expected_version=stale.version,
            updates={"status": e1.TaskStatus.SUBMITTED},
        )
        assert won is None and store.get("B").status == e1.TaskStatus.PENDING_DEPENDENCY
        assert released == []

    def test_repeat_trigger_after_release_is_a_noop(self):
        store, released = e1.InMemoryTaskStore(), []
        make_a(store, status=e1.TaskStatus.COMPLETED, build_passed=True)
        e1.submit_task(store, request(), user_id="u1", task_id="B", now=NOW, on_released=released.append)
        again = e1.advance(store, "B", now=NOW, on_released=released.append)
        assert again.outcome == e1.Outcome.SKIPPED
        assert len(released) == 1


class TestE1Validation:
    def test_other_users_task_looks_like_it_does_not_exist(self):
        store = e1.InMemoryTaskStore()
        make_a(store)
        with pytest.raises(e1.DependencyValidationError, match="not found"):
            e1.submit_task(store, request(), user_id="someone-else")

    def test_dependency_must_target_same_repo(self):
        store = e1.InMemoryTaskStore()
        make_a(store)
        with pytest.raises(e1.DependencyValidationError, match="different repository"):
            e1.submit_task(store, request(repo="acme/other"), user_id="u1")

    def test_multiple_dependencies_need_an_explicit_base_branch(self):
        store = e1.InMemoryTaskStore()
        make_a(store, "A")
        make_a(store, "A2")
        with pytest.raises(e1.DependencyValidationError, match="base_branch is required"):
            e1.submit_task(store, request(depends_on=["A", "A2"]), user_id="u1")
        b = e1.submit_task(store, request(depends_on=["A", "A2"], base_branch="bgagent/A2"), user_id="u1")
        assert b.base_branch == "bgagent/A2"

    def test_base_branch_must_belong_to_a_dependency(self):
        store = e1.InMemoryTaskStore()
        make_a(store)
        with pytest.raises(e1.DependencyValidationError, match="one of the dependencies"):
            e1.submit_task(store, request(base_branch="main"), user_id="u1")

    @pytest.mark.parametrize("ref", ["--upload-pack=x", "a..b", "a b", "feature:x", "a//b", "x.lock"])
    def test_unsafe_base_branch_rejected_by_the_model(self, ref):
        with pytest.raises(ValidationError):
            request(base_branch=ref)

    def test_dependency_without_a_usable_branch_is_rejected(self):
        store = e1.InMemoryTaskStore()
        make_a(store, branch_name="pending:pr_resolution")
        with pytest.raises(e1.DependencyValidationError, match="no usable branch"):
            e1.submit_task(store, request(), user_id="u1")

    def test_too_many_or_duplicate_dependencies_rejected_by_the_model(self):
        with pytest.raises(ValidationError):
            request(depends_on=["A", "A"])
        with pytest.raises(ValidationError):
            request(depends_on=[f"T{i}" for i in range(e1.MAX_DEPENDENCIES + 1)])

    def test_task_without_dependencies_is_submitted_directly(self):
        b = e1.submit_task(e1.InMemoryTaskStore(), request(depends_on=[]), user_id="u1")
        assert b.status == e1.TaskStatus.SUBMITTED and b.dependency_deadline is None


# =========================================================================== E6

CUSTOMER = "cust_42"


def user_auth() -> e6.AgenticPlatformAuth:
    return e6.AgenticPlatformAuth(
        type="user", user=e6.UserAuth(user_id="user-1", metadata={"custom:customer_id": CUSTOMER})
    )


def invoice_body(**overrides) -> dict:
    return {
        "invoice_id": "INV-1001",
        "customer_id": CUSTOMER,
        "status": "paid",
        "currency": "USD",
        "total": 120.5,
        "line_items": [{"description": "Plan", "quantity": 1, "unit_price": 120.5, "amount": 120.5}],
        "card_number": "4111111111111111",
        **overrides,
    }


def ok(body: dict) -> e6.HttpResponse:
    return e6.HttpResponse(200, json.dumps(body).encode())


class FakeTransport:
    def __init__(self, *script):
        self.script, self.calls = list(script), []

    def get(self, url, headers, timeout):
        self.calls.append((url, headers, timeout))
        step = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if isinstance(step, Exception):
            raise step
        return step


def make_tool(transport, auth=None, **client_kwargs):
    sleeps = []
    client = e6.BillingClient(
        "http://billing.internal", transport, sleep=sleeps.append, jitter=lambda d: d, **client_kwargs
    )
    tool = e6.GetInvoiceTool(
        client, auth_provider=lambda: auth or user_auth(), token_provider=lambda: "jwt-token", max_output_chars=4000
    )
    return tool, sleeps


class TestE6Access:
    def test_owner_reads_own_invoice(self):
        transport = FakeTransport(ok(invoice_body()))
        tool, _ = make_tool(transport)
        result = tool.get_invoice("INV-1001")

        url, headers, _ = transport.calls[0]
        assert url == f"http://billing.internal/v1/customers/{CUSTOMER}/invoices/INV-1001"
        assert headers["Authorization"] == "Bearer jwt-token"
        assert result["invoice"]["total"] == 120.5
        assert "card_number" not in result["invoice"]  # not on the allow-list
        assert result["truncated"] is False

    def test_customer_comes_from_the_jwt_not_the_model(self):
        assert list(inspect.signature(e6.GetInvoiceTool.get_invoice).parameters) == ["self", "invoice_id"]
        transport = FakeTransport(ok(invoice_body()))
        make_tool(transport)[0].get_invoice("INV-1001")
        assert CUSTOMER in transport.calls[0][0]

    @pytest.mark.parametrize("claim", ["customer_id", "custom:tenant_id", "tenant_id"])
    def test_alternative_claim_names_work(self, claim):
        auth = e6.AgenticPlatformAuth(type="user", user=e6.UserAuth(user_id="u", metadata={claim: CUSTOMER}))
        assert e6.resolve_caller_identity(auth).customer_id == CUSTOMER

    def test_cross_customer_response_is_blocked(self):
        tool, _ = make_tool(FakeTransport(ok(invoice_body(customer_id="cust_other"))))
        with pytest.raises(PermissionError):
            tool.get_invoice("INV-1001")

    def test_response_without_customer_is_blocked(self):
        body = invoice_body()
        del body["customer_id"]
        with pytest.raises(PermissionError):
            make_tool(FakeTransport(ok(body)))[0].get_invoice("INV-1001")

    @pytest.mark.parametrize("status", [401, 403])
    def test_upstream_denial_is_permission_error(self, status):
        with pytest.raises(PermissionError):
            make_tool(FakeTransport(e6.HttpResponse(status, b"{}")))[0].get_invoice("INV-1001")

    def test_not_found(self):
        with pytest.raises(e6.InvoiceNotFound):
            make_tool(FakeTransport(e6.HttpResponse(404, b"{}")))[0].get_invoice("INV-9999")

    @pytest.mark.parametrize(
        "auth",
        [
            None,
            e6.AgenticPlatformAuth(type="service"),
            e6.AgenticPlatformAuth(type="user", user=e6.UserAuth(user_id="u", metadata={})),
            e6.AgenticPlatformAuth(
                type="user",
                user=e6.UserAuth(user_id="u", metadata={"customer_id": "a", "tenant_id": "b"}),  # conflicting
            ),
            e6.AgenticPlatformAuth(type="user", user=e6.UserAuth(user_id="u", metadata={"customer_id": "../x"})),
        ],
    )
    def test_missing_or_ambiguous_identity_fails_closed_without_calling_upstream(self, auth):
        transport = FakeTransport(ok(invoice_body()))
        tool = e6.GetInvoiceTool(
            e6.BillingClient("http://billing.internal", transport), auth_provider=lambda: auth
        )
        with pytest.raises(PermissionError):
            tool.get_invoice("INV-1001")
        assert transport.calls == []

    def test_default_auth_provider_reads_the_request_context(self):
        e6.set_auth_context(user_auth())
        try:
            transport = FakeTransport(ok(invoice_body()))
            tool = e6.GetInvoiceTool(e6.BillingClient("http://billing.internal", transport))
            assert tool.get_invoice("INV-1001")["invoice"]["invoice_id"] == "INV-1001"
        finally:
            e6.set_auth_context(None)


class TestE6InvoiceIdValidation:
    @pytest.mark.parametrize(
        "bad",
        [
            "../../admin", "INV-1/../x", "INV-1/items", "INV-1?x=1", "INV-1#frag", "INV%2F1", "INV-1\n",
            "http://evil.test", "INV 1", "", "ab", "-INV-1", "x" * 65, None, 1001, ["INV-1001"],
        ],
    )  # fmt: skip
    def test_rejected_before_any_request(self, bad):
        transport = FakeTransport(ok(invoice_body()))
        with pytest.raises(e6.InvoiceValidationError):
            make_tool(transport)[0].get_invoice(bad)
        assert transport.calls == []

    @pytest.mark.parametrize("good", ["INV-1001", "inv_2024_0007", "A1B", "x" * 64])
    def test_accepted(self, good):
        assert e6.validate_invoice_id(good) == good


class TestE6Resilience:
    def test_retries_timeouts_then_succeeds(self):
        transport = FakeTransport(TimeoutError(), TimeoutError(), ok(invoice_body()))
        tool, sleeps = make_tool(transport)
        assert tool.get_invoice("INV-1001")["invoice"]["status"] == "paid"
        assert len(transport.calls) == 3
        assert sleeps == [0.2, 0.4]  # exponential backoff

    def test_retries_transient_http_errors(self):
        transport = FakeTransport(e6.HttpResponse(503, b""), e6.HttpResponse(429, b""), ok(invoice_body()))
        make_tool(transport)[0].get_invoice("INV-1001")
        assert len(transport.calls) == 3

    def test_gives_up_after_bounded_attempts(self):
        transport = FakeTransport(TimeoutError())
        tool, _ = make_tool(transport, max_attempts=3)
        with pytest.raises(e6.BillingUnavailable, match="3 attempts"):
            tool.get_invoice("INV-1001")
        assert len(transport.calls) == 3

    @pytest.mark.parametrize("status", [400, 404])
    def test_client_errors_are_not_retried(self, status):
        transport = FakeTransport(e6.HttpResponse(status, b"{}"))
        with pytest.raises(e6.BillingError):
            make_tool(transport)[0].get_invoice("INV-1001")
        assert len(transport.calls) == 1

    def test_total_deadline_caps_attempts_and_shrinks_per_call_timeout(self):
        now = [0.0]

        class SlowTransport(FakeTransport):
            def get(self, url, headers, timeout):
                now[0] += 0.6
                return super().get(url, headers, timeout)

        transport = SlowTransport(TimeoutError())
        client = e6.BillingClient(
            "http://billing.internal", transport, total_timeout_s=1.0, per_attempt_timeout_s=3.0,
            clock=lambda: now[0], sleep=lambda s: None, jitter=lambda d: d,
        )  # fmt: skip
        with pytest.raises(e6.BillingUnavailable):
            client.get_invoice(CUSTOMER, "INV-1001")
        assert len(transport.calls) == 2
        assert transport.calls[1][2] == pytest.approx(0.4)

    def test_invalid_json_and_wrong_shape(self):
        for body in (b"<html>", b"[1,2]"):
            with pytest.raises(e6.BillingError):
                make_tool(FakeTransport(e6.HttpResponse(200, body)))[0].get_invoice("INV-1001")

    def test_base_url_must_be_plain_http_url(self):
        for url in ("file:///etc/passwd", "http://user:pw@host", "ftp://host", "http://host?x=1", "nonsense"):
            with pytest.raises(ValueError):
                e6.BillingClient(url)


class TestE6Truncation:
    def test_many_line_items_are_cut_and_labelled(self):
        items = [{"description": f"item {i} " + "x" * 400, "quantity": 1, "amount": i} for i in range(500)]
        tool, _ = make_tool(FakeTransport(ok(invoice_body(line_items=items))))
        result = tool.get_invoice("INV-1001")

        assert len(json.dumps(result)) <= 4000
        assert result["truncated"] is True
        assert result["invoice"]["line_items_total"] == 500
        assert len(result["invoice"]["line_items"]) < 500
        assert "omitted" in result["notice"]
        assert result["invoice"]["total"] == 120.5  # headline fields survive

    def test_oversized_text_field_is_clipped(self):
        summary = e6.summarize_invoice(invoice_body(status="y" * 50_000))
        assert summary["truncated"] is True
        assert len(summary["invoice"]["status"]) < 400

    def test_small_invoice_is_untouched(self):
        summary = e6.summarize_invoice(invoice_body())
        assert summary["truncated"] is False and summary["invoice"]["line_items_total"] == 1

    def test_body_over_the_byte_cap_is_refused(self):
        big = e6.HttpResponse(200, b"{" + b" " * (e6.MAX_BODY_BYTES + 1) + b"}")
        with pytest.raises(e6.PayloadTooLarge):
            make_tool(FakeTransport(big))[0].get_invoice("INV-1001")


class TestE6ReadOnly:
    def test_client_surface_is_a_single_read_method(self):
        public = [n for n, _ in inspect.getmembers(e6.BillingClient, inspect.isfunction) if not n.startswith("_")]
        assert public == ["get_invoice"]
        assert list(inspect.signature(e6.Transport.get).parameters) == ["self", "url", "headers", "timeout"]

    def test_urllib_transport_sends_only_get_and_does_not_follow_redirects(self):
        seen: list[tuple[str, str]] = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append(("GET", self.path))
                if self.path.endswith("INV-REDIR"):
                    self.send_response(302)
                    self.send_header("Location", "/v1/elsewhere")
                    self.end_headers()
                    return
                body = json.dumps(invoice_body()).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            client = e6.BillingClient(f"http://127.0.0.1:{server.server_port}")
            assert client.get_invoice(CUSTOMER, "INV-1001")["invoice_id"] == "INV-1001"
            with pytest.raises(e6.BillingError, match="302"):
                client.get_invoice(CUSTOMER, "INV-REDIR")
        finally:
            server.shutdown()
            server.server_close()

        assert {method for method, _ in seen} == {"GET"}
        assert all("elsewhere" not in path for _, path in seen)

    def test_register_tools_exposes_only_get_invoice(self):
        class FakeMcp:
            def __init__(self):
                self.tools = {}

            def tool(self):
                return lambda fn: self.tools.setdefault(fn.__name__, fn)

        mcp = FakeMcp()
        tool, _ = make_tool(FakeTransport(ok(invoice_body())))
        e6.register_tools(mcp, tool)
        assert list(mcp.tools) == ["get_invoice"]
        assert mcp.tools["get_invoice"]("INV-1001")["invoice"]["invoice_id"] == "INV-1001"


# =========================================================================== D2

CLEAN_FILES = [d2.ChangedFile("src/app.py", 20, 5), d2.ChangedFile("tests/test_app.py", 30, 0)]


class FakeRunner:
    """Maps a tool name (ruff, mypy, pytest, semgrep) to a result; unmapped tools pass."""

    def __init__(self, **by_tool: d2.CommandResult):
        self.results, self.calls = by_tool, []

    def __call__(self, argv, timeout_s, cwd):
        self.calls.append(tuple(argv))
        tool = "pytest" if tuple(argv[:3]) == ("python", "-m", "pytest") else argv[0]
        return self.results.get(tool, d2.CommandResult(0))


def agent_ctx(files=CLEAN_FILES, runner=None, **kw) -> d2.GateContext:
    return d2.GateContext(d2.AuthorKind.AGENT, files, runner=runner or FakeRunner(), **kw)


def review(who, state="APPROVED", sha="abc", bot=False) -> d2.Review:
    return d2.Review(who, state, sha, bot)


PR = d2.PullRequest(author="bgagent", head_sha="abc")
runner_under_test = d2.GateRunner()


class TestD2PrePr:
    def test_clean_change_passes_all_agent_gates(self):
        report = runner_under_test.run(d2.Stage.PRE_PR, agent_ctx())
        assert report.passed, report.summary()
        assert [r.name for r in report.results] == [
            "forbidden_paths", "diff_size", "lint", "typecheck", "unit_tests",
        ]  # fmt: skip

    @pytest.mark.parametrize("failing", ["ruff", "mypy", "pytest"])
    def test_each_command_gate_blocks(self, failing):
        runner = FakeRunner(**{failing: d2.CommandResult(1, "boom\nlast line")})
        report = runner_under_test.run(d2.Stage.PRE_PR, agent_ctx(runner=runner))
        assert not report.passed
        assert len(report.failures) == 1 and "last line" in report.failures[0].detail

    def test_timeout_is_reported_as_timeout_not_failure(self):
        runner = FakeRunner(pytest=d2.CommandResult(124, "", timed_out=True))
        report = runner_under_test.run(d2.Stage.PRE_PR, agent_ctx(runner=runner))
        assert "timed out" in report.failures[0].detail

    @pytest.mark.parametrize(
        "path",
        [
            ".github/workflows/ci.yml", "./.github/workflows/deploy.yml", ".GitHub/Workflows/x.yml",
            "src/../.github/workflows/x.yml", ".env", "app/.env.production", "infra/secrets/db.json",
            "deploy/server.pem", "home/id_rsa", ".aws/credentials", "../outside.txt", "..\\outside.txt",
            ".github/CODEOWNERS",
        ],
    )  # fmt: skip
    def test_forbidden_paths_block_agent_changes(self, path):
        files = [*CLEAN_FILES, d2.ChangedFile(path, 1, 0)]
        report = runner_under_test.run(d2.Stage.PRE_PR, agent_ctx(files))
        assert [f.name for f in report.failures] == ["forbidden_paths"]

    def test_rename_out_of_a_forbidden_path_is_caught_via_old_path(self):
        files = [d2.ChangedFile(".github/workflows/ci.yml", 0, 10), d2.ChangedFile("docs/ci.yml", 10, 0)]
        assert not runner_under_test.run(d2.Stage.PRE_PR, agent_ctx(files)).passed

    @pytest.mark.parametrize(
        "files",
        [
            [d2.ChangedFile(f"f{i}.py", 1, 0) for i in range(51)],
            [d2.ChangedFile("big.py", 900, 200)],
        ],
    )
    def test_oversized_diff_blocks(self, files):
        report = runner_under_test.run(d2.Stage.PRE_PR, agent_ctx(files))
        assert [f.name for f in report.failures] == ["diff_size"]

    def test_fail_fast_skips_slow_gates_after_a_cheap_failure(self):
        runner = FakeRunner()
        files = [d2.ChangedFile(".env", 1, 0)]
        report = runner_under_test.run(d2.Stage.PRE_PR, agent_ctx(files, runner), fail_fast=True)
        assert not report.passed and runner.calls == []
        assert all(r.skipped for r in report.results[1:])

    def test_default_collects_every_failure_in_one_pass(self):
        runner = FakeRunner(ruff=d2.CommandResult(1, "lint"), mypy=d2.CommandResult(1, "types"))
        report = runner_under_test.run(d2.Stage.PRE_PR, agent_ctx(runner=runner))
        assert {f.name for f in report.failures} == {"lint", "typecheck"}

    def test_gate_that_raises_fails_closed(self):
        def exploding(argv, timeout_s, cwd):
            raise RuntimeError("disk on fire")

        report = runner_under_test.run(d2.Stage.PRE_PR, agent_ctx(runner=exploding))
        assert not report.passed and "gate error" in report.failures[0].detail

    def test_human_may_touch_workflows_in_pre_pr(self):
        ctx = d2.GateContext(
            d2.AuthorKind.HUMAN, [d2.ChangedFile(".github/workflows/ci.yml", 3, 1)], runner=FakeRunner()
        )
        report = runner_under_test.run(d2.Stage.PRE_PR, ctx)
        assert report.passed and report.results[0].skipped

    def test_missing_tool_fails_the_gate(self):
        policy = d2.GatePolicy(lint=("definitely-not-installed-xyz",))
        ctx = d2.GateContext(d2.AuthorKind.AGENT, CLEAN_FILES)  # real subprocess runner
        result = d2.CommandGate("lint", policy.lint, 5).evaluate(ctx)
        assert not result.passed and "exit 127" in result.detail


class TestD2PreMerge:
    def merge_ctx(self, reviews, runner=None, files=CLEAN_FILES, kind=d2.AuthorKind.AGENT) -> d2.GateContext:
        return d2.GateContext(kind, files, runner=runner or FakeRunner(), pull_request=PR, reviews=reviews)

    def test_all_gates_green_with_a_human_approval(self):
        report = runner_under_test.run(d2.Stage.PRE_MERGE, self.merge_ctx([review("alice")]))
        assert report.passed, report.summary()
        assert [r.name for r in report.results] == ["forbidden_paths", "sast", "integration_tests", "human_approval"]

    def test_sast_finding_blocks(self):
        runner = FakeRunner(semgrep=d2.CommandResult(1, "finding"))
        report = runner_under_test.run(d2.Stage.PRE_MERGE, self.merge_ctx([review("alice")], runner))
        assert [f.name for f in report.failures] == ["sast"]

    def test_integration_failure_blocks(self):
        runner = FakeRunner(pytest=d2.CommandResult(1, "it failed"))
        report = runner_under_test.run(d2.Stage.PRE_MERGE, self.merge_ctx([review("alice")], runner))
        assert "integration_tests" in [f.name for f in report.failures]

    def test_no_approval_blocks(self):
        report = runner_under_test.run(d2.Stage.PRE_MERGE, self.merge_ctx([]))
        assert [f.name for f in report.failures] == ["human_approval"]

    @pytest.mark.parametrize(
        "reviews",
        [
            [review("bgagent")],  # author cannot approve own PR
            [review("copilot-bot", bot=True)],  # bots do not count as humans
            [review("alice", sha="old-sha")],  # stale: approved a previous commit
            [review("alice"), review("alice", "CHANGES_REQUESTED")],  # later verdict wins
            [review("alice"), review("bob", "CHANGES_REQUESTED")],  # any open objection blocks
            [review("alice", "COMMENTED")],
        ],
    )
    def test_invalid_approvals_do_not_count(self, reviews):
        report = runner_under_test.run(d2.Stage.PRE_MERGE, self.merge_ctx(reviews))
        assert [f.name for f in report.failures] == ["human_approval"]

    def test_later_approval_supersedes_earlier_changes_requested(self):
        reviews = [review("alice", "CHANGES_REQUESTED"), review("alice")]
        assert runner_under_test.run(d2.Stage.PRE_MERGE, self.merge_ctx(reviews)).passed

    def test_two_approvals_can_be_required(self):
        strict = d2.GateRunner(d2.GatePolicy(required_approvals=2))
        assert not strict.run(d2.Stage.PRE_MERGE, self.merge_ctx([review("alice")])).passed
        assert strict.run(d2.Stage.PRE_MERGE, self.merge_ctx([review("alice"), review("bob")])).passed
        assert not strict.run(d2.Stage.PRE_MERGE, self.merge_ctx([review("alice"), review("alice")])).passed

    def test_agent_pr_touching_workflows_is_blocked_at_merge_even_if_pre_pr_was_bypassed(self):
        files = [d2.ChangedFile(".github/workflows/ci.yml", 5, 0)]
        report = runner_under_test.run(d2.Stage.PRE_MERGE, self.merge_ctx([review("alice")], files=files))
        assert [f.name for f in report.failures] == ["forbidden_paths"]

    def test_human_pr_still_needs_a_different_human_approver(self):
        pr = d2.PullRequest(author="alice", head_sha="abc")
        ctx = d2.GateContext(d2.AuthorKind.HUMAN, CLEAN_FILES, runner=FakeRunner(), pull_request=pr, reviews=[review("alice")])
        assert [f.name for f in runner_under_test.run(d2.Stage.PRE_MERGE, ctx).failures] == ["human_approval"]

    def test_missing_pr_context_fails_closed(self):
        ctx = d2.GateContext(d2.AuthorKind.AGENT, CLEAN_FILES, runner=FakeRunner())
        assert not runner_under_test.run(d2.Stage.PRE_MERGE, ctx).passed

    def test_stages_are_independent(self):
        """A change can pass pre-PR and still be blocked at merge, and vice versa."""
        pre = runner_under_test.run(d2.Stage.PRE_PR, agent_ctx())
        merge = runner_under_test.run(d2.Stage.PRE_MERGE, self.merge_ctx([]))
        assert pre.passed and not merge.passed
