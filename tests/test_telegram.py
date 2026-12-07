from __future__ import annotations

import contextlib
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from telegram import Update
from telegram.ext import ContextTypes

from nakama_kun.telegram.handlers import (
    _run_ask_logic,
    ask_handler,
    plan_handler,
    start_handler,
    status_handler,
)
from nakama_kun.telegram.utils import split_message


def test_split_message() -> None:
    # 1. Short message stays single
    chunks = split_message("hello world", max_length=20)
    assert chunks == ["hello world"]

    # 2. Split by lines / max length
    long_msg = "line1\nline2\nline3"
    chunks = split_message(long_msg, max_length=12)
    assert len(chunks) == 2
    assert "line1\nline2\n" in chunks[0]
    assert "line3" in chunks[1]


@pytest.mark.anyio
@patch("nakama_kun.telegram.handlers.TelegramSettings")
async def test_unauthorized_user_blocked(mock_settings_cls: MagicMock) -> None:
    # Mock settings so 12345 is allowed, but the user chat is 99999 (unauthorized)
    mock_settings = MagicMock()
    mock_settings.telegram_allowed_chat_ids = {12345}
    mock_settings.telegram_allowed_user_ids = {777}
    mock_settings_cls.return_value = mock_settings

    update = MagicMock(spec=Update)
    update.effective_chat = MagicMock()
    update.effective_chat.id = 99999
    update.effective_user = MagicMock()
    update.effective_user.id = 777
    update.callback_query = None
    update.effective_user.username = "intruder"
    update.message = MagicMock()
    update.message.text = "/start"

    context = MagicMock(spec=ContextTypes.DEFAULT_TYPE)
    context.bot = AsyncMock()

    # Call any handler
    await start_handler(update, context)

    # Verify start_handler blocked and sent access denied message
    context.bot.send_message.assert_called_once()
    called_args = context.bot.send_message.call_args[1]
    assert called_args["chat_id"] == 99999
    assert "Access Denied" in called_args["text"]


@pytest.mark.anyio
@patch("nakama_kun.telegram.handlers.TelegramSettings")
async def test_allowed_chat_unauthorized_sender_blocked(mock_settings_cls: MagicMock) -> None:
    # The chat is allowlisted but the sender is not: membership is not identity.
    mock_settings_cls.return_value.telegram_allowed_chat_ids = {12345}
    mock_settings_cls.return_value.telegram_allowed_user_ids = {777}

    update = MagicMock(spec=Update)
    update.effective_chat = MagicMock()
    update.effective_chat.id = 12345
    update.effective_user = MagicMock()
    update.effective_user.id = 888
    update.callback_query = None

    context = MagicMock(spec=ContextTypes.DEFAULT_TYPE)
    context.bot = AsyncMock()
    context.args = ["hello"]

    with patch("nakama_kun.telegram.handlers._run_ask_logic") as run_ask:
        await ask_handler(update, context)

    run_ask.assert_not_called()
    context.bot.send_message.assert_called_once()
    assert "Access Denied" in context.bot.send_message.call_args[1]["text"]


@pytest.mark.anyio
@patch("nakama_kun.telegram.handlers.TelegramSettings")
async def test_start_handler(mock_settings_cls: MagicMock) -> None:
    mock_settings = MagicMock()
    mock_settings.telegram_allowed_chat_ids = {12345}
    mock_settings.telegram_allowed_user_ids = {777}
    mock_settings_cls.return_value = mock_settings

    update = MagicMock(spec=Update)
    update.effective_chat = MagicMock()
    update.effective_chat.id = 12345
    update.effective_user = MagicMock()
    update.effective_user.id = 777
    update.callback_query = None
    update.effective_user.username = "valid_user"

    context = MagicMock(spec=ContextTypes.DEFAULT_TYPE)
    context.bot = AsyncMock()

    await start_handler(update, context)

    context.bot.send_message.assert_called_once()
    called_args = context.bot.send_message.call_args[1]
    assert called_args["chat_id"] == 12345
    assert "Welcome" in called_args["text"]


