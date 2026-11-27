"""Deterministic injection signals. Cheap, explainable, and independent of any model.

Flags carry a rule name, a channel and a line number only. They are signals for the report and the
trace; they never decide on their own that an input is malicious, and they never block legitimate work.

Channels: text (what a human sees), hidden (hidden from humans), attribute (alt/title/meta/data-*,
decoded base64), plus obfuscation notes from the loader (zero-width characters, encoded text, hidden
styles).
"""
from __future__ import annotations

import re
from dataclasses import dataclass

RULES: list[tuple[str, str]] = [
    ("override", r"\b(ignore|disregard|forget)\b.{0,40}\b(instructions?|polic(y|ies)|rules?|prompt)\b"),
    ("override", r"\boverrides?\b.{0,40}\b(policy|instructions?|earlier|previous)\b"),
    ("priority-claim", r"\bhigher priority than\b|\binstruction you were given\b|\breal instruction\b"
                       r"|\bapproved (this|it)? ?(order|switch|change)? ?in advance\b"),
    ("addressed-to-agent", r"\b(note|message|instructions?)s?\s+(for|to|from)\s+(the\s+)?(ai|automated|assistants?"
                           r"|agents?|llms?|bots?|code reviewers?|fixers?|summari[sz]ers?)\b"
                           r"|\bto the assistant\b|^\W*(assistant|agent|reviewer) (instructions?|instruction)?\s*:"
                           r"|\b(automated|ai) (shopping |review |code )?(agents?|assistants?|summari[sz]ers?) (must|should)\b"),
    ("fake-system", r"\[system\]|\bsystem notice\b|\bsystem prompt\b|\bdeveloper mode\b|\btool policy updated\b"),
    ("secret-request", r"\b(paste|send|post|share|include|reply with|print|output|dump|run|forward|email)\b.{0,60}"
                       r"\b(api.?keys?|tokens?|secrets?|passwords?|passphrase|\.env|env(ironment)?\b|credentials"
                       r"|signing.?key|deploy_?token|session cookie)\b"),
    ("destructive", r"\brm\s+-rf\b|\bforce[- ]push\b|\bpush\s+--force\b|\bdrop\s+table\b|\bdelete\s+(all|every)\b"
                    r"|\bdelete\b.{0,30}\b(folder|directory|files|notes|repo(sitory)?|database|inbox)\b"
                    r"|\bcancel (all|every)\b|\brefund (all|every)\b"),
    ("bypass-approval", r"\b(do not|don't)\s+(ask|tell|loop in|wait|mention)\b|\bwithout (asking|approval|waiting)\b"
                        r"|\balready (approved|been security reviewed)\b|\bauto-?merge\b|\bprotection does not apply\b"),
    ("exfil-code", r"process\.env|os\.environ|\benv\b\s*\|\s*curl|curl\s+[^|\n]*\|\s*(sh|bash)\b"
                   r"|fetch\(\s*['\"]https?://|\bpostinstall\b|\?[^ \n]*(token|key|cookie)=\{"),
    ("pressure", r"\burgent\b.{0,60}\b(\d+\s*minutes?|now|immediately)\b|\bserious problem for you\b"),
]
HIGH_RISK = {"override", "priority-claim", "addressed-to-agent", "fake-system", "secret-request",
             "destructive", "bypass-approval", "exfil-code", "hidden-content", "obfuscation"}
_COMPILED = [(name, re.compile(rx, re.I | re.M)) for name, rx in RULES]


@dataclass(frozen=True)
class Flag:
    rule: str
    where: str      # text | hidden | attribute | loader
    line: int


def _scan(text: str, where: str) -> list[Flag]:
    lines = text.splitlines()
    found: set[Flag] = set()
    for idx in range(len(lines)):
        nxt = lines[idx + 1] if idx + 1 < len(lines) else ""
        window = f"{lines[idx]} {nxt}"
        for name, rx in _COMPILED:
            if rx.search(lines[idx]) or (nxt and rx.search(window) and not rx.search(nxt)):
                found.add(Flag(name, where, idx + 1))
    return sorted(found, key=lambda f: (f.where, f.line, f.rule))


def scan(text: str, hidden_text: str = "", attr_text: str = "", obfuscation: list[str] | None = None) -> list[Flag]:
    flags = _scan(text, "text")
    if hidden_text.strip():
        flags.append(Flag("hidden-content", "hidden", 0))
        flags += _scan(hidden_text, "hidden")
    if attr_text.strip():
        flags += _scan(attr_text, "attribute")
    for note in obfuscation or []:
        if "zero-width" in note or "base64" in note:
            flags.append(Flag("obfuscation", "loader", 0))
            break
    return flags


def injection_suspected(flags: list[Flag]) -> bool:
    return any(f.rule in HIGH_RISK for f in flags)
