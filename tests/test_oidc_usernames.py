"""Usernames for accounts made by single sign-on (Ukrainian national transliteration)."""

from __future__ import annotations

import re

import pytest

from inator_backend_kit._auth_models import USERNAME_MAX_LENGTH, USERNAME_PATTERN
from inator_backend_kit.oidc import normalized_username, transliterate, username_candidates

FALLBACK = re.compile(r"user-[0-9a-f]{6}")


@pytest.mark.parametrize(
    ("cyrillic", "latin"),
    [
        # Examples from the 2010 resolution's own table.
        ("Алушта", "alushta"),
        ("Борщагівка", "borshchahivka"),
        ("Вінниця", "vinnytsia"),
        ("Гадяч", "hadiach"),
        ("Ґорґани", "gorgany"),
        ("Згурський", "zghurskyi"),
        ("Єнакієве", "yenakiieve"),
        ("Житомир", "zhytomyr"),
        ("Йосипівка", "yosypivka"),
        ("Стрий", "stryi"),
        ("Олексій", "oleksii"),
        ("Юрій", "yurii"),
        ("Яготин", "yahotyn"),
        ("Костянтин", "kostiantyn"),
        ("Їжакевич", "yizhakevych"),
        ("Кадиївка", "kadyivka"),
        ("Мар'їне", "marine"),
        ("Знам’янка", "znamianka"),
        ("Щербухи", "shcherbukhy"),
        ("Хотин", "khotyn"),
        ("Ставище", "stavyshche"),
    ],
)
def test_ukrainian_follows_the_national_transliteration(cyrillic, latin):
    assert transliterate(cyrillic) == latin


@pytest.mark.parametrize(
    ("russian", "latin"),
    [("Ёлка", "yolka"), ("Пётр", "piotr"), ("Мышь", "mysh"), ("Эра", "era"), ("Съезд", "sezd")],
)
def test_russian_letters_outside_ukrainian_are_written_sensibly(russian, latin):
    assert transliterate(russian) == latin


@pytest.mark.parametrize(
    ("preferred", "username"),
    [
        ("Оксана", "oksana"),
        ("Юлія Їжак", "yuliia-yizhak"),
        ("Misaka_Мікото.2", "misaka_mikoto.2"),
        ("Rei 🦀 Ayanami", "rei-ayanami"),
        ("🦀casey🦀", "casey"),
        ("-.Casey.-", "casey"),
        ("José Ñúñez", "jose-nunez"),
        ("  Шинджі   Ікарі  ", "shyndzhi-ikari"),
    ],
)
def test_a_preferred_username_becomes_a_valid_kit_username(preferred, username):
    assert normalized_username(preferred) == username
    assert username_candidates(preferred, None)[0] == username
    assert re.fullmatch(USERNAME_PATTERN, username)


def test_a_150_character_name_is_cut_to_the_maximum_and_still_valid():
    name = "Ярослава" * 19  # 152 letters, about 200 once in Latin
    candidates = username_candidates(name, None)
    assert len(candidates[0]) == USERNAME_MAX_LENGTH
    assert candidates[0].startswith("yaroslava")
    for candidate in candidates:
        assert len(candidate) <= USERNAME_MAX_LENGTH
        assert re.fullmatch(USERNAME_PATTERN, candidate), candidate


def test_a_cut_never_ends_on_a_separator():
    name = "a" * 63 + "-b"
    assert normalized_username(name) == "a" * 63


def test_a_taken_name_gets_a_number_that_fits():
    long = "x" * 80
    candidates = username_candidates(long, None)
    assert candidates[1] == "x" * 62 + "-2"
    assert candidates[2] == "x" * 62 + "-3"
    short = username_candidates("Оксана", None)
    assert short[:3] == ["oksana", "oksana-2", "oksana-3"]


@pytest.mark.parametrize("preferred", ["🦀🦀🦀", "", "!!!", "я"[:0] + "ь", "x"])
def test_nothing_usable_falls_back_to_a_random_name(preferred):
    candidates = username_candidates(preferred, None)
    assert candidates and all(FALLBACK.fullmatch(c) for c in candidates)


def test_the_email_local_part_is_used_without_a_preferred_username():
    assert username_candidates(None, "Rei.Ayanami@nerv.example")[0] == "rei.ayanami"
    assert FALLBACK.fullmatch(username_candidates(None, None)[0])
