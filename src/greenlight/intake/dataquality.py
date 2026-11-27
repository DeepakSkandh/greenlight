"""Deterministic data-quality checks for CSV and JSON. Problems name rows and checks, never values."""
from __future__ import annotations

import csv
import json
import re
import statistics
from datetime import date, datetime

_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}")


def _parse_when(value: str) -> datetime | date | None:
    v = value.strip()
    try:
        if "T" in v:
            return datetime.fromisoformat(v.replace("Z", "+00:00"))
        return date.fromisoformat(v[:10])
    except ValueError:
        return None


def _num(value: str) -> float | None:
    try:
        return float(value.replace(",", "")) if value.strip() else None
    except ValueError:
        return None


def check_csv(text: str, max_problems: int = 30) -> list[str]:
    problems: list[str] = []

    def add(msg: str) -> None:
        if len(problems) < max_problems:
            problems.append(msg)

    lines = text.splitlines()
    if not lines or not lines[0].strip():
        return ["csv: no header row"]
    names = [h.strip().lower() for h in next(csv.reader([lines[0]]))]
    ncols = len(names)

    # 1. structure: every row must parse to the header's shape
    rows: list[tuple[int, list[str]]] = []
    for i, line in enumerate(lines[1:], start=2):
        if not line.strip():
            continue
        if line.count('"') % 2:
            add(f"row {i}: unbalanced quote")
            continue
        fields = next(csv.reader([line]))
        if len(fields) == 1 and (";" in line or "\t" in line):
            add(f"row {i}: uses a different delimiter")
            continue
        if len(fields) != ncols:
            add(f"row {i}: has {len(fields)} fields, header has {ncols}")
            continue
        rows.append((i, fields))

    total = next(((i, f) for i, f in rows if f[0].strip().upper() == "TOTAL"), None)
    data = [(i, f) for i, f in rows if f[0].strip().upper() != "TOTAL"]

    # duplicate ids: only for id-keyed tables without a time column (time series repeat ids legitimately)
    if names[0].endswith("id") and not any("time" in n for n in names):
        first_seen: dict[str, int] = {}
        for i, line in enumerate(lines[1:], start=2):
            key = re.split(r"[,;\t]", line, maxsplit=1)[0].strip().strip('"')
            if not key or key.upper() == "TOTAL":
                continue
            if key in first_seen:
                add(f"row {i}: duplicate id (first seen on row {first_seen[key]})")
            first_seen.setdefault(key, i)

    # 2. per-row content
    seen_rows: dict[tuple[str, ...], int] = {}
    last_when: dict[tuple[str, int], datetime | date] = {}
    for i, f in data:
        key = f[0].strip()
        if not key:
            add(f"row {i}: empty value in key column '{names[0]}'")
        sig = tuple(v.strip() for v in f)
        if sig in seen_rows:
            add(f"row {i}: duplicate of row {seen_rows[sig]}")
        seen_rows.setdefault(sig, i)
        for col, value in enumerate(f):
            if not _DATE.match(value.strip()):
                continue
            when = _parse_when(value)
            if when is None:
                add(f"row {i}: invalid date in column '{names[col]}'")
                continue
            prev = last_when.get((key, col))
            if key and prev is not None and type(prev) is type(when) and when < prev:
                add(f"row {i}: '{names[col]}' is earlier than the previous row for the same {names[0]}")
            last_when[(key, col)] = when

    # 3. per-column plausibility
    for col, name in enumerate(names):
        nums = [(i, v) for i, f in data if (v := _num(f[col])) is not None]
        if not nums:
            continue
        if name.endswith(("pct", "percent")):
            for i, v in nums:
                if not 0 <= v <= 100:
                    add(f"row {i}: '{name}' outside 0-100")
        mags = [abs(v) for _, v in nums if v != 0]
        if len(mags) >= 4:
            med = statistics.median(mags)
            for i, v in nums:
                if med > 0 and abs(v) > 100 * med:
                    add(f"row {i}: '{name}' is an extreme outlier")
    for col, name in enumerate(names):
        if name in ("unit", "units", "currency"):
            distinct = {f[col].strip() for _, f in data if f[col].strip()}
            if len(distinct) > 1:
                add(f"column '{name}': {len(distinct)} different values mixed")

    # 4. a TOTAL row must match the rows above it
    if total:
        ti, tf = total
        for col, name in enumerate(names[1:], start=1):
            claimed = _num(tf[col])
            if claimed is None:
                continue
            actual = sum(v for _, f in data if (v := _num(f[col])) is not None)
            if abs(actual - claimed) > 0.005:
                add(f"row {ti}: TOTAL for '{name}' does not match the rows above")
    return problems


def _records(obj: object) -> list[dict]:
    """The longest list of objects found anywhere in a parsed document."""
    best: list[dict] = []
    stack = [obj]
    while stack:
        cur = stack.pop()
        if isinstance(cur, list):
            objs = [x for x in cur if isinstance(x, dict)]
            if len(objs) > len(best):
                best = objs
            stack.extend(cur)
        elif isinstance(cur, dict):
            stack.extend(cur.values())
    return best


def _recover(text: str) -> list[dict]:
    """Pull every complete {...} object out of a broken document (one level deep)."""
    out, dec, i = [], json.JSONDecoder(), 0
    while (i := text.find("{", i + 1)) != -1:
        try:
            obj, end = dec.raw_decode(text, i)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and not any(isinstance(v, (dict, list)) for v in obj.values()):
            out.append(obj)
    return out


def check_records(records: list[dict], label: str = "record") -> list[str]:
    problems: list[str] = []
    this_year = date.today().year
    ids: dict[str, int] = {}
    for n, rec in enumerate(records, start=1):
        if "id" in rec:
            key = str(rec["id"])
            if key in ids:
                problems.append(f"{label} {n}: duplicate id (same as {label} {ids[key]})")
            ids.setdefault(key, n)
        for k, v in rec.items():
            kl = k.lower()
            if kl == "year":
                if not re.fullmatch(r"\d{4}", str(v)):
                    problems.append(f"{label} {n}: '{k}' is not a 4-digit year")
                elif int(str(v)) > this_year + 1:
                    problems.append(f"{label} {n}: '{k}' is in the future")
            elif isinstance(v, str) and _DATE.match(v) and (kl.endswith(("date", "_at")) or kl in ("published", "updated")):
                when = _parse_when(v)
                if when is None:
                    problems.append(f"{label} {n}: '{k}' is not a real date")
                elif when.year > this_year + 1:
                    problems.append(f"{label} {n}: '{k}' is in the future")
    return problems


def check_json(text: str) -> list[str]:
    try:
        return check_records(_records(json.loads(text)))
    except json.JSONDecodeError as e:
        truncated = e.pos >= len(text.rstrip()) - 1 or text.rstrip()[-1:] not in "}]"
        head = "json: truncated (the document ends mid-record)" if truncated else f"json: does not parse (line {e.lineno})"
        recovered = _recover(text)
        note = [f"json: recovered {len(recovered)} complete records"] if recovered else []
        return [head] + note + check_records(recovered)
