"""Application entry point: ``python -m birthday_bot``."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
import sys
from pathlib import Path
from typing import IO, Any

from aiogram.types import BotCommand, BotCommandScopeAllPrivateChats

from . import __version__
from .config import ConfigError, load_config
from .context import build_context
from .db import Database
from .logging_setup import register_secret, setup_logging
from .migrations import has_user_data, migrate
from .services.telegram_gateway import AiogramGateway
from .services.telegram_retry import ApiHealth

LOG = logging.getLogger("birthday_bot")


class SingleInstanceLock:
    """Prevents two bot processes from sharing one database (duplicate scheduling)."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._fh: IO[str] | None = None

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.path, "a+")  # noqa: SIM115 - kept open for the process lifetime
        try:
            # sys.platform checks (not os.name) let mypy skip the other platform's branch.
            if sys.platform == "win32":  # pragma: no cover - development on Windows
                import msvcrt

                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            fh.close()
            raise SystemExit("Another bot instance is already running with this data directory") from exc
        self._fh = fh

    def release(self) -> None:
        if self._fh is not None:
            self._fh.close()
            self._fh = None


async def run() -> None:
    try:
        config = load_config()
    except ConfigError as exc:
        setup_logging()
        LOG.critical("Configuration error: %s", exc)
        raise SystemExit(2) from exc
    register_secret(config.bot_token)
    register_secret(config.gemini_api_key)
    setup_logging(config.log_level, config.log_format)
    LOG.info("Starting ASVAD Birthday Bot %s", __version__)

    lock = SingleInstanceLock(config.lock_path)
    lock.acquire()
    db = Database(config.db_path)
    db.open()
    if not db.integrity_ok():
        LOG.critical("Database integrity check failed; restore a backup (see DEPLOY_RU.md)")
        raise SystemExit(3)

    health = ApiHealth()
    bot = AiogramGateway.make_bot(config.bot_token, health)
    gateway = AiogramGateway(bot)
    ctx = build_context(config, db, gateway, api_health=health)

    def backup_before_migration(_pending: list[Any]) -> None:
        if has_user_data(db):
            info = ctx.backups.create("pre_migration")
            LOG.info("Pre-migration backup: %s", info.name)

    migrate(db, before=backup_before_migration)

    try:
        me = await bot.get_me()
    except Exception as exc:
        LOG.critical("Cannot reach Telegram or the bot token is invalid (%s)", type(exc).__name__)
        await bot.session.close()
        raise SystemExit(4) from exc
    ctx.bot_username = me.username or ""
    if ctx.settings.group_chat_id is None:
        LOG.warning("Corporate group is not configured yet: send /setgroup in the group as an owner")
    if not config.gemini_enabled:
        LOG.warning("GEMINI_API_KEY is not set: local message templates will be used")

    from .bot.app import build_dispatcher

    dp = build_dispatcher(ctx)
    with contextlib.suppress(Exception):
        await bot.set_my_commands(
            [
                BotCommand(command="start", description="Меню / Menyu"),
                BotCommand(command="help", description="Помощь / Yordam"),
                BotCommand(command="cancel", description="Отмена / Bekor qilish"),
            ],
            scope=BotCommandScopeAllPrivateChats(),
        )

    stop = asyncio.Event()
    scheduler_task = asyncio.create_task(ctx.scheduler.run(stop), name="scheduler")
    loop = asyncio.get_running_loop()

    async def shutdown() -> None:
        LOG.info("Shutdown requested")
        stop.set()
        await dp.stop_polling()

    if os.name == "posix":
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, lambda: asyncio.ensure_future(shutdown()))

    allowed = sorted(set(dp.resolve_used_update_types()) | {"my_chat_member"})
    try:
        await dp.start_polling(bot, allowed_updates=allowed, handle_signals=False, close_bot_session=False)
    finally:
        stop.set()
        with contextlib.suppress(asyncio.CancelledError, TimeoutError):
            await asyncio.wait_for(scheduler_task, timeout=20)
        await ctx.gemini.aclose()
        await bot.session.close()
        db.close()
        lock.release()
        LOG.info("Stopped")


def main() -> None:
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        pass
    except SystemExit as exc:
        sys.exit(exc.code)


if __name__ == "__main__":
    main()
