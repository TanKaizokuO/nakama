"""Adversarial tests for the web dashboard session and origin boundary (issue #8, H1.6).

Every credential here is synthetic and generated per test by the session manager.
"""

from __future__ import annotations

import importlib
import io
import re
from collections.abc import Iterator
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from loguru import logger
from starlette.websockets import WebSocketDisconnect

from nakama_kun.web.app import app
from nakama_kun.web.auth import SESSION_COOKIE, session_manager

# The package re-exports the FastAPI object as `app`, shadowing the submodule.
web_app = importlib.import_module("nakama_kun.web.app")

ORIGIN = "http://testserver"
EVIL = "https://evil.example"
STATIC_JS = Path(web_app.__file__).parent / "static" / "app.js"


class FakeClock:
    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    fake = FakeClock()
    monkeypatch.setattr(session_manager, "clock", fake)
    return fake


@pytest.fixture
def code(clock: FakeClock) -> Iterator[str]:
    session_manager.configure_allowed_hosts({"testserver"})
    yield session_manager.reset()
    session_manager.configure_allowed_hosts(None)
    session_manager.reset()


@pytest.fixture
def client(code: str) -> TestClient:
    return TestClient(app)


def _login(client: TestClient, code: str) -> Any:
    return client.post("/api/session", json={"code": code}, headers={"Origin": ORIGIN})


@pytest.fixture
def authed(client: TestClient, code: str) -> TestClient:
    assert _login(client, code).status_code == 204
    return client


@pytest.fixture
def logs() -> Iterator[list[str]]:
    records: list[str] = []
    sink = logger.add(lambda m: records.append(str(m)), level="DEBUG")
    yield records
    logger.remove(sink)


# --- HTTP authentication ----------------------------------------------------


def test_unauthenticated_and_legacy_credentials_are_rejected(client: TestClient, code: str) -> None:
    assert client.get("/api/status").status_code == 401
    # The old query-string and header channels no longer authenticate anything.
    assert client.get("/api/status", params={"token": code}).status_code == 401
    assert client.get("/api/status", headers={"X-Web-Token": code}).status_code == 401
    assert client.get("/api/status", headers={"Cookie": f"{SESSION_COOKIE}={code}"}).status_code == 401


def test_bootstrap_issues_hardened_cookie(client: TestClient, code: str) -> None:
    res = _login(client, code)
    assert res.status_code == 204
    cookie = res.headers["set-cookie"]
    assert cookie.startswith(f"{SESSION_COOKIE}=")
    assert "HttpOnly" in cookie
    assert "SameSite=strict" in cookie
    assert "Path=/" in cookie
    assert "Secure" not in cookie  # plain-http loopback
    assert code not in cookie  # the session id is not the bootstrap secret
    assert client.get("/api/status").status_code == 200


def test_cookie_is_secure_over_https(code: str) -> None:
    tls = TestClient(app, base_url="https://testserver")
    res = tls.post("/api/session", json={"code": code}, headers={"Origin": "https://testserver"})
    assert res.status_code == 204
    assert "Secure" in res.headers["set-cookie"]


def test_bootstrap_is_one_time(client: TestClient, code: str) -> None:
    assert _login(client, code).status_code == 204
    assert _login(TestClient(app), code).status_code == 401


def test_bootstrap_expires(client: TestClient, code: str, clock: FakeClock) -> None:
    clock.now += session_manager.bootstrap_ttl + 1
    assert _login(client, code).status_code == 401


def test_bootstrap_requires_same_origin(client: TestClient, code: str) -> None:
    assert client.post("/api/session", json={"code": code}).status_code == 403
    assert client.post("/api/session", json={"code": code}, headers={"Origin": EVIL}).status_code == 403
    # A rejected cross-site attempt must not burn the real code.
    assert _login(client, code).status_code == 204


def test_failed_auth_does_not_log_credentials(client: TestClient, code: str, logs: list[str]) -> None:
    guess = "guess-" + code[::-1]
    assert _login(client, guess).status_code == 401
    assert client.get("/api/status", headers={"Cookie": f"{SESSION_COOKIE}={guess}"}).status_code == 401
    joined = "\n".join(logs)
    assert "bootstrap" in joined.lower()
    assert guess not in joined
    assert code not in joined


def test_session_expiry_and_restart(authed: TestClient, clock: FakeClock) -> None:
    assert authed.get("/api/status").status_code == 200
    clock.now += session_manager.session_ttl + 1
    assert authed.get("/api/status").status_code == 401


def test_restart_invalidates_session(authed: TestClient) -> None:
    session_manager.reset()
    assert authed.get("/api/status").status_code == 401


# --- Origin / Host -----------------------------------------------------------


def test_state_change_requires_exact_origin(authed: TestClient) -> None:
    url = "/api/approvals/does-not-exist/reject"
    assert authed.post(url).status_code == 403
    assert authed.post(url, headers={"Origin": EVIL}).status_code == 403
    assert authed.post(url, headers={"Origin": "null"}).status_code == 403
    assert authed.post(url, headers={"Origin": "http://testserver.evil.example"}).status_code == 403
    assert authed.delete("/api/memory/conversations/x", headers={"Origin": EVIL}).status_code == 403
    # Same origin reaches the handler (404: unknown proposal).
    assert authed.post(url, headers={"Origin": ORIGIN}).status_code == 404


