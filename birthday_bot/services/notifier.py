"""Administrator notifications with per-topic rate limiting."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any

from ..i18n import t
from ..repositories import AdminRepo, PrefsRepo
from .telegram_gateway import AmbiguousDeliveryError, NotDeliveredError, TelegramGateway

LOG = logging.getLogger(__name__)


class Notifier:
    def __init__(
        self,
        gateway: TelegramGateway,
        owner_ids: frozenset[int],
        admins: AdminRepo,
        prefs: PrefsRepo,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.gateway = gateway
        self.owner_ids = owner_ids
        self.admins = admins
        self.prefs = prefs
        self._monotonic = monotonic
        self._last: dict[str, float] = {}

    def recipients(self, owners_only: bool = False) -> list[int]:
        ids = set(self.owner_ids)
        if not owners_only:
            ids.update(int(r["telegram_user_id"]) for r in self.admins.all())
        return sorted(ids)

    def lang(self, user_id: int) -> str:
        return self.prefs.language(user_id) or "ru"

    async def notify(
        self,
        key: str,
        text_key: str,
        *,
        owners_only: bool = False,
        min_interval: float = 1800,
        markup_factory: Callable[[str], Any] | None = None,
        **params: Any,
    ) -> int:
        """Send a localized notification. ``key`` de-duplicates within ``min_interval`` seconds."""
        now = self._monotonic()
        last = self._last.get(key)
        if last is not None and now - last < min_interval:
            return 0
        self._last[key] = now
        sent = 0
        for user_id in self.recipients(owners_only):
            lang = self.lang(user_id)
            try:
                await self.gateway.send_message(
                    user_id, t(lang, text_key, **params), markup_factory(lang) if markup_factory else None
                )
                sent += 1
            except (NotDeliveredError, AmbiguousDeliveryError) as exc:
                # The admin may have never opened a chat with the bot; log, don't crash.
                LOG.warning("Admin notification not delivered (%s)", getattr(exc, "reason", "error"))
        return sent