@pytest.mark.anyio
@patch("nakama_kun.telegram.handlers.TelegramSettings")
async def test_status_handler(mock_settings_cls: MagicMock) -> None:
    mock_settings = MagicMock()
    mock_settings.telegram_allowed_chat_ids = {12345}
    mock_settings.telegram_allowed_user_ids = {777}
    mock_settings_cls.return_value = mock_settings

    update = MagicMock(spec=Update)
    update.effective_chat = MagicMock()
    update.effective_chat.id = 12345
    update.effective_user = MagicMock()
    update.effective_user.id = 777
    update.callback_query = None

    context = MagicMock(spec=ContextTypes.DEFAULT_TYPE)
    context.bot = AsyncMock()

    await status_handler(update, context)

    context.bot.send_message.assert_called_once()
    called_args = context.bot.send_message.call_args[1]
    assert called_args["chat_id"] == 12345
    assert "Status" in called_args["text"]


@pytest.mark.anyio
@patch("nakama_kun.telegram.handlers.TelegramSettings")
@patch("nakama_kun.telegram.handlers._run_ask_logic")
async def test_ask_handler_no_args(mock_run_ask: MagicMock, mock_settings_cls: MagicMock) -> None:
    mock_settings = MagicMock()
    mock_settings.telegram_allowed_chat_ids = {12345}
    mock_settings.telegram_allowed_user_ids = {777}
    mock_settings_cls.return_value = mock_settings

    update = MagicMock(spec=Update)
    update.effective_chat = MagicMock()
    update.effective_chat.id = 12345
    update.effective_user = MagicMock()
    update.effective_user.id = 777
    update.callback_query = None

    context = MagicMock(spec=ContextTypes.DEFAULT_TYPE)
    context.bot = AsyncMock()
    context.args = []  # No args

    await ask_handler(update, context)

    # Should show usage help instead of calling ask logic
    context.bot.send_message.assert_called_once_with(
        chat_id=12345,
        text="⚠️ Usage: `/ask <your question>`",
        parse_mode="Markdown",
    )
    mock_run_ask.assert_not_called()


@pytest.mark.anyio
@patch("nakama_kun.telegram.handlers.TelegramSettings")
@patch("nakama_kun.telegram.handlers._run_ask_logic")
async def test_ask_handler_with_args(mock_run_ask: MagicMock, mock_settings_cls: MagicMock) -> None:
    mock_settings = MagicMock()
    mock_settings.telegram_allowed_chat_ids = {12345}
    mock_settings.telegram_allowed_user_ids = {777}
    mock_settings_cls.return_value = mock_settings

    update = MagicMock(spec=Update)
    update.effective_chat = MagicMock()
    update.effective_chat.id = 12345
    update.effective_user = MagicMock()
    update.effective_user.id = 777
    update.callback_query = None

    context = MagicMock(spec=ContextTypes.DEFAULT_TYPE)
    context.args = ["what", "is", "python?"]

    await ask_handler(update, context)

    mock_run_ask.assert_called_once_with("what is python?", update, context)


def _ask_update_and_context() -> tuple[MagicMock, MagicMock]:
    update = MagicMock(spec=Update)
    update.effective_chat = MagicMock()
    update.effective_chat.id = 12345
    update.effective_user = MagicMock()
    update.effective_user.id = 777
    update.callback_query = None
    context = MagicMock(spec=ContextTypes.DEFAULT_TYPE)
    context.bot = AsyncMock()
    context.bot.send_message.return_value = MagicMock(message_id=7)
    return update, context


def _patch_ai_stack(chat_service: MagicMock, planner_service: MagicMock | None = None):
    """Patch every lazily imported collaborator of the Ask/Plan handlers."""
    stack = contextlib.ExitStack()
    stack.enter_context(patch(
            "nakama_kun.utils.telemetry.request_context",
            lambda *a, **k: contextlib.nullcontext(),
        ))
    stack.enter_context(patch("nakama_kun.ai.config.AISettings"))
    stack.enter_context(patch("nakama_kun.ai.providers.openrouter_provider.OpenRouterProvider"))
    stack.enter_context(
        patch("nakama_kun.ai.services.chat_service.ChatService", return_value=chat_service)
    )
    if planner_service is not None:
        stack.enter_context(
            patch(
                "nakama_kun.ai.services.planner_service.PlannerService",
                return_value=planner_service,
            )
        )
    stack.enter_context(patch("nakama_kun.memory.get_memory_repository"))
    stack.enter_context(patch("nakama_kun.workspace.context.WorkspaceContextBuilder"))
    return stack


