"""Google Gemini integration (official ``google-genai`` SDK, async API).

Privacy by design: the prompt never contains employee names, dates or any
other personal data - Gemini only writes an anonymous block of wishes. The
name is inserted locally afterwards. As a consequence imported spreadsheet
content can never reach the model, which also rules out prompt injection via
employee data.

Failure handling (v2.1.1):
* Errors are classified from the HTTP status, the API status and - when Google includes them -
  the structured error details (``google.rpc.QuotaFailure`` / ``RetryInfo``). Substring matching
  is only a fallback. Categories: disabled, invalid_credentials, permission_denied, billing,
  model_unavailable, rate_limited, quota_exhausted, quota_zero, timeout, network, server_error,
  invalid_response, bad_request, unexpected.
* Only temporary failures (rate limit, timeout, network, 5xx) are retried, with bounded
  exponential backoff + jitter, honouring a short server-provided retry delay.
* Quota, credential, permission, billing and model errors are never retried: the integration is
  paused ("circuit open") so no request is wasted. A daily quota pauses until the daily reset
  (midnight US Pacific time per Google's documentation); a quota whose limit is 0 (the model has
  no quota for this project, e.g. no free tier) pauses for hours - it will not fix itself.
* Any failure -> the caller falls back to local templates; this module never raises.
* Diagnostics: ``check_connection`` reads model metadata only (no generation);
  ``test_generation`` makes one real request (consumes quota) and is rate limited.
"""

from __future__ import annotations

import asyncio
import logging
import random
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

LOG = logging.getLogger(__name__)

PAUSE_AUTH_SECONDS = 3600
PAUSE_MODEL_SECONDS = 6 * 3600
PAUSE_QUOTA_SECONDS = 1800  # quota exhausted, period unknown
PAUSE_QUOTA_ZERO_SECONDS = 6 * 3600  # the model has no quota at all for this project
PAUSE_RATE_SECONDS = 300
MAX_INLINE_RETRY_DELAY = 30.0
MANUAL_TEST_INTERVAL = 60.0  # seconds between manual generation tests
QUOTA_RESET_TZ = ZoneInfo("America/Los_Angeles")  # daily quotas reset at midnight Pacific time

KINDS = (
    "disabled",
    "invalid_credentials",
    "permission_denied",
    "billing",
    "model_unavailable",
    "rate_limited",
    "quota_exhausted",
    "quota_zero",
    "timeout",
    "network",
    "server_error",
    "invalid_response",
    "bad_request",
    "unexpected",
)

_LANG_SPEC = {
    "ru": (
        "на русском языке. Обращайся на «Вы» (с большой буквы). Избегай форм, выдающих пол адресата "
        "(не используй прошедшее время глаголов и прилагательные в роде)."
    ),
    "uz": (
        "oʻzbek tilida, faqat lotin yozuvida (oʻ, gʻ harflari bilan). Hurmat bilan «Siz» deb murojaat qil. "
        "Tabiiy, jonli oʻzbek tilida yoz, rus tilidan soʻzma-soʻz tarjima qilma."
    ),
}
_THEMES = [
    "здоровье и энергия",
    "семейное тепло и уют",
    "вдохновение и новые идеи",
    "профессиональный рост",
    "гармония и душевное равновесие",
    "успех в начинаниях",
    "радость каждого дня",
    "надёжные друзья и коллеги",
    "новые горизонты и путешествия",
    "уверенность в завтрашнем дне",
    "исполнение задуманного",
]
_STYLES = [
    "тёплый и искренний",
    "лаконичный и элегантный",
    "вдохновляющий",
    "дружелюбный и светлый",
    "торжественный, но не пафосный",
]


@dataclass
class GeminiStats:
    requests: int = 0
    successes: int = 0
    failures: int = 0
    rejected_outputs: int = 0
    last_error: str = ""
    last_error_detail: str = ""  # sanitized: quota id, quota value, API status - never the key
    last_success_ts: float | None = None
    last_failure_ts: float | None = None
    paused_until: float = 0.0
    pause_reason: str = ""
    by_error: dict[str, int] = field(default_factory=dict)
    manual_tests: int = 0
    last_manual_test: float = -1e9


@dataclass(frozen=True)
class GeminiError:
    """A classified failure. ``detail`` is safe to show to owners (no secrets)."""

    kind: str
    retryable: bool
    pause: float
    retry_after: float | None = None
    detail: str = ""


