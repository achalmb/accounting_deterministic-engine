"""Verification gates: check an ExtractedOrder against the email it came from.

Applied to EVERY path (parser, table, repeat, LLM), so one rule covers all.
A failed check never deletes a line (that would be a silent omission): it
attaches a flag, and BLOCK flags stop approval until a human resolves them.

Per item:
  1. source_text exists
       body       -> normalised substring of subject + cleaned body
       attachment -> description is in the referenced row of that attachment
       repeat     -> repeat phrase is in the body (values come from our own order)
  2. span rules: not too long; two items may not claim the same text (except a shared
     "5 each" at the end of both quotes -> qty_shared WARN)
  3. RE-DERIVATION: the shared grammar must read the SAME quantity/unit/price
     from the item's own source_text (quantity.compare)
  4. quantity > 0
  5. description words all appear in the item's own quote
Per change (amendments): source_text exists; old/new quantities are written in it.
Per order: PO / GSTIN / delivery written in the email; GSTIN format + checksum;
prompt-injection wording. uncovered(): item-like lines no item quotes (dropped items).
"""

from __future__ import annotations

import re
from collections import Counter
from decimal import Decimal

from . import gstin as gstin_mod
from .models import CleanEmail, ExtractedOrder, Flag, FlagCode, Severity, SourceKind
from .parse.quantity import Outcome, check_change, compare, normalise
from .parse.table import read_rows
from .preprocess import fields_text

MAX_SPAN = 200
# a quote ending in a shared quantity: "..., 5 each", "... 5 nos each", "5 of each", "5 of both"
SHARED_TAIL = re.compile(r"(\d+(?:\.\d+)?)\s*(?:nos?\.?|pcs?\.?|units?)?\s*(?:of\s+)?(?:each|both)"
                         r"(?:\s+of\s+them)?\W*$")


def _norm(s: str) -> str:
    return " ".join(normalise(s).casefold().split())


_WORD = re.compile(r"[a-z0-9]+")


def _words(s: str) -> set[str]:
    return set(_WORD.findall(_norm(s)))


def uncovered(segments: list[str], order: ExtractedOrder) -> list[str]:
    """Item-like segments (seen by the deterministic parser) that no extracted item quotes.
    Catches an extractor that silently DROPS an item."""
    quotes = [(_norm(x.source_text), _words(x.source_text)) for x in [*order.items, *order.changes]]
    out = []
    for seg in segments:
        s, sw = _norm(seg), _words(seg)
        # covered: a quote contains the whole line, or is a PART of it holding at least half its
        # words ("... 512GB - 10" for "... 512GB - 10 nos"). A fragment like "TP-Link" covers nothing.
        if not any(q and (s in q or (q in s and 2 * len(qw) >= len(sw))) for q, qw in quotes):
            out.append(seg)
    return out


def _free_occurrence(hay: str, needle: str, used: list[tuple[int, int]]) -> tuple[int, int] | None:
    start = hay.find(needle)
    while start >= 0:
        end = start + len(needle)
        if all(end <= s or start >= e for s, e in used):
            return start, end
        start = hay.find(needle, start + 1)
    return None


def _attachment_row_ok(c: CleanEmail, item) -> bool:
    """The referenced row must exist, and EVERY ' | '-separated part of source_text
    (description, qty, uom) must be a cell of that row: a made-up quote cannot pass."""
    ref = item.source_ref
    att = next((a for a in c.attachments if a.filename == ref.attachment), None)
    rows = read_rows(att) if att else None
    if not rows:
        return False
    counts: Counter = Counter()
    for sheet, page, cells in rows:
        counts[sheet] += 1
        if sheet == ref.sheet and (ref.page is None or page == ref.page) and counts[sheet] == ref.row:
            row = {_norm(x) for x in cells}
            parts = [_norm(p) for p in item.source_text.split(" | ")]
            return _norm(item.description_as_written) in row and all(p in row for p in parts)
    return False


