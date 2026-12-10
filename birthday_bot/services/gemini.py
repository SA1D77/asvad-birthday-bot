"""Google Gemini integration (official ``google-genai`` SDK, async API).

Privacy by design: the prompt never contains employee names, dates or any
other personal data - Gemini only writes an anonymous block of wishes. The
name is inserted locally afterwards. As a consequence imported spreadsheet
content can never reach the model, which also rules out prompt injection via
employee data.

Failure handling:
* timeouts, 5xx and 429 -> bounded retries with exponential backoff + jitter
* invalid key / permission / unknown model -> no retries; the integration is
  paused ("circuit open") for a while so we don't burn requests
* any failure -> caller falls back to local templates; never raises
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

LOG = logging.getLogger(__name__)

PAUSE_AUTH_SECONDS = 3600
PAUSE_MODEL_SECONDS = 3600
PAUSE_QUOTA_SECONDS = 1800
PAUSE_RATE_SECONDS = 300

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
    last_success_ts: float | None = None
    paused_until: float = 0.0
    pause_reason: str = ""
    by_error: dict[str, int] = field(default_factory=dict)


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
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.model = model
        self.enabled = bool(api_key)
        self.timeout = timeout_seconds
        self.max_retries = max_retries
        self.stats = GeminiStats()
        self._sleep = sleep
        self._monotonic = monotonic
        self._client: Any = None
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

    def _record_error(self, kind: str) -> None:
        self.stats.failures += 1
        self.stats.last_error = kind
        self.stats.by_error[kind] = self.stats.by_error.get(kind, 0) + 1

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
            except Exception as exc:
                kind, retry, pause = classify_gemini_error(exc)
                self._record_error(kind)
                LOG.warning("Gemini request failed (%s), attempt %s", kind, attempt + 1)
                if pause:
                    self._pause(pause, kind)
                    return None
                if not retry or attempt >= self.max_retries:
                    if kind == "rate_limited":
                        self._pause(PAUSE_RATE_SECONDS, kind)
                    return None
                await self._sleep(min(30.0, 2.0 * (2**attempt)) + rng.uniform(0, 1))
                continue
            self.stats.successes += 1
            self.stats.last_success_ts = time.time()
            return text
        return None


def classify_gemini_error(exc: BaseException) -> tuple[str, bool, float]:
    """Return (kind, retryable, pause_seconds)."""
    code: int | None = getattr(exc, "code", None)
    message = str(getattr(exc, "message", "") or exc).lower()
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)) or "timeout" in type(exc).__name__.lower():
        return "timeout", True, 0
    if isinstance(code, int):
        if code == 429:
            if "quota" in message and ("day" in message or "exhaust" in message or "billing" in message):
                return "quota_exhausted", False, PAUSE_QUOTA_SECONDS
            return "rate_limited", True, 0
        if code in (401, 403) or (code == 400 and ("api key" in message or "api_key" in message)):
            return "invalid_credentials", False, PAUSE_AUTH_SECONDS
        if code == 404:
            return "model_unavailable", False, PAUSE_MODEL_SECONDS
        if code >= 500:
            return "server_error", True, 0
        return "bad_request", False, 0
    if "connect" in message or "network" in message:
        return "network", True, 0
    return "unexpected", False, 0
