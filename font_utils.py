"""Desktop font parsing helpers used only by the compatibility Tk frontend."""

from __future__ import annotations

import re


def parse_cinnamon_font_spec(value: str) -> tuple[str, int] | None:
    """Parse Cinnamon's ``font-name`` value into a family and point size."""
    text = value.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "'\"":
        text = text[1:-1].strip()
    match = re.fullmatch(r"(.+?)\s+(\d+(?:\.\d+)?)", text)
    if not match:
        return None
    family = match.group(1).strip()
    if not family:
        return None
    size = int(float(match.group(2)) + 0.5)
    return family, max(6, size)
