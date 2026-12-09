# Plugs into (sample-agentic-platform):
#   src/agentic_platform/core/context/request_context.py   caller identity + token come from here (stand-in below)
#   src/agentic_platform/tool/                             plain-function tools for agents; this is one
#   Secrets: AWS Secrets Manager via an injected client (the agent IRSA role already has GetSecretValue)
"""J2: secure rewrite of "a tool that calls an internal API for the model".

The AI-written original:
  1. built the API URL from a value the model passed in          -> SSRF / path traversal
  2. used a shared admin key from a .env file in the repository   -> committed, over-privileged secret
  3. stored the user's token in the task record                   -> long-lived credential at rest
  4. logged request headers when a call failed                    -> secrets in logs

This version:
  1. Base URL is configuration (HTTPS only, validated once). The model supplies only `resource_id`,
     which must match a strict regex and is quoted into one path segment. Redirects are off.
  2. The service key is read from an injected `SecretProvider` (Secrets Manager in production),
     cached briefly so rotation works, and never read from the environment or a file.
  3. The caller's token and tenant come from the request context (set by auth middleware), are used
     for the one call, and are never written to the task record. The caller must own the task and
     belong to its tenant.
  4. Failures are logged through `redact_headers` / `scrub_text`; the error raised to the model is generic.
"""

from __future__ import annotations

import contextvars
import ipaddress
import json
import logging
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Optional, Protocol

logger = logging.getLogger(__name__)

REDACTED = "[REDACTED]"
MAX_BODY_BYTES = 1024 * 1024
DEFAULT_TIMEOUT_S = 10.0
RESULT_FIELDS = ("id", "name", "status", "updated_at")  # allow-list: nothing else reaches the model

# fullmatch only: `$` would accept a trailing newline.
_RESOURCE_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{2,63}")
_TENANT_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_TASK_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_HOST_RE = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+")
_BASE_URL_RE = re.compile(r"https://(?P<host>[a-z0-9.-]+)(?P<port>:\d{1,5})?(?P<path>(/[A-Za-z0-9._~-]+)*)")


# --------------------------------------------------------------------------- errors (messages are model-safe)


class ToolError(Exception):
    """Base class. Messages never contain headers, tokens, keys or upstream bodies."""


class ConfigError(ToolError):
    pass


class ValidationError(ToolError):
    pass


class AccessDenied(ToolError):
    pass


class NotFound(ToolError):
    pass


class UpstreamError(ToolError):
    pass


# --------------------------------------------------------------------------- fix 4: redaction

_SENSITIVE_HEADER_RE = re.compile(
    r"auth|cookie|token|secret|api[-_]?key|password|credential|signature|session", re.IGNORECASE
)
_BEARER_RE = re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]+")
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]*")


def scrub_text(text: str) -> str:
    """Remove bearer/basic credentials and JWT-shaped strings from free text."""
    return _JWT_RE.sub(REDACTED, _BEARER_RE.sub(lambda m: f"{m.group(1)} {REDACTED}", text))


def redact_headers(headers: Mapping[str, str]) -> dict[str, str]:
    """Copy of `headers` that is safe to log. Sensitive names are blanked; other values are scrubbed.

    Matching is by name pattern (case-insensitive) rather than a fixed list, so a new header such as
    `X-Amz-Security-Token` or `X-Internal-Auth` is covered by default.
    """
    return {
        name: REDACTED if _SENSITIVE_HEADER_RE.search(name) else scrub_text(str(value))
        for name, value in headers.items()
    }


# --------------------------------------------------------------------------- fix 2: secret provider


class SecretProvider(Protocol):
    def get_secret(self, secret_id: str) -> str: ...


class SecretUnavailable(ToolError):
    pass


