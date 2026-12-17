"""Pipeline stages as plain functions. The runtime (step 9) calls these from worker threads.

deterministic(): pre-processed email + triage -> ExtractedOrder from the
deterministic readers, plus the gate decision. Readers are tried in order:
  1. table attachment (CSV / XLSX / PDF); the BODY is parsed as well, because
     "PO attached, also send 5 switches" has items in both places
  2. repeat order ("same as last time") -> copy last approved order
  3. catalogue-driven free-text parser
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal

from .amend import build_revision, read_changes
from .draft import LineInput, build_draft
from .gate import GateDecision, decide
from .match import MatchResult, MatchStatus, ProductMatcher, model_numbers
from .models import (
    CleanEmail,
    DraftSalesOrder,
    ExtractedBy,
    ExtractedItem,
    ExtractedOrder,
    Flag,
    FlagCode,
    Intent,
    MatchMethod,
    Severity,
    SourceKind,
    SourceRef,
)
from .parse.catalogue import ParsedLine, parse_free_text
from .parse.fields import find_delivery, find_gstins, find_po_numbers
from .parse.quantity import Status
from .parse.table import parse_attachments
from .ports import MasterData, OrderHistory, StockProvider
from .preprocess import fields_text
from .triage import REPEAT, Triage
from .verify import uncovered, verify


@dataclass
class DetResult:
    path: ExtractedBy | None
    order: ExtractedOrder
    lines: list[ParsedLine] = field(default_factory=list)
    leftovers: list[str] = field(default_factory=list)
    gate: GateDecision = field(default_factory=lambda: GateDecision(False))
    notes: list[str] = field(default_factory=list)      # e.g. an attachment not read: WARN, but no LLM call


def _repeat_lines(c: CleanEmail, tri: Triage, history: OrderHistory) -> list[ParsedLine]:
    m = REPEAT.search(c.text)
    last = history.last_approved(tri.customer_id) if tri.customer_id else None
    if not m or last is None:
        return []
    out = []
    for ln in last.lines:
        item = ExtractedItem(source_text=m.group(0), description_as_written=ln.description_as_written,
                             quantity=Decimal(ln.qty) if ln.qty is not None else None, unit_as_written=ln.unit,
                             source_ref=SourceRef(kind=SourceKind.REPEAT, order_ref=last.order_ref))
        mr = MatchResult(MatchStatus.RESOLVED, ln.sku, MatchMethod.SKU, 1.0, [(ln.sku, 1.0)],
                         f"copied from {last.order_ref}")
        out.append(ParsedLine(item, mr, Status.OK, ExtractedBy.REPEAT))
    return out


def deterministic(c: CleanEmail, tri: Triage, master: MasterData, history: OrderHistory,
                  received_at: datetime | None = None) -> DetResult:
    ft = fields_text(c)
    ours = master.company().gstin.upper()
    # our own GSTIN often appears too (quoted acknowledgement, "billed by ..."): never the customer's
    gst = [g for g in find_gstins(ft) if g.value != ours]
    pos, deliv = find_po_numbers(ft), find_delivery(ft, received_at)
    order = ExtractedOrder(
        intent=tri.intent,
        customer_gstin=gst[0].value if gst else None,
        customer_po_number=pos[0] if pos else None,
        requested_delivery=deliv[0].text if deliv else None,
    )
    matcher = ProductMatcher(master.products(), master.aliases(tri.customer_id))
    if tri.intent in (Intent.AMENDMENT, Intent.CANCELLATION):
        read = read_changes(c.text, matcher, tri.intent)
        order.changes = read.changes
        reasons = []
        if not read.changes:
            reasons.append("no change read")
        if read.unclear:
            reasons.append(f"{len(read.unclear)} sentence(s) look like changes but could not be read")
        return DetResult(ExtractedBy.PARSER, order, [], read.unclear,
                         GateDecision(not reasons, reasons or ["all changes read deterministically"]))
    if tri.intent != Intent.ORDER:
        return DetResult(None, order, gate=decide([], [], tri.intent))

    path, lines, leftovers = None, [], []
    tables = parse_attachments(c.attachments, matcher, tri.customer_id)
    if tables.lines:
        body_lines, body_left = parse_free_text(c.text, matcher, tri.customer_id)
        path, lines, leftovers = ExtractedBy.TABLE, tables.lines + body_lines, tables.leftovers + body_left
    elif tri.repeat_requested and (rep := _repeat_lines(c, tri, history)):
        path, lines = ExtractedBy.REPEAT, rep
    else:
        path = ExtractedBy.PARSER
        lines, leftovers = parse_free_text(c.text, matcher, tri.customer_id)
    order.items = [ln.item for ln in lines]
    return DetResult(path, order, lines, leftovers, decide(lines, leftovers, tri.intent), tables.notes)


def finalise(c: CleanEmail, tri: Triage, det: DetResult, master: MasterData, stock: StockProvider,
             history: OrderHistory, llm_order: ExtractedOrder | None = None,
             extra_flags: list[Flag] | None = None) -> DraftSalesOrder:
    """Verify + build the draft.

    llm_order: the LLM's items replace the deterministic BODY items; attachment lines
    stay from the table reader (the model only sees the body). Order-level fields the
    LLM left empty are filled from the deterministic regexes. Intent stays triage's
    (a disagreement is flagged). Every item-like line the parser saw must be quoted
    by some LLM item, else ITEM_NOT_COVERED (catches dropped items).
    extra_flags: e.g. an LLM failure flag; the deterministic partial result is drafted.
    Nothing an extractor returns is dropped silently: items in an amendment email and
    changes in an order email are not used, so each one is flagged for the reviewer.
    """
    flags: list[Flag] = list(extra_flags or [])
    if tri.doubt:
        flags.append(Flag(code=FlagCode.INTENT_UNCERTAIN, severity=Severity.WARN, message=tri.doubt))
    for note in det.notes:
        flags.append(Flag(code=FlagCode.LEFTOVER_TEXT, severity=Severity.WARN, message=note))
    if llm_order is not None:
        # Attachment rows come from the table reader. The model only sees the body, so it cannot
        # return them (its schema has no source_ref). An extractor that DOES return attachment rows
        # (a future table-aware model, or the eval's tamper test) replaces them: no duplicates.
        returns_att = any(it.source_ref.kind == SourceKind.ATTACHMENT for it in llm_order.items)
        att = [] if returns_att else [ln for ln in det.lines if ln.item.source_ref.kind == SourceKind.ATTACHMENT]
        order = llm_order.model_copy(update={
            "items": [ln.item for ln in att] + list(llm_order.items),
            "intent": tri.intent,
            "customer_gstin": llm_order.customer_gstin or det.order.customer_gstin,
            "customer_po_number": llm_order.customer_po_number or det.order.customer_po_number,
            "requested_delivery": llm_order.requested_delivery or det.order.requested_delivery,
        })
        if llm_order.intent != tri.intent:
            flags.append(Flag(code=FlagCode.CONFLICTING_VALUES, severity=Severity.WARN,
                              message=f"model read intent '{llm_order.intent.value}', triage '{tri.intent.value}'"))
        seen = [ln.item.source_text for ln in det.lines if ln.item.source_ref.kind == SourceKind.BODY]
        seen += [ch.source_text for ch in det.order.changes]
        for seg in uncovered(seen + det.leftovers, order):
            flags.append(Flag(code=FlagCode.ITEM_NOT_COVERED, severity=Severity.WARN,
                              message=f"no extracted item quotes this line: '{seg}'"))
        inputs = [LineInput(ln.item, ln.extracted_by, ln.match) for ln in att] + \
                 [LineInput(it, ExtractedBy.LLM) for it in llm_order.items]
        path, leftovers = ExtractedBy.LLM, []
    else:
        order = det.order
        inputs = [LineInput(ln.item, ln.extracted_by, ln.match) for ln in det.lines]
        path, leftovers = det.path, det.leftovers
    flags += verify(order, c, tri.injection_suspected, model_numbers(master.products()))
    is_change = tri.intent in (Intent.AMENDMENT, Intent.CANCELLATION)
    for it in (order.items if is_change else []):
        flags.append(Flag(code=FlagCode.LEFTOVER_TEXT, severity=Severity.WARN,
                          message=f"listed as a new item, but this email changes an order: '{it.source_text}' "
                                  "is NOT in the proposal; add it by hand if wanted"))
    for ch in (order.changes if not is_change else []):
        flags.append(Flag(code=FlagCode.LEFTOVER_TEXT, severity=Severity.WARN,
                          message=f"change wording in a new order: '{ch.source_text}' was not applied; check it"))
    if is_change:
        return build_revision(c, tri.intent, tri.linked_order_ref, order, path=path, master=master, stock=stock,
                              history=history, flags=flags, unclear=leftovers)
    return build_draft(c, order, inputs, path=path, master=master, stock=stock, history=history,
                       verify_flags=flags, leftovers=leftovers)
