"""Administrator notifications with per-topic rate limiting and unreachable-recipient tracking."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any

from ..i18n import t
from ..repositories import AdminRepo, PrefsRepo
from .telegram_gateway import AmbiguousDeliveryError, NotDeliveredError, TelegramGateway

LOG = logging.getLogger(__name__)

# Telegram refuses to message a user who never pressed /start in the bot ("chat not found")
# or who blocked it ("forbidden"). Retrying every notification is pointless and floods the
# logs, so such recipients are muted for a while. Any message from them unmutes them at once.
PERMANENT_REASONS = frozenset({"chat_not_found", "forbidden"})
UNREACHABLE_MUTE_SECONDS = 6 * 3600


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
        self._unreachable: dict[int, tuple[str, float]] = {}  # user_id -> (reason, muted_until)

    def recipients(self, owners_only: bool = False) -> list[int]:
        ids = set(self.owner_ids)
        if not owners_only:
            ids.update(int(r["telegram_user_id"]) for r in self.admins.all())
        return sorted(ids)

    def lang(self, user_id: int) -> str:
        return self.prefs.language(user_id) or "ru"

    # ---- unreachable recipients ---------------------------------------------------
    def mark_reachable(self, user_id: int) -> None:
        """Called for every update from a user: they evidently have a chat with the bot now."""
        if self._unreachable.pop(user_id, None) is not None:
            LOG.info("Notification recipient %s is reachable again", user_id)

    def unreachable(self) -> dict[int, str]:
        """Admins/owners that currently cannot receive notifications, with the Telegram reason."""
        wanted = set(self.recipients())
        return {uid: reason for uid, (reason, _) in self._unreachable.items() if uid in wanted}

    def _is_muted(self, user_id: int, now: float) -> bool:
        entry = self._unreachable.get(user_id)
        return entry is not None and now < entry[1]

    # ---- sending --------------------------------------------------------------------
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
        """Send a localized notification. ``key`` de-duplicates within ``min_interval`` seconds.

        Returns the number of recipients that received it. If nobody received it because of a
        transient error, the rate-limit slot is released so the next attempt is not suppressed.
        """
        now = self._monotonic()
        previous = self._last.get(key)
        if previous is not None and now - previous < min_interval:
            return 0
        self._last[key] = now
        sent = 0
        transient_failure = False
        newly_unreachable: list[tuple[int, str]] = []
        for user_id in self.recipients(owners_only):
            if self._is_muted(user_id, now):
                continue
            lang = self.lang(user_id)
            try:
                await self.gateway.send_message(
                    user_id, t(lang, text_key, **params), markup_factory(lang) if markup_factory else None
                )
                sent += 1
            except NotDeliveredError as exc:
                if exc.reason in PERMANENT_REASONS:
                    was_known = user_id in self._unreachable
                    self._unreachable[user_id] = (exc.reason, now + UNREACHABLE_MUTE_SECONDS)
                    if not was_known:
                        LOG.warning(
                            "Admin %s cannot receive notifications (%s): they must open the bot and press /start",
                            user_id,
                            exc.reason,
                        )
                        newly_unreachable.append((user_id, exc.reason))
                else:
                    transient_failure = True
                    LOG.warning("Admin notification to %s not delivered (%s)", user_id, exc.reason)
            except AmbiguousDeliveryError as exc:
                transient_failure = True
                LOG.warning("Admin notification to %s may not have been delivered (%s)", user_id, exc.reason)
        if sent == 0 and transient_failure:
            if previous is None:
                self._last.pop(key, None)
            else:
                self._last[key] = previous
        for user_id, reason in newly_unreachable:
            await self._report_unreachable(user_id, reason, now)
        return sent

    async def _report_unreachable(self, user_id: int, reason: str, now: float) -> None:
        """Tell the reachable owners (once per mute period) that an admin gets no alerts."""
        for owner_id in sorted(self.owner_ids):
            if owner_id == user_id or self._is_muted(owner_id, now):
                continue
            lang = self.lang(owner_id)
            try:
                await self.gateway.send_message(
                    owner_id,
                    t(lang, "notify_admin_unreachable", uid=user_id, reason=t(lang, f"unreachable_{reason}")),
                )
            except (NotDeliveredError, AmbiguousDeliveryError) as exc:
                LOG.warning("Could not report unreachable admin to owner %s (%s)", owner_id, exc.reason)
