"""Small helpers for removing credentials from user-visible diagnostics."""

from __future__ import annotations

import re
from typing import Any

SLICER_TOKEN_PATTERN = re.compile(r"eyJ[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")


def redact_message(message: Any, *secrets: str | None) -> str:
    """Return bounded diagnostic text with configured secrets removed."""
    result = str(message) or "Unknown error"
    result = SLICER_TOKEN_PATTERN.sub("<redacted>", result)
    for secret in secrets:
        if secret:
            result = result.replace(secret, "<redacted>")
    return result[:240]
