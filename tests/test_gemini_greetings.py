import random

import pytest

from birthday_bot.services.gemini import GeminiClient, build_prompt, classify_gemini_error
from birthday_bot.services.greetings import WISHES, sanitize_ai_text
from tests.conftest import FakeGenerate, add_employee


class ApiErr(Exception):
    def __init__(self, code, message=""):
        super().__init__(message)
        self.code = code
        self.message = message


async def no_sleep(_):
    return None


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


GOOD_RU = (
    "Желаем крепкого здоровья, вдохновения и благополучия. Пусть каждый день приносит радость и новые возможности!"
)
GOOD_UZ = "Sizga mustahkam sogʻliq, ilhom va farovonlik tilaymiz. Har bir kuningiz quvonch va yangi imkoniyatlarga boy boʻlsin!"


async def test_retries_server_errors_then_succeeds():
    gen = FakeGenerate([ApiErr(503), ApiErr(500), GOOD_RU])
    client = GeminiClient("k", "m", 5, 3, generate_fn=gen, sleep=no_sleep)
    assert await client.generate_wishes("ru") == GOOD_RU
    assert client.stats.requests == 3 and client.stats.failures == 2 and client.stats.successes == 1


async def test_gives_up_after_max_retries():
    gen = FakeGenerate([ApiErr(503)] * 10)
    client = GeminiClient("k", "m", 5, 2, generate_fn=gen, sleep=no_sleep)
    assert await client.generate_wishes("ru") is None
    assert client.stats.requests == 3


@pytest.mark.parametrize(
    "err,kind",
    [
        (ApiErr(400, "API key not valid"), "invalid_credentials"),
        (ApiErr(403, "permission denied"), "permission_denied"),
        (ApiErr(404, "model not found"), "model_unavailable"),
        (ApiErr(429, "Quota exceeded per day"), "quota_exhausted"),
    ],
)
async def test_non_retryable_errors_pause_integration(err, kind):
    clock = Clock()
    gen = FakeGenerate([err, GOOD_RU])
    client = GeminiClient("k", "m", 5, 3, generate_fn=gen, sleep=no_sleep, monotonic=clock)
    assert await client.generate_wishes("ru") is None
    assert client.stats.requests == 1  # no retries
    assert client.status.startswith("paused")
    assert await client.generate_wishes("ru") is None  # circuit open: no API call
    assert client.stats.requests == 1
    clock.t += 2 * 86400  # longest pause: a daily quota waits for the next reset
    assert await client.generate_wishes("ru") == GOOD_RU
    assert classify_gemini_error(err)[0] == kind


async def test_rate_limit_retried_then_paused():
    clock = Clock()
    gen = FakeGenerate([ApiErr(429, "Resource exhausted")] * 5)
    client = GeminiClient("k", "m", 5, 1, generate_fn=gen, sleep=no_sleep, monotonic=clock)
    assert await client.generate_wishes("ru") is None
    assert client.stats.requests == 2
    assert client.status == "paused:rate_limited"


async def test_timeout_is_retryable():
    gen = FakeGenerate([TimeoutError(), GOOD_RU])
    client = GeminiClient("k", "m", 5, 2, generate_fn=gen, sleep=no_sleep)
    assert await client.generate_wishes("ru") == GOOD_RU


async def test_disabled_without_key_makes_no_calls():
    gen = FakeGenerate()
    client = GeminiClient("", "m", 5, 2, generate_fn=None, sleep=no_sleep)
    assert client.status == "disabled"
    assert await client.generate_wishes("ru") is None
    assert gen.prompts == []


async def test_prompt_contains_no_personal_data(ctx, fake_generate):
    add_employee(ctx, "Секретов Секрет Секретович", 10, 12)
    await ctx.composer.compose("Секрет", "ru")
    await ctx.composer.compose("Секрет", "ru_uz")
    assert fake_generate.prompts
    for system, prompt in fake_generate.prompts:
        for pii in ("Секрет", "10.12", "500", "ASVAD"):
            assert pii not in system + prompt


def test_build_prompt_varies():
    prompts = {build_prompt("ru", random.Random(seed))[1] for seed in range(20)}
    assert len(prompts) > 5


@pytest.mark.parametrize(
    "raw",
    [
        None,
        "",
        "Коротко.",
        "Желаем Вам счастья в ваши 30 лет! Пусть всё будет прекрасно и каждый день приносит много радости!",
        "Желаем успехов! Подробнее на https://example.com — пусть каждый день будет полон радости и света.",
        "Дорогой [Имя], желаем крепкого здоровья и благополучия, пусть каждый день приносит радость!",
        "We wish you all the best on your birthday and great success in everything you do every day!",
        "Желаем крепкого здоровья! Пусть рядом будет много друзей, а бокал всегда будет полон вина.",
    ],
)
def test_sanitizer_rejects_bad_output(raw):
    assert sanitize_ai_text(raw, "ru") is None


def test_sanitizer_cleans_markup_and_emoji():
    raw = "**Желаем** крепкого здоровья 🎉, вдохновения и благополучия!\nПусть каждый день приносит радость.\nС уважением, коллектив"
    clean = sanitize_ai_text(raw, "ru")
    assert clean is not None
    assert "*" not in clean and "🎉" not in clean and "уважением" not in clean


def test_sanitizer_checks_script_for_uzbek():
    assert sanitize_ai_text(GOOD_UZ, "uz") == GOOD_UZ
    assert sanitize_ai_text(GOOD_RU, "uz") is None


async def test_fallback_used_when_ai_output_invalid(ctx, fake_generate):
    fake_generate.outputs = ["<script>alert(1)</script> плохо"] * 3
    composed = await ctx.composer.compose("Даврон", "ru")
    assert composed.source == "fallback"
    assert any(w in composed.html for w in WISHES["ru"])
    assert ctx.gemini.stats.rejected_outputs >= 1


async def test_name_is_html_escaped_and_signature_present(ctx):
    composed = await ctx.composer.compose("<b>Хакер</b>", "ru")
    assert "&lt;b&gt;Хакер&lt;/b&gt;" in composed.html
    assert "ASVAD Logistics" in composed.html


async def test_custom_signature_and_bilingual(ctx):
    ctx.settings.set("signature_ru", "С уважением, {company} — HR")
    composed = await ctx.composer.compose("Даврон", "ru_uz")
    assert "С уважением, ASVAD Logistics — HR" in composed.html
    assert "Eng ezgu tilaklar bilan" in composed.html
    assert "Tugʻilgan" in composed.html or "tugʻilgan" in composed.html


async def test_fallback_messages_vary(ctx, fake_generate):
    ctx.gemini.enabled = False
    texts = {(await ctx.composer.compose("Даврон", "ru")).html for _ in range(8)}
    assert len(texts) >= 6
