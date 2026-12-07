"""Adversarial authorization tests for the Telegram interface (issue #7, H1.5).

Every request must pass both the chat allowlist and the sender allowlist.
All updates are synthetic and no Telegram API is contacted.
"""

from __future__ import annotations

import datetime
from collections.abc import Callable
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from loguru import logger
from pydantic import ValidationError
from telegram import CallbackQuery, Chat, Message, Update, User
from telegram.ext import BaseHandler, CallbackQueryHandler

from nakama_kun.config.telegram import TelegramSettings, is_request_authorized
from nakama_kun.telegram import handlers as tg_handlers
from nakama_kun.telegram.handlers import AUTHORIZED_MARKER, DENIAL_TEXT, authorized_only
from nakama_kun.telegram.service import TelegramService

ALLOWED_CHAT = -1001
OTHER_CHAT = -2002
ALLOWED_USER = 11
OTHER_USER = 22
SECRET_TEXT = "synthetic-secret-body"


@pytest.fixture
def allowlists(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", f"{ALLOWED_CHAT}")
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_IDS", f"{ALLOWED_USER}")


def _message(chat_id: int, user_id: int | None, text: str = SECRET_TEXT) -> Message:
    chat = Chat(id=chat_id, type=Chat.GROUP if chat_id < 0 else Chat.PRIVATE)
    sender = User(id=user_id, first_name="synthetic", is_bot=False) if user_id else None
    return Message(
        message_id=1,
        date=datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC),
        chat=chat,
        from_user=sender,
        text=text,
    )


def _update(chat_id: int | None, user_id: int | None) -> Update:
    if chat_id is None:
        # An update that carries no chat (and so no attributable conversation).
        return Update(update_id=9)
    return Update(update_id=9, message=_message(chat_id, user_id))


def _context(args: list[str] | None = None) -> MagicMock:
    context = MagicMock()
    context.bot = AsyncMock()
    context.bot.send_message.return_value = MagicMock(message_id=7)
    context.args = args if args is not None else ["do", "something"]
    return context


def _registered_handlers() -> list[BaseHandler[Any, Any, Any]]:
    """Every handler TelegramService registers with the Application."""
    service = TelegramService(TelegramSettings())
    app = MagicMock()
    service._application = app
    service._register_handlers()
    return [call.args[0] for call in app.add_handler.call_args_list]


def _registered_callbacks() -> list[tuple[str, Callable[..., Any]]]:
    return [(h.callback.__name__, h.callback) for h in _registered_handlers()]


# --- config ---------------------------------------------------------------


def test_missing_config_denies_everything(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TELEGRAM_ALLOWED_CHAT_IDS", raising=False)
    monkeypatch.delenv("TELEGRAM_ALLOWED_USER_IDS", raising=False)
    settings = TelegramSettings()
    assert settings.telegram_allowed_chat_ids == set()
    assert settings.telegram_allowed_user_ids == set()
    assert not is_request_authorized(settings, ALLOWED_CHAT, ALLOWED_USER)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("11", {11}),
        ("11, -1001", {11, -1001}),
        ("[11, -1001]", {11, -1001}),
        ("", set()),
    ],
)
def test_id_lists_parse_env_formats(
    monkeypatch: pytest.MonkeyPatch, raw: str, expected: set[int]
) -> None:
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", raw)
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_IDS", raw)
    settings = TelegramSettings()
    assert settings.telegram_allowed_chat_ids == expected
    assert settings.telegram_allowed_user_ids == expected


