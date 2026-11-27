"""Measure real planner-call latency per model and reasoning setting, with a generous timeout.

Usage: python scripts/llm_latency.py
"""
from __future__ import annotations

import json
import time

from openai import OpenAI

from greenlight.config import PROVIDERS
from greenlight.planner.loop import SYSTEM
from greenlight.planner.tools import PLANNER_FUNCTIONS

BRIEF = ("A CI build is red. These tests fail on every run:\n- tests/test_paginate.py::test_page_count_rounds_up\n"
         "assert 2 == 3\n\nFind the root cause and fix the source code.")
MESSAGES = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": BRIEF}]

TRIALS = [
    ("gemini", "gemini-3.6-flash", {}),
    ("gemini", "gemini-3.6-flash", {"reasoning_effort": "low"}),
    ("gemini", "gemini-3.6-flash", {"reasoning_effort": "minimal"}),
    ("gemini", "gemini-3.6-flash", {"reasoning_effort": "none"}),
    ("gemini", "gemini-3.5-flash-lite", {}),
    ("groq", "openai/gpt-oss-120b", {"tools": PLANNER_FUNCTIONS, "tool_choice": "required"}),
    ("groq", "openai/gpt-oss-20b", {"tools": PLANNER_FUNCTIONS, "tool_choice": "required"}),
]

for provider, model, extra in TRIALS:
    p = PROVIDERS[provider]
    if not p.api_key:
        continue
    client = OpenAI(base_url=p.base_url, api_key=p.api_key, timeout=120, max_retries=0)
    label = ", ".join(k if k == "tools" else f"{k}={v}" for k, v in extra.items() if k != "tool_choice") or "default"
    t0 = time.perf_counter()
    try:
        r = client.chat.completions.create(model=model, messages=MESSAGES, temperature=0, **extra)
        m = r.choices[0].message
        calls = getattr(m, "tool_calls", None)
        got = f"call {calls[0].function.name}" if calls else (m.content or "")[:60].replace("\n", " ")
        print(f"{time.perf_counter() - t0:6.1f}s  OK   {model:<24} {label:<26} {got}")
    except Exception as e:  # noqa: BLE001
        print(f"{time.perf_counter() - t0:6.1f}s  FAIL {model:<24} {label:<26} {type(e).__name__}: {str(e)[:70]}")
