"""Per-visitor request limits and visitor logging.

Why this exists
---------------
On 2026-12-18 a crawler took the site down twice. In the morning a burst of ``/dossier/<TICKER>``
requests filled all 60 uvicorn slots (``--limit-concurrency 60``) and the site answered 503 for
about four minutes. In the afternoon the same kind of crawl pulled ``/api/pdf/debt/<ISIN>`` and
``/api/pdf/fund/<code>``; PDF builds are slow, they backed up, and ``/health`` stopped answering
for about five minutes.

The existing slowapi limit (100/minute) never fired: it keyed on ``request.client.host``, which
behind Render is one of a handful of internal 10.x proxy addresses, so every visitor shared a few
buckets and nobody was ever told to slow down.

What this module does
---------------------
* ``resolve_visitor`` works out the real visitor address behind Cloudflare and Render.
* ``VisitorLimitMiddleware`` is a pure ASGI middleware that gives each visitor:
    - a cap on requests in progress at the same time,
    - a burst limit (requests per short window),
    - a tighter rate and in-progress cap for PDF downloads (``/api/pdf/``).
  A visitor over a limit gets an immediate 429 with ``Retry-After``, so the rejected request never
  holds one of the server's 60 slots.
* One log line per request with the visitor's address, method, path (never the query string),
  status, duration and browser name, written to the server's own output (Render's logs). A
  throttled warning when a visitor is limited goes through the app logger, which also ships to
  Better Stack.

State is in memory. That is correct for the current deployment (one Render instance, uvicorn
``--workers 1``). With more workers or instances each one would count separately.

This module imports only the standard library so it can be tested without the web stack.
"""

from __future__ import annotations

import ipaddress
import logging
import math
import os
import sys
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from typing import Callable, Deque, Dict, Iterable, List, Optional, Sequence, Tuple

# Warnings (a visitor was limited, a setting was ignored) go through the app logger, which ships to
# Better Stack. They are rare and throttled.
logger = logging.getLogger("equity_research.web.visitors")

# The one-line-per-request log goes to the server's own output only (Render's log view), not to
# Better Stack, so a crawl can't run up the Better Stack log volume. It does not propagate.
request_logger = logging.getLogger("visitor_requests")
request_logger.propagate = False


def _ensure_request_log_handler() -> None:
    if request_logger.handlers:
        return
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    request_logger.addHandler(handler)
    request_logger.setLevel(logging.INFO)

# Cloudflare's published edge ranges, from https://www.cloudflare.com/ips/ (list last updated
# 2023-09-28). Only a request whose edge peer is inside one of these gets its CF-Connecting-IP
# trusted; anyone hitting the Render origin directly cannot pick their own bucket.
CLOUDFLARE_IP_RANGES: Tuple[str, ...] = (
    "173.245.48.0/20",
    "103.21.244.0/22",
    "103.22.200.0/22",
    "103.31.4.0/22",
    "141.101.64.0/18",
    "108.162.192.0/18",
    "190.93.240.0/20",
    "188.114.96.0/20",
    "197.234.240.0/22",
    "198.41.128.0/17",
    "162.158.0.0/15",
    "104.16.0.0/13",
    "104.24.0.0/14",
    "172.64.0.0/13",
    "131.0.72.0/22",
    "2400:cb00::/32",
    "2606:4700::/32",
    "2803:f800::/32",
    "2405:b500::/32",
    "2405:8100::/32",
    "2a06:98c0::/29",
    "2c0f:f248::/32",
)
_CLOUDFLARE_NETWORKS = tuple(ipaddress.ip_network(cidr) for cidr in CLOUDFLARE_IP_RANGES)

# Paths that are never limited or logged here: static assets, uptime checks, crawler metadata and
# payment/email webhooks (a provider retrying a webhook must never be refused).
EXEMPT_EXACT_PATHS = frozenset({"/health", "/healthz", "/robots.txt"})
EXEMPT_PATH_PREFIXES: Tuple[str, ...] = (
    "/static/",
    "/api/health/",
    "/favicon",
    "/sitemap",
    "/api/billing/webhook",
    "/api/webhooks/",
)
PDF_PATH_PREFIX = "/api/pdf/"

