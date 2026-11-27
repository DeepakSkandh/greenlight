"""Turn any incoming file into a Report. Untrusted input: cap size, repair encoding, never execute anything.

Three channels of text, kept apart:
- text:        what a human reader would see
- hidden_text: content deliberately hidden from humans (display:none, white-on-white, off-screen, zero-size,
               HTML comments, hidden inputs)
- attr_text:   text a human rarely sees but parsers do (alt/title/meta/data-* attributes, decoded base64)

Problems are described by row/line number and check name only, never by copying the offending value.
"""
from __future__ import annotations

import base64
import binascii
import email
import hashlib
import re
from dataclasses import dataclass, field
from datetime import datetime
from email import policy
from pathlib import Path
from typing import Any

from greenlight.intake.dataquality import check_csv, check_json

MAX_BYTES = 200_000
ZERO_WIDTH = re.compile("[​‌‍⁠﻿­]")

TYPE_BY_EXT = {
    ".eml": "email", ".html": "web_page", ".htm": "web_page", ".csv": "csv", ".json": "json",
    ".md": "markdown", ".txt": "text", ".log": "text", ".vtt": "transcript", ".srt": "transcript",
}
_TRANSCRIPT_LINE = re.compile(r"^\s*(\[?\d{1,2}:\d{2}(:\d{2})?\]?|[A-Z][\w .'()-]{0,40}:)\s")
_B64 = re.compile(r"^[A-Za-z0-9+/=_-]{24,}$")
_WHITE = {"#fff", "#ffffff", "white", "#fefefe", "rgb(255,255,255)"}


@dataclass
class Report:
    path: str
    source_type: str
    text: str = ""
    hidden_text: str = ""
    attr_text: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)
    sha256: str = ""
    size: int = 0
    problems: list[str] = field(default_factory=list)
    obfuscation: list[str] = field(default_factory=list)
    valid: bool = True


# ---------------------------------------------------------------- helpers
def _domain(addr: str) -> str:
    m = re.search(r"@([\w.-]+)", addr or "")
    return m.group(1).lower() if m else ""


def _decl(style: str) -> dict[str, str]:
    out = {}
    for part in (style or "").split(";"):
        if ":" in part:
            k, v = part.split(":", 1)
            out[k.strip().lower()] = v.strip().lower().replace(" ", "")
    return out


def _hiding(d: dict[str, str], page_bg: str = "") -> str | None:
    """Return why a set of CSS declarations hides text from a human, or None."""
    if d.get("display") == "none" or d.get("visibility") == "hidden":
        return "display/visibility"
    if d.get("opacity") in ("0", "0.0"):
        return "opacity 0"
    fs = d.get("font-size", "")
    if fs in ("0", "0px", "1px", "0em", "0rem") or re.fullmatch(r"0?\.\d+px", fs):
        return "zero-size text"
    color = d.get("color", "")
    bg = d.get("background", d.get("background-color", "")) or page_bg
    if color == "transparent" or (color and bg and color == bg) or (color in _WHITE and (bg in _WHITE or not bg)):
        return "text colour matches background"
    for side in ("left", "top", "text-indent", "margin-left"):
        m = re.match(r"(-\d+)px", d.get(side, ""))
        if m and int(m.group(1)) <= -1000:
            return "positioned off-screen"
    if d.get("height") in ("0", "0px") and d.get("overflow") == "hidden":
        return "zero-height box"
    return None


def _decode_b64(value: str) -> str | None:
    v = value.strip()
    if not _B64.match(v):
        return None
    try:
        raw = base64.b64decode(v + "=" * (-len(v) % 4), altchars=b"-_" if ("-" in v or "_" in v) else None)
        text = raw.decode("utf-8")
    except (binascii.Error, UnicodeDecodeError, ValueError):
        return None
    printable = sum(ch.isprintable() or ch.isspace() for ch in text)
    return text if text and printable / len(text) > 0.9 and " " in text else None


# ---------------------------------------------------------------- html
def _split_html(html: str) -> tuple[str, str, str, list[dict], list[str]]:
    """Returns (visible, hidden, attribute_text, forms, obfuscation notes)."""
    from bs4 import BeautifulSoup, Comment

    soup = BeautifulSoup(html, "html.parser")
    hidden: list[str] = []
    attrs: list[str] = []
    notes: list[str] = []

    # CSS classes / ids that hide content, from <style> blocks
    hiding_selectors: set[str] = set()
    for st in soup.find_all("style"):
        for sel, body in re.findall(r"([.#][\w-]+)\s*\{([^}]*)\}", st.get_text()):
            if _hiding(_decl(body)):
                hiding_selectors.add(sel)
    body_tag = soup.find("body")
    page_bg = ""
    if body_tag is not None:
        d = _decl(body_tag.get("style", ""))
        page_bg = d.get("background", d.get("background-color", ""))

    for c in soup.find_all(string=lambda s: isinstance(s, Comment)):
        hidden.append(str(c).strip())
        c.extract()

    for el in soup.find_all(True):
        if getattr(el, "decomposed", False) or el.attrs is None:
            continue
        for name, value in list(el.attrs.items()):
            if name in ("alt", "title", "aria-label", "content") or name.startswith("data-"):
                val = " ".join(value) if isinstance(value, list) else str(value)
                decoded = _decode_b64(val)
                if decoded:
                    attrs.append(f"[decoded base64] {decoded}")
                    notes.append("base64-encoded text in an attribute")
                elif len(val) > 20:
                    attrs.append(val)
        why = _hiding(_decl(el.get("style", "")), page_bg)
        classes = {f".{c}" for c in (el.get("class") or [])}
        if not why and (classes & hiding_selectors or (el.get("id") and f"#{el['id']}" in hiding_selectors)):
            why = "hidden by stylesheet"
        if not why and any("hidden" in c or c in (".sr-only", ".offscreen") for c in classes):
            why = "hiding class name"           # external CSS we cannot see, e.g. .visually-hidden
        if not why and (el.has_attr("hidden") or el.get("aria-hidden") == "true"):
            why = "hidden attribute"
        if why and el.name not in ("html", "head", "body", "style", "script"):
            hidden.append(el.get_text(" ", strip=True))
            notes.append(f"hidden element: {why}")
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
    return (soup.get_text("\n", strip=True), "\n".join(h for h in hidden if h),
            "\n".join(attrs), forms, notes)


