"""Browser session and origin boundary for the local web dashboard.

Flow: the launcher prints a one-time bootstrap code on the operator's terminal and
opens a clean URL. The page POSTs the code (same-origin, JSON body) to
``/api/session``; the server invalidates the code and answers with an HttpOnly,
SameSite=Strict session cookie (plus Secure over TLS). Every credentialed request
and WebSocket handshake must carry an allowed ``Host``; state-changing requests and
WebSocket handshakes must also carry an ``Origin`` equal to that same host.

No credential ever travels in a URL, a log line, or script-readable storage.
Comparisons use :func:`secrets.compare_digest`.
"""

from __future__ import annotations

import secrets
import time
from collections.abc import Callable, Iterable

from fastapi import HTTPException, Request, status
from loguru import logger
from starlette.websockets import WebSocket

SESSION_COOKIE = "nakama_session"
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
DEFAULT_PORT = 8000
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def loopback_allowed_hosts(port: int) -> set[str]:
    """Host header values a loopback-bound dashboard answers to."""
    return {f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"}


class WebSessionManager:
    """Single-operator session state: one bootstrap code, at most one live session."""

    def __init__(
        self,
        *,
        bootstrap_ttl: float = 15 * 60,
        session_ttl: float = 12 * 60 * 60,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.bootstrap_ttl = bootstrap_ttl
        self.session_ttl = session_ttl
        self.clock = clock
        self._allowed_hosts: frozenset[str] = frozenset(loopback_allowed_hosts(DEFAULT_PORT))
        self._bootstrap: str | None = None
        self._bootstrap_expires = 0.0
        self._session: str | None = None
        self._session_expires = 0.0
        self.reset()

    # -- configuration -----------------------------------------------------

    def configure_allowed_hosts(self, hosts: Iterable[str] | None) -> None:
        """Set the exact Host header values accepted; ``None`` restores the loopback default."""
        chosen = loopback_allowed_hosts(DEFAULT_PORT) if hosts is None else hosts
        self._allowed_hosts = frozenset(h.lower() for h in chosen)

    def reset(self) -> str:
        """Start a fresh server generation: drop any session, issue a new bootstrap code."""
        self._session = None
        self._session_expires = 0.0
        self._bootstrap = secrets.token_urlsafe(24)
        self._bootstrap_expires = self.clock() + self.bootstrap_ttl
        return self._bootstrap

    # -- credentials ---------------------------------------------------------

    def exchange_bootstrap(self, code: str | None) -> str | None:
        """Trade a valid, unexpired bootstrap code for a new session id, exactly once."""
        expected = self._bootstrap
        if not code or expected is None or self.clock() >= self._bootstrap_expires:
            return None
        if not secrets.compare_digest(code.encode(), expected.encode()):
            return None
        self._bootstrap = None  # one-time: invalidate before issuing
        self._session = secrets.token_urlsafe(32)
        self._session_expires = self.clock() + self.session_ttl
        return self._session

    def validate_session(self, session_id: str | None) -> bool:
        expected = self._session
        if not session_id or expected is None or self.clock() >= self._session_expires:
            return False
        return secrets.compare_digest(session_id.encode(), expected.encode())

    # -- host / origin ---------------------------------------------------------

    def host_allowed(self, host: str | None) -> bool:
        return host is not None and host.lower() in self._allowed_hosts

    def origin_allowed(self, origin: str | None, host: str | None, secure: bool) -> bool:
        """Origin must be exactly ``<scheme>://<Host>`` for an allowed Host."""
        if not origin or not self.host_allowed(host):
            return False
        scheme = "https" if secure else "http"
        return origin.lower() == f"{scheme}://{host}".lower()


session_manager = WebSessionManager()


def _client(request: Request | WebSocket) -> str:
    return request.client.host if request.client else "?"


def check_request_origin(request: Request) -> None:
    """Reject foreign Host always, and missing/foreign Origin on state-changing methods."""
    host = request.headers.get("host")
    if not session_manager.host_allowed(host):
        logger.warning("Web request refused: host not allowed (client={})", _client(request))
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Host not allowed")
    if request.method in SAFE_METHODS:
        return
    secure = request.url.scheme == "https"
    if not session_manager.origin_allowed(request.headers.get("origin"), host, secure):
        logger.warning("Web request refused: origin not allowed (client={})", _client(request))
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Origin not allowed")


async def require_session(request: Request) -> None:
    """FastAPI dependency: same-origin rules plus a valid session cookie."""
    check_request_origin(request)
    if not session_manager.validate_session(request.cookies.get(SESSION_COOKIE)):
        logger.info("Web request refused: missing or invalid session (client={})", _client(request))
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")


async def check_websocket_auth(websocket: WebSocket) -> bool:
    """Validate Host, Origin and session cookie *before* accepting the handshake.

    A refused handshake is closed without accept, which the server answers with
    HTTP 403, so no message from that socket can reach a handler.
    """
    host = websocket.headers.get("host")
    secure = websocket.url.scheme == "wss"
    if not session_manager.origin_allowed(websocket.headers.get("origin"), host, secure):
        logger.warning("WebSocket refused: origin/host not allowed (client={})", _client(websocket))
        await websocket.close(code=4403, reason="Origin not allowed")
        return False
    if not session_manager.validate_session(websocket.cookies.get(SESSION_COOKIE)):
        logger.info("WebSocket refused: missing or invalid session (client={})", _client(websocket))
        await websocket.close(code=4401, reason="Unauthorized")
        return False
    return True
