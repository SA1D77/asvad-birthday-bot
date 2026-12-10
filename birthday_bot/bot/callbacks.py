"""Typed callback payloads (<= 64 bytes). Every handler re-checks permissions and
entity state; destructive confirmations carry a timestamp and expire."""

from __future__ import annotations

import time

from aiogram.filters.callback_data import CallbackData

CONFIRM_TTL_MINUTES = 30


def now_minutes() -> int:
    return int(time.time() // 60)


def is_fresh(ts: int, ttl: int = CONFIRM_TTL_MINUTES) -> bool:
    return 0 <= now_minutes() - ts <= ttl


class Nav(CallbackData, prefix="n"):
    to: str
    arg: str = ""
    page: int = 0


class Emp(CallbackData, prefix="e"):
    act: str
    id: int
    page: int = 0


class Dlv(CallbackData, prefix="d"):
    act: str
    id: int


class Imp(CallbackData, prefix="i"):
    act: str
    id: int
    ts: int


class Cfm(CallbackData, prefix="c"):
    """Second step of a destructive action (the user already saw a confirmation dialog)."""

    act: str
    id: int = 0
    arg: str = ""
    ts: int


class Set(CallbackData, prefix="s"):
    act: str
    val: str = ""


class Bk(CallbackData, prefix="b"):
    act: str
    name: str = ""


class Pv(CallbackData, prefix="p"):
    act: str
    id: int = 0


class Dbm(CallbackData, prefix="m"):
    """Database management (owner only). ``tok`` is a single-use confirmation token."""

    act: str
    tok: str = ""
    ts: int = 0


class Lang(CallbackData, prefix="l"):
    code: str
