from __future__ import annotations

from typing import Any

from loguru import logger
from telegram.ext import Application, ApplicationBuilder

from nakama_kun.config.telegram import TelegramSettings


class TelegramService:
    """Manages the lifecycle of the Telegram bot application."""

    def __init__(self, settings: TelegramSettings) -> None:
        self.settings = settings
        self._application: Application[Any, Any, Any, Any, Any, Any] | None = None
        self._is_running = False

    @property
    def is_running(self) -> bool:
        return self._is_running

    async def start(self) -> None:
        """Initialize and start polling the Telegram bot."""
        if self._is_running:
            logger.warning("Telegram bot is already running.")
            return

        token_str = self.settings.telegram_bot_token.get_secret_value() if self.settings.telegram_bot_token else None
        if not token_str:
            raise ValueError("TELEGRAM_BOT_TOKEN is not set.")

        logger.info("Initializing Telegram bot application...")
        self._application = ApplicationBuilder().token(token_str).build()

        # Set up base handlers
        self._register_handlers()

        await self._application.initialize()
        await self._application.start()
        
        # Start polling
        if self._application.updater:
            await self._application.updater.start_polling()
            logger.info("Telegram bot started polling successfully.")
            self._is_running = True
        else:
            logger.error("Failed to retrieve updater from Application.")

    async def stop(self) -> None:
        """Gracefully stop and clean up the Telegram bot."""
        if not self._is_running or not self._application:
            logger.warning("Telegram bot is not running.")
            return

        logger.info("Stopping Telegram bot...")
        if self._application.updater:
            await self._application.updater.stop()
        
        await self._application.stop()
        await self._application.shutdown()
        self._is_running = False
        logger.info("Telegram bot shutdown complete.")

    def _register_handlers(self) -> None:
        """Register command and message handlers.

        Every route must be wrapped by ``authorized_only``; registration fails
        loudly if one is not, so an unguarded route cannot ship silently.
        """
        from telegram.ext import (
            BaseHandler,
            CallbackQueryHandler,
            CommandHandler,
            MessageHandler,
            filters,
        )

        from nakama_kun.telegram.approval import (
            CALLBACK_PATTERN,
            approval_callback_handler,
        )
        from nakama_kun.telegram.handlers import (
            AUTHORIZED_MARKER,
            agent_handler,
            ask_handler,
            message_handler,
            plan_handler,
            start_handler,
            status_handler,
        )

        handlers: list[BaseHandler[Any, Any, Any]] = [
            CommandHandler("start", start_handler),
            CommandHandler("status", status_handler),
            CommandHandler("ask", ask_handler),
            CommandHandler("plan", plan_handler),
            # block=False: /agent waits on approval buttons, so it must not
            # stop the application from processing the button presses.
            CommandHandler("agent", agent_handler, block=False),
            CallbackQueryHandler(approval_callback_handler, pattern=CALLBACK_PATTERN),
            # Plain text message handler
            MessageHandler(filters.TEXT & (~filters.COMMAND), message_handler),
        ]

        for handler in handlers:
            if not getattr(handler.callback, AUTHORIZED_MARKER, False):
                raise RuntimeError(
                    f"Telegram handler {handler.callback!r} is not wrapped by authorized_only"
                )

        if self._application:
            for handler in handlers:
                self._application.add_handler(handler)
            logger.info(
                "Command handlers (/start, /status, /ask, /plan, /agent), approval buttons "
                "and message handler registered."
            )
