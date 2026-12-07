from __future__ import annotations

import asyncio
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from loguru import logger

from nakama_kun.safety.models import FileChangeProposal
from nakama_kun.utils.telemetry import TelemetryCollector
from nakama_kun.web.app import app, lifespan
from nakama_kun.web.auth import session_manager
from nakama_kun.web.service_wiring import get_web_context, pending_approvals

ORIGIN = {"Origin": "http://testserver"}


@pytest.fixture
def bootstrap_code() -> Iterator[str]:
    """Allow TestClient's host and start a fresh session generation."""
    session_manager.configure_allowed_hosts({"testserver"})
    yield session_manager.reset()
    session_manager.configure_allowed_hosts(None)
    session_manager.reset()


@pytest.fixture
def client(bootstrap_code: str) -> TestClient:
    return TestClient(app)


@pytest.fixture
def authed_client(client: TestClient, bootstrap_code: str) -> TestClient:
    """A client holding the session cookie obtained through the one-time bootstrap."""
    res = client.post("/api/session", json={"code": bootstrap_code}, headers=ORIGIN)
    assert res.status_code == 204
    return client


def test_auth_required_endpoints(client: TestClient) -> None:
    """Ensure accessing sensitive API endpoints without or with invalid sessions returns 401."""
    # 1. No session
    res = client.get("/api/status")
    assert res.status_code == 401

    # 2. Invalid session cookie
    res = client.get("/api/status", headers={"Cookie": "nakama_session=wrong-session"})
    assert res.status_code == 401


def test_status_endpoint_success(authed_client: TestClient) -> None:
    """Ensure status API endpoint successfully returns config data with a valid session."""
    res = authed_client.get("/api/status")
    assert res.status_code == 200
    data = res.json()
    assert "workspace_root" in data
    assert "model" in data
    assert "rag_enabled" in data


def test_workspace_files_api(authed_client: TestClient) -> None:
    """Ensure workspace files can be listed with a valid session."""
    res = authed_client.get("/api/workspace/files")
    assert res.status_code == 200
    data = res.json()
    assert isinstance(data, list)


def test_workspace_file_escape_protection(authed_client: TestClient) -> None:
    """Ensure directory traversal/path escape outside of the workspace is blocked."""
    # Path escaping query
    res = authed_client.get(
        "/api/workspace/file",
        params={"path": "../../escape.txt"},
    )
    assert res.status_code == 400


@pytest.mark.anyio
async def test_web_approval_provider_flow(authed_client: TestClient) -> None:
    """Ensure WebApprovalProvider blocks execution and resumes on user approve/reject API calls."""
    ctx = get_web_context()
    proposal = FileChangeProposal(
        file_path=Path(ctx.workspace_root) / "test_dummy.txt",
        change_type="create",
        original_content=None,
        proposed_content="Hello world",
        diff_text="+++ b/test_dummy.txt\n+Hello world",
    )

    # We mock broadcast_message to prevent Websocket broadcast side-effects
    with patch("nakama_kun.web.service_wiring.broadcast_message", new_callable=AsyncMock) as mock_broadcast:
        # We start the request_approval in a background thread or task so we can approve it via the REST API
        approval_task = asyncio.create_task(ctx.approval_provider.request_approval(proposal))

        # Give it a millisecond to yield control and queue itself
        await asyncio.sleep(0.1)

        # Check that it's registered in pending_approvals
        assert len(pending_approvals) == 1
        proposal_id = list(pending_approvals.keys())[0]

        # Call the approval API
        res = authed_client.post(f"/api/approvals/{proposal_id}/approve", headers=ORIGIN)
        assert res.status_code == 200

        # Wait for the task to finish and check the decision
        approved = await approval_task
        assert approved is True
        assert len(pending_approvals) == 0
        mock_broadcast.assert_called_once()


@pytest.mark.anyio
async def test_web_approval_provider_reject(authed_client: TestClient) -> None:
    """Ensure WebApprovalProvider blocks execution and resumes as False on reject API calls."""
    ctx = get_web_context()
    proposal = FileChangeProposal(
        file_path=Path(ctx.workspace_root) / "test_dummy.txt",
        change_type="delete",
        original_content="Some content",
        proposed_content=None,
        diff_text="--- a/test_dummy.txt",
    )

    with patch("nakama_kun.web.service_wiring.broadcast_message", new_callable=AsyncMock):
        approval_task = asyncio.create_task(ctx.approval_provider.request_approval(proposal))
        await asyncio.sleep(0.1)

        proposal_id = list(pending_approvals.keys())[0]

        # Call the reject API
        res = authed_client.post(f"/api/approvals/{proposal_id}/reject", headers=ORIGIN)
        assert res.status_code == 200

        approved = await approval_task
        assert approved is False
        assert len(pending_approvals) == 0


@pytest.fixture
def recorded_logs(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Swap the telemetry sink for a recorder so tests see exactly what the app attaches."""
    records: list[str] = []

    def record(message: Any) -> None:
        records.append(message.record["message"])

    monkeypatch.setattr(TelemetryCollector, "handle_log_record", record)
    return records


def test_telemetry_sink_attached_only_while_app_runs(recorded_logs: list[str]) -> None:
    """The app lifespan attaches the telemetry sink on startup and removes it on shutdown."""
    logger.info("before startup")
    with TestClient(app):
        logger.info("while running")
    logger.info("after shutdown")

    assert recorded_logs == ["while running"]


@pytest.mark.anyio
async def test_telemetry_sink_removed_when_lifespan_body_raises(recorded_logs: list[str]) -> None:
    """Shutdown detaches the telemetry sink even when the serving phase raises."""
    with pytest.raises(RuntimeError, match="serving failed"):
        async with lifespan(app):
            logger.info("while running")
            raise RuntimeError("serving failed")
    logger.info("after shutdown")

    assert recorded_logs == ["while running"]
