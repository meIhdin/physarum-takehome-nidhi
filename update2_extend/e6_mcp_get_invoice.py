# Plugs into (sample-agentic-platform):
#   src/agentic_platform/mcp_server/billing_mcp_server/server.py   new FastMCP server, sibling of
#       src/agentic_platform/mcp_server/bedrock_kb_mcp_server/server.py (see register_tools below)
#   src/agentic_platform/core/context/request_context.py           get_auth_context() / get_auth_token()
#   src/agentic_platform/service/memory_gateway/api/caller_identity.py   fail-closed pattern copied here
"""E6: read-only MCP tool `get_invoice(invoice_id)` over an internal billing API.

Security model:
  * The tool takes ONLY `invoice_id` from the model. The customer is derived from the verified JWT
    claims already placed on the request by the auth middleware (never from model input).
  * GET only; the transport interface has no other verb.
  * The API call is scoped to the caller's customer in the URL, and the response's customer is
    checked again before anything is returned.
  * Output is allow-listed and size-bounded before it reaches the model context.

The `AgenticPlatformAuth` / `UserAuth` classes and context vars below are stand-ins with the same shape
as `core/models/auth_models.py` and `core/context/request_context.py`; in the real repo import those
instead and delete the stand-ins.
"""

from __future__ import annotations

import contextvars
import json
import random
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal, Optional, Protocol

from pydantic import BaseModel, Field

# --------------------------------------------------------------------------- auth stand-ins


class UserAuth(BaseModel):
    user_id: str
    username: Optional[str] = None
    email: Optional[str] = None
    groups: list[str] = Field(default_factory=list)
    provider: str = "generic"
    metadata: dict[str, Any] = Field(default_factory=dict)  # verified JWT payload in the real middleware


class AgenticPlatformAuth(BaseModel):
    type: Literal["service", "user", "api_key"]
    user: Optional[UserAuth] = None


_auth_context_var: contextvars.ContextVar[Optional[AgenticPlatformAuth]] = contextvars.ContextVar(
    "auth_context", default=None
)
_auth_token_var: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar("auth_token", default=None)


def set_auth_context(context: Optional[AgenticPlatformAuth]) -> None:
    _auth_context_var.set(context)


def get_auth_context() -> Optional[AgenticPlatformAuth]:
    return _auth_context_var.get()


def set_auth_token(token: Optional[str]) -> None:
    _auth_token_var.set(token)


def get_auth_token() -> Optional[str]:
    return _auth_token_var.get()


# --------------------------------------------------------------------------- errors


class BillingError(Exception):
    """Base class; message text is safe to show to the model."""


class InvoiceNotFound(BillingError):
    pass


class BillingUnavailable(BillingError):
    pass


class PayloadTooLarge(BillingError):
    pass


class InvoiceValidationError(ValueError):
    pass


# --------------------------------------------------------------------------- caller identity

# Claim names checked in order. Cognito custom attributes arrive as `custom:<name>`.
CUSTOMER_CLAIMS = ("custom:customer_id", "customer_id", "custom:tenant_id", "tenant_id")
_CUSTOMER_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_INVOICE_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{2,63}")  # fullmatch: '$' would accept a trailing newline


@dataclass(frozen=True)
class CallerIdentity:
    user_id: str
    customer_id: str


def resolve_caller_identity(auth: Optional[AgenticPlatformAuth]) -> CallerIdentity:
    """Fail closed: no verified user, or no unambiguous customer claim, means PermissionError."""
    if auth is None or auth.type != "user" or auth.user is None or not auth.user.user_id:
        raise PermissionError("An authenticated user is required to read invoices")
    claims = auth.user.metadata or {}
    values = {str(claims[name]) for name in CUSTOMER_CLAIMS if claims.get(name)}
    if len(values) != 1:
        raise PermissionError("Caller has no unambiguous customer identity")
    customer_id = values.pop()
    if not _CUSTOMER_ID_RE.fullmatch(customer_id):
        raise PermissionError("Caller customer identity is malformed")
    return CallerIdentity(user_id=auth.user.user_id, customer_id=customer_id)


def validate_invoice_id(invoice_id: object) -> str:
    if not isinstance(invoice_id, str) or not _INVOICE_ID_RE.fullmatch(invoice_id):
        raise InvoiceValidationError(
            "invoice_id must be 3-64 characters: letters, digits, '-' or '_', starting with a letter or digit"
        )
    return invoice_id


# --------------------------------------------------------------------------- transport (GET only)

MAX_BODY_BYTES = 2 * 1024 * 1024


