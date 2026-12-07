"""Telegram /agent asks the requesting user to approve each file write.

All updates are synthetic and no Telegram API is contacted.
"""

from __future__ import annotations

import asyncio
import datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from telegram import CallbackQuery, Chat, Message, Update, User

from nakama_kun.safety.models import AutoApprovalProvider, FileChangeProposal
from nakama_kun.telegram import approval
from nakama_kun.telegram.approval import (
    CALLBACK_PATTERN,
    TelegramApprovalProvider,
    approval_callback_handler,
)

CHAT = -1001
OTHER_CHAT = -2002
USER = 11
OTHER_USER = 22  # allowlisted too, but did not start the task


@pytest.fixture(autouse=True)
def allowlists(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", f"{CHAT},{OTHER_CHAT}")
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_IDS", f"{USER},{OTHER_USER}")


def _proposal(tmp_path: Path, diff: str = "--- a\n+++ b\n+x = 1\n") -> FileChangeProposal:
    return FileChangeProposal(
        file_path=tmp_path / "pkg" / "mod.py",
        change_type="update",
        original_content="",
        proposed_content="x = 1\n",
        diff_text=diff,
    )


def _bot() -> AsyncMock:
    bot = AsyncMock()
    bot.send_message.return_value = MagicMock(message_id=7)
    return bot


async def _wait_for_request(bot: AsyncMock) -> dict[str, Any]:
    for _ in range(200):
        if bot.send_message.await_count:
            return dict(bot.send_message.await_args.kwargs)
        await asyncio.sleep(0.005)
    raise AssertionError("approval request was never sent")


def _press(data: str, *, chat_id: int = CHAT, user_id: int = USER) -> tuple[Update, AsyncMock]:
    chat = Chat(id=chat_id, type=Chat.GROUP)
    sender = User(id=user_id, first_name="synthetic", is_bot=False)
    message = Message(
        message_id=7,
        date=datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC),
        chat=chat,
        text="✍️ Approve update of pkg/mod.py?",
    )
    query = CallbackQuery(id="q", from_user=sender, chat_instance="ci", message=message, data=data)
    query_bot = AsyncMock()
    query.set_bot(query_bot)
    message.set_bot(query_bot)
    return Update(update_id=1, callback_query=query), query_bot


def _button_data(request: dict[str, Any]) -> tuple[str, str]:
    row = request["reply_markup"].inline_keyboard[0]
    return row[0].callback_data, row[1].callback_data


@pytest.mark.anyio
@pytest.mark.parametrize(("button", "expected"), [(0, True), (1, False)])
async def test_requesting_user_decides(tmp_path: Path, button: int, expected: bool) -> None:
    bot = _bot()
    provider = TelegramApprovalProvider(bot, CHAT, USER, workspace=tmp_path)
    task = asyncio.ensure_future(provider.request_approval(_proposal(tmp_path)))
    request = await _wait_for_request(bot)

    assert request["chat_id"] == CHAT
    assert "pkg/mod.py" in request["text"] and "+x = 1" in request["text"]
    assert str(tmp_path) not in request["text"]

    update, query_bot = _press(_button_data(request)[button])
    await approval_callback_handler(update, MagicMock(bot=_bot()))
    assert await task is expected
    query_bot.answer_callback_query.assert_awaited_once()
    query_bot.edit_message_text.assert_awaited_once()
    assert approval.pending_count() == 0


@pytest.mark.anyio
@pytest.mark.parametrize(("chat_id", "user_id"), [(CHAT, OTHER_USER), (OTHER_CHAT, USER)])
async def test_other_user_or_chat_cannot_answer(tmp_path: Path, chat_id: int, user_id: int) -> None:
    bot = _bot()
    provider = TelegramApprovalProvider(bot, CHAT, USER, timeout_s=5)
    task = asyncio.ensure_future(provider.request_approval(_proposal(tmp_path)))
    approve, reject = _button_data(await _wait_for_request(bot))

    update, query_bot = _press(approve, chat_id=chat_id, user_id=user_id)
    await approval_callback_handler(update, MagicMock(bot=_bot()))
    assert not task.done()
    assert "Only the user" in query_bot.answer_callback_query.await_args.kwargs["text"]

    update, _ = _press(reject)
    await approval_callback_handler(update, MagicMock(bot=_bot()))
    assert await task is False


