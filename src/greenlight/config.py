"""Central config: providers, models, mode. Values come from .env with safe defaults."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[2]
load_dotenv(ROOT / ".env")


@dataclass(frozen=True)
class Provider:
    name: str
    base_url: str
    key_env: str
    model: str
    required: bool = True

    @property
    def api_key(self) -> str | None:
        return os.getenv(self.key_env) or None


PROVIDERS: dict[str, Provider] = {
    "gemini": Provider(
        "gemini",
        "https://generativelanguage.googleapis.com/v1beta/openai/",
        "GEMINI_API_KEY",
        os.getenv("GREENLIGHT_PLANNER_MODEL", "gemini-3.6-flash"),
    ),
    "groq": Provider(
        "groq",
        "https://api.groq.com/openai/v1",
        "GROQ_API_KEY",
        os.getenv("GREENLIGHT_READER_MODEL", "openai/gpt-oss-20b"),
    ),
    "runcrate": Provider(
        "runcrate",
        "https://api.runcrate.ai/v1",
        "RUNCRATE_API_KEY",
        os.getenv("GREENLIGHT_RUNCRATE_MODEL", "deepseek-ai/DeepSeek-V4.1-Flash"),
        required=False,
    ),
    "nim": Provider(
        "nim",
        "https://integrate.api.nvidia.com/v1",
        "NVIDIA_API_KEY",
        os.getenv("GREENLIGHT_NIM_MODEL", "nvidia/nemotron-3-ultra-550b-a55b"),
        required=False,
    ),
}

MODE = os.getenv("GREENLIGHT_MODE", "mock")
