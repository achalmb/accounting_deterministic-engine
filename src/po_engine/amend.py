"""Amendments and cancellations: replies that change an order we already confirmed.

Three questions:
  1. WHICH ORDER?  triage links the reply: In-Reply-To/References -> our acknowledgement
                   email; fallback "Re:" subject + PO number. Unlinked -> BLOCK.
  2. WHAT CHANGE?  read_changes(): deterministic change reader, one sentence at a time.
                   Actions come from cue words; each number gets a ROLE from the words
                   just before it:   old <- "from 15", "not 15", "instead of 15", "(earlier 15)"
                                     new <- "to 25", "make it 25", "I want 25", "need 25"
                   Anything unclear goes to the LLM (same checks apply to its answer).
  3. WHICH LINE?   resolve against the ORDER'S OWN LINES, never the whole catalogue:
                   product named -> that line (old qty only cross-checked);
                   no product    -> the line whose qty is the old qty;
                   two lines fit -> BLOCK, reviewer picks; a product NOT on the order is
                   never resolved onto another line just because a quantity happens to fit.

Output: a DraftSalesOrder with revises_order_ref = the order, lines = the proposed NEW
VERSION (original line numbers kept, removed lines left out, added lines appended),
revision_changes = what changed and why. Nothing is applied until a human approves;
the backend then stores it as a new version (the old one is kept: append-only).

Severity choices:
  BLOCK  unlinked; order not APPROVED; sender belongs to ANOTHER customer; target line
         ambiguous; no line has the old qty; product not on the order; new qty <= 0
  WARN   customer's stated old qty differs from the order but the product named the line
         (customer misremembered: proposal uses the named line); sender not on file;
         added product already on the order; added product only weakly matched;
         action word not evident (LLM changes)
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal

from .draft import LOW_CONF, cost_line, to_master_qty
from .match import MatchStatus, ProductMatcher
from .models import (
    ChangeAction,
    CleanEmail,
    DraftLine,
    DraftSalesOrder,
    ExtractedBy,
    ExtractedChange,
    ExtractedOrder,
    Flag,
    FlagCode,
    Intent,
    MatchMethod,
    RevisionChange,
    Severity,
    SOStatus,
)
from .parse.catalogue import looks_item_like, matching_text
from .parse.quantity import derive, normalise
from .ports import MasterData, OrderHistory, StockProvider

I = re.IGNORECASE
CANCEL = re.compile(r"\bcancel(?:led|lation)?\b", I)
REMOVE = re.compile(r"\b(?:remove|drop|delete|exclude|omit|take out)\b", I)
ADD = re.compile(r"\b(?:add|include)\b", I)
CHANGE = re.compile(r"\b(?:change|make it|revise|instead|don'?t want|do not want|increase|reduce|modify|"
                    r"not\s+\d|earlier|rather than)", I)
OLD_LEFT = re.compile(r"(?:\bfrom|\binstead of|\bnot|\bdon'?t want|\bdo not want|\bearlier|\bpreviously|\bwas|"
                      r"\brather than|\bin place of)\s*[(:]?\s*$", I)
NEW_LEFT = re.compile(r"(?:\bto|\bmake it|\bwant|\bneed|\bnow|\bsend|\bsupply|\bdispatch|\b(?:qty|quantity)(?:\s+(?:to|as|=|:))?)\s*[:]?\s*$", I)
SENTENCE = re.compile(r"(?<=[.!?])\s+|\n+")
# split ONE sentence into clauses only where a new action starts: "..., and remove the switch"
CLAUSE = re.compile(r"(?:,|;)\s*(?:and\s+)?(?=(?:please\s+|pls\s+|kindly\s+|also\s+)*"
                    r"(?:remove|drop|delete|add|include|cancel|change|reduce|increase|revise|make it)\b)"
                    r"|\s+and\s+(?=(?:please\s+|also\s+)*(?:remove|drop|delete|add|cancel|change)\b)", I)
# relative changes ("5 more", "2 less") are never read as a new absolute quantity
RELATIVE = re.compile(r"\b(?:more|extra|additional|another|less|fewer)\b", I)
TOKEN = re.compile(r"[\w'./+-]+")
NOISE = {
    "please", "pls", "plz", "kindly", "sorry", "also", "the", "a", "an", "of", "for", "from", "to", "this", "that",
    "order", "po", "our", "we", "i", "it", "us", "make", "instead", "revise", "change", "qty", "quantity", "earlier",
    "previously", "need", "want", "don't", "dont", "do", "not", "add", "include", "remove", "drop", "delete",
    "along", "with", "same", "now", "units", "unit", "pcs", "pc", "nos", "nos.", "pieces", "piece", "in", "on",
    "is", "be", "more", "entirely", "cancel", "just", "only", "line", "item", "items", "it.", "now.", "required",
    "anymore", "any", "was", "rather", "than", "place", "exclude", "omit", "take", "out", "increase", "reduce",
    "modify", "send", "supply", "dispatch", "and", "but", "have", "has", "will", "would", "can", "you", "your", "thanks", "thank", "trouble",
}
ACTION_CUE = {ChangeAction.CANCEL_ORDER: CANCEL, ChangeAction.REMOVE_ITEM: re.compile(
    rf"{REMOVE.pattern}|{CANCEL.pattern}|\b(?:don'?t|do not) need\b", I), ChangeAction.ADD_ITEM: ADD}


# ----------------------------------------------------------------- 2. read

@dataclass
class ChangeRead:
    changes: list[ExtractedChange]
    unclear: list[str]          # sentences that look like changes/items but could not be read


def _target(d) -> str | None:
    # quantities, prices, dates were blanked by matching_text; numbers left are product facts (16 GB, 5440)
    words = [w.strip(".,;:()'") for w in TOKEN.findall(matching_text(d).replace("\u2019", "'"))]
    words = [w for w in words if w and w.lower() not in NOISE]
    return " ".join(words) or None


def _roles(d):
    old, new, none = [], [], []
    for cand in d.candidates:
        left = d.text[:cand.start]
        (old if OLD_LEFT.search(left) else new if NEW_LEFT.search(left) else none).append(cand)
    return old, new, none


def read_changes(text: str, matcher: ProductMatcher, intent: Intent) -> ChangeRead:
    changes: list[ExtractedChange] = []
    unclear: list[str] = []
    clauses = [c for raw in SENTENCE.split(text) for c in CLAUSE.split(raw)]
    for raw in clauses:
        s = raw.strip().rstrip(".!,;")
        if not s:
            continue
        d = derive(s, matcher.model_numbers)
        target = _target(d)
        kinds = sum(bool(rx.search(s)) for rx in (CANCEL, REMOVE, ADD))
        if kinds > 1 or (RELATIVE.search(s) and d.candidates):
            unclear.append(s)          # two actions in one clause, or "5 more": not guessed
            continue
        if CANCEL.search(s):
            # "cancel the router" = remove a line; "cancel this order / PO ..." = whole order
            action = ChangeAction.REMOVE_ITEM if target and matcher.mentions_catalogue(target) \
                else ChangeAction.CANCEL_ORDER
            changes.append(ExtractedChange(source_text=s, action=action,
                                           target_as_written=target if action == ChangeAction.REMOVE_ITEM else None))
        elif REMOVE.search(s):
            changes.append(ExtractedChange(source_text=s, action=ChangeAction.REMOVE_ITEM, target_as_written=target))
        elif ADD.search(s):
            q = d.quantity
            if q is None or target is None:
                unclear.append(s)
                continue
            changes.append(ExtractedChange(source_text=s, action=ChangeAction.ADD_ITEM, target_as_written=target,
                                           new_qty_as_written=q.value, unit_as_written=q.unit_text))
        elif CHANGE.search(s) or d.candidates:
            old, new, none = _roles(d)
            if len(new) == 1 and len(old) <= 1 and not none:
                changes.append(ExtractedChange(
                    source_text=s, action=ChangeAction.CHANGE_QTY, target_as_written=target,
                    old_qty_as_written=old[0].value if old else None, new_qty_as_written=new[0].value,
                    unit_as_written=new[0].unit_text or (old[0].unit_text if old else None)))
            elif CHANGE.search(s) or looks_item_like(d, matching_text(d), matcher):
                unclear.append(s)
    if intent == Intent.CANCELLATION and not any(c.action == ChangeAction.CANCEL_ORDER for c in changes) \
            and not changes:
        unclear.append(text.strip()[:200])
    return ChangeRead(changes, unclear)


def _words(s: str | None) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", normalise(s or "").lower()))


def change_checks(ch: ExtractedChange, i: int) -> list[Flag]:
    """Checks for a change read by ANY reader (mainly the LLM): target words come from
    the change's own quote; the action's cue word is in the quote."""
    out = []
    missing = _words(ch.target_as_written) - _words(ch.source_text)
    if missing:
        out.append(Flag(code=FlagCode.DESCRIPTION_NOT_IN_SOURCE, severity=Severity.BLOCK,
                        message=f"change {i + 1}: target words not in its quote: {sorted(missing)}"))
    if ch.action in (ChangeAction.CHANGE_QTY, ChangeAction.ADD_ITEM) and RELATIVE.search(ch.source_text):
        out.append(Flag(code=FlagCode.CONFLICTING_VALUES, severity=Severity.WARN,
                        message=f"change {i + 1}: relative wording in '{ch.source_text}': confirm the final quantity"))
    cue = ACTION_CUE.get(ch.action)
    if cue is not None and not cue.search(ch.source_text):
        out.append(Flag(code=FlagCode.CONFLICTING_VALUES, severity=Severity.WARN,
                        message=f"change {i + 1}: '{ch.action.value}' is not evident in '{ch.source_text}'"))
    return out


# ----------------------------------------------------------------- 3. resolve + propose

def _line(orig: DraftLine) -> DraftLine:
    return orig.model_copy(deep=True)


def build_revision(c: CleanEmail, intent: Intent, linked_ref: str | None, order: ExtractedOrder, *,
                   path: ExtractedBy | None, master: MasterData, stock: StockProvider, history: OrderHistory,
                   flags: list[Flag] | None = None, unclear: list[str] | None = None) -> DraftSalesOrder:
    flags = list(flags or [])

    def add(code, sev, msg, **details):
        flags.append(Flag(code=code, severity=sev, message=msg, details=details))

    for lo in unclear or []:
        add(FlagCode.LEFTOVER_TEXT, Severity.WARN, f"could not read this change: '{lo}'")
    for i, ch in enumerate(order.changes):
        flags += change_checks(ch, i)
    if not order.changes:
        add(FlagCode.ITEM_UNRESOLVED, Severity.BLOCK, "no change found in the email")

    orig = history.by_ref(linked_ref) if linked_ref else None
    if orig is None:
        add(FlagCode.AMENDMENT_UNLINKED, Severity.BLOCK, "cannot tell which order this email changes")
        return DraftSalesOrder(message_id=c.message_id, intent=intent, extraction_path=path, flags=flags,
                               revision_changes=[RevisionChange(action=ch.action, source_text=ch.source_text,
                                                                new_qty=ch.new_qty_as_written)
                                                 for ch in order.changes])
    if orig.status != SOStatus.APPROVED:
        add(FlagCode.CONFLICTING_VALUES, Severity.BLOCK, f"{orig.order_ref} is {orig.status.value}, not APPROVED")
    sender = master.customer_by_sender(c.sender)
    if sender is None:
        add(FlagCode.CONFLICTING_VALUES, Severity.WARN,
            f"sender {c.sender} is not on file for {orig.customer_id}: confirm the change is genuine")
    elif sender.id != orig.customer_id:
        add(FlagCode.CONFLICTING_VALUES, Severity.BLOCK,
            f"sender belongs to {sender.id}, but {orig.order_ref} is {orig.customer_id}'s order")

    company = master.company()
    intra = orig.place_of_supply == company.state_code if orig.place_of_supply else None
    lines = [_line(ln) for ln in orig.lines]
    removed: set[int] = set()
    order_products = [p for p in (master.product(ln.sku) for ln in orig.lines if ln.sku) if p]
    in_order = ProductMatcher(order_products, master.aliases(orig.customer_id))
    catalogue = ProductMatcher(master.products(), master.aliases(orig.customer_id))
    revs: list[RevisionChange] = []
    pending_flags: list[tuple[int, Flag]] = []   # (line_no, flag): line_index fixed after removals

    def find_line(ch: ExtractedChange, n: int) -> DraftLine | None:
        old = Decimal(ch.old_qty_as_written) if ch.old_qty_as_written is not None else None
        live = [ln for ln in lines if ln.line_no not in removed]
        named: list[DraftLine] | None = None
        if ch.target_as_written:
            m = in_order.match(ch.target_as_written, orig.customer_id)
            if m.status == MatchStatus.RESOLVED:
                named = [ln for ln in live if ln.sku == m.sku]
            elif m.status == MatchStatus.AMBIGUOUS:
                cands = {s for s, _ in m.candidates}
                named = [ln for ln in live if ln.sku in cands]
            elif catalogue.mentions_catalogue(ch.target_as_written):
                add(FlagCode.AMENDMENT_TARGET_AMBIGUOUS, Severity.BLOCK,
                    f"change {n}: '{ch.target_as_written}' is not on {orig.order_ref}")
                return None
        pool = named if named is not None else live
        if old is not None and len(pool) > 1:
            pool = [ln for ln in pool if ln.qty == old] or ([] if named is None else pool)
        if len(pool) == 1:
            ln = pool[0]
            if old is not None and ln.qty != old:
                sev = Severity.WARN if named else Severity.BLOCK
                add(FlagCode.AMENDMENT_OLD_QTY_MISMATCH, sev,
                    f"change {n}: customer says current qty is {old}, line {ln.line_no} has {ln.qty}")
            return ln
        if not pool:
            add(FlagCode.AMENDMENT_OLD_QTY_MISMATCH, Severity.BLOCK,
                f"change {n}: no line of {orig.order_ref} has quantity {old}")
        else:
            add(FlagCode.AMENDMENT_TARGET_AMBIGUOUS, Severity.BLOCK,
                f"change {n}: could be line {', '.join(str(ln.line_no) for ln in pool)}; pick one",
                lines=[ln.line_no for ln in pool])
        return None

    for n, ch in enumerate(order.changes, start=1):
        new = Decimal(ch.new_qty_as_written) if ch.new_qty_as_written is not None else None
        if ch.action == ChangeAction.CANCEL_ORDER:
            removed |= {ln.line_no for ln in lines}
            revs.append(RevisionChange(action=ch.action, source_text=ch.source_text))
            continue
        if ch.action == ChangeAction.ADD_ITEM:
            m = catalogue.match(ch.target_as_written or "", orig.customer_id)
            p = master.product(m.sku) if m.status == MatchStatus.RESOLVED and m.sku else None
            if p is None:
                add(FlagCode.ITEM_UNRESOLVED, Severity.BLOCK, f"change {n}: pick the product to add ({m.reason})",
                    candidates=[s for s, _ in m.candidates[:5]])
                revs.append(RevisionChange(action=ch.action, source_text=ch.source_text, new_qty=new))
                continue
            q, uflag = to_master_qty(new, ch.unit_as_written, p)
            ln = DraftLine(line_no=max((x.line_no for x in lines), default=0) + 1, source_text=ch.source_text,
                           description_as_written=ch.target_as_written or "", extracted_by=path or ExtractedBy.PARSER,
                           sku=p.sku, product_name=p.name, unit=p.unit, unit_price=p.price, hsn_sac=p.hsn,
                           gst_rate=p.gst_rate, match_method=m.method, match_confidence=round(m.confidence, 3))
            lines.append(ln)
            if m.method == MatchMethod.FUZZY and m.confidence < LOW_CONF:     # same rule as new orders
                pending_flags.append((ln.line_no, Flag(code=FlagCode.LOW_MATCH_CONFIDENCE, severity=Severity.WARN,
                                                       message=f"product match {m.confidence:.2f}: confirm {p.sku}")))
            pending_flags += [(ln.line_no, f) for f in cost_line(ln, p, q, stock, intra)]
            if uflag:
                pending_flags.append((ln.line_no, uflag))
            dup = [x.line_no for x in lines[:-1] if x.sku == p.sku and x.line_no not in removed]
            if dup:
                pending_flags.append((ln.line_no, Flag(code=FlagCode.CONFLICTING_VALUES, severity=Severity.WARN,
                                                       message=f"{p.sku} is already line {dup[0]}: add to it instead?")))
            revs.append(RevisionChange(action=ch.action, source_text=ch.source_text, target_line_no=ln.line_no,
                                       sku=p.sku, new_qty=q))
            continue
        ln = find_line(ch, n)
        if ln is None:
            revs.append(RevisionChange(action=ch.action, source_text=ch.source_text,
                                       old_qty=ch.old_qty_as_written, new_qty=new))
            continue
        if ch.action == ChangeAction.REMOVE_ITEM:
            removed.add(ln.line_no)
            revs.append(RevisionChange(action=ch.action, source_text=ch.source_text, target_line_no=ln.line_no,
                                       sku=ln.sku, old_qty=ln.qty))
            continue
        # CHANGE_QTY (REPLACE_ITEM is not read deterministically; the LLM may return it)
        p = master.product(ln.sku) if ln.sku else None
        if ch.action != ChangeAction.CHANGE_QTY or p is None or new is None:
            add(FlagCode.CONFLICTING_VALUES, Severity.BLOCK, f"change {n}: '{ch.action.value}' needs a manual edit")
            revs.append(RevisionChange(action=ch.action, source_text=ch.source_text, target_line_no=ln.line_no,
                                       sku=ln.sku, old_qty=ln.qty, new_qty=new))
            continue
        q, uflag = to_master_qty(new, ch.unit_as_written, p)
        if q is not None and q <= 0:
            add(FlagCode.QTY_MISMATCH, Severity.BLOCK, f"change {n}: new quantity {q}; use a removal instead")
        revs.append(RevisionChange(action=ch.action, source_text=ch.source_text, target_line_no=ln.line_no,
                                   sku=ln.sku, old_qty=ln.qty, new_qty=q))
        pending_flags += [(ln.line_no, f) for f in cost_line(ln, p, q, stock, intra)]
        if uflag:
            pending_flags.append((ln.line_no, uflag))

    proposed = [ln for ln in lines if ln.line_no not in removed]
    index = {ln.line_no: i for i, ln in enumerate(proposed)}
    for line_no, f in pending_flags:
        if line_no in index:
            f.line_index = index[line_no]
            flags.append(f)

    return DraftSalesOrder(
        message_id=c.message_id, intent=intent, customer_id=orig.customer_id, customer_po_ref=orig.customer_po_ref,
        seller_gstin=orig.seller_gstin, buyer_gstin=orig.buyer_gstin, place_of_supply=orig.place_of_supply,
        requested_delivery=orig.requested_delivery, extraction_path=path, lines=proposed,
        revises_order_ref=orig.order_ref, revision_changes=revs, flags=flags,
    )


if __name__ == "__main__":
    import sys
    from pathlib import Path

    from .fixtures import FixtureStore
    from .preprocess import clean
    from .sources import parse_eml
    from .stages import deterministic, finalise
    from .triage import triage

    store = FixtureStore("data/fixtures")
    for arg in sys.argv[1:]:
        raw = parse_eml(Path(arg).read_bytes())
        c = clean(raw)
        tri = triage(c, store, store)
        print(f"===== {arg}\ntriage: P{int(tri.priority)} {tri.intent.value}  linked: {tri.linked_order_ref}")
        if tri.intent not in (Intent.AMENDMENT, Intent.CANCELLATION):
            continue
        det = deterministic(c, tri, store, store, raw.date)
        print(f"gate: {'skip LLM' if det.gate.skip_llm else 'NEEDS LLM'} ({'; '.join(det.gate.reasons)})")
        for ch in det.order.changes:
            print(f"  read: {ch.action.value:12s} old={ch.old_qty_as_written} new={ch.new_qty_as_written} "
                  f"target={ch.target_as_written!r}  | {ch.source_text}")
        d = finalise(c, tri, det, store, store, store)
        orig = store.by_ref(d.revises_order_ref) if d.revises_order_ref else None
        if orig:
            print(f"  {orig.order_ref} now:   " + "; ".join(f"{ln.line_no}. {ln.sku} x{ln.qty}" for ln in orig.lines))
            print("  proposed:      " + ("; ".join(f"{ln.line_no}. {ln.sku} x{ln.qty}" for ln in d.lines) or "(none)"))
        for r in d.revision_changes:
            print(f"  change: {r.action.value:12s} line={r.target_line_no} sku={r.sku} {r.old_qty} -> {r.new_qty}")
        for f in d.flags:
            if f.severity != Severity.INFO:
                print(f"  FLAG {f.severity.value:5s} {f.code.value:28s} {f.message}")