class AwsSecretsManagerProvider:
    """Reads secrets through an injected client with the boto3 `secretsmanager` shape.

    Production: `AwsSecretsManagerProvider(boto3.client("secretsmanager"))`. The task role gets
    `secretsmanager:GetSecretValue` on that one secret; there is no key in the repo or the image.
    A short TTL cache avoids a call per request and still picks up rotation.
    """

    def __init__(self, client: Any, *, ttl_s: float = 300.0, clock: Callable[[], float] = time.monotonic) -> None:
        self._client = client
        self._ttl_s = ttl_s
        self._clock = clock
        self._cache: dict[str, tuple[float, str]] = {}

    def get_secret(self, secret_id: str) -> str:
        now = self._clock()
        cached = self._cache.get(secret_id)
        if cached and now - cached[0] < self._ttl_s:
            return cached[1]
        try:
            value = self._client.get_secret_value(SecretId=secret_id).get("SecretString")
        except Exception as exc:  # the client's error text may name the secret; keep it out of our message
            raise SecretUnavailable("Service credential is unavailable") from exc
        if not value:
            raise SecretUnavailable("Service credential is unavailable")
        self._cache[secret_id] = (now, value)
        return value


# --------------------------------------------------------------------------- fix 3: caller context


@dataclass(frozen=True)
class CallerContext:
    """Who is calling, from the verified JWT. The token is kept out of repr() so it cannot leak via logs."""

    user_id: str
    tenant_id: str
    token: str = field(repr=False)

    @classmethod
    def from_verified_claims(cls, claims: Mapping[str, Any], token: str) -> "CallerContext":
        user_id = str(claims.get("sub") or "")
        tenant_id = str(claims.get("tenant_id") or claims.get("custom:tenant_id") or "")
        if not user_id or not token or not _TENANT_ID_RE.fullmatch(tenant_id):
            raise AccessDenied("A verified caller with a tenant is required")
        return cls(user_id=user_id, tenant_id=tenant_id, token=token)


_caller_var: contextvars.ContextVar[Optional[CallerContext]] = contextvars.ContextVar("j2_caller", default=None)


def set_caller(caller: Optional[CallerContext]) -> contextvars.Token:
    """Called by the auth middleware once per request."""
    return _caller_var.set(caller)


def get_caller() -> CallerContext:
    caller = _caller_var.get()
    if caller is None:
        raise AccessDenied("A verified caller with a tenant is required")  # fail closed
    return caller


@dataclass
class TaskRecord:
    """What is persisted for a task. There is deliberately no token / credential field."""

    task_id: str
    owner_id: str
    tenant_id: str
    description: str = ""


class TaskStore(Protocol):
    def get(self, task_id: str) -> Optional[TaskRecord]: ...


class InMemoryTaskStore:
    def __init__(self, *tasks: TaskRecord) -> None:
        self._tasks = {t.task_id: t for t in tasks}

    def get(self, task_id: str) -> Optional[TaskRecord]:
        return self._tasks.get(task_id)


# --------------------------------------------------------------------------- fix 1: config + transport


@dataclass(frozen=True)
class ToolConfig:
    """Trusted configuration. Nothing here comes from the model."""

    base_url: str
    secret_id: str
    timeout_s: float = DEFAULT_TIMEOUT_S

    def __post_init__(self) -> None:
        match = _BASE_URL_RE.fullmatch(self.base_url)
        if not match:
            raise ConfigError("base_url must be https://host[:port][/path] with no credentials, query or fragment")
        host = match.group("host")
        try:
            ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            raise ConfigError("base_url must use a DNS name, not an IP address")
        if not _HOST_RE.fullmatch(host) or ".." in self.base_url:
            raise ConfigError("base_url has an invalid host or path")
        if not self.secret_id:
            raise ConfigError("secret_id is required")


@dataclass(frozen=True)
class HttpResponse:
    status: int
    body: bytes = b""
    headers: Mapping[str, str] = field(default_factory=dict)


Transport = Callable[[str, Mapping[str, str], float], HttpResponse]  # (url, headers, timeout); GET only


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect could send the Authorization header to a host we never configured."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def urllib_transport(url: str, headers: Mapping[str, str], timeout_s: float) -> HttpResponse:
    opener = urllib.request.build_opener(_NoRedirect)
    request = urllib.request.Request(url, headers=dict(headers), method="GET")
    try:
        with opener.open(request, timeout=timeout_s) as resp:
            return HttpResponse(resp.status, resp.read(MAX_BODY_BYTES + 1), dict(resp.headers))
    except urllib.error.HTTPError as exc:  # non-2xx, including blocked redirects (3xx)
        return HttpResponse(exc.code, exc.read(MAX_BODY_BYTES + 1), dict(exc.headers))
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise UpstreamError("Upstream service is unreachable") from exc


