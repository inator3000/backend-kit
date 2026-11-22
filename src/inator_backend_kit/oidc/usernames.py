"""Usernames for accounts made by single sign-on.

The provider's ``preferred_username`` (else the local part of its e-mail) is
turned into a name the kit accepts (``USERNAME_PATTERN``: lowercase
``a-z0-9._-``, starting and ending with a letter or digit, at most
``USERNAME_MAX_LENGTH`` characters):

1. Cyrillic is written in Latin letters by Ukraine's national
   transliteration (Cabinet of Ministers resolution No. 55 of 2010): є, ї, й,
   ю, я are ye, yi, y, yu, ya at the start of a word and ie, i, i, iu, ia
   elsewhere, "зг" is "zgh", ь and the apostrophe are dropped. The Russian
   letters it lacks follow the same idea: ё is yo/io, ы is y, э is e, ъ is
   dropped.
2. Accents come off other Latin letters (é is e); whitespace becomes ``-``;
   anything else outside ``a-z0-9._-`` (emoji, punctuation) is dropped.
3. Leading and trailing ``.``, ``_`` and ``-`` go, and the name is cut to
   the maximum length.

A taken name gets ``-2``, ``-3``… (cut so the whole still fits); a name
with fewer than two characters left becomes ``user-<6 hex>``.
"""

from __future__ import annotations

import re
import secrets
import unicodedata

from .._auth_models import USERNAME_MAX_LENGTH, USERNAME_MIN_LENGTH, USERNAME_PATTERN

# Letters written the same wherever they stand in a word.
_LETTERS = {
    "а": "a", "б": "b", "в": "v", "г": "h", "ґ": "g", "д": "d", "е": "e",
    "ж": "zh", "з": "z", "и": "y", "і": "i", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "kh", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "shch",
    "ь": "", "ы": "y", "э": "e", "ъ": "",
}
# (start of a word, elsewhere)
_INITIAL_OR_NOT = {
    "є": ("ye", "ie"), "ї": ("yi", "i"), "й": ("y", "i"), "ю": ("yu", "iu"),
    "я": ("ya", "ia"), "ё": ("yo", "io"),
}
# The apostrophe in Ukrainian words (м'ята): dropped, and the word goes on.
_APOSTROPHES = "'’ʼ`´"
_COLLISION_SUFFIXES = range(2, 50)
_FALLBACK_PREFIX = "user-"


def _is_letter(ch: str) -> bool:
    return ch.isalpha() or unicodedata.category(ch) == "Mn"


def transliterate(text: str) -> str:
    """``text`` with its Cyrillic letters in Latin (lowercased)."""

    text = unicodedata.normalize("NFC", text).lower()
    text = "".join(ch for ch in text if ch not in _APOSTROPHES)
    out: list[str] = []
    for i, ch in enumerate(text):
        if ch in _INITIAL_OR_NOT:
            initial = i == 0 or not _is_letter(text[i - 1])
            out.append(_INITIAL_OR_NOT[ch][0 if initial else 1])
        elif ch == "г" and i > 0 and text[i - 1] == "з":
            out.append("gh")
        else:
            out.append(_LETTERS.get(ch, ch))
    return "".join(out)


def normalized_username(raw: str) -> str:
    """``raw`` as a kit username, possibly too short (see the module doc)."""

    latin = unicodedata.normalize("NFKD", transliterate(raw))
    latin = "".join(ch for ch in latin if not unicodedata.combining(ch)).lower()
    kept = re.sub(r"[^a-z0-9._\-\s]+", "", latin)
    kept = re.sub(r"\s+", "-", kept.strip())
    return _trim(kept[:USERNAME_MAX_LENGTH])


def _trim(name: str) -> str:
    return re.sub(r"^[._-]+|[._-]+$", "", name)


def _valid(name: str) -> bool:
    return (
        USERNAME_MIN_LENGTH <= len(name) <= USERNAME_MAX_LENGTH
        and re.fullmatch(USERNAME_PATTERN, name) is not None
    )


def username_candidates(preferred_username: str | None, email: str | None) -> list[str]:
    """Names to try for a new account, best first; the last ones are random."""

    raw = preferred_username or (email or "").split("@")[0]
    base = normalized_username(raw)
    candidates: list[str] = []
    if _valid(base):
        candidates.append(base)
        for n in _COLLISION_SUFFIXES:
            suffix = f"-{n}"
            candidate = _trim(base[: USERNAME_MAX_LENGTH - len(suffix)]) + suffix
            if _valid(candidate):
                candidates.append(candidate)
    candidates.extend(f"{_FALLBACK_PREFIX}{secrets.token_hex(3)}" for _ in range(3))
    return candidates
