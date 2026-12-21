"""Indian phone normalization to E.164.

Ported from ai-voice-agent (MIT), src/lib/phone.js. Two deliberate changes:
- A number without "+" is accepted only if it is clearly Indian. The original
  treated any 11-15 digit string as international, so a typo such as an extra
  trailing zero became a dialable foreign number.
- "+91" numbers must have exactly ten national digits.
"""

import re

_FORMATTING = re.compile(r"[\s\-().]")


def normalize_phone(raw: str | None) -> str | None:
    """Return the E.164 form, or None if the input cannot be trusted."""
    if not raw:
        return None
    s = _FORMATTING.sub("", str(raw).strip())
    if not s:
        return None

    if s.startswith("+"):
        digits = s[1:]
        if not re.fullmatch(r"[1-9][0-9]{6,14}", digits):
            return None
        if digits.startswith("91") and not re.fullmatch(r"91[1-9][0-9]{9}", digits):
            return None
        return s

    if s.startswith("0"):
        s = s[1:]
    if re.fullmatch(r"91[6-9][0-9]{9}", s):
        return "+" + s
    if re.fullmatch(r"[6-9][0-9]{9}", s):
        return "+91" + s
    return None