@pytest.mark.anyio
async def test_unlisted_user_never_reaches_the_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_IDS", f"{OTHER_USER}")
    bot = _bot()
    provider = TelegramApprovalProvider(bot, CHAT, USER, timeout_s=5)
    task = asyncio.ensure_future(provider.request_approval(_proposal(tmp_path)))
    approve, _ = _button_data(await _wait_for_request(bot))
    update, _ = _press(approve)  # USER is no longer allowlisted
    await approval_callback_handler(update, MagicMock(bot=_bot()))
    assert not task.done()
    task.cancel()


@pytest.mark.anyio
async def test_timeout_rejects_and_removes_buttons(tmp_path: Path) -> None:
    bot = _bot()
    provider = TelegramApprovalProvider(bot, CHAT, USER, timeout_s=0.05)
    late_answer = MagicMock()

    async def press_during_cleanup(**_kwargs: Any) -> None:
        approve, _ = _button_data(bot.send_message.await_args_list[0].kwargs)
        update, query_bot = _press(approve)
        await approval_callback_handler(update, MagicMock(bot=bot))
        late_answer(query_bot.answer_callback_query.await_args.kwargs["text"])

    bot.edit_message_reply_markup.side_effect = press_during_cleanup
    assert await provider.request_approval(_proposal(tmp_path)) is False
    bot.edit_message_reply_markup.assert_awaited_once()
    late_answer.assert_called_once_with("This request has expired.")
    assert "rejected" in bot.send_message.await_args_list[-1].kwargs["text"]
    assert approval.pending_count() == 0


@pytest.mark.anyio
async def test_late_or_unknown_press_is_answered_as_expired(tmp_path: Path) -> None:
    bot = _bot()
    provider = TelegramApprovalProvider(bot, CHAT, USER, timeout_s=0.05)
    task = asyncio.ensure_future(provider.request_approval(_proposal(tmp_path)))
    approve, _ = _button_data(await _wait_for_request(bot))
    assert await task is False

    for data in (approve, "nkapprove:doesnotexist:y"):
        update, query_bot = _press(data)
        await approval_callback_handler(update, MagicMock(bot=_bot()))
        assert "expired" in query_bot.answer_callback_query.await_args.kwargs["text"]


@pytest.mark.anyio
async def test_send_failure_rejects(tmp_path: Path) -> None:
    bot = _bot()
    bot.send_message.side_effect = RuntimeError("network down")
    provider = TelegramApprovalProvider(bot, CHAT, USER)
    assert await provider.request_approval(_proposal(tmp_path)) is False
    assert approval.pending_count() == 0


@pytest.mark.anyio
async def test_long_diff_is_truncated(tmp_path: Path) -> None:
    bot = _bot()
    provider = TelegramApprovalProvider(bot, CHAT, USER, timeout_s=0.05)
    await provider.request_approval(_proposal(tmp_path, diff="+" + "y" * 10_000))
    text = bot.send_message.await_args_list[0].kwargs["text"]
    assert len(text) < 4096
    assert "more characters" in text


def test_callback_pattern_matches_only_approval_buttons() -> None:
    import re

    assert re.match(CALLBACK_PATTERN, "nkapprove:abc:y")
    assert not re.match(CALLBACK_PATTERN, "approve")


@pytest.mark.anyio
async def test_agent_handler_uses_telegram_approval_not_auto_approval() -> None:
    from nakama_kun.telegram import handlers as tg_handlers

    chat = Chat(id=CHAT, type=Chat.GROUP)
    sender = User(id=USER, first_name="synthetic", is_bot=False)
    message = Message(
        message_id=1,
        date=datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC),
        chat=chat,
        from_user=sender,
        text="/agent fix it",
    )
    context = MagicMock()
    context.bot = _bot()
    context.args = ["fix", "it"]

    captured: dict[str, Any] = {}

    class FakeAgent:
        def __init__(self, chat_service: Any, approval_provider: Any) -> None:
            captured["provider"] = approval_provider
            self._registry = MagicMock()

        async def _agent_loop(self, *args: Any, **kwargs: Any) -> str:
            return "done"

    with (
        patch("nakama_kun.ai.config.AISettings"),
        patch("nakama_kun.ai.providers.openrouter_provider.OpenRouterProvider"),
        patch("nakama_kun.ai.services.chat_service.ChatService"),
        patch("nakama_kun.modes.agent_mode.AgentMode", FakeAgent),
        patch("nakama_kun.telegram.utils.send_response_in_chunks", new=AsyncMock()),
    ):
        await tg_handlers.agent_handler(Update(update_id=1, message=message), context)

    provider = captured["provider"]
    assert isinstance(provider, TelegramApprovalProvider)
    assert not isinstance(provider, AutoApprovalProvider)
    assert provider._chat_id == CHAT and provider._user_id == USER
