"""Shared daily-time picker for Telegram settings screens.

One component for Digest and Dream Mode: preset timed buttons for fast
picking, an "Enter time" button for manual entry, a regex parser for
natural time text ("daily 9pm", "9pm daily", "nightly 11", "9:30 AM",
"21:00", "every day at 9"), and clocked AM/PM display. Stored values
stay normalized ``"HH:MM"``.
"""
from __future__ import annotations

import re
from typing import Any, Optional

# Optional schedule words before or after the time, optional "at", hour,
# optional ":MM" minutes, optional meridiem. A dot is deliberately not a
# separator: "9.30" could be a decimal or a date, so it is rejected
# rather than guessed. Caps are enforced in parse_time_input: 1-12 with
# AM/PM, 0-23 without, minutes 0-59.
_SCHEDULE = r"(daily|nightly|every\s+day|each\s+day|every\s+night)"
_TIME_INPUT_RE = re.compile(
    rf"^(?:{_SCHEDULE}\s+)?"
    r"(?:at\s+)?"
    r"(\d{1,2})(?::(\d{2}))?\s*"
    r"(a\.?m\.?|p\.?m\.?)?"
    rf"(?:\s+{_SCHEDULE})?$",
    re.IGNORECASE,
)
_STORED_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")

DIGEST_PRESETS = ("06:00", "07:00", "08:00", "09:00",
                  "10:00", "12:00", "18:00", "21:00")
DREAM_PRESETS = ("22:00", "23:00", "00:00", "01:00",
                 "02:00", "03:00", "04:00", "05:00")


def parse_time_input(value: Any) -> Optional[str]:
    """Normalize natural time text to ``"HH:MM"``; None when invalid.

    A bare hour is 24-hour ("11" is 11:00), except with a nightly
    schedule word and no meridiem: "nightly 11" is 23:00, "nightly 12"
    is 00:00, and "nightly 3" stays 03:00 — evening hours read as PM,
    the small hours as AM. A daily schedule word never shifts the hour.
    """
    match = _TIME_INPUT_RE.match(" ".join(str(value or "").split()))
    if not match:
        return None
    schedule = " ".join((match.group(1) or match.group(5) or "").lower().split())
    if match.group(1) and match.group(5):
        return None  # schedule words on both sides: ambiguous, do not guess
    hour = int(match.group(2))
    minute = int(match.group(3) or 0)
    meridiem = (match.group(4) or "").replace(".", "").lower()
    if minute > 59:
        return None
    if meridiem:
        if not 1 <= hour <= 12:
            return None
        if meridiem == "am":
            hour = 0 if hour == 12 else hour
        else:
            hour = 12 if hour == 12 else hour + 12
    elif hour > 23:
        return None
    elif schedule in {"nightly", "every night"} and 7 <= hour <= 11:
        hour += 12
    elif schedule in {"nightly", "every night"} and hour == 12:
        hour = 0
    return f"{hour:02d}:{minute:02d}"


def format_clock_time(value: Any) -> str:
    """``"09:00"`` -> ``"9:00 AM"``; unparseable values pass through."""
    match = _STORED_RE.match(str(value or "").strip())
    if not match:
        return str(value or "")
    hour, minute = int(match.group(1)), match.group(2)
    suffix = "AM" if hour < 12 else "PM"
    return f"{hour % 12 or 12}:{minute} {suffix}"


def time_picker_rows(action_prefix: str, presets: tuple[str, ...],
                     current: Optional[str], *,
                     back_action: str, close_action: str) -> list:
    """Preset timed buttons (4 per row), Enter time, then Back | Close.

    ``action_prefix`` is the callback stem: presets fire
    ``<prefix>-time-set:HH:MM`` and manual entry ``<prefix>-enter-time``.
    The current time's preset is highlighted with the success style.
    """
    rows = []
    for offset in range(0, len(presets), 4):
        rows.append([
            (format_clock_time(preset),
             f"{action_prefix}-time-set:{preset}",
             "success" if preset == current else None)
            for preset in presets[offset:offset + 4]
        ])
    rows.append([("Enter time", f"{action_prefix}-enter-time", "primary")])
    rows.append([("‹ Back", back_action, "primary"),
                 ("Close", close_action, "danger")])
    return rows
