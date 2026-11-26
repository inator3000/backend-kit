"""A browser's User-Agent read as the words a sessions list shows.

``parse_user_agent`` names the browser, the operating system and the kind of
device ("Firefox", "Linux", "desktop") for the common browsers, with no
database and no dependency. It is a label for a person looking at their own
sessions, not a security decision: a User-Agent is whatever the client sends.
Anything it does not recognise (a script, ``curl``) is ``None`` throughout.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

DeviceKind = Literal["desktop", "mobile", "tablet"]

# Longest User-Agent kept with a session; real browsers send 100-300 bytes.
USER_AGENT_MAX_LENGTH = 512

# Order matters: Edge, Opera and Samsung Internet also say "Chrome", Chrome
# on iOS says "Safari", so the more specific token comes first.
_BROWSERS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("Edge", re.compile(r"\b(?:Edg|EdgA|EdgiOS|Edge)/")),
    ("Opera", re.compile(r"\b(?:OPR|OPT|Opera)/")),
    ("Samsung Internet", re.compile(r"\bSamsungBrowser/")),
    ("Vivaldi", re.compile(r"\bVivaldi/")),
    ("Yandex", re.compile(r"\bYaBrowser/")),
    ("Firefox", re.compile(r"\b(?:Firefox|FxiOS)/")),
    ("Chrome", re.compile(r"\b(?:Chrome|CriOS|Chromium)/")),
    ("Safari", re.compile(r"\bVersion/[\d.]+.*\bSafari/")),
)


@dataclass(frozen=True)
class UserAgentInfo:
    """What a User-Agent says: each part ``None`` when it does not say."""

    browser: str | None = None
    os: str | None = None
    device: DeviceKind | None = None


def _operating_system(user_agent: str) -> str | None:
    if "iPad" in user_agent:
        return "iPadOS"
    if "iPhone" in user_agent or "iPod" in user_agent:
        return "iOS"
    if "Android" in user_agent:
        return "Android"
    if "CrOS" in user_agent:
        return "ChromeOS"
    if "Windows" in user_agent:
        return "Windows"
    if "Macintosh" in user_agent or "Mac OS X" in user_agent:
        return "macOS"
    if "Linux" in user_agent or "X11" in user_agent:
        return "Linux"
    return None


def _device(user_agent: str, os: str | None) -> DeviceKind | None:
    if os is None:
        return None
    if os == "iPadOS" or "Tablet" in user_agent:
        return "tablet"
    if os == "Android":
        # Android phones say "Mobile"; tablets leave it out.
        return "mobile" if "Mobile" in user_agent else "tablet"
    if os == "iOS" or "Mobi" in user_agent:
        return "mobile"
    return "desktop"


def parse_user_agent(user_agent: str | None) -> UserAgentInfo:
    """Read ``user_agent`` as browser, operating system and device kind."""

    if not user_agent or not user_agent.startswith("Mozilla/"):
        return UserAgentInfo()
    os = _operating_system(user_agent)
    browser = next(
        (name for name, pattern in _BROWSERS if pattern.search(user_agent)), None
    )
    return UserAgentInfo(browser=browser, os=os, device=_device(user_agent, os))
