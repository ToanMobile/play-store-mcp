"""Store-listing limits and checks (no API calls).

Every number is taken from Google's Play Console help, read on ``CHECKED_ON``:
text limits from "Create and set up your app" (answer 9859152), image
requirements and the short-description style rules from "Add preview assets"
(answer 9866151). A requirement the page does not state is left out, not guessed.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any

CHECKED_ON = "2026-12-07"
TEXT_SOURCE = "https://support.google.com/googleplay/android-developer/answer/9859152"
IMAGE_SOURCE = "https://support.google.com/googleplay/android-developer/answer/9866151"

TEXT_LIMITS = {"title": 30, "short_description": 80, "full_description": 4000}

_JPEG_OR_PNG24 = "JPEG or 24-bit PNG (no alpha)"
_MB = 1024 * 1024

# Keys are the Publisher API's imageType values.
IMAGE_SPECS: dict[str, dict[str, Any]] = {
    "icon": {
        "format": "32-bit PNG (with alpha)",
        "width": 512,
        "height": 512,
        "max_bytes": 1024 * 1024,
        "required": True,
    },
    "featureGraphic": {
        "format": _JPEG_OR_PNG24,
        "width": 1024,
        "height": 500,
        "required": True,
    },
    "phoneScreenshots": {
        "format": _JPEG_OR_PNG24,
        "min_side": 320,
        "max_side": 3840,
        "max_aspect_ratio": 2.3,
        "recommended_aspect_ratios": ["16:9", "9:16"],
        "max_bytes": 8 * _MB,
        "min_count": 2,
        "max_count": 8,
    },
    "sevenInchScreenshots": {
        "format": _JPEG_OR_PNG24,
        "min_side": 1080,
        "max_side": 7680,
        "max_aspect_ratio": 2.3,
        "recommended_aspect_ratios": ["16:9", "9:16"],
        "recommended_min_count": 4,
        "max_count": 8,
    },
    "tenInchScreenshots": {
        "format": _JPEG_OR_PNG24,
        "min_side": 1080,
        "max_side": 7680,
        "max_aspect_ratio": 2.3,
        "recommended_aspect_ratios": ["16:9", "9:16"],
        "recommended_min_count": 4,
        "max_count": 8,
    },
    "tvScreenshots": {
        "format": _JPEG_OR_PNG24,
        "min_side": 320,
        "max_side": 3840,
        "min_count": 1,
        "max_count": 8,
        "note": "At least one is required to publish an Android TV app.",
    },
    "wearScreenshots": {
        "format": _JPEG_OR_PNG24,
        "min_side": 384,
        "max_side": 3840,
        "aspect_ratio": "1:1",
        "min_count": 1,
        "max_count": 8,
    },
    "tvBanner": {
        "format": _JPEG_OR_PNG24,
        "width": 1280,
        "height": 720,
        "note": "Required to publish an Android TV app.",
    },
}


def image_specs() -> dict[str, Any]:
    """Image requirements per Publisher API imageType, with their source."""
    return {
        "image_types": IMAGE_SPECS,
        "note": (
            "At least two screenshots across device types are needed to publish. "
            "Sizes are in pixels. A limit that is not listed is not stated by Google."
        ),
        "source": IMAGE_SOURCE,
        "checked_on": CHECKED_ON,
    }


_REPEATED_PUNCTUATION_RE = re.compile(r"[!?*~$%^&+<>_\\-]{2,}|\.{4,}|…")


# Emoji parts and symbols outside Unicode category So: keycap, emoji variation
# selector, double punctuation emoji, arrows.
_SYMBOL_RE = re.compile(r"[\u20e3\ufe0f\u203c\u2049\u2190-\u21ff]")


def _style_warnings(short_description: str) -> list[str]:
    """Departures from Google's style rules for the short description."""
    warnings = []
    if short_description.splitlines() != [short_description]:
        warnings.append("short_description contains a line break")
    if any(unicodedata.category(ch) == "So" for ch in short_description) or _SYMBOL_RE.search(
        short_description
    ):
        warnings.append("short_description contains an emoji or symbol")
    if _REPEATED_PUNCTUATION_RE.search(short_description):
        warnings.append("short_description contains repeated punctuation")
    return warnings


def check_metadata(
    title: str | None, short_description: str | None, full_description: str | None
) -> dict[str, Any]:
    """Check the given listing fields against Google's published limits."""
    given = {
        "title": title,
        "short_description": short_description,
        "full_description": full_description,
    }
    fields = {name: text for name, text in given.items() if text is not None}
    errors: list[str] = []
    lengths: dict[str, dict[str, int]] = {}
    for name, text in fields.items():
        limit = TEXT_LIMITS[name]
        lengths[name] = {"length": len(text), "limit": limit, "remaining": limit - len(text)}
        if not text.strip():
            errors.append(f"{name} is empty")
        elif len(text) > limit:
            errors.append(f"{name} is {len(text)} characters; the limit is {limit}")
    if not fields:
        errors.append("Nothing to check: pass title, short_description or full_description")
    return {
        "valid": not errors,
        "errors": errors,
        "warnings": _style_warnings(short_description) if short_description else [],
        "lengths": lengths,
        "sources": [TEXT_SOURCE, IMAGE_SOURCE],
        "checked_on": CHECKED_ON,
    }


def locale_coverage(
    listings: list[dict[str, Any]], target_locales: list[str] | None
) -> dict[str, Any]:
    """Which locales have a listing, which targets are missing, which are incomplete."""
    present = {str(item["language"]): item for item in listings if item.get("language")}
    incomplete = {
        language: missing
        for language, item in sorted(present.items())
        if (missing := [name for name in TEXT_LIMITS if not (item.get(name) or "").strip()])
    }
    result: dict[str, Any] = {
        "present": sorted(present),
        "count": len(present),
        "incomplete": incomplete,
    }
    if target_locales is not None:
        # Language tags are case-insensitive: "en-us" names the en-US listing.
        have = {language.lower() for language in present}
        targets = {t.strip().lower(): t.strip() for t in target_locales if t.strip()}
        result["missing"] = sorted(tag for key, tag in targets.items() if key not in have)
        result["extra"] = sorted(tag for tag in present if tag.lower() not in targets)
    return result
