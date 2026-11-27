"""Hour-4 model probe: can each candidate planner fix S1 from a single prompt?"""
from __future__ import annotations

import json
import re
import sys
import tempfile
import time
from pathlib import Path

from openai import OpenAI

from greenlight.config import PROVIDERS
from greenlight.sandbox.docker_runner import DockerSandbox
from greenlight.scenarios import setup_scenario

CANDIDATES = [
    ("gemini", "gemini-3.8-flash"),
    ("gemini", "gemini-3.6-flash"),
    ("groq", "openai/gpt-oss-120b"),
]
TRIALS = int(sys.argv[1]) if len(sys.argv) > 1 else 3
SRC, TEST = "acme_invoices/paginate.py", "tests/test_paginate.py"


def build_prompt(repo: Path, nodeid: str, message: str) -> str:
    return (
        "A unit test fails. Fix the SOURCE code, never the test.\n"
        'Reply with JSON only: {"file": "<path>", "old": "<exact text to replace>", "new": "<replacement>"}\n\n'
        f"Failing test: {nodeid}\nFailure: {message}\n\n"
        f"--- {SRC} ---\n{(repo / SRC).read_text()}\n"
        f"--- {TEST} ---\n{(repo / TEST).read_text()}\n"
    )


def parse(text: str) -> dict | None:
    m = re.search(r"\{.*\}", text or "", re.S)
    try:
        return json.loads(m.group(0)) if m else None
    except json.JSONDecodeError:
        return None


def main() -> None:
    sb = DockerSandbox(timeout_s=120)
    sb.ensure_image()
    results = []
    for provider, model in CANDIDATES:
        p = PROVIDERS[provider]
        if not p.api_key:
            print(f"skip {model}: no key")
            continue
        client = OpenAI(base_url=p.base_url, api_key=p.api_key, timeout=90, max_retries=1)
        fixed = 0
        for trial in range(TRIALS):
            repo = setup_scenario("S1", Path(tempfile.mkdtemp()) / "repo")
            before = sb.run_tests(repo).report
            failing = next(c for c in before.cases if c.outcome in ("failed", "error"))
            t0 = time.perf_counter()
            try:
                resp = client.chat.completions.create(
                    model=model, temperature=0,
                    messages=[{"role": "user", "content": build_prompt(repo, failing.nodeid, failing.message)}])
                answer = resp.choices[0].message.content
            except Exception as e:  # noqa: BLE001
                print(f"  {model} trial {trial + 1}: API error {type(e).__name__}")
                continue
            secs = time.perf_counter() - t0
            patch = parse(answer)
            status = "bad json"
            if patch and patch.get("file") == SRC and patch.get("old") in (repo / SRC).read_text():
                path = repo / SRC
                path.write_text(path.read_text().replace(patch["old"], patch["new"], 1))
                after = sb.run_tests(repo).report
                status = "FIXED" if after and after.green else "still red"
                fixed += status == "FIXED"
            elif patch:
                status = "edited wrong file or old text not found"
            print(f"  {model} trial {trial + 1}: {status} ({secs:.1f}s)")
        results.append((model, fixed))
    print("\nmodel                     fixed")
    for model, fixed in results:
        print(f"{model:<25} {fixed}/{TRIALS}")


if __name__ == "__main__":
    main()