_MAX_UA_CHARS = 200


def _parse_ip(value: str) -> Optional[ipaddress._BaseAddress]:
    value = (value or "").strip()
    if not value:
        return None
    # "[2001:db8::1]:443" and "203.0.113.5:443" forms occasionally appear in forwarding headers.
    if value.startswith("[") and "]" in value:
        value = value[1:value.index("]")]
    elif value.count(":") == 1 and "." in value:
        value = value.split(":", 1)[0]
    try:
        return ipaddress.ip_address(value)
    except ValueError:
        return None


def _is_cloudflare(addr: ipaddress._BaseAddress) -> bool:
    return any(addr.version == net.version and addr in net for net in _CLOUDFLARE_NETWORKS)


@dataclass(frozen=True)
class Visitor:
    """Who a request is from. ``key`` is the bucket the limits count against."""

    ip: str
    key: str
    via: str  # "cloudflare" when CF-Connecting-IP was trusted, "direct" otherwise


def _bucket_key(addr: ipaddress._BaseAddress) -> str:
    # One IPv6 user usually owns a whole /64, so count the /64 rather than each address.
    if addr.version == 6:
        return str(ipaddress.ip_network(f"{addr}/64", strict=False))
    return str(addr)


def resolve_visitor(headers: Dict[str, str], client_host: Optional[str]) -> Optional[Visitor]:
    """Work out the real visitor behind Cloudflare and Render.

    ``headers`` must have lower-case names. Render appends the address that connected to it to
    X-Forwarded-For (and keeps whatever a client sent before that), so the edge peer is the
    right-most public address in that header. If that peer is a Cloudflare edge, Cloudflare's
    CF-Connecting-IP names the visitor; otherwise the peer itself is the visitor, and any
    CF-Connecting-IP it sent is ignored because it could be made up.

    Returns ``None`` when no address can be identified (for example the test client), in which case
    the caller should not limit the request.
    """
    edge: Optional[ipaddress._BaseAddress] = None
    xff = headers.get("x-forwarded-for", "")
    if xff:
        for hop in reversed(xff.split(",")):
            addr = _parse_ip(hop)
            if addr is not None and addr.is_global:
                edge = addr
                break
    if edge is None:
        edge = _parse_ip(client_host or "")
    if edge is None:
        return None

    if _is_cloudflare(edge):
        cf = _parse_ip(headers.get("cf-connecting-ip", ""))
        if cf is not None:
            return Visitor(ip=str(cf), key=_bucket_key(cf), via="cloudflare")
    return Visitor(ip=str(edge), key=_bucket_key(edge), via="direct")


def _env_flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        logger.warning("Ignoring %s=%r: not a whole number; using %d.", name, raw, default)
        return default
    if value < 1:
        logger.warning("Ignoring %s=%r: must be 1 or more; using %d.", name, raw, default)
        return default
    return value


@dataclass(frozen=True)
class VisitorLimits:
    """The thresholds. Every value can be changed with an environment variable, no deploy of code."""

    enabled: bool = True
    log_requests: bool = True
    max_in_flight: int = 8
    burst_requests: int = 30
    burst_window_seconds: int = 10
    pdf_requests: int = 10
    pdf_window_seconds: int = 600
    pdf_max_in_flight: int = 2
    max_tracked_visitors: int = 20000
    warn_interval_seconds: int = 10

    @classmethod
    def from_env(cls) -> "VisitorLimits":
        return cls(
            enabled=_env_flag("VISITOR_LIMITS_ENABLED", True),
            log_requests=_env_flag("VISITOR_REQUEST_LOG", True),
            max_in_flight=_env_int("VISITOR_MAX_IN_FLIGHT", cls.max_in_flight),
            burst_requests=_env_int("VISITOR_BURST_REQUESTS", cls.burst_requests),
            burst_window_seconds=_env_int("VISITOR_BURST_WINDOW_SECONDS", cls.burst_window_seconds),
            pdf_requests=_env_int("VISITOR_PDF_REQUESTS", cls.pdf_requests),
            pdf_window_seconds=_env_int("VISITOR_PDF_WINDOW_SECONDS", cls.pdf_window_seconds),
            pdf_max_in_flight=_env_int("VISITOR_PDF_MAX_IN_FLIGHT", cls.pdf_max_in_flight),
            max_tracked_visitors=_env_int("VISITOR_MAX_TRACKED", cls.max_tracked_visitors),
        )