# --------------------------------------------------------------------------- the tool


def validate_resource_id(resource_id: object) -> str:
    if not isinstance(resource_id, str) or not _RESOURCE_ID_RE.fullmatch(resource_id):
        raise ValidationError(
            "resource_id must be 3-64 characters: letters, digits, '-' or '_', starting with a letter or digit"
        )
    return resource_id


class SecureResourceTool:
    """`fetch_resource(task_id, resource_id)`: the only two things the model controls."""

    def __init__(
        self,
        config: ToolConfig,
        secrets: SecretProvider,
        tasks: TaskStore,
        transport: Transport = urllib_transport,
    ) -> None:
        self._config = config
        self._secrets = secrets
        self._tasks = tasks
        self._transport = transport
        self._base_url = config.base_url.rstrip("/")

    def fetch_resource(self, task_id: str, resource_id: str) -> dict[str, Any]:
        caller = get_caller()
        resource_id = validate_resource_id(resource_id)
        task = self._authorize(caller, task_id)

        # The tenant segment comes from the verified caller, not from the model; both segments are quoted.
        url = (
            f"{self._base_url}/tenants/{urllib.parse.quote(caller.tenant_id, safe='')}"
            f"/resources/{urllib.parse.quote(resource_id, safe='')}"
        )
        if not url.startswith(self._base_url + "/"):
            raise ValidationError("Refusing to call a URL outside the configured API")

        service_key = self._secrets.get_secret(self._config.secret_id)
        headers = {
            "Authorization": f"Bearer {caller.token}",  # caller's own, short-lived, per request
            "X-Api-Key": service_key,  # service identity, from the secret store
            "Accept": "application/json",
        }

        try:
            response = self._transport(url, headers, self._config.timeout_s)
        except UpstreamError:
            self._log_failure(url, headers, None, task.task_id)
            raise
        if not 200 <= response.status < 300:
            self._log_failure(url, headers, response, task.task_id)
            raise _error_for_status(response.status)
        return self._parse(response, caller)

    def _authorize(self, caller: CallerContext, task_id: object) -> TaskRecord:
        # Same error for "missing" and "not yours" so task ids cannot be probed.
        if not isinstance(task_id, str) or not _TASK_ID_RE.fullmatch(task_id):
            raise NotFound("Task not found")
        task = self._tasks.get(task_id)
        if task is None or task.owner_id != caller.user_id or task.tenant_id != caller.tenant_id:
            raise NotFound("Task not found")
        return task

    def _parse(self, response: HttpResponse, caller: CallerContext) -> dict[str, Any]:
        if len(response.body) > MAX_BODY_BYTES:
            raise UpstreamError("Upstream response is too large")
        try:
            payload = json.loads(response.body)
        except ValueError as exc:
            raise UpstreamError("Upstream returned an invalid response") from exc
        if not isinstance(payload, dict):
            raise UpstreamError("Upstream returned an invalid response")
        # Defence in depth: even if the upstream ignored our tenant scoping, never pass another tenant's data on.
        if payload.get("tenant_id") != caller.tenant_id:
            raise AccessDenied("Resource does not belong to the caller's tenant")
        return {key: payload[key] for key in RESULT_FIELDS if key in payload}

    @staticmethod
    def _log_failure(
        url: str, request_headers: Mapping[str, str], response: Optional[HttpResponse], task_id: str
    ) -> None:
        logger.warning(
            "resource call failed task_id=%s url=%s status=%s request_headers=%s response_headers=%s",
            task_id,
            url,
            response.status if response else "no_response",
            redact_headers(request_headers),
            redact_headers(response.headers) if response else {},
        )


def _error_for_status(status: int) -> ToolError:
    if status in (401, 403):
        return AccessDenied("The caller is not allowed to read this resource")
    if status == 404:
        return NotFound("Resource not found")
    return UpstreamError(f"Upstream error (HTTP {status})")