@dataclass(frozen=True)
class HttpResponse:
    status: int
    body: bytes


class Transport(Protocol):
    """The only HTTP verb this module can issue is GET: there is no method parameter."""

    def get(self, url: str, headers: dict[str, str], timeout: float) -> HttpResponse:
        """Raise TimeoutError / ConnectionError on network trouble; return any HTTP status as a value."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:  # type: ignore[override]
        return None  # a redirect could leave the internal host; surface it as an unexpected status


class UrllibTransport:
    def get(self, url: str, headers: dict[str, str], timeout: float) -> HttpResponse:
        request = urllib.request.Request(url, headers=headers, method="GET")
        opener = urllib.request.build_opener(_NoRedirect)
        try:
            with opener.open(request, timeout=timeout) as response:
                return HttpResponse(response.status, response.read(MAX_BODY_BYTES + 1))
        except urllib.error.HTTPError as exc:
            return HttpResponse(exc.code, exc.read(MAX_BODY_BYTES + 1))
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, (socket.timeout, TimeoutError)):
                raise TimeoutError(str(exc.reason)) from exc
            raise ConnectionError(str(exc.reason)) from exc


# --------------------------------------------------------------------------- billing client

RETRYABLE_STATUSES = frozenset({408, 425, 429, 500, 502, 503, 504})


class BillingClient:
    """Read-only client: exposes a single GET-backed method."""

    def __init__(
        self,
        base_url: str,
        transport: Optional[Transport] = None,
        *,
        max_attempts: int = 3,
        per_attempt_timeout_s: float = 3.0,
        total_timeout_s: float = 10.0,
        backoff_base_s: float = 0.2,
        backoff_max_s: float = 2.0,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        jitter: Callable[[float], float] = lambda d: random.uniform(d / 2, d),
    ) -> None:
        parsed = urllib.parse.urlsplit(base_url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.query:
            raise ValueError("base_url must be an http(s) URL without credentials or query")
        self._base = base_url.rstrip("/")
        self._transport = transport or UrllibTransport()
        self._max_attempts = max_attempts
        self._per_attempt = per_attempt_timeout_s
        self._total = total_timeout_s
        self._backoff_base = backoff_base_s
        self._backoff_max = backoff_max_s
        self._sleep = sleep
        self._clock = clock
        self._jitter = jitter

    def get_invoice(self, customer_id: str, invoice_id: str, bearer_token: Optional[str] = None) -> dict[str, Any]:
        path = (
            f"/v1/customers/{urllib.parse.quote(customer_id, safe='')}"
            f"/invoices/{urllib.parse.quote(invoice_id, safe='')}"
        )
        headers = {"Accept": "application/json"}
        if bearer_token:
            headers["Authorization"] = f"Bearer {bearer_token}"  # let the billing API enforce authz too
        response = self._get_with_retries(self._base + path, headers)

        if response.status == 200:
            return self._parse(response)
        if response.status in (401, 403):
            raise PermissionError("Access to this invoice was denied by the billing API")
        if response.status == 404:
            raise InvoiceNotFound("Invoice not found")
        raise BillingError(f"Billing API returned unexpected status {response.status}")

    def _get_with_retries(self, url: str, headers: dict[str, str]) -> HttpResponse:
        deadline = self._clock() + self._total
        last_problem = "no attempt made"
        for attempt in range(1, self._max_attempts + 1):
            remaining = deadline - self._clock()
            if remaining <= 0:
                break
            try:
                response = self._transport.get(url, headers, min(self._per_attempt, remaining))
            except (TimeoutError, ConnectionError) as exc:
                last_problem = f"{type(exc).__name__}"
            else:
                if response.status not in RETRYABLE_STATUSES:
                    return response
                last_problem = f"HTTP {response.status}"
            if attempt < self._max_attempts:
                delay = min(self._backoff_max, self._backoff_base * 2 ** (attempt - 1))
                self._sleep(min(self._jitter(delay), max(deadline - self._clock(), 0)))
        raise BillingUnavailable(f"Billing API unavailable after {self._max_attempts} attempts ({last_problem})")

    @staticmethod
    def _parse(response: HttpResponse) -> dict[str, Any]:
        if len(response.body) > MAX_BODY_BYTES:
            raise PayloadTooLarge("Invoice response is too large to process")
        try:
            data = json.loads(response.body)
        except ValueError as exc:
            raise BillingError("Billing API returned invalid JSON") from exc
        if not isinstance(data, dict):
            raise BillingError("Billing API returned an unexpected payload shape")
        return data


# --------------------------------------------------------------------------- output shaping

INVOICE_FIELDS = (
    "invoice_id", "customer_id", "status", "currency", "subtotal", "tax", "total",
    "amount_due", "issued_at", "due_at", "paid_at", "line_items",
)  # fmt: skip
LINE_ITEM_FIELDS = ("description", "quantity", "unit_price", "amount", "tax")
DEFAULT_MAX_OUTPUT_CHARS = 6000


def _clip(value: Any, max_str: int, clipped: list[bool]) -> Any:
    if isinstance(value, (dict, list)):
        value = json.dumps(value, default=str)
    if isinstance(value, str) and len(value) > max_str:
        clipped.append(True)
        return f"{value[:max_str]}...[{len(value) - max_str} chars truncated]"
    return value


def summarize_invoice(raw: dict[str, Any], max_chars: int = DEFAULT_MAX_OUTPUT_CHARS) -> dict[str, Any]:
    """Allow-list fields, clip strings, and shrink line items until the JSON fits in `max_chars`.

    Unknown fields are dropped (payment instruments, internal notes). Free-text fields are untrusted
    data that a prompt-injection could hide in, so they are clipped and the result is labelled as data.
    """
    items = raw.get("line_items") if isinstance(raw.get("line_items"), list) else []

    def build(item_limit: int, max_str: int) -> dict[str, Any]:
        clipped: list[bool] = []
        invoice = {k: _clip(raw[k], max_str, clipped) for k in INVOICE_FIELDS if k in raw and k != "line_items"}
        if "line_items" in raw:
            invoice["line_items"] = [
                {f: _clip(it[f], max_str, clipped) for f in LINE_ITEM_FIELDS if isinstance(it, dict) and f in it}
                for it in items[:item_limit]
            ]
            invoice["line_items_total"] = len(items)
        shown = len(invoice.get("line_items", []))
        omitted = len(items) - shown
        result: dict[str, Any] = {"invoice": invoice, "truncated": omitted > 0 or bool(clipped)}
        if omitted > 0:
            result["notice"] = f"Showing {shown} of {len(items)} line items; the rest were omitted to save space."
        return result

    for item_limit, max_str in ((25, 300), (10, 200), (5, 100), (0, 100)):
        result = build(item_limit, max_str)
        if len(json.dumps(result)) <= max_chars:
            return result
    keep = ("invoice_id", "status", "currency", "total", "amount_due")
    return {
        "invoice": {k: _clip(raw[k], 50, []) for k in keep if k in raw},
        "truncated": True,
        "notice": "Invoice summary was reduced to its headline fields.",
    }


# --------------------------------------------------------------------------- the tool


class GetInvoiceTool:
    def __init__(
        self,
        client: BillingClient,
        *,
        auth_provider: Callable[[], Optional[AgenticPlatformAuth]] = get_auth_context,
        token_provider: Callable[[], Optional[str]] = get_auth_token,
        max_output_chars: int = DEFAULT_MAX_OUTPUT_CHARS,
    ) -> None:
        self._client = client
        self._auth_provider = auth_provider
        self._token_provider = token_provider
        self._max_output_chars = max_output_chars

    def get_invoice(self, invoice_id: str) -> dict[str, Any]:
        identity = resolve_caller_identity(self._auth_provider())
        invoice_id = validate_invoice_id(invoice_id)
        raw = self._client.get_invoice(identity.customer_id, invoice_id, self._token_provider())

        # Defence in depth: never trust the upstream to have scoped the query. Missing counts as a mismatch.
        if raw.get("customer_id") != identity.customer_id:
            raise PermissionError("Invoice does not belong to the authenticated customer")
        if raw.get("invoice_id") != invoice_id:
            raise BillingError("Billing API returned a different invoice than requested")
        return summarize_invoice(raw, self._max_output_chars)


def register_tools(mcp: Any, tool: GetInvoiceTool) -> None:
    """Attach to a FastMCP instance in billing_mcp_server/server.py, e.g.

        mcp = FastMCP("billing", host="0.0.0.0", port=8080, stateless_http=True)
        register_tools(mcp, GetInvoiceTool(BillingClient(os.environ["BILLING_API_BASE_URL"])))
    """

    @mcp.tool()
    def get_invoice(invoice_id: str) -> dict[str, Any]:
        """Fetch one invoice (read-only) for the authenticated customer.

        Args:
            invoice_id: Invoice identifier, e.g. INV-100234.
        """
        return tool.get_invoice(invoice_id)