@dataclass
class _VisitorState:
    in_flight: int = 0
    pdf_in_flight: int = 0
    recent: Deque[float] = field(default_factory=deque)
    recent_pdf: Deque[float] = field(default_factory=deque)
    last_warned: float = -math.inf
    last_seen: float = 0.0


class VisitorTracker:
    """Counts each visitor's requests. Single-threaded use from the event loop only."""

    def __init__(self, limits: VisitorLimits, clock: Callable[[], float] = time.monotonic):
        self.limits = limits
        self._clock = clock
        self._states: "OrderedDict[str, _VisitorState]" = OrderedDict()

    def __len__(self) -> int:
        return len(self._states)

    def _state(self, key: str, now: float) -> _VisitorState:
        state = self._states.get(key)
        if state is None:
            state = _VisitorState()
            self._states[key] = state
            self._prune(now)
        else:
            self._states.move_to_end(key)
        state.last_seen = now
        return state

    def _prune(self, now: float) -> None:
        # Drop the least recently seen visitors with nothing in progress once over the cap.
        excess = len(self._states) - self.limits.max_tracked_visitors
        if excess <= 0:
            return
        for key in list(self._states.keys()):
            if excess <= 0:
                break
            state = self._states[key]
            if state.in_flight == 0 and state.pdf_in_flight == 0:
                del self._states[key]
                excess -= 1

    @staticmethod
    def _trim(window: Deque[float], horizon: float) -> None:
        while window and window[0] <= horizon:
            window.popleft()

    def admit(self, key: str, is_pdf: bool) -> Tuple[Optional[str], int]:
        """Return ``(None, 0)`` and count the request, or ``(reason, retry_after_seconds)``."""
        limits = self.limits
        now = self._clock()
        state = self._state(key, now)

        self._trim(state.recent, now - limits.burst_window_seconds)
        if state.in_flight >= limits.max_in_flight:
            return "too_many_at_once", 2
        if len(state.recent) >= limits.burst_requests:
            retry = state.recent[0] + limits.burst_window_seconds - now
            return "burst", max(1, math.ceil(retry))

        if is_pdf:
            self._trim(state.recent_pdf, now - limits.pdf_window_seconds)
            if state.pdf_in_flight >= limits.pdf_max_in_flight:
                return "pdf_at_once", 5
            if len(state.recent_pdf) >= limits.pdf_requests:
                retry = state.recent_pdf[0] + limits.pdf_window_seconds - now
                return "pdf_rate", max(1, math.ceil(retry))
            state.recent_pdf.append(now)
            state.pdf_in_flight += 1

        state.recent.append(now)
        state.in_flight += 1
        return None, 0

    def release(self, key: str, is_pdf: bool) -> None:
        state = self._states.get(key)
        if state is None:
            return
        state.in_flight = max(0, state.in_flight - 1)
        if is_pdf:
            state.pdf_in_flight = max(0, state.pdf_in_flight - 1)

    def should_warn(self, key: str) -> bool:
        state = self._states.get(key)
        if state is None:
            return False
        now = self._clock()
        if now - state.last_warned >= self.limits.warn_interval_seconds:
            state.last_warned = now
            return True
        return False


def is_exempt_path(path: str) -> bool:
    return path in EXEMPT_EXACT_PATHS or path.startswith(EXEMPT_PATH_PREFIXES)


