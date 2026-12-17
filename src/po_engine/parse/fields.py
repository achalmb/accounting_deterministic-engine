"""Order-level fields found by regex: PO number, GSTIN, requested delivery.

Run these on the subject + full body BEFORE signature stripping: the GSTIN
usually sits in the signature, and the PO number is often only in the subject.
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass
from datetime import date, datetime

from .. import gstin as gstin_mod

I = re.IGNORECASE

# "PO No. 4500012345", "P.O. 77/2026-27", "PO#A-1182", "Purchase Order PO-2291", "PO: PO-2291"
_PO_VALUE = r"(?P<po>[A-Z0-9](?:[A-Z0-9/\-]*[A-Z0-9])?)"
PO_RE = re.compile(
    rf"\b(?:p\.?\s?o\.?|purchase\s+order)(?![a-z])\s*(?:no\.?|number|num|ref\.?)?\s*[:#.\-]?\s*{_PO_VALUE}", I)
PO_SELF_RE = re.compile(r"\b(?P<po>PO-\d+)\b", I)     # a PO number that itself starts with "PO-"
PO_STOPWORDS = {"no", "number", "num", "ref", "attached", "for", "and", "the"}


def find_po_numbers(text: str) -> list[str]:
    """PO references in order of appearance, de-duplicated (case-insensitive)."""
    found: list[tuple[int, str]] = []
    for rx in (PO_RE, PO_SELF_RE):
        for m in rx.finditer(text):
            v = m.group("po")
            if v.lower() in PO_STOPWORDS or not any(ch.isdigit() for ch in v):
                continue
            found.append((m.start("po"), v))
    out, seen = [], set()
    for _, v in sorted(found):
        if v.upper() not in seen:
            seen.add(v.upper())
            out.append(v)
    # drop bare numbers that are the tail of a longer value ("2291" inside "PO-2291")
    return [v for v in out if not any(v != w and w.upper().endswith(v.upper()) for w in out)]


@dataclass(frozen=True)
class GstinHit:
    value: str
    valid: bool        # format + checksum


def find_gstins(text: str) -> list[GstinHit]:
    seen, out = set(), []
    for m in gstin_mod.GSTIN_IN_TEXT_RE.finditer(text):
        v = m.group(0).upper()
        if v not in seen:
            seen.add(v)
            out.append(GstinHit(v, gstin_mod.is_valid(v)))
    return out


# ----- delivery -------------------------------------------------------------

DELIVERY_RE = re.compile(
    r"\b(?:on or before|latest by|not later than|by|before|within)\s+"
    r"(?:\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4}|[^.\n,;]{1,25}?)(?=[.\n,;]|$)", I)
URGENT_RE = re.compile(r"\b(?:urgent(?:ly)?|asap|a\.s\.a\.p\.?|immediately|today|tomorrow|next week)\b", I)


@dataclass(frozen=True)
class DeliveryHint:
    text: str              # literal phrase, e.g. "by 20 Dec"
    date: date | None      # resolved against the email's date, if possible
    relative: bool         # no explicit year written -> reviewer should confirm
    urgent: bool


def _resolve(phrase: str, base: datetime) -> date | None:
    import dateparser  # slow import; only when needed

    p = re.sub(r"^(?:on or before|latest by|not later than|by|before)\s+", "", phrase, flags=I)
    p = re.sub(r"^within\s+", "in ", p, flags=I)
    if p.lower() in ("urgent", "urgently", "asap", "a.s.a.p", "a.s.a.p.", "immediately"):
        return None
    dt = dateparser.parse(p, settings={"PREFER_DATES_FROM": "future", "DATE_ORDER": "DMY",
                                       "RELATIVE_BASE": base.replace(tzinfo=None)})
    return dt.date() if dt else None


def _shortest_dated(phrase: str, base: datetime) -> tuple[str, date | None]:
    """'by 20 Dec against PO 22' -> ('by 20 Dec', date). Trims trailing words until it parses."""
    words = phrase.split()
    for k in range(len(words), 1, -1):
        cand = " ".join(words[:k])
        d = _resolve(cand, base)
        if d is not None:
            return cand, d
    return phrase, None


def find_delivery(text: str, received_at: datetime | None = None) -> list[DeliveryHint]:
    base = received_at or datetime.now()
    hits: list[tuple[int, str]] = [(m.start(), m.group(0).strip()) for m in DELIVERY_RE.finditer(text)]
    hits += [(m.start(), m.group(0)) for m in URGENT_RE.finditer(text)
             if not any(s <= m.start() < s + len(h) for s, h in hits)]
    out = []
    for _, phrase in sorted(hits):
        urgent = bool(URGENT_RE.fullmatch(phrase))
        phrase, d = (phrase, None) if urgent else _shortest_dated(phrase, base)
        if d is None and not urgent:
            continue      # "by courier", "within the premises": not a date
        out.append(DeliveryHint(phrase, d, relative=not re.search(r"\b\d{4}\b", phrase), urgent=urgent))
    return out


if __name__ == "__main__":
    text = " ".join(sys.argv[1:]) or "Please supply against our PO No. 4500012345 by 20 Dec. GSTIN: 06EXDCG8935C1ZA"
    base = datetime(2026, 12, 15, 10, 0)
    print("text:     ", text)
    print("PO:       ", find_po_numbers(text))
    print("GSTIN:    ", [(g.value, "valid" if g.valid else "INVALID") for g in find_gstins(text)])
    for h in find_delivery(text, base):
        print(f"delivery:  {h.text!r} -> {h.date}  relative={h.relative} urgent={h.urgent}  (base {base:%d %b %Y})")
