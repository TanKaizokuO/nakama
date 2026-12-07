from __future__ import annotations

import json
from typing import Annotated, Any

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from nakama_kun.config import find_env_file


def _parse_id_list(v: Any) -> set[int]:
    """Parse a Telegram ID allowlist.

    Accepts a comma-separated string (``"1,-100200"``), a JSON list string
    (``"[1, -100200]"``), a single integer, or an iterable of integers.
    Empty input yields an empty set, which denies every request. Anything
    unparseable raises ``ValueError`` so a bad value never widens access.
    """
    if v is None:
        return set()
    if isinstance(v, bool):
        raise ValueError("Telegram ID allowlist entries must be integers")
    if isinstance(v, int):
        return {v}
    if isinstance(v, str):
        text = v.strip()
        if not text:
            return set()
        if text.startswith("["):
            return _parse_id_list(json.loads(text))
        return {int(part.strip()) for part in text.split(",") if part.strip()}
    if isinstance(v, (set, list, tuple, frozenset)):
        ids: set[int] = set()
        for item in v:
            if isinstance(item, bool):
                raise ValueError("Telegram ID allowlist entries must be integers")
            ids.add(int(item))
        return ids
    raise ValueError("Invalid format for a Telegram ID allowlist")


class TelegramSettings(BaseSettings):
    """Configuration settings for nakama_kun's Telegram interface.

    Authorization is fail-closed: a request is served only when its chat ID is
    in ``TELEGRAM_ALLOWED_CHAT_IDS`` *and* its sender's user ID is in
    ``TELEGRAM_ALLOWED_USER_IDS``. Either list empty or missing denies all.
    """

    model_config = SettingsConfigDict(
        env_file=find_env_file(),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    telegram_bot_token: SecretStr | None = Field(
        default=None, validation_alias="TELEGRAM_BOT_TOKEN"
    )
    telegram_allowed_chat_ids: Annotated[set[int], NoDecode] = Field(
        default_factory=set, validation_alias="TELEGRAM_ALLOWED_CHAT_IDS"
    )
    telegram_allowed_user_ids: Annotated[set[int], NoDecode] = Field(
        default_factory=set, validation_alias="TELEGRAM_ALLOWED_USER_IDS"
    )

    @field_validator(
        "telegram_allowed_chat_ids", "telegram_allowed_user_ids", mode="before"
    )
    @classmethod
    def parse_id_lists(cls, v: Any) -> set[int]:
        """Convert a comma-separated string, JSON list or iterable to a set of ints."""
        return _parse_id_list(v)


def is_request_authorized(
    settings: TelegramSettings, chat_id: int | None, user_id: int | None
) -> bool:
    """Return True only when both the chat and the sender are allowlisted.

    A missing chat or sender identity is always denied; there is no fallback
    to chat-only authorization.
    """
    if chat_id is None or user_id is None:
        return False
    return bool(
        chat_id in settings.telegram_allowed_chat_ids
        and user_id in settings.telegram_allowed_user_ids
    )