def _headers_from_scope(scope) -> Dict[str, str]:
    headers: Dict[str, str] = {}
    for raw_name, raw_value in scope.get("headers") or ():
        try:
            name = raw_name.decode("latin-1").lower()
            value = raw_value.decode("latin-1")
        except Exception:  # pragma: no cover - ASGI servers always give bytes
            continue
        if name in headers:
            headers[name] = f"{headers[name]},{value}"
        else:
            headers[name] = value
    return headers


def clean_user_agent(user_agent: str) -> str:
    """Printable, single-line, trimmed browser name for logs."""
    cleaned = "".join(ch if ch.isprintable() else " " for ch in (user_agent or ""))
    cleaned = " ".join(cleaned.split())
    if len(cleaned) > _MAX_UA_CHARS:
        cleaned = cleaned[:_MAX_UA_CHARS] + "..."
    return cleaned or "-"


def visitor_from_scope(scope) -> Optional[Visitor]:
    client = scope.get("client")
    client_host = client[0] if client else None
    return resolve_visitor(_headers_from_scope(scope), client_host)


def visitor_key_for_request(request) -> str:
    """slowapi key function: the same per-visitor bucket the middleware uses."""
    visitor = visitor_from_scope(request.scope)
    if visitor is not None:
        return visitor.key
    client = request.scope.get("client")
    return (client[0] if client else None) or "unknown"


class VisitorLimitMiddleware:
    """Pure ASGI middleware. Add it last so it runs first, before any other work on the request."""

    def __init__(self, app, limits: Optional[VisitorLimits] = None,
                 clock: Callable[[], float] = time.monotonic):
        self.app = app
        self.limits = limits or VisitorLimits.from_env()
        self.tracker = VisitorTracker(self.limits, clock=clock)
        self._clock = clock
        if self.limits.log_requests:
            _ensure_request_log_handler()

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path") or "/"
        if is_exempt_path(path) or not (self.limits.enabled or self.limits.log_requests):
            await self.app(scope, receive, send)
            return

        headers = _headers_from_scope(scope)
        client = scope.get("client")
        visitor = resolve_visitor(headers, client[0] if client else None)
        if visitor is None:
            await self.app(scope, receive, send)
            return

        method = scope.get("method") or "GET"
        user_agent = clean_user_agent(headers.get("user-agent", ""))
        is_pdf = path.startswith(PDF_PATH_PREFIX)
        started = time.monotonic()

        if self.limits.enabled:
            reason, retry_after = self.tracker.admit(visitor.key, is_pdf)
            if reason is not None:
                if self.tracker.should_warn(visitor.key):
                    logger.warning(
                        "Visitor limited: ip=%s via=%s reason=%s method=%s path=%s retry_after=%ss ua=%s",
                        visitor.ip, visitor.via, reason, method, path, retry_after, user_agent,
                    )
                await _send_429(send, retry_after)
                self._log(visitor, method, path, 429, started, user_agent)
                return

        status_holder: List[int] = [0]

        async def send_wrapper(message):
            if message.get("type") == "http.response.start":
                status_holder[0] = int(message.get("status") or 0)
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            if self.limits.enabled:
                self.tracker.release(visitor.key, is_pdf)
            self._log(visitor, method, path, status_holder[0] or 500, started, user_agent)

    def _log(self, visitor: Visitor, method: str, path: str, status: int,
             started: float, user_agent: str) -> None:
        if not self.limits.log_requests:
            return
        elapsed_ms = int((time.monotonic() - started) * 1000)
        request_logger.info(
            "Visitor request: ip=%s via=%s method=%s path=%s status=%d ms=%d ua=%s",
            visitor.ip, visitor.via, method, path, status, elapsed_ms, user_agent,
        )


async def _send_429(send, retry_after: int) -> None:
    body = b"Too many requests. Please wait a moment and try again.\n"
    await send({
        "type": "http.response.start",
        "status": 429,
        "headers": [
            (b"content-type", b"text/plain; charset=utf-8"),
            (b"content-length", str(len(body)).encode("ascii")),
            (b"retry-after", str(int(retry_after)).encode("ascii")),
            (b"cache-control", b"no-store"),
        ],
    })
    await send({"type": "http.response.body", "body": body})
