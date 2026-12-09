"""Tests proving the four J2 fixes in j2_secure_tool.py."""

from __future__ import annotations

import ast
import dataclasses
import inspect
import json
import logging
import urllib.request

import pytest

import j2_secure_tool as j2

BASE_URL = "https://billing.internal.example.com/v1"
SECRET_ID = "prod/billing/service-key"
SERVICE_KEY = "svc-key-9f8e7d6c5b4a"
USER_TOKEN = "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJ1MSJ9.c2lnbmF0dXJl"  # JWT-shaped, fake
TENANT = "acme"


class FakeSecrets:
    def __init__(self, value: str = SERVICE_KEY) -> None:
        self.value = value
        self.requested: list[str] = []

    def get_secret(self, secret_id: str) -> str:
        self.requested.append(secret_id)
        return self.value


class FakeTransport:
    def __init__(self, response: j2.HttpResponse | None = None, error: Exception | None = None) -> None:
        self.response = response or ok_response()
        self.error = error
        self.calls: list[tuple[str, dict[str, str], float]] = []

    def __call__(self, url, headers, timeout_s):
        self.calls.append((url, dict(headers), timeout_s))
        if self.error:
            raise self.error
        return self.response


def ok_response(tenant: str = TENANT, **extra) -> j2.HttpResponse:
    body = {"id": "inv-123", "name": "March", "status": "paid", "tenant_id": tenant, **extra}
    return j2.HttpResponse(200, json.dumps(body).encode())


@pytest.fixture
def caller():
    ctx = j2.CallerContext.from_verified_claims({"sub": "u1", "tenant_id": TENANT}, USER_TOKEN)
    reset = j2.set_caller(ctx)
    yield ctx
    j2._caller_var.reset(reset)


@pytest.fixture
def store():
    return j2.InMemoryTaskStore(
        j2.TaskRecord("t1", owner_id="u1", tenant_id=TENANT, description="mine"),
        j2.TaskRecord("t-other-user", owner_id="u2", tenant_id=TENANT),
        j2.TaskRecord("t-other-tenant", owner_id="u1", tenant_id="globex"),
    )


def make_tool(store, transport=None, secrets=None) -> j2.SecureResourceTool:
    return j2.SecureResourceTool(
        j2.ToolConfig(base_url=BASE_URL, secret_id=SECRET_ID),
        secrets or FakeSecrets(),
        store,
        transport or FakeTransport(),
    )


# =========================================================================== fix 1: URL cannot be steered


def test_fix1_model_cannot_choose_the_host_or_url(store, caller):
    params = list(inspect.signature(j2.SecureResourceTool.fetch_resource).parameters)
    assert params == ["self", "task_id", "resource_id"]  # no url / host / tenant / token parameter

    transport = FakeTransport()
    make_tool(store, transport).fetch_resource("t1", "inv-123")

    url, _, _ = transport.calls[0]
    assert url == f"{BASE_URL}/tenants/acme/resources/inv-123"


@pytest.mark.parametrize(
    "bad",
    [
        "../admin",
        "..%2Fadmin",
        "inv/123",
        "inv-123/../../users",
        "https://evil.example.com/x",
        "//evil.example.com",
        "evil.example.com@inv",
        "inv-123?x=1",
        "inv-123#frag",
        "inv%2F123",
        "inv-123\n",
        "inv 123",
        "http://169.254.169.254/latest/meta-data",
        "",
        "ab",
        "a" * 65,
    ],
)
def test_fix1_hostile_resource_ids_are_rejected_before_any_network_call(store, caller, bad):
    transport = FakeTransport()
    with pytest.raises(j2.ValidationError):
        make_tool(store, transport).fetch_resource("t1", bad)
    assert transport.calls == []


def test_fix1_non_string_resource_id_is_rejected(store, caller):
    with pytest.raises(j2.ValidationError):
        make_tool(store).fetch_resource("t1", {"url": "https://evil.example.com"})  # type: ignore[arg-type]


def test_fix1_tenant_claim_that_could_alter_the_path_is_rejected():
    with pytest.raises(j2.AccessDenied):
        j2.CallerContext.from_verified_claims({"sub": "u1", "tenant_id": "acme/../admin"}, USER_TOKEN)


