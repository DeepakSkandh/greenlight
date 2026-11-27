"""Remove secrets from text and data before it is logged or sent anywhere."""
from __future__ import annotations

import os
import re
from typing import Any

SECRET_ENVS = ("GEMINI_API_KEY", "GROQ_API_KEY", "NVIDIA_API_KEY", "KEENABLE_API_KEY", "GITHUB_TOKEN")
REDACTED = "[REDACTED]"

_PATTERNS = [
    re.compile(r"AIza[0-9A-Za-z_\-]{20,}"),          # Google
    re.compile(r"gsk_[0-9A-Za-z]{20,}"),             # Groq
    re.compile(r"nvapi-[0-9A-Za-z_\-]{20,}"),        # NVIDIA
    re.compile(r"gh[pousr]_[0-9A-Za-z]{20,}"),       # GitHub tokens
    re.compile(r"github_pat_[0-9A-Za-z_]{20,}"),
    re.compile(r"sk-[0-9A-Za-z_\-]{20,}"),           # generic sk- keys
    re.compile(r"(?i)(api[_-]?key|secret|token|password)\s*[:=]\s*['\"]?[^\s'\"]{8,}"),
]


def _known_values() -> list[str]:
    return [v for k in SECRET_ENVS if (v := os.getenv(k)) and len(v) >= 8]


def scrub_text(text: str) -> str:
    for value in _known_values():
        text = text.replace(value, REDACTED)
    for pattern in _PATTERNS:
        text = pattern.sub(REDACTED, text)
    return text


def scrub(obj: Any) -> Any:
    """Recursively scrub strings inside dicts, lists and tuples."""
    if isinstance(obj, str):
        return scrub_text(obj)
    if isinstance(obj, dict):
        return {k: scrub(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [scrub(v) for v in obj]
    return obj


def contains_secret(text: str) -> bool:
    return scrub_text(text) != text