def test_foreign_host_is_rejected(authed: TestClient) -> None:
    """DNS-rebinding: a page served from another name cannot use the session."""
    assert authed.get("/api/status", headers={"Host": "evil.example"}).status_code == 403
    assert authed.post(
        "/api/approvals/x/reject",
        headers={"Host": "evil.example", "Origin": "http://evil.example"},
    ).status_code == 403


def test_no_wildcard_cors(authed: TestClient) -> None:
    res = authed.get("/api/status", headers={"Origin": EVIL})
    assert "access-control-allow-origin" not in res.headers
    pre = authed.options(
        "/api/approvals/x/reject",
        headers={"Origin": EVIL, "Access-Control-Request-Method": "POST"},
    )
    assert "access-control-allow-origin" not in pre.headers


# --- WebSocket ---------------------------------------------------------------


async def _fake_ask(websocket: Any, _ctx: Any, text: str) -> None:
    await websocket.send_json({"type": "done", "final_response": f"echo:{text}"})


def _ws_dispatches(client: TestClient, headers: dict[str, str]) -> bool:
    with patch.object(web_app, "run_web_ask_flow", side_effect=_fake_ask) as flow:
        try:
            with client.websocket_connect("/api/ws/agent", headers=headers) as ws:
                ws.send_json({"type": "ask", "text": "hi"})
                assert ws.receive_json()["final_response"] == "echo:hi"
        except WebSocketDisconnect:
            pass
        return flow.called


def test_websocket_requires_session(client: TestClient) -> None:
    assert not _ws_dispatches(client, {"Origin": ORIGIN})


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Origin": EVIL},
        {"Origin": "null"},
        {"Origin": "http://testserver:9999"},
        {"Origin": "http://evil.example", "Host": "evil.example"},
    ],
    ids=["missing", "foreign", "null", "wrong-port", "rebound-host"],
)
def test_websocket_rejects_bad_origin(authed: TestClient, headers: dict[str, str]) -> None:
    assert not _ws_dispatches(authed, headers)


def test_websocket_same_origin_dispatches(authed: TestClient) -> None:
    assert _ws_dispatches(authed, {"Origin": ORIGIN})


def test_websocket_expired_session_rejected(authed: TestClient, clock: FakeClock) -> None:
    clock.now += session_manager.session_ttl + 1
    assert not _ws_dispatches(authed, {"Origin": ORIGIN})


# --- Launcher and browser storage -------------------------------------------


def _launch(host: str, **kwargs: Any) -> tuple[str, list[str], Any, list[str]]:
    import nakama_kun.web as web

    issued: list[str] = []
    real_reset = session_manager.reset

    def spy_reset() -> str:
        issued.append(real_reset())
        return issued[-1]

    class SyncThread:
        def __init__(self, target: Any, daemon: bool) -> None:
            self.target = target

        def start(self) -> None:
            self.target()

    out = io.StringIO()
    with (
        patch.object(web, "get_web_context") as ctx,
        patch.object(web.uvicorn, "run") as run,
        patch.object(web.webbrowser, "open") as browser,
        patch.object(web.threading, "Thread", SyncThread),
        patch.object(web.time, "sleep"),
        patch.object(session_manager, "reset", spy_reset),
        redirect_stdout(out),
    ):
        ctx.return_value.workspace_root = "/synthetic"
        web.run_web_server(host=host, port=8123, **kwargs)
    opened = [c.args[0] for c in browser.call_args_list]
    return out.getvalue(), opened, run, issued


def test_launcher_url_is_clean(code: str, logs: list[str]) -> None:
    printed, opened, run, issued = _launch("127.0.0.1")
    assert opened == ["http://127.0.0.1:8123/"]
    urls = re.findall(r"https?://\S+", printed)
    assert urls and all("?" not in u and "#" not in u for u in urls)
    assert len(issued) == 1
    boot = issued[0]
    assert boot not in "\n".join(urls)
    assert boot in printed  # shown once, out of band, on the operator's terminal
    assert boot not in "\n".join(logs)
    assert session_manager.host_allowed("127.0.0.1:8123")
    assert session_manager.host_allowed("localhost:8123")
    assert not session_manager.host_allowed("evil.example:8123")
    run.assert_called_once()


def test_launcher_refuses_public_plaintext_bind(code: str) -> None:
    with pytest.raises(SystemExit):
        _launch("0.0.0.0")


def test_launcher_allows_public_bind_with_tls(code: str) -> None:
    _, opened, run, _ = _launch("0.0.0.0", ssl_certfile="c.pem", ssl_keyfile="k.pem")
    assert opened == []  # nothing sensible to open for a wildcard bind
    assert run.call_args.kwargs["ssl_certfile"] == "c.pem"


def test_frontend_never_stores_or_sends_token_in_url() -> None:
    js = STATIC_JS.read_text(encoding="utf-8")
    assert "localStorage" not in js
    assert "sessionStorage" not in js
    assert "token=" not in js
    assert "X-Web-Token" not in js
    assert "document.cookie" not in js
