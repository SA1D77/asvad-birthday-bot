"""Composition of congratulation messages (Telegram HTML).

Structure: headline with the employee's name (inserted locally, HTML-escaped)
-> team greeting -> wishes (Gemini or local fallback) -> gratitude ->
signature on behalf of the company team. AI text is validated and sanitized
before use; on any doubt it is replaced with a local fallback.
"""

from __future__ import annotations

import html
import json
import random
import re
import unicodedata
from dataclasses import dataclass

from .gemini import GeminiClient
from .settings import SettingsService

MAX_MESSAGE_LEN = 3900
MIN_WISH_LEN = 60
MAX_WISH_LEN = 600

# ---------------------------------------------------------------------------
# Local phrase bank (used for structure, and as the complete fallback)
# ---------------------------------------------------------------------------
HEADLINES = {
    "ru": [
        "🎉 С днём рождения, {name}!",
        "🎂 {name}, с днём рождения!",
        "🎉 {name}, поздравляем с днём рождения!",
        "🌟 С днём рождения, {name}!",
    ],
    "uz": [
        "🎉 Tugʻilgan kuningiz muborak, {name}!",
        "🎂 {name}, tugʻilgan kuningiz bilan!",
        "🎉 {name}, tugʻilgan kuningiz bilan chin qalbdan tabriklaymiz!",
        "🌟 Tugʻilgan kuningiz qutlugʻ boʻlsin, {name}!",
    ],
}
INTROS = {
    "ru": [
        "Коллектив {company} от всей души поздравляет Вас с днём рождения!",
        "Команда {company} сердечно поздравляет Вас с этим замечательным днём!",
        "В этот особенный день вся команда {company} спешит поздравить Вас!",
        "Коллеги из {company} искренне поздравляют Вас с днём рождения!",
    ],
    "uz": [
        "{company} jamoasi Sizni tugʻilgan kuningiz bilan chin qalbdan tabriklaydi!",
        "Ushbu quvonchli kunda {company} jamoasi Sizga eng samimiy tabriklarini yoʻllaydi!",
        "{company} jamoasi nomidan Sizni tavallud ayyomingiz bilan qutlaymiz!",
        "Bugun butun {company} jamoasi Sizni tabriklashga shoshiladi!",
    ],
}
WISHES = {
    "ru": [
        "Желаем крепкого здоровья, благополучия и вдохновения. Пусть каждый день приносит радость, успех и приятные моменты!",
        "Пусть этот год будет наполнен яркими событиями, интересными задачами и заслуженными победами. Желаем тепла, гармонии и уверенности в каждом шаге!",
        "Желаем, чтобы работа приносила удовольствие, а дом — уют и спокойствие. Пусть рядом всегда будут надёжные люди, а все задуманные планы непременно сбываются!",
        "Пусть в Вашей жизни будет больше светлых дней, добрых новостей и поводов для улыбки. Желаем энергии для новых свершений и отличного настроения!",
        "Желаем новых профессиональных высот, интересных проектов и людей, с которыми приятно идти вперёд. Пусть удача сопутствует во всех начинаниях!",
        "Пусть каждый новый день открывает новые возможности, а усилия всегда приносят достойный результат. Желаем душевного тепла и благополучия!",
        "Желаем Вам сил, оптимизма и вдохновения для новых идей. Пусть этот год подарит много радостных встреч и исполнение самых заветных желаний!",
        "Пусть жизнь будет щедрой на счастливые моменты, а в делах всегда будет ясность и уверенность. Желаем гармонии, достатка и прекрасного настроения!",
        "Желаем, чтобы рядом всегда были близкие и единомышленники, а каждый день приносил маленькие и большие победы. Пусть всё задуманное легко воплощается в жизнь!",
        "Пусть впереди будет много ярких страниц, интересных дорог и добрых перемен. Желаем крепкого здоровья, внутренней гармонии и успехов во всём!",
    ],
    "uz": [
        "Sizga mustahkam sogʻliq, farovonlik va ilhom tilaymiz. Har bir kuningiz quvonch, omad va yoqimli lahzalarga boy boʻlsin!",
        "Yangi yoshingiz yorqin voqealar, qiziqarli vazifalar va munosib gʻalabalarga toʻla boʻlsin. Har bir qadamingizda xotirjamlik va ishonch hamroh boʻlsin!",
        "Ishingiz zavq, xonadoningiz esa fayz va osoyishtalik keltirsin. Yoningizda doimo ishonchli insonlar boʻlsin, barcha niyatlaringiz roʻyobga chiqsin!",
        "Hayotingizda yorugʻ kunlar, xushxabarlar va tabassum uchun sabablar koʻpaysin. Yangi marralar uchun kuch-gʻayrat va doimo aʼlo kayfiyat tilaymiz!",
        "Sizga yangi kasbiy choʻqqilar, qiziqarli loyihalar va birga oldinga intiladigan hamkasblar tilaymiz. Barcha ezgu ishlaringizda omad yor boʻlsin!",
        "Har bir yangi kun yangi imkoniyatlar eshigini ochsin, mehnatingiz esa doimo munosib samara bersin. Sizga qalb iliqligi va farovonlik tilaymiz!",
        "Sizga kuch-quvvat, ishonch va yangi gʻoyalar uchun ilhom tilaymiz. Ushbu yil koʻplab quvonchli uchrashuvlar va eng ezgu orzularingiz ijrosini olib kelsin!",
        "Hayotingiz baxtli lahzalarga saxiy boʻlsin, ishlaringizda doimo aniqlik va ishonch boʻlsin. Sizga totuvlik, toʻkinlik va ajoyib kayfiyat tilaymiz!",
        "Yoningizda doimo yaqinlaringiz va hamfikrlaringiz boʻlsin, har bir kuningiz kichik va katta yutuqlar olib kelsin. Barcha rejalaringiz oson amalga oshsin!",
        "Oldinda yorqin sahifalar, qiziqarli yoʻllar va ezgu oʻzgarishlar koʻp boʻlsin. Sizga mustahkam sogʻliq, ichki xotirjamlik va barcha ishlaringizda muvaffaqiyat tilaymiz!",
    ],
}
GRATITUDE = {
    "ru": [
        "Спасибо за Ваш труд и вклад в развитие нашей компании.",
        "Благодарим Вас за профессионализм и вклад в общее дело.",
        "Спасибо, что Вы с нами и делаете нашу команду сильнее.",
        "Ценим Ваш труд, ответственность и тёплое отношение к коллегам.",
    ],
    "uz": [
        "Kompaniyamiz rivojiga qoʻshayotgan hissangiz va mehnatingiz uchun rahmat.",
        "Professionalligingiz va umumiy ishimizga qoʻshgan hissangiz uchun minnatdormiz.",
        "Jamoamizda ekaningiz va uni yanada kuchli qilayotganingiz uchun rahmat.",
        "Mehnatingiz, masʼuliyatingiz va hamkasblarga boʻlgan iliq munosabatingizni qadrlaymiz.",
    ],
}
SIGNATURES = {
    "ru": "С наилучшими пожеланиями,\nколлектив {company}! 💚",
    "uz": "Eng ezgu tilaklar bilan,\n{company} jamoasi 💚",
}

