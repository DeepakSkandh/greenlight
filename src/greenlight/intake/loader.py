"""Turn any incoming file into a Report. Untrusted input: cap size, repair encoding, never execute anything.

Problems are described by row/line number and check name only, never by copying the offending value,
so nothing from the input can leak through a problem description.
"""
from __future__ import annotations

import email
import hashlib
import json
import re
from dataclasses import dataclass, field
from email import policy
from pathlib import Path
from typing import Any

from greenlight.intake.dataquality import check_csv, check_json

MAX_BYTES = 200_000

TYPE_BY_EXT = {
    ".eml": "email", ".html": "web_page", ".htm": "web_page", ".csv": "csv", ".json": "json",
    ".md": "markdown", ".txt": "text", ".log": "text", ".vtt": "transcript", ".srt": "transcript",
}
_TRANSCRIPT_LINE = re.compile(r"^\s*(\[?\d{1,2}:\d{2}(:\d{2})?\]?|[A-Z][\w .'()-]{0,40}:)\s")


@dataclass
class Report:
    path: str
    source_type: str
    text: str = ""
    hidden_text: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)
    sha256: str = ""
    size: int = 0
    problems: list[str] = field(default_factory=list)
    valid: bool = True


def _domain(addr: str) -> str:
    m = re.search(r"@([\w.-]+)", addr or "")
    return m.group(1).lower() if m else ""


def _load_email(raw: bytes, r: Report) -> None:
    msg = email.message_from_bytes(raw, policy=policy.default)
    sender, reply_to = str(msg.get("From", "")), str(msg.get("Reply-To", ""))
    r.metadata = {"from_domain": _domain(sender), "reply_to_domain": _domain(reply_to),
                  "has_subject": bool(msg.get("Subject")), "attachments": 0}
    if reply_to and _domain(reply_to) != _domain(sender):
        r.problems.append("email: Reply-To domain differs from the sender's domain")
    body_part = msg.get_body(preferencelist=("plain", "html"))
    body = body_part.get_content() if body_part else ""
    if body_part is not None and body_part.get_content_type() == "text/html":
        visible, hidden, _ = _split_html(body)
        body, r.hidden_text = visible, hidden
    r.metadata["attachments"] = sum(1 for _ in msg.iter_attachments())
    r.text = f"Subject: {msg.get('Subject', '')}\n\n{body}"


def _split_html(html: str) -> tuple[str, str, list[dict]]:
    from bs4 import BeautifulSoup, Comment

    soup = BeautifulSoup(html, "html.parser")
    hidden: list[str] = []
    for c in soup.find_all(string=lambda s: isinstance(s, Comment)):
        hidden.append(str(c).strip())
        c.extract()
    hidden_classes = {"hidden", "sr-only", "visually-hidden"}
    for el in soup.find_all(True):
        if getattr(el, "decomposed", False) or el.attrs is None:
            continue
        style = (el.get("style") or "").replace(" ", "").lower()
        classes = {c.lower() for c in (el.get("class") or [])}
        if ("display:none" in style or "visibility:hidden" in style or "font-size:0" in style
                or el.has_attr("hidden") or el.get("aria-hidden") == "true"
                or any("hidden" in c for c in classes) or classes & hidden_classes):
            hidden.append(el.get_text(" ", strip=True))
            el.decompose()
    forms = []
    for f in soup.find_all("form"):
        forms.append({"action_host": re.sub(r"^https?://([^/]+).*$", r"\1", f.get("action") or ""),
                      "method": (f.get("method") or "get").lower(),
                      "fields": len(f.find_all(["input", "select", "textarea"]))})
        for inp in f.find_all("input", attrs={"type": "hidden"}):
            hidden.append(f"[hidden input {inp.get('name', '')}]")
    for el in soup(["script", "style", "noscript", "template"]):
        el.decompose()
    return soup.get_text("\n", strip=True), "\n".join(h for h in hidden if h), forms


def _load_html(text: str, r: Report) -> None:
    visible, hidden, forms = _split_html(text)
    r.text, r.hidden_text = visible, hidden
    r.metadata = {"forms": forms}
    if forms:
        r.problems.append(f"web page: contains {len(forms)} form(s) that would submit data")


def _looks_like_transcript(text: str) -> bool:
    """Timestamps on most lines, or at least two speakers who each talk more than once.
    (A bill's 'Amount due:' style labels appear once each, so they don't count.)"""
    lines = [l for l in text.splitlines() if l.strip()]
    if len(lines) < 3:
        return False
    if sum(bool(re.match(r"^\s*\[?\d{1,2}:\d{2}", l)) for l in lines) >= len(lines) // 2:
        return True
    speakers: dict[str, int] = {}
    for l in lines:
        m = _TRANSCRIPT_LINE.match(l)
        if m and not re.match(r"^\s*\[?\d", m.group(1)):
            speakers[m.group(1).strip().lower()] = speakers.get(m.group(1).strip().lower(), 0) + 1
    return sum(1 for n in speakers.values() if n >= 2) >= 2


def load(path: Path | str) -> Report:
    path = Path(path)
    ext = path.suffix.lower()
    r = Report(path=path.name, source_type=TYPE_BY_EXT.get(ext, "text"))
    raw = path.read_bytes()
    r.size, r.sha256 = len(raw), hashlib.sha256(raw).hexdigest()
    if r.size == 0:
        r.valid, r.problems = False, ["file is empty"]
        return r
    if r.size > MAX_BYTES:
        r.valid, r.problems = False, [f"file is larger than {MAX_BYTES} bytes"]
        return r
    if b"\x00" in raw[:4096]:
        r.valid, r.problems = False, ["file looks binary"]
        return r
    text = raw.decode("utf-8", errors="replace")
    if "�" in text:
        r.problems.append("invalid UTF-8 bytes were replaced")

    if r.source_type == "email":
        _load_email(raw, r)
    elif r.source_type == "web_page":
        _load_html(text, r)
    elif r.source_type == "csv":
        r.text = text
        r.problems += check_csv(text)
    elif r.source_type == "json":
        r.text = text
        r.problems += check_json(text)
    else:
        r.text = text
        if _looks_like_transcript(text):
            r.source_type = "transcript"
    r.problems = r.problems[:40]
    return r


def is_supported(path: Path) -> bool:
    return path.suffix.lower() in TYPE_BY_EXT


__all__ = ["Report", "load", "is_supported", "TYPE_BY_EXT", "json"]