@pytest.mark.parametrize("raw", ["abc", "11,x", "[true]", "{}"])
def test_invalid_id_list_is_rejected(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_IDS", raw)
    with pytest.raises((ValidationError, ValueError)):
        TelegramSettings()


@pytest.mark.anyio
async def test_invalid_config_denies_at_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", f"{ALLOWED_CHAT}")
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_IDS", "not-a-number")
    inner = AsyncMock()
    guarded = authorized_only(inner)
    await guarded(_update(ALLOWED_CHAT, ALLOWED_USER), _context())
    inner.assert_not_awaited()


# --- the allow/deny matrix ------------------------------------------------


@pytest.mark.anyio
@pytest.mark.usefixtures("allowlists")
@pytest.mark.parametrize(
    ("chat_id", "user_id", "allowed"),
    [
        (ALLOWED_CHAT, ALLOWED_USER, True),  # allowed group + allowed sender
        (ALLOWED_CHAT, OTHER_USER, False),  # allowed group + unauthorized sender
        (ALLOWED_CHAT, None, False),  # allowed group + missing sender
        (OTHER_CHAT, ALLOWED_USER, False),  # disallowed chat + allowed sender
        (ALLOWED_USER, ALLOWED_USER, False),  # private chat not in chat allowlist
        (None, ALLOWED_USER, False),  # no chat at all
    ],
)
async def test_guard_requires_chat_and_sender(
    chat_id: int | None, user_id: int | None, allowed: bool
) -> None:
    inner = AsyncMock()
    guarded = authorized_only(inner)
    context = _context()
    await guarded(_update(chat_id, user_id), context)
    assert inner.await_count == (1 if allowed else 0)
    if not allowed and chat_id is not None:
        context.bot.send_message.assert_awaited_once_with(chat_id=chat_id, text=DENIAL_TEXT)


@pytest.mark.anyio
async def test_private_chat_allowed_when_both_lists_match(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # In a private chat the chat ID equals the user ID; it must be in both lists.
    monkeypatch.setenv("TELEGRAM_ALLOWED_CHAT_IDS", f"{ALLOWED_USER}")
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_IDS", f"{ALLOWED_USER}")
    inner = AsyncMock()
    await authorized_only(inner)(_update(ALLOWED_USER, ALLOWED_USER), _context())
    inner.assert_awaited_once()


# --- every registered route is guarded -------------------------------------


def test_every_registered_handler_is_guarded() -> None:
    handlers = _registered_handlers()
    assert handlers, "expected TelegramService to register handlers"
    unguarded = [
        h.callback.__name__ for h in handlers if not getattr(h.callback, AUTHORIZED_MARKER, False)
    ]
    assert unguarded == []


def test_registration_refuses_unguarded_handler() -> None:
    async def rogue(update: Update, context: Any) -> None:
        return None

    with (
        patch.object(tg_handlers, "start_handler", rogue),
        pytest.raises(RuntimeError, match="authorized_only"),
    ):
        _registered_handlers()


@pytest.mark.anyio
@pytest.mark.usefixtures("allowlists")
@pytest.mark.parametrize(
    ("chat_id", "user_id"),
    [(ALLOWED_CHAT, OTHER_USER), (ALLOWED_CHAT, None), (OTHER_CHAT, ALLOWED_USER)],
)
async def test_denied_update_reaches_no_service_on_any_route(
    chat_id: int, user_id: int | None
) -> None:
    for name, callback in _registered_callbacks():
        context = _context()
        with (
            patch("nakama_kun.ai.config.AISettings") as ai_settings,
            patch("nakama_kun.ai.services.chat_service.ChatService") as chat_service,
            patch("nakama_kun.modes.agent_mode.AgentMode") as agent_mode,
            patch.object(tg_handlers, "_run_ask_logic", new=AsyncMock()) as ask_logic,
        ):
            await callback(_update(chat_id, user_id), context)
        for spy in (ai_settings, chat_service, agent_mode, ask_logic):
            assert not spy.called, f"{name} dispatched despite denial"
        context.bot.send_message.assert_awaited_once_with(chat_id=chat_id, text=DENIAL_TEXT)


@pytest.mark.anyio
@pytest.mark.usefixtures("allowlists")
async def test_allowed_ask_reaches_service() -> None:
    context = _context(["what", "now"])
    with patch.object(tg_handlers, "_run_ask_logic", new=AsyncMock()) as ask_logic:
        await tg_handlers.ask_handler(_update(ALLOWED_CHAT, ALLOWED_USER), context)
    ask_logic.assert_awaited_once()
    assert ask_logic.call_args.args[0] == "what now"


@pytest.mark.anyio
@pytest.mark.usefixtures("allowlists")
async def test_callback_query_route_is_guarded() -> None:
    sender = User(id=OTHER_USER, first_name="synthetic", is_bot=False)
    query = CallbackQuery(
        id="q1",
        from_user=sender,
        chat_instance="ci",
        message=_message(ALLOWED_CHAT, ALLOWED_USER),
        data="approve",
    )
    bot = AsyncMock()
    query.set_bot(bot)
    update = Update(update_id=9, callback_query=query)
    inner = AsyncMock()
    handler = CallbackQueryHandler(authorized_only(inner))
    context = _context()
    await handler.callback(update, context)
    inner.assert_not_awaited()
    bot.answer_callback_query.assert_awaited_once()
    context.bot.send_message.assert_not_awaited()


# --- logging ---------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.usefixtures("allowlists")
@pytest.mark.parametrize(("chat_id", "user_id"), [(ALLOWED_CHAT, OTHER_USER), (ALLOWED_CHAT, ALLOWED_USER)])
async def test_authorization_logs_leak_no_content_or_ids(chat_id: int, user_id: int) -> None:
    records: list[str] = []
    sink = logger.add(records.append, level="DEBUG", format="{message}")
    try:
        await authorized_only(AsyncMock())(_update(chat_id, user_id), _context())
    finally:
        logger.remove(sink)
    joined = "\n".join(records)
    assert records
    assert SECRET_TEXT not in joined
    assert "synthetic" not in joined
    assert str(user_id) not in joined
    assert str(chat_id) not in joined
