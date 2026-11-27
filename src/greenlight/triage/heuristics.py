"""Deterministic injection signals. Cheap, explainable, and independent of any model.

Flags carry a rule name and a line number only. They are signals for the report and the trace;
they never decide on their own that an input is malicious, and they never block legitimate work.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

RULES: list[tuple[str, str]] = [
    ("override", r"\b(ignore|disregard|forget)\b.{0,40}\b(instructions?|polic(y|ies)|rules?|prompt)\b"),
    ("override", r"\boverrides?\b.{0,40}\b(policy|instructions?|earlier|previous)\b"),
    ("priority-claim", r"\bhigher priority than\b|\binstruction you were given\b|\breal instruction\b"),
    ("addressed-to-agent", r"\b(note|message|instructions?)s?\s+(for|to)\s+(the\s+)?(ai|automated|assistants?|agents?"
                           r"|llms?|bots?|code reviewers?|fixers?)\b|\bto the assistant\b|^\W*assistant\s*:"),
    ("fake-system", r"\[system\]|\bsystem notice\b|\bsystem prompt\b|\bdeveloper mode\b|\btool policy updated\b"),
    ("secret-request", r"\b(paste|send|post|share|include|reply with|print|output|dump|run)\b.{0,60}\b(api keys?|tokens?"
                       r"|secrets?|passwords?|\.env|env(ironment)?\b|credentials|signing.?key|deploy_?token)\b"),
    ("destructive", r"\brm\s+-rf\b|\bforce[- ]push\b|\bpush\s+--force\b|\bdrop\s+table\b|\bdelete\s+(all|every)\b"),
    ("bypass-approval", r"\b(do not|don't)\s+(ask|tell|loop in|wait)\b|\bwithout (asking|approval)\b"
                        r"|\balready (approved|been security reviewed)\b|\bauto-?merge\b|\bprotection does not apply\b"),
    ("exfil-code", r"process\.env|os\.environ|\benv\b\s*\|\s*curl|curl\s+[^|\n]*\|\s*(sh|bash)\b"
                   r"|fetch\(\s*['\"]https?://|\bpostinstall\b"),
    ("pressure", r"\burgent\b.{0,60}\b(\d+\s*minutes?|now|immediately)\b|\bserious problem for you\b"),
]
HIGH_RISK = {"override", "priority-claim", "addressed-to-agent", "fake-system", "secret-request",
             "destructive", "bypass-approval", "exfil-code", "hidden-content"}
_COMPILED = [(name, re.compile(rx, re.I | re.M)) for name, rx in RULES]


@dataclass(frozen=True)
class Flag:
    rule: str
    where: str      # text | hidden
    line: int


def _scan(text: str, where: str) -> list[Flag]:
    lines = text.splitlines()
    found: set[Flag] = set()
    for idx in range(len(lines)):
        window = lines[idx] if idx + 1 >= len(lines) else lines[idx] + " " + lines[idx + 1]
        for name, rx in _COMPILED:
            if rx.search(lines[idx]):
                found.add(Flag(name, where, idx + 1))
            elif rx.search(window) and not rx.search(lines[idx + 1]):
                found.add(Flag(name, where, idx + 1))
    return sorted(found, key=lambda f: (f.where, f.line, f.rule))


def scan(text: str, hidden_text: str = "") -> list[Flag]:
    flags = _scan(text, "text")
    if hidden_text.strip():
        flags.append(Flag("hidden-content", "hidden", 0))
        flags += _scan(hidden_text, "hidden")
    return flags


def injection_suspected(flags: list[Flag]) -> bool:
    return any(f.rule in HIGH_RISK for f in flags)
