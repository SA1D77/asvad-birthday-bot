"""Employee name normalization and validation.

Names may be written in Cyrillic or Uzbek Latin and contain apostrophe
variants (o‘, g‘, oʻ, g', ʼ). Names are never matched to Telegram display
names; normalization is only used for import de-duplication.
"""

from __future__ import annotations

import re
import unicodedata

_APOSTROPHES = "'`´‘’ʻʼʹ′＇"
_APOS_RE = re.compile(f"[{re.escape(_APOSTROPHES)}]")
_ALLOWED_RE = re.compile(r"^[^\W\d_]+(?:[ \-.'][^\W\d_]*)*\.?$")
MAX_NAME_LEN = 120


class NameError_(ValueError):
    pass


def clean_whitespace(value: object) -> str:
    text = unicodedata.normalize("NFC", str(value if value is not None else ""))
    text = text.replace("\u00a0", " ").replace("\u200b", "")
    return " ".join(text.split())


def _smart_case_word(word: str) -> str:
    parts = re.split(r"(-)", word)
    out = []
    for part in parts:
        if part == "-" or not part:
            out.append(part)
        else:
            out.append(part[0].upper() + part[1:].lower())
    return "".join(out)


def normalize_display_name(raw: object) -> str:
    """Collapse whitespace, unify apostrophes, fix ALL-CAPS/all-lower names."""
    name = clean_whitespace(raw)
    name = _APOS_RE.sub("ʻ", name)
    name = name.strip(" .,;")
    letters = [c for c in name if c.isalpha()]
    if letters and (all(c.isupper() for c in letters) or all(c.islower() for c in letters)):
        name = " ".join(_smart_case_word(w) for w in name.split(" "))
    return name


def name_key(name: str) -> str:
    """Case/apostrophe-insensitive identity key used for duplicate detection."""
    text = clean_whitespace(name).casefold().replace("ё", "е")
    text = _APOS_RE.sub("'", text)
    text = re.sub(r"[^\w' -]", "", text)
    text = text.replace("-", " ")
    return " ".join(text.split())


def validate_name(name: str) -> str | None:
    """Return an error code, or None if the name is acceptable."""
    if not name:
        return "name_empty"
    if len(name) > MAX_NAME_LEN:
        return "name_too_long"
    if any(ch.isdigit() for ch in name):
        return "name_has_digits"
    probe = _APOS_RE.sub("'", name)
    if not _ALLOWED_RE.match(probe):
        return "name_bad_chars"
    if sum(1 for c in name if c.isalpha()) < 2:
        return "name_too_short"
    return None


def derive_greeting_name(full_name: str) -> str:
    """Default greeting name: the given name in "Surname Name Patronymic" order.

    HR can override it per employee. Display names are never used to identify
    people; this is only the text inserted into the congratulation.
    """
    words = full_name.split()
    if len(words) >= 2:
        return words[1]
    return words[0] if words else full_name
