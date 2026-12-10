"""Dispatcher assembly."""

from __future__ import annotations

import logging
from typing import Any

from aiogram import Dispatcher
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import ErrorEvent, InlineKeyboardButton, InlineKeyboardMarkup

from ..context import AppContext
from ..i18n import t
from .callbacks import Dlv
from .handlers import (
    backups,
    common,
    database,
    deliveries,
    employees,
    fallback,
    group,
    import_excel,
    preview,
    settings,
    status,
)
from .middlewares import ContextMiddleware, MenuResetMiddleware, RateLimitMiddleware
from .ui import all_menu_labels

LOG = logging.getLogger(__name__)


def approval_markup(delivery_id: int, lang: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=t(lang, "btn_open_delivery"), callback_data=Dlv(act="view", id=delivery_id).pack()
                ),
                InlineKeyboardButton(
                    text=t(lang, "btn_approve"), callback_data=Dlv(act="approve", id=delivery_id).pack()
                ),
            ]
        ]
    )


def build_dispatcher(ctx: AppContext) -> Dispatcher:
    dp = Dispatcher(storage=MemoryStorage())
    dp.update.outer_middleware(ContextMiddleware(ctx))
    limiter = RateLimitMiddleware()
    dp.message.outer_middleware(limiter)
    dp.callback_query.outer_middleware(limiter)
    dp.message.outer_middleware(MenuResetMiddleware(all_menu_labels()))
    # Order matters: specific routers first, the deny-all fallback last.
    routers = (
        group.router,
        common.router,
        import_excel.router,
        deliveries.router,
        employees.router,
        preview.router,
        settings.router,
        status.router,
        backups.router,
        database.router,
        fallback.router,
    )
    for router in routers:
        # Handler routers are module-level singletons; detach them from a previously built
        # dispatcher so the function can be called more than once in one process (tests).
        previous = router.parent_router
        if previous is not None:
            previous.sub_routers.remove(router)
            router._parent_router = None
    dp.include_routers(*routers)
    ctx.delivery.approval_markup = approval_markup

    @dp.errors()
    async def on_error(event: ErrorEvent) -> bool:
        LOG.error(
            "Unhandled error while processing an update: %s", type(event.exception).__name__, exc_info=event.exception
        )
        await ctx.notifier.notify(
            "handler_error",
            "notify_handler_error",
            owners_only=True,
            min_interval=3600,
            error=type(event.exception).__name__,
        )
        update: Any = event.update
        target = update.message or (update.callback_query.message if update.callback_query else None)
        if target is not None and getattr(target.chat, "type", "") == "private":
            try:
                await target.answer(t(ctx.language(target.chat.id), "err_generic"))
            except Exception:
                LOG.debug("Could not report error to user", exc_info=True)
        return True

    return dp