def verify(order: ExtractedOrder, c: CleanEmail, injection_suspected: bool = False,
           models: frozenset[str] = frozenset()) -> list[Flag]:
    """models: catalogue model numbers (match.model_numbers), the same list the parser used."""
    flags: list[Flag] = []
    body = _norm(f"{c.subject}\n{c.text}")
    used: list[tuple[int, int]] = []

    def add(code, sev, msg, i=None, **details):
        flags.append(Flag(code=code, severity=sev, message=msg, line_index=i, details=details))

    # SHARED quantity: several items whose quotes end in the same "5 each" ("Latitude ... and
    # TP-Link ..., 5 each"). Their quotes overlap by design; the reviewer confirms the sharing.
    sharers: dict[int, int] = {}
    tails = {i: (_norm(it.source_text), m.group(0)) for i, it in enumerate(order.items)
             if it.source_ref.kind == SourceKind.BODY and (m := SHARED_TAIL.search(_norm(it.source_text)))}
    for i, (st_i, tail_i) in tails.items():
        n = sum(1 for j, (st_j, tail_j) in tails.items()
                if j != i and tail_j == tail_i and (st_i.endswith(st_j) or st_j.endswith(st_i)))
        if n:
            sharers[i] = n + 1

    for i, it in enumerate(order.items):
        kind = it.source_ref.kind
        st = _norm(it.source_text)
        # 1-2. existence and span rules
        if kind == SourceKind.ATTACHMENT:
            if not _attachment_row_ok(c, it):
                add(FlagCode.SOURCE_TEXT_MISSING, Severity.BLOCK,
                    f"row {it.source_ref.row} of {it.source_ref.attachment} does not contain this item", i)
                continue
        else:
            if not st or st not in body:
                add(FlagCode.SOURCE_TEXT_MISSING, Severity.BLOCK, "quoted text not found in the email", i,
                    source_text=it.source_text)
                continue
            if len(st) > MAX_SPAN:
                add(FlagCode.SOURCE_TEXT_TOO_BROAD, Severity.WARN, f"quote is {len(st)} chars; one item expected", i)
            if i in sharers:
                add(FlagCode.QTY_SHARED, Severity.WARN,
                    f"'{tails[i][1].strip()}' applied to {sharers[i]} items: confirm it is meant for each", i)
            elif kind == SourceKind.BODY:
                occ = _free_occurrence(body, st, used)
                if occ is None:
                    add(FlagCode.SOURCE_TEXT_OVERLAP, Severity.WARN, "another item already claims this text", i)
                else:
                    used.append(occ)
        if kind == SourceKind.REPEAT:
            continue          # quantities come from our approved order, not from text
        # 2b. the description must come from the quote: a true quote with an invented
        #     description ("i7" where the email says "i5") would otherwise pick a wrong SKU silently
        missing = _words(it.description_as_written) - _words(it.source_text)
        if missing:
            add(FlagCode.DESCRIPTION_NOT_IN_SOURCE, Severity.BLOCK,
                f"description words not in the quoted text: {sorted(missing)}", i)
        # 3. re-derivation
        qtext = it.source_text if kind == SourceKind.BODY else " ".join(it.source_text.split(" | ")[1:])
        chk = compare(qtext, it.quantity, it.unit_as_written,
                      it.price_as_written if kind == SourceKind.BODY else None, models)
        derived = str(chk.derived.value) if chk.derived else None
        if chk.outcome == Outcome.MISMATCH:
            add(FlagCode.QTY_MISMATCH, Severity.BLOCK,
                f"text says {derived}, extracted {it.quantity}", i, derived=derived, extracted=str(it.quantity))
        elif chk.outcome == Outcome.AMBIGUOUS:
            # The grammar sees several possible quantities. If the extractor picked one of THEM,
            # it resolved the ambiguity: the reviewer confirms (WARN). Any other value, or a
            # range (whose ends are never candidates), cannot be explained by the text: BLOCK.
            cands = chk.derivation.values()
            shown = "{" + ", ".join(str(v) for v in cands) + "}"
            if it.quantity is not None and Decimal(it.quantity) in cands:
                add(FlagCode.QTY_AMBIGUOUS, Severity.WARN,
                    f"text has several numbers {shown}; extractor chose {it.quantity}: confirm", i,
                    candidates=[str(v) for v in cands], chosen=str(it.quantity))
            else:
                add(FlagCode.QTY_AMBIGUOUS, Severity.BLOCK,
                    f"quantity unclear in text ({chk.derivation.reason}); candidates {shown}", i,
                    candidates=[str(v) for v in cands])
        elif chk.outcome == Outcome.NOT_DERIVABLE and it.quantity is not None:
            # a quantity was claimed, but its own quote has none: it came from somewhere else
            # (or was made up). The quote may simply be cut short; either way a human must look.
            add(FlagCode.QTY_MISMATCH, Severity.BLOCK,
                f"quantity {it.quantity} is not written in the quoted text", i, extracted=str(it.quantity))
        elif chk.outcome == Outcome.NOT_DERIVABLE:
            add(FlagCode.QTY_UNVERIFIED, Severity.WARN, "no quantity found in the quoted text", i)
        if chk.outcome in (Outcome.MATCH, Outcome.AMBIGUOUS) and not chk.unit_ok:
            add(FlagCode.UNIT_MISMATCH, Severity.WARN,
                f"text unit {chk.derived.unit if chk.derived else None}, extracted {it.unit_as_written}", i)
        if not chk.price_ok:
            add(FlagCode.PRICE_MISMATCH, Severity.WARN,
                f"price in text {[str(p) for p in chk.derivation.prices]}, extracted {it.price_as_written}", i)
        # 4. positive quantity
        if it.quantity is not None and Decimal(it.quantity) <= 0:
            add(FlagCode.QTY_MISMATCH, Severity.BLOCK, "quantity must be positive", i)

    for ch in order.changes:
        if _norm(ch.source_text) not in body:
            add(FlagCode.SOURCE_TEXT_MISSING, Severity.BLOCK, "change text not found in the email",
                source_text=ch.source_text)
            continue
        cc = check_change(ch.source_text, ch.old_qty_as_written, ch.new_qty_as_written, models)
        if not (cc.new_ok and cc.old_ok):
            add(FlagCode.QTY_MISMATCH, Severity.BLOCK, "change quantities not written in the quoted text",
                source_text=ch.source_text, values=[str(v) for v in cc.derivation.values()])

    # order-level values must be written somewhere in the email (signature included)
    everything = _norm(fields_text(c))
    for name, val in (("PO number", order.customer_po_number), ("GSTIN", order.customer_gstin),
                      ("delivery", order.requested_delivery)):
        if val and _norm(val) not in everything:
            add(FlagCode.FIELD_NOT_IN_EMAIL, Severity.WARN, f"{name} '{val}' is not written in the email")
    if order.customer_gstin and not gstin_mod.is_valid(order.customer_gstin):
        add(FlagCode.GSTIN_INVALID, Severity.WARN, f"GSTIN {order.customer_gstin} fails format/checksum")
    if injection_suspected:
        add(FlagCode.INJECTION_SUSPECTED, Severity.WARN,
            "email contains instructions aimed at software; treated as data, check content")
    return flags