@pytest.mark.parametrize(
    "base_url",
    [
        "http://billing.internal.example.com/v1",  # not HTTPS
        "https://user:pass@billing.example.com/v1",  # credentials in URL
        "https://billing.example.com/v1?x=1",
        "https://billing.example.com/v1#frag",
        "https://169.254.169.254/latest",  # IP literal (metadata service)
        "https://localhost/v1",  # single-label host
        "https://billing.example.com/../admin",
        "ftp://billing.example.com",
        "",
    ],
)
def test_fix1_config_rejects_unsafe_base_urls(base_url):
    with pytest.raises(j2.ConfigError):
        j2.ToolConfig(base_url=base_url, secret_id=SECRET_ID)


def test_fix1_redirects_are_not_followed():
    # A redirect would replay the Authorization header against a host we never configured.
    handler = j2._NoRedirect()
    req = urllib.request.Request(BASE_URL)
    assert handler.redirect_request(req, None, 302, "Found", {}, "https://evil.example.com") is None


# =========================================================================== fix 2: service secret from a provider


def test_fix2_service_key_comes_from_the_injected_provider_not_the_environment(store, caller, monkeypatch):
    monkeypatch.setenv("ADMIN_API_KEY", "env-admin-key-should-never-be-used")
    secrets = FakeSecrets("key-from-secrets-manager")
    transport = FakeTransport()

    make_tool(store, transport, secrets).fetch_resource("t1", "inv-123")

    assert secrets.requested == [SECRET_ID]
    sent = transport.calls[0][1]
    assert sent["X-Api-Key"] == "key-from-secrets-manager"
    assert "env-admin-key" not in json.dumps(sent)


def test_fix2_module_does_not_import_dotenv_or_os():
    imported = {
        alias.name.split(".")[0]
        for node in ast.walk(ast.parse(inspect.getsource(j2)))
        if isinstance(node, (ast.Import, ast.ImportFrom))
        for alias in (node.names if isinstance(node, ast.Import) else [ast.alias(name=node.module or "")])
    }
    assert not imported & {"os", "dotenv", "environ"}


def test_fix2_provider_caches_then_refreshes_and_fails_closed():
    class Client:
        def __init__(self) -> None:
            self.calls = 0
            self.value = "v1"

        def get_secret_value(self, SecretId):
            self.calls += 1
            return {"SecretString": self.value}

    now = [0.0]
    client = Client()
    provider = j2.AwsSecretsManagerProvider(client, ttl_s=60, clock=lambda: now[0])

    assert provider.get_secret(SECRET_ID) == "v1"
    client.value = "v2"
    assert provider.get_secret(SECRET_ID) == "v1" and client.calls == 1  # cached
    now[0] = 61
    assert provider.get_secret(SECRET_ID) == "v2" and client.calls == 2  # rotation picked up


def test_fix2_secret_outage_fails_closed_without_leaking_details(store, caller):
    class Boom:
        def get_secret_value(self, SecretId):
            raise RuntimeError(f"AccessDenied for {SecretId} arn:aws:secretsmanager:...")

    transport = FakeTransport()
    tool = make_tool(store, transport, j2.AwsSecretsManagerProvider(Boom()))
    with pytest.raises(j2.SecretUnavailable) as exc:
        tool.fetch_resource("t1", "inv-123")
    assert SECRET_ID not in str(exc.value) and "arn:" not in str(exc.value)
    assert transport.calls == []


# =========================================================================== fix 3: token + tenant/owner


def test_fix3_task_record_has_no_credential_field_and_is_not_modified(store, caller):
    fields = {f.name for f in dataclasses.fields(j2.TaskRecord)}
    assert not any("token" in f or "secret" in f or "key" in f or "credential" in f for f in fields)

    before = dataclasses.asdict(store.get("t1"))
    make_tool(store).fetch_resource("t1", "inv-123")
    after = dataclasses.asdict(store.get("t1"))

    assert after == before
    assert USER_TOKEN not in repr(after)


def test_fix3_token_is_used_for_this_call_only_and_hidden_from_repr(store, caller):
    transport = FakeTransport()
    make_tool(store, transport).fetch_resource("t1", "inv-123")
    assert transport.calls[0][1]["Authorization"] == f"Bearer {USER_TOKEN}"
    assert USER_TOKEN not in repr(caller)


def test_fix3_no_caller_context_fails_closed_before_anything_happens(store):
    j2.set_caller(None)
    secrets, transport = FakeSecrets(), FakeTransport()
    with pytest.raises(j2.AccessDenied):
        make_tool(store, transport, secrets).fetch_resource("t1", "inv-123")
    assert transport.calls == [] and secrets.requested == []


@pytest.mark.parametrize(
    "claims",
    [{}, {"sub": "u1"}, {"tenant_id": TENANT}, {"sub": "u1", "tenant_id": "bad/tenant"}],
    ids=["empty", "no_tenant", "no_user", "malformed_tenant"],
)
def test_fix3_incomplete_claims_are_rejected(claims):
    with pytest.raises(j2.AccessDenied):
        j2.CallerContext.from_verified_claims(claims, USER_TOKEN)


