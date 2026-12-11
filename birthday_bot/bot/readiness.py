"""Operational readiness (v2.1.1): is the bot actually able to congratulate today?

A healthy container (heartbeat + database) is not the same as being ready: the group may be
missing, the list empty or automatic sending off. Gemini is never required - local templates are
a supported mode - so its unavailability only changes the summary to "using local greetings".
"""

from __future__ import annotations

from dataclasses import dataclass, field

from ..context import AppContext


@dataclass(frozen=True)
class Readiness:
    state: str  # critical | not_configured | auto_disabled | telegram_problems | fallback | ready
    missing: list[str] = field(default_factory=list)  # group, employees
    db_ok: bool = True
    gemini_ok: bool = True


def assess(ctx: AppContext) -> Readiness:
    db_ok = ctx.db.integrity_ok()
    missing = []
    if ctx.settings.group_chat_id is None:
        missing.append("group")
    if ctx.employees.counts()["active"] == 0:
        missing.append("employees")
    gemini_ok = ctx.gemini.status == "ok"
    if not db_ok:
        state = "critical"
    elif missing:
        state = "not_configured"
    elif not ctx.settings.get_bool("auto_enabled"):
        state = "auto_disabled"
    elif ctx.api_health.recently_failing():
        state = "telegram_problems"
    elif not gemini_ok:
        state = "fallback"
    else:
        state = "ready"
    return Readiness(state, missing, db_ok, gemini_ok)


async def auto_enable_problems(ctx: AppContext) -> tuple[list[str], list[str]]:
    """(blocking problems, warnings) for switching automatic congratulations on.

    Blocking: no group, no active employees, invalid send time, database integrity failure, or
    Telegram says the bot cannot post. A temporarily unreachable Telegram API is only a warning.
    """
    blocking: list[str] = []
    warnings: list[str] = []
    if not ctx.db.integrity_ok():
        blocking.append("auto_err_db")
    if ctx.employees.counts()["active"] == 0:
        blocking.append("auto_err_employees")
    try:
        hh, mm = (int(x) for x in ctx.settings.get("send_time").split(":"))
        if not (0 <= hh < 24 and 0 <= mm < 60):
            raise ValueError
    except ValueError:
        blocking.append("auto_err_schedule")
    chat_id = ctx.settings.group_chat_id
    if chat_id is None:
        blocking.append("auto_err_group")
    else:
        check = await ctx.gateway.check_group(chat_id)
        if check.problem == "api_unavailable":
            warnings.append("auto_warn_group_unverified")
        elif not check.ok:
            blocking.append(f"group_problem_{check.problem}")
    if ctx.gemini.status != "ok":
        warnings.append("auto_warn_gemini")
    return blocking, warnings