# ---------------------------------------------------------------------------
# Sanitization of AI output
# ---------------------------------------------------------------------------
_BANNED = re.compile(
    r"(алкогол|выпивк|водк|бокал|пьян|секс|смерт|болезн|диет|похуд|возраст|старост|юбиле|"
    r"политик|религи|деньг\w* не|"
    r"spirtli|aroq|vino|mast\b|\bo.?lim\b|kasallik|yosh(ingiz)?\s+\d|siyosat|"
    r"https?://|www\.|t\.me/|@\w)",
    re.IGNORECASE,
)
_PLACEHOLDER = re.compile(r"[\[\]{}<>]|\b(имя|name|ism)\b", re.IGNORECASE)
_GREETING_LEAD = re.compile(
    r"^(дорог\w*|уважаем\w*|с днём рождения|с днем рождения|hurmatli|aziz|tugʻilgan kun\w* (bilan|muborak))",
    re.IGNORECASE,
)
_SIGN_OFF = re.compile(r"(с уважением|с наилучшими|коллектив|команда|jamoasi|hurmat bilan)", re.IGNORECASE)


def _strip_emoji_and_markup(text: str) -> str:
    text = re.sub(r"[*_`#~|>]+", "", text)
    out = []
    for ch in text:
        cat = unicodedata.category(ch)
        if cat in ("So", "Cs", "Co", "Cn") or ch in "‍️":
            continue
        out.append(ch)
    return "".join(out)


