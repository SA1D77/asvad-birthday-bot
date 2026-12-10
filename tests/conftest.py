"""Shared fixtures. No real Telegram or Gemini credentials are ever used."""

from __future__ import annotations

import io
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from openpyxl import Workbook

from birthday_bot.clock import FixedClock
from birthday_bot.config import Config, load_config
from birthday_bot.context import AppContext, build_context
from birthday_bot.db import Database
from birthday_bot.migrations import migrate
from birthday_bot.models import Membership
from birthday_bot.services.gemini import GeminiClient
from birthday_bot.services.telegram_gateway import GroupCheck, MembershipCheck

TZ = ZoneInfo("Asia/Tashkent")
GROUP_ID = -1001234567890
OWNER_ID = 1001
FAKE_TOKEN = "123456789:" + "A" * 35  # format-valid, not a real token


def local(*args: int) -> datetime:
    return datetime(*args, tzinfo=TZ)  # type: ignore[misc]


class FakeGateway:
    """In-memory Telegram: records messages, configurable membership and failures."""

    def __init__(self) -> None:
        self.group_messages: list[tuple[int, str]] = []
        self.direct_messages: list[tuple[int, str]] = []
        self.photos: list[tuple[int, str, str | None]] = []
        self.membership_map: dict[int, MembershipCheck] = {}
        self.default_membership = MembershipCheck(Membership.MEMBER)
        self.send_errors: list[Exception] = []  # raised (FIFO) for group sends
        self.membership_calls = 0
        self.group_check = GroupCheck(True, True, "", "Corporate")
        self.dm_errors: dict[int, Exception] = {}  # user_id -> error for direct messages
        self._next_id = 100

    async def send_message(self, chat_id: int, html: str, reply_markup: Any = None) -> int:
        if chat_id < 0:
            if self.send_errors:
                raise self.send_errors.pop(0)
            self.group_messages.append((chat_id, html))
        else:
            if chat_id in self.dm_errors:
                raise self.dm_errors[chat_id]
            self.direct_messages.append((chat_id, html))
        self._next_id += 1
        return self._next_id

    async def send_photo(self, chat_id: int, file_id: str, caption_html: str | None) -> int:
        if self.send_errors:
            raise self.send_errors.pop(0)
        self.photos.append((chat_id, file_id, caption_html))
        self._next_id += 1
        return self._next_id

    async def check_group(self, chat_id: int) -> GroupCheck:
        return self.group_check

    async def membership(self, chat_id: int, user_id: int) -> MembershipCheck:
        self.membership_calls += 1
        return self.membership_map.get(user_id, self.default_membership)


class FakeGenerate:
    """Replacement for the SDK call; records prompts so tests can assert no PII is sent."""

    def __init__(self, outputs: list[Any] | None = None) -> None:
        self.outputs = list(outputs or [])
        self.prompts: list[tuple[str, str]] = []

    async def __call__(self, system: str, prompt: str, temperature: float) -> str:
        self.prompts.append((system, prompt))
        if not self.outputs:
            return (
                "Желаем крепкого здоровья, вдохновения и благополучия. Пусть каждый день приносит радость, "
                "новые возможности и приятные встречи!"
            )
        item = self.outputs.pop(0)
        if isinstance(item, BaseException):
            raise item
        return str(item)


async def _no_sleep(_: float) -> None:
    return None


@pytest.fixture
def config(tmp_path: Path) -> Config:
    return load_config(
        {
            "BOT_TOKEN": FAKE_TOKEN,
            "OWNER_IDS": str(OWNER_ID),
            "DATA_DIR": str(tmp_path / "data"),
            "BACKUP_DIR": str(tmp_path / "backups"),
            "GEMINI_API_KEY": "",
        }
    )


@pytest.fixture
def clock() -> FixedClock:
    return FixedClock(local(2026, 12, 10, 8, 0))


@pytest.fixture
def db(config: Config) -> Database:
    database = Database(config.db_path)
    database.open()
    migrate(database)
    yield database  # type: ignore[misc]
    database.close()


@pytest.fixture
def gateway() -> FakeGateway:
    return FakeGateway()


@pytest.fixture
def fake_generate() -> FakeGenerate:
    return FakeGenerate()


@pytest.fixture
def ctx(
    config: Config, db: Database, gateway: FakeGateway, clock: FixedClock, fake_generate: FakeGenerate
) -> AppContext:
    gemini = GeminiClient("test-key", "gemini-test", 5, 2, generate_fn=fake_generate, sleep=_no_sleep)
    context = build_context(config, db, gateway, clock=clock, gemini=gemini)  # type: ignore[arg-type]
    context.delivery.pause = 0
    context.settings.set("group_chat_id", str(GROUP_ID))
    return context


def add_employee(ctx: AppContext, name: str, day: int, month: int, *, link_user: int | None = None) -> int:
    from birthday_bot.names import derive_greeting_name

    emp_id = ctx.employees.add(name, derive_greeting_name(name), month, day)
    if link_user is not None:
        ctx.links.link(emp_id, link_user, "admin", OWNER_ID)
    return emp_id


def make_workbook(sheets: dict[str, list[list[Any]]], merges: dict[str, list[str]] | None = None) -> bytes:
    wb = Workbook()
    first = True
    for title, rows in sheets.items():
        ws = wb.active if first else wb.create_sheet()
        assert ws is not None
        ws.title = title
        first = False
        for row in rows:
            ws.append(row)
        for rng in (merges or {}).get(title, []):
            ws.merge_cells(rng)
    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()
