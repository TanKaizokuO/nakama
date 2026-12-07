"""Telegram approval of file writes, using inline Approve / Reject buttons.

``/agent`` runs with a :class:`TelegramApprovalProvider`. Each proposed file
change is sent to the chat that started the task, with a truncated diff and
two buttons. The agent waits until the requesting user presses one; the
decision is reported back through :func:`approval_callback_handler`.

The provider fails closed: a send error, a timeout, a press from another user
or a stale button never approves anything.
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from loguru import logger
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from nakama_kun.safety.models import ApprovalProvider, FileChangeProposal
from nakama_kun.telegram.handlers import authorized_only

CALLBACK_PREFIX = "nkapprove"
CALLBACK_PATTERN = rf"^{CALLBACK_PREFIX}:"
DEFAULT_TIMEOUT_S = 300.0
MAX_DIFF_CHARS = 3000  # Telegram messages are capped at 4096 characters.


@dataclass
class _Pending:
    chat_id: int
    user_id: int
    future: asyncio.Future[bool] = field(repr=False)


_pending: dict[str, _Pending] = {}


def pending_count() -> int:
    """Number of approvals waiting for an answer (for tests and status)."""
    return len(_pending)


def _format_request(proposal: FileChangeProposal, workspace: Path | None) -> str:
    path = proposal.file_path
    if workspace is not None:
        with contextlib.suppress(ValueError):
            path = path.resolve().relative_to(workspace.resolve())
    diff = proposal.diff_text or "(no diff)"
    if len(diff) > MAX_DIFF_CHARS:
        diff = diff[:MAX_DIFF_CHARS] + f"\n… [{len(diff) - MAX_DIFF_CHARS} more characters]"
    return f"✍️ Approve {proposal.change_type} of {path}?\n\n{diff}"


class TelegramApprovalProvider(ApprovalProvider):
    """Ask the Telegram user who started a task to approve each file change."""

    def __init__(
        self,
        bot: Any,
        chat_id: int,
        user_id: int,
        *,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        workspace: Path | None = None,
    ) -> None:
        self._bot = bot
        self._chat_id = chat_id
        self._user_id = user_id
        self._timeout_s = timeout_s
        self._workspace = workspace

    async def request_approval(self, proposal: FileChangeProposal) -> bool:
        approval_id = uuid.uuid4().hex[:16]
        future: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        _pending[approval_id] = _Pending(self._chat_id, self._user_id, future)
        keyboard = InlineKeyboardMarkup(
            [[
                InlineKeyboardButton("✅ Approve", callback_data=f"{CALLBACK_PREFIX}:{approval_id}:y"),
                InlineKeyboardButton("❌ Reject", callback_data=f"{CALLBACK_PREFIX}:{approval_id}:n"),
            ]]
        )
        message = None
        try:
            message = await self._bot.send_message(
                chat_id=self._chat_id,
                text=_format_request(proposal, self._workspace),
                reply_markup=keyboard,
            )
            return await asyncio.wait_for(future, timeout=self._timeout_s)
        except TimeoutError:
            logger.info(f"Telegram approval {approval_id} timed out; rejecting.")
            if message is not None:
                try:
                    await self._bot.edit_message_reply_markup(
                        chat_id=self._chat_id, message_id=message.message_id, reply_markup=None
                    )
                    await self._bot.send_message(
                        chat_id=self._chat_id,
                        text=f"⌛ No answer within {int(self._timeout_s)} s: change rejected.",
                    )
                except Exception as exc:
                    logger.warning(f"Could not report approval timeout: {type(exc).__name__}")
            return False
        except Exception as exc:
            logger.error(f"Telegram approval {approval_id} failed ({type(exc).__name__}); rejecting.")
            return False
        finally:
            _pending.pop(approval_id, None)
            if not future.done():
                future.cancel()


@authorized_only
async def approval_callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Resolve a pending approval from an Approve / Reject button press."""
    query = update.callback_query
    if query is None:
        return
    parts = (query.data or "").split(":")
    if len(parts) != 3 or parts[0] != CALLBACK_PREFIX or parts[2] not in {"y", "n"}:
        await query.answer("Unknown action.")
        return
    _, approval_id, choice = parts

    pending = _pending.get(approval_id)
    if pending is None or pending.future.done():
        await query.answer("This request has expired.")
        return

    chat = update.effective_chat
    user = update.effective_user
    if chat is None or user is None or chat.id != pending.chat_id or user.id != pending.user_id:
        await query.answer("Only the user who started this task can answer.")
        return

    approved = choice == "y"
    pending.future.set_result(approved)
    await query.answer("Approved." if approved else "Rejected.")
    try:
        verdict = "✅ Approved" if approved else "❌ Rejected"
        original = getattr(query.message, "text", None)
        await query.edit_message_text(f"{original}\n\n{verdict}" if original else verdict)
    except Exception as exc:
        logger.warning(f"Could not update approval message: {type(exc).__name__}")