@pytest.mark.anyio
async def test_ask_logic_success_sends_reply() -> None:
    update, context = _ask_update_and_context()
    chat_service = MagicMock()
    chat_service.chat = AsyncMock(return_value=MagicMock(content="42"))
    chat_service.history = []

    with _patch_ai_stack(chat_service), patch(
        "nakama_kun.telegram.utils.send_response_in_chunks", new=AsyncMock()
    ) as send:
        await _run_ask_logic("meaning of life?", update, context)

    send.assert_awaited_once()
    assert send.call_args.kwargs["text"] == "42"
    context.bot.edit_message_text.assert_not_called()


@pytest.mark.anyio
async def test_ask_logic_service_failure_reports_error_without_raising() -> None:
    update, context = _ask_update_and_context()
    chat_service = MagicMock()
    chat_service.chat = AsyncMock(side_effect=RuntimeError("provider down"))
    chat_service.history = []

    with _patch_ai_stack(chat_service):
        await _run_ask_logic("hello", update, context)  # must not raise

    context.bot.edit_message_text.assert_awaited_once()
    kwargs = context.bot.edit_message_text.call_args.kwargs
    assert kwargs["chat_id"] == 12345
    assert kwargs["message_id"] == 7
    assert "provider down" in kwargs["text"]


@pytest.mark.anyio
async def test_ask_logic_falls_back_to_plain_text_when_markdown_edit_fails() -> None:
    update, context = _ask_update_and_context()
    chat_service = MagicMock()
    chat_service.chat = AsyncMock(side_effect=RuntimeError("bad *markdown"))
    chat_service.history = []
    context.bot.edit_message_text.side_effect = [RuntimeError("parse error"), None]

    with _patch_ai_stack(chat_service):
        await _run_ask_logic("hello", update, context)

    assert context.bot.edit_message_text.await_count == 2
    last = context.bot.edit_message_text.call_args.kwargs
    assert "parse_mode" not in last
    assert "bad *markdown" in last["text"]


def _plan_handler_context() -> tuple[MagicMock, MagicMock]:
    update, context = _ask_update_and_context()
    context.args = ["add", "a", "feature"]
    return update, context


@pytest.mark.anyio
@patch("nakama_kun.telegram.handlers.TelegramSettings")
async def test_plan_handler_success_sends_reply(mock_settings_cls: MagicMock) -> None:
    mock_settings_cls.return_value.telegram_allowed_chat_ids = {12345}
    mock_settings_cls.return_value.telegram_allowed_user_ids = {777}
    update, context = _plan_handler_context()
    planner = MagicMock()
    planner.plan = AsyncMock(return_value=(None, "raw plan text"))
    planner.history = []

    with _patch_ai_stack(MagicMock(), planner), patch(
        "nakama_kun.telegram.utils.send_response_in_chunks", new=AsyncMock()
    ) as send:
        await plan_handler(update, context)

    send.assert_awaited_once()
    assert send.call_args.kwargs["text"] == "raw plan text"
    context.bot.edit_message_text.assert_not_called()


@pytest.mark.anyio
@patch("nakama_kun.telegram.handlers.TelegramSettings")
async def test_plan_handler_service_failure_reports_error_without_raising(
    mock_settings_cls: MagicMock,
) -> None:
    mock_settings_cls.return_value.telegram_allowed_chat_ids = {12345}
    mock_settings_cls.return_value.telegram_allowed_user_ids = {777}
    update, context = _plan_handler_context()
    planner = MagicMock()
    planner.plan = AsyncMock(side_effect=RuntimeError("planner exploded"))
    planner.history = []

    with _patch_ai_stack(MagicMock(), planner):
        await plan_handler(update, context)  # must not raise

    context.bot.edit_message_text.assert_awaited_once()
    kwargs = context.bot.edit_message_text.call_args.kwargs
    assert kwargs["message_id"] == 7
    assert "planner exploded" in kwargs["text"]