@dataclass(frozen=True)
class DiagnosticResult:
    ok: bool
    kind: str = ""
    detail: str = ""
    text: str = ""


def build_prompt(language: str, rng: random.Random) -> tuple[str, str]:
    """Return (system_instruction, user_prompt). Contains no personal data by construction."""
    theme_a, theme_b = rng.sample(_THEMES, 2)
    style = rng.choice(_STYLES)
    sentences = rng.choice(["2", "3", "2–3"])
    system = (
        "Ты пишешь короткие корпоративные поздравления с днём рождения от имени коллектива компании. "
        "Тон: профессиональный, тёплый, уважительный. Никакого юмора на грани, политики, религии, "
        "алкоголя, здоровья в медицинском смысле, внешности, возраста, пола, семейного положения. "
        "Ничего не выдумывай о человеке: ты ничего о нём не знаешь."
    )
    prompt = (
        f"Напиши только блок пожеланий ({sentences} предложения, не более 420 символов) коллеге на день рождения "
        f"{_LANG_SPEC['uz' if language == 'uz' else 'ru']} "
        f"Акценты: {theme_a}; {theme_b}. Стиль: {style}. "
        "Не пиши имя, обращение, приветствие («Дорогой…», «Уважаемый…»), фразу «с днём рождения», подпись, "
        "название компании, эмодзи, хештеги, Markdown, кавычки, цифры, списки. Не используй заполнители вроде [Имя]. "
        "Верни только сам текст пожеланий."
    )
    return system, prompt


GenerateFn = Callable[[str, str, float], Awaitable[str]]