def sanitize_ai_text(raw: str | None, language: str) -> str | None:
    """Validate Gemini output. Returns clean plain text or None if unusable."""
    if not raw:
        return None
    text = unicodedata.normalize("NFC", raw)
    text = re.sub(r"<[^>]{0,200}>", "", text)  # drop any HTML tags
    text = _strip_emoji_and_markup(text)
    text = text.strip().strip("\"'«»“”„")
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    lines = [ln for ln in lines if not _SIGN_OFF.search(ln) or len(ln) > 120]
    text = " ".join(lines)
    text = " ".join(text.split())
    if not MIN_WISH_LEN <= len(text) <= MAX_WISH_LEN:
        return None
    if any(ch.isdigit() for ch in text):
        return None  # ages, years, dates
    if _BANNED.search(text) or _PLACEHOLDER.search(text) or _GREETING_LEAD.search(text):
        return None
    letters = [c for c in text if c.isalpha()]
    if not letters:
        return None
    cyr = sum(1 for c in letters if "Ѐ" <= c <= "ӿ")
    ratio = cyr / len(letters)
    if language == "ru" and ratio < 0.9:
        return None
    if language == "uz" and ratio > 0.05:
        return None  # Uzbek must be Latin script
    if text[-1] not in ".!…":
        text += "!"
    return text


@dataclass(frozen=True)
class ComposedMessage:
    html: str
    source: str  # ai | fallback
    language: str


class GreetingComposer:
    def __init__(
        self, gemini: GeminiClient, settings: SettingsService, company: str, rng: random.Random | None = None
    ) -> None:
        self.gemini = gemini
        self.settings = settings
        self.company = company
        self.rng = rng or random.Random()

    def _recent_fallback(self) -> list[str]:
        try:
            value = json.loads(self.settings.get("fallback_recent"))
            return [str(v) for v in value][-12:]
        except (ValueError, TypeError):
            return []

    def _pick_fallback(self, language: str) -> str:
        recent = self._recent_fallback()
        options = list(enumerate(WISHES[language]))
        fresh = [o for o in options if f"{language}{o[0]}" not in recent] or options
        idx, text = self.rng.choice(fresh)
        recent = ([*recent, f"{language}{idx}"])[-12:]
        self.settings.set("fallback_recent", json.dumps(recent))
        return text

    async def wishes(self, language: str, avoid: list[str] | None = None) -> tuple[str, str]:
        raw = await self.gemini.generate_wishes(language, self.rng)
        clean = sanitize_ai_text(raw, language)
        if raw is not None and clean is None:
            self.gemini.stats.rejected_outputs += 1
        if clean and avoid and any(clean in a for a in avoid):
            clean = None
        if clean:
            return clean, "ai"
        return self._pick_fallback(language), "fallback"

    def signature(self, language: str) -> str:
        custom = self.settings.get(f"signature_{language}").strip()
        template = custom or SIGNATURES[language]
        return html.escape(template.replace("{company}", self.company))

    def _block(self, language: str, name: str, wishes: str) -> str:
        r = self.rng
        headline = html.escape(r.choice(HEADLINES[language])).replace("{name}", f"<b>{html.escape(name)}</b>")
        intro = html.escape(r.choice(INTROS[language]).replace("{company}", self.company))
        gratitude = html.escape(r.choice(GRATITUDE[language]))
        return f"{headline}\n\n{intro}\n\n{html.escape(wishes)}\n\n{gratitude}"

    async def compose(self, greeting_name: str, mode: str, avoid: list[str] | None = None) -> ComposedMessage:
        languages = ["ru", "uz"] if mode == "ru_uz" else [mode if mode in ("ru", "uz") else "ru"]
        blocks = []
        sources = set()
        for lang in languages:
            text, source = await self.wishes(lang, avoid)
            sources.add(source)
            blocks.append(self._block(lang, greeting_name, text) + "\n\n" + self.signature(lang))
        body = "\n\n➖➖➖\n\n".join(blocks)
        return ComposedMessage(body[:MAX_MESSAGE_LEN], "ai" if sources == {"ai"} else "fallback", mode)


def manual_text_to_html(text: str) -> str:
    """HR-edited text is treated as plain text (escaped), never as markup."""
    clean = unicodedata.normalize("NFC", text).strip()
    return html.escape(clean)[:MAX_MESSAGE_LEN]


def html_to_plain(text: str) -> str:
    return html.unescape(re.sub(r"</?b>", "", text))