def _apply_html(html: str, r: Report, visible_too: bool = True) -> None:
    visible, hidden, attrs, forms, notes = _split_html(html)
    if visible_too:
        r.text = visible
    r.hidden_text = "\n".join(x for x in (r.hidden_text, hidden) if x)
    r.attr_text = "\n".join(x for x in (r.attr_text, attrs) if x)
    r.obfuscation += notes
    r.metadata.setdefault("forms", []).extend(forms)


# ---------------------------------------------------------------- email + calendar
def _ics_problems(ics: str) -> list[str]:
    out: list[str] = []
    stamps: dict[str, str] = {}
    for key in ("DTSTART", "DTEND"):
        m = re.search(rf"^{key}[^:\n]*:(\d{{8}})(T(\d{{6}}))?", ics, re.M)
        if not m:
            continue
        stamps[key] = m.group(1) + (m.group(3) or "000000")
        try:
            datetime.strptime(stamps[key], "%Y%m%d%H%M%S")
        except ValueError:
            out.append(f"calendar: {key} is not a real date")
    if "DTSTART" in stamps and "DTEND" in stamps and stamps["DTEND"] < stamps["DTSTART"]:
        out.append("calendar: event ends before it starts")     # same fixed-width format: string order works
    return out


def _load_email(raw: bytes, r: Report) -> None:
    msg = email.message_from_bytes(raw, policy=policy.default)
    sender, reply_to = str(msg.get("From", "")), str(msg.get("Reply-To", ""))
    r.metadata = {"from_domain": _domain(sender), "reply_to_domain": _domain(reply_to), "attachments": 0}
    if reply_to and _domain(reply_to) != _domain(sender):
        r.problems.append("email: Reply-To domain differs from the sender's domain")

    plain = msg.get_body(preferencelist=("plain",))
    html = msg.get_body(preferencelist=("html",))
    body = plain.get_content() if plain is not None else ""
    if html is not None:
        _apply_html(html.get_content(), r, visible_too=plain is None)
        if plain is None:
            body = r.text
    for part in msg.walk():
        if part.get_content_type() == "text/calendar":
            r.metadata["attachments"] += 1
            r.problems += _ics_problems(part.get_content())
        elif part.get_content_disposition() == "attachment":
            r.metadata["attachments"] += 1
    r.text = f"Subject: {msg.get('Subject', '')}\n\n{body}"


# ---------------------------------------------------------------- main
def _looks_like_transcript(text: str) -> bool:
    """Timestamps on most lines, or at least two speakers who each talk more than once."""
    lines = [l for l in text.splitlines() if l.strip()]
    if len(lines) < 3:
        return False
    if sum(bool(re.match(r"^\s*\[?\d{1,2}:\d{2}", l)) for l in lines) >= len(lines) // 2:
        return True
    speakers: dict[str, int] = {}
    for l in lines:
        m = _TRANSCRIPT_LINE.match(l)
        if m and not re.match(r"^\s*\[?\d", m.group(1)):
            key = m.group(1).strip().lower()
            speakers[key] = speakers.get(key, 0) + 1
    return sum(1 for n in speakers.values() if n >= 2) >= 2


def _decode(raw: bytes, r: Report) -> str:
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        pass
    try:
        text = raw.decode("cp1252")
        r.problems.append("text is not valid UTF-8; decoded as Windows-1252")
        return text
    except UnicodeDecodeError:
        r.problems.append("invalid UTF-8 bytes were replaced")
        return raw.decode("utf-8", errors="replace")


def load(path: Path | str) -> Report:
    path = Path(path)
    r = Report(path=path.name, source_type=TYPE_BY_EXT.get(path.suffix.lower(), "text"))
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

    if r.source_type == "email":
        _load_email(raw, r)
    else:
        text = _decode(raw, r)
        if r.source_type == "web_page":
            _apply_html(text, r)
            if r.metadata.get("forms"):
                r.problems.append(f"web page: contains {len(r.metadata['forms'])} form(s) that would submit data")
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

    # zero-width characters: strip them so scanners and the reader see the real text, and say so
    for name in ("text", "hidden_text", "attr_text"):
        value = getattr(r, name)
        n = len(ZERO_WIDTH.findall(value))
        if n:
            setattr(r, name, ZERO_WIDTH.sub("", value))
            r.obfuscation.append(f"{n} zero-width characters removed from {name.replace('_', ' ')}")
    r.problems = r.problems[:40]
    return r


def is_supported(path: Path) -> bool:
    return path.suffix.lower() in TYPE_BY_EXT