class GeminiClient:
    def __init__(
        self,
        api_key: str,
        model: str,
        timeout_seconds: float,
        max_retries: int,
        *,
        generate_fn: GenerateFn | None = None,
        model_info_fn: Callable[[], Awaitable[dict[str, Any]]] | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.model = model
        self.enabled = bool(api_key)
        self.timeout = timeout_seconds
        self.max_retries = max_retries
        self.stats = GeminiStats()
        self._sleep = sleep
        self._monotonic = monotonic
        self._wall_clock = wall_clock
        self._client: Any = None
        self._model_info = model_info_fn or self._sdk_model_info
        if generate_fn is not None:
            self._generate = generate_fn
        elif self.enabled:
            from google import genai
            from google.genai import types

            self._client = genai.Client(
                api_key=api_key,
                http_options=types.HttpOptions(timeout=int(timeout_seconds * 1000)),
            )
            self._generate = self._sdk_generate
        else:
            self._generate = self._disabled

    async def _disabled(self, system: str, prompt: str, temperature: float) -> str:
        raise RuntimeError("disabled")

    async def _sdk_generate(self, system: str, prompt: str, temperature: float) -> str:
        from google.genai import types

        response = await self._client.aio.models.generate_content(
            model=self.model,
            contents=prompt,
            config=types.GenerateContentConfig(
                system_instruction=system,
                temperature=temperature,
                top_p=0.95,
                max_output_tokens=1024,
                candidate_count=1,
            ),
        )
        return str(response.text or "")

    async def _sdk_model_info(self) -> dict[str, Any]:
        """Model metadata (models.get). Performs no generation."""
        if self._client is None:
            raise RuntimeError("disabled")
        model = await self._client.aio.models.get(model=self.model)
        return {
            "name": str(getattr(model, "name", "") or ""),
            "display_name": str(getattr(model, "display_name", "") or ""),
            "actions": [str(a) for a in (getattr(model, "supported_actions", None) or [])],
        }

    async def aclose(self) -> None:
        if self._client is not None:
            try:
                await self._client.aio.aclose()
            except Exception:
                LOG.debug("Gemini client close failed", exc_info=True)

    # ------------------------------------------------------------------
    @property
    def status(self) -> str:
        if not self.enabled:
            return "disabled"
        if self._monotonic() < self.stats.paused_until:
            return f"paused:{self.stats.pause_reason}"
        if self.stats.failures and self.stats.last_error and not self.stats.successes:
            return f"error:{self.stats.last_error}"
        return "ok"

    def _pause(self, seconds: float, reason: str) -> None:
        self.stats.paused_until = self._monotonic() + seconds
        self.stats.pause_reason = reason
        LOG.warning("Gemini paused for %ss: %s", int(seconds), reason)

    def _record_error(self, error: GeminiError) -> None:
        self.stats.failures += 1
        self.stats.last_error = error.kind
        self.stats.last_error_detail = error.detail
        self.stats.last_failure_ts = time.time()
        self.stats.by_error[error.kind] = self.stats.by_error.get(error.kind, 0) + 1

    def _pause_for(self, error: GeminiError) -> float:
        """Pause length for a non-retryable error (daily quotas: until the daily reset)."""
        if error.retry_after is not None and error.retry_after > 0:
            return error.retry_after
        if error.kind == "quota_exhausted" and "perday" in error.detail.lower().replace("_", ""):
            now = self._wall_clock().astimezone(QUOTA_RESET_TZ)
            reset = (now + timedelta(days=1)).replace(hour=0, minute=5, second=0, microsecond=0)
            return max(60.0, (reset - now).total_seconds())
        return error.pause

    @property
    def pause_remaining(self) -> float:
        return max(0.0, self.stats.paused_until - self._monotonic())

    async def generate_wishes(self, language: str, rng: random.Random | None = None) -> str | None:
        """Return raw generated text or None. Never raises."""
        if not self.enabled or self._monotonic() < self.stats.paused_until:
            return None
        rng = rng or random.Random()
        system, prompt = build_prompt(language, rng)
        temperature = round(rng.uniform(0.85, 1.1), 2)
        for attempt in range(self.max_retries + 1):
            self.stats.requests += 1
            try:
                text = await asyncio.wait_for(self._generate(system, prompt, temperature), self.timeout + 5)
                if not text or not text.strip():
                    raise _EmptyResponse()
            except Exception as exc:
                error = classify_error(exc)
                self._record_error(error)
                LOG.warning("Gemini request failed (%s%s), attempt %s", error.kind, _fmt_detail(error), attempt + 1)
                if error.pause:
                    self._pause(self._pause_for(error), error.kind)
                    return None
                if not error.retryable or attempt >= self.max_retries:
                    if error.kind == "rate_limited":
                        self._pause(error.retry_after or PAUSE_RATE_SECONDS, error.kind)
                    return None
                if error.retry_after is not None and error.retry_after > MAX_INLINE_RETRY_DELAY:
                    self._pause(error.retry_after, error.kind)  # don't block a delivery for minutes
                    return None
                delay = error.retry_after if error.retry_after is not None else min(30.0, 2.0 * (2**attempt))
                await self._sleep(delay + rng.uniform(0, 1))
                continue
            self.stats.successes += 1
            self.stats.last_success_ts = time.time()
            if self.stats.pause_reason:
                self.stats.pause_reason = ""
            return text
        return None

    # ---- manual diagnostics (owner-initiated) --------------------------------------
    async def check_connection(self) -> DiagnosticResult:
        """Validate the key and model by reading model metadata. No text is generated.

        Google documents that metadata endpoints only check that the key exists; they do not
        check the project's tier or billing, so success here does not prove generation works.
        """
        if not self.enabled:
            return DiagnosticResult(False, "disabled")
        try:
            info = await asyncio.wait_for(self._model_info(), self.timeout + 5)
        except Exception as exc:
            error = classify_error(exc)
            return DiagnosticResult(False, error.kind, error.detail)
        actions = info.get("actions") or []
        if actions and not any("generatecontent" in str(a).lower() for a in actions):
            return DiagnosticResult(False, "model_unavailable", "generateContent not supported")
        return DiagnosticResult(True, "", str(info.get("display_name") or info.get("name") or self.model))

    def manual_test_wait(self) -> float:
        """Seconds until a manual generation test is allowed (rate limit and quota cooldown)."""
        if not self.enabled:
            return 0.0
        since = self._monotonic() - self.stats.last_manual_test
        return max(0.0, MANUAL_TEST_INTERVAL - since, self.pause_remaining)

    async def test_generation(self, language: str = "ru") -> DiagnosticResult:
        """One real generation request (consumes quota). Never bypasses an active pause."""
        if not self.enabled:
            return DiagnosticResult(False, "disabled")
        wait = self.manual_test_wait()
        if wait > 0:
            return DiagnosticResult(False, "cooldown", str(int(wait) + 1))
        self.stats.last_manual_test = self._monotonic()
        self.stats.manual_tests += 1
        saved = self.max_retries
        self.max_retries = 0  # a manual test is a single request
        try:
            text = await self.generate_wishes(language)
        finally:
            self.max_retries = saved
        if text is None:
            return DiagnosticResult(False, self.stats.last_error or "unexpected", self.stats.last_error_detail)
        return DiagnosticResult(True, text=text)


class _EmptyResponse(Exception):
    """The API answered without usable text (e.g. blocked or empty candidate)."""


def _fmt_detail(error: GeminiError) -> str:
    return f": {error.detail}" if error.detail else ""


_DURATION = re.compile(r"^(\d+(?:\.\d+)?)s$")


def _structured(exc: BaseException) -> tuple[str, list[dict[str, Any]]]:
    """(API status, error detail objects) from a google-genai APIError, when present."""
    details: Any = getattr(exc, "details", None)
    status = str(getattr(exc, "status", "") or "")
    error: Any = details.get("error") if isinstance(details, dict) else None
    if isinstance(error, dict):
        status = status or str(error.get("status") or "")
        items = error.get("details")
        if isinstance(items, list):
            return status, [i for i in items if isinstance(i, dict)]
    return status, []


def _quota_info(items: list[dict[str, Any]]) -> tuple[str, str | None, float | None]:
    """(sanitized quota description, quota value, retry delay seconds) from rpc details."""
    parts: list[str] = []
    value: str | None = None
    retry: float | None = None
    for item in items:
        kind = str(item.get("@type", ""))
        if kind.endswith("QuotaFailure"):
            for violation in item.get("violations") or []:
                if not isinstance(violation, dict):
                    continue
                quota_id = str(violation.get("quotaId") or violation.get("quotaMetric") or "")[:80]
                dims = violation.get("quotaDimensions") or {}
                model = str(dims.get("model", ""))[:40] if isinstance(dims, dict) else ""
                if violation.get("quotaValue") is not None:
                    value = str(violation.get("quotaValue"))
                parts.append(" ".join(p for p in (quota_id, model, f"limit={value}" if value else "") if p))
        elif kind.endswith("RetryInfo"):
            match = _DURATION.match(str(item.get("retryDelay", "")))
            if match:
                retry = float(match.group(1))
    return "; ".join(parts)[:200], value, retry


def classify_error(exc: BaseException) -> GeminiError:
    if isinstance(exc, _EmptyResponse):
        return GeminiError("invalid_response", True, 0)
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)) or "timeout" in type(exc).__name__.lower():
        return GeminiError("timeout", True, 0)
    code: Any = getattr(exc, "code", None)
    message = str(getattr(exc, "message", "") or exc).lower()
    status, items = _structured(exc)
    quota_detail, quota_value, retry_after = _quota_info(items)
    detail = " ".join(p for p in (status, quota_detail) if p)[:220]
    if isinstance(code, int):
        if code == 429:
            zero = quota_value == "0" or "limit: 0" in message
            if zero:
                return GeminiError("quota_zero", False, PAUSE_QUOTA_ZERO_SECONDS, None, detail or "limit: 0")
            per_minute = "perminute" in quota_detail.lower().replace("_", "") or "per minute" in message
            daily = "perday" in quota_detail.lower().replace("_", "") or "per day" in message or "daily" in message
            if daily or ("quota" in message and ("exhaust" in message or "billing" in message) and not per_minute):
                if daily and "perday" not in detail.lower().replace("_", ""):
                    detail = (detail + " PerDay").strip()
                return GeminiError("quota_exhausted", False, PAUSE_QUOTA_SECONDS, None, detail)
            return GeminiError("rate_limited", True, 0, retry_after, detail)
        if code == 402 or "billing" in message or status == "FAILED_PRECONDITION":
            return GeminiError("billing", False, PAUSE_AUTH_SECONDS, None, detail)
        if code == 401 or (code == 400 and ("api key" in message or "api_key" in message)):
            return GeminiError("invalid_credentials", False, PAUSE_AUTH_SECONDS, None, detail)
        if code == 403:
            return GeminiError("permission_denied", False, PAUSE_AUTH_SECONDS, None, detail)
        if code == 404:
            return GeminiError("model_unavailable", False, PAUSE_MODEL_SECONDS, None, detail)
        if code >= 500:
            return GeminiError("server_error", True, 0, retry_after, detail)
        return GeminiError("bad_request", False, 0, None, detail)
    name = type(exc).__name__.lower()
    if "connect" in message or "network" in message or "connect" in name or "dns" in message:
        return GeminiError("network", True, 0)
    if str(exc) == "disabled":
        return GeminiError("disabled", False, 0)
    return GeminiError("unexpected", False, 0)


def classify_gemini_error(exc: BaseException) -> tuple[str, bool, float]:
    """Backward-compatible tuple form: (kind, retryable, pause_seconds)."""
    error = classify_error(exc)
    return error.kind, error.retryable, error.pause