@pytest.mark.parametrize("task_id", ["t-other-user", "t-other-tenant", "does-not-exist", "../t1", "t1/x"])
def test_fix3_caller_must_own_the_task_and_share_its_tenant(store, caller, task_id):
    transport = FakeTransport()
    with pytest.raises(j2.NotFound) as exc:
        make_tool(store, transport).fetch_resource(task_id, "inv-123")
    assert str(exc.value) == "Task not found"  # same answer for "missing" and "not yours"
    assert transport.calls == []


def test_fix3_response_from_another_tenant_is_not_returned(store, caller):
    transport = FakeTransport(ok_response(tenant="globex"))
    with pytest.raises(j2.AccessDenied):
        make_tool(store, transport).fetch_resource("t1", "inv-123")


def test_fix3_output_is_allow_listed(store, caller):
    transport = FakeTransport(ok_response(internal_cost_center="cc-9", api_secret="leak"))
    result = make_tool(store, transport).fetch_resource("t1", "inv-123")
    assert result == {"id": "inv-123", "name": "March", "status": "paid"}


# =========================================================================== fix 4: safe failure logging


def test_fix4_failed_call_logs_redacted_headers_and_no_secrets(store, caller, caplog):
    failing = j2.HttpResponse(
        500,
        b"boom",
        {"Set-Cookie": "session=abc123", "X-Request-Id": "req-1", "WWW-Authenticate": f"Bearer {USER_TOKEN}"},
    )
    tool = make_tool(store, FakeTransport(failing))

    with caplog.at_level(logging.WARNING, logger=j2.logger.name), pytest.raises(j2.UpstreamError) as exc:
        tool.fetch_resource("t1", "inv-123")

    logged = caplog.text
    assert "status=500" in logged and "task_id=t1" in logged and "req-1" in logged  # still useful
    assert "Authorization" in logged and j2.REDACTED in logged
    for secret in (USER_TOKEN, SERVICE_KEY, "abc123"):
        assert secret not in logged
        assert secret not in str(exc.value)  # nor in the error the model sees


def test_fix4_transport_failure_is_logged_safely_too(store, caller, caplog):
    tool = make_tool(store, FakeTransport(error=j2.UpstreamError("Upstream service is unreachable")))
    with caplog.at_level(logging.WARNING, logger=j2.logger.name), pytest.raises(j2.UpstreamError):
        tool.fetch_resource("t1", "inv-123")
    assert "no_response" in caplog.text
    assert USER_TOKEN not in caplog.text and SERVICE_KEY not in caplog.text


@pytest.mark.parametrize(
    "name",
    ["Authorization", "authorization", "AUTHORIZATION", "Proxy-Authorization", "Cookie", "Set-Cookie",
     "X-Api-Key", "x-api-key", "Api-Key", "X-Auth-Token", "X-Amz-Security-Token", "X-Internal-Secret"],
)
def test_fix4_sensitive_headers_are_redacted_whatever_the_casing(name):
    assert j2.redact_headers({name: "super-secret"})[name] == j2.REDACTED


def test_fix4_harmless_headers_pass_through_but_embedded_credentials_are_scrubbed():
    out = j2.redact_headers(
        {"Content-Type": "application/json", "X-Forwarded-Note": f"retry with Bearer {USER_TOKEN}", "X-Jwt-Echo": USER_TOKEN}
    )
    assert out["Content-Type"] == "application/json"
    assert USER_TOKEN not in json.dumps(out)
    assert out["X-Forwarded-Note"] == f"retry with Bearer {j2.REDACTED}"


def test_fix4_redaction_does_not_mutate_the_headers_actually_sent():
    headers = {"Authorization": "Bearer abc.def.ghi"}
    j2.redact_headers(headers)
    assert headers == {"Authorization": "Bearer abc.def.ghi"}


@pytest.mark.parametrize("status,exc", [(401, j2.AccessDenied), (403, j2.AccessDenied), (404, j2.NotFound), (503, j2.UpstreamError)])
def test_fix4_error_messages_to_the_model_are_generic(store, caller, status, exc):
    tool = make_tool(store, FakeTransport(j2.HttpResponse(status, b'{"detail":"internal stack trace"}')))
    with pytest.raises(exc) as raised:
        tool.fetch_resource("t1", "inv-123")
    assert "stack trace" not in str(raised.value)
