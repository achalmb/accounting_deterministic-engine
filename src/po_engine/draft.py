"""Draft sales order assembly: ExtractedOrder (as written) -> DraftSalesOrder (what it means for us).

Everything that decides money comes from master data, never from the email:
  SKU, product name, unit, price, HSN, GST rate  <- product master
  customer, buyer GSTIN, place of supply         <- customer master
  seller GSTIN                                   <- company row
A price written in the email is compared with the list price and flagged if
it differs. It is never used.

Per line:
  * product: the precomputed match (parser/table/repeat) or a fresh match on
    description_as_written (LLM lines)
  * quantity converted to the product's master unit (dozen -> x12,
    metres -> rolls when the roll length is known). Anything else is flagged.
  * stock: available now, and the shortfall. Reservation happens at APPROVAL
    (backend), not here.
  * tax: PROVISIONAL taxable value and CGST/SGST or IGST, so reviewers see
    totals. The tax invoice (phase 2) recomputes and owns the final numbers.

Flag severities: BLOCK = cannot approve until fixed; WARN = reviewer must look;
INFO = context only (shortfall, relative delivery date).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

from .match import MatchResult, MatchStatus, ProductMatcher, match_customer
from .models import (
    CleanEmail,
    DraftLine,
    DraftSalesOrder,
    ExtractedBy,
    ExtractedItem,
    ExtractedOrder,
    Flag,
    FlagCode,
    Intent,
    MatchMethod,
    Product,
    Severity,
)
from .parse.quantity import canon_unit
from .ports import MasterData, OrderHistory, StockProvider

LOW_CONF = 0.75
CENT = Decimal("0.01")
MULTIPLIERS = {"dozen": Decimal(12)}
# Master units where one unit IS one physical piece, so "10 pcs" = 10 units.
# Deliberately NOT pack/box/roll/pair: "5 pcs" of a "box of 10" may mean 5 items or 5 boxes.
PIECE_UNITS = {"length"}


@dataclass
class LineInput:
    item: ExtractedItem
    extracted_by: ExtractedBy
    match: MatchResult | None = None


def _tidy(d: Decimal) -> Decimal:
    """6.0 -> 6, 1.50 -> 1.5 (without the 1E+2 that Decimal.normalize gives for 100)."""
    return d.quantize(Decimal(1)) if d == d.to_integral_value() else d.normalize()


def to_master_qty(qty: Decimal | None, unit_written: str | None, p: Product) -> tuple[Decimal | None, Flag | None]:
    """Convert an as-written quantity to the product's master unit, or explain why not."""
    if qty is None:
        return None, None
    q, u = Decimal(qty), canon_unit(unit_written)
    if u is None or u == p.unit:
        return q, None
    if u in MULTIPLIERS:
        conv = _tidy(q * MULTIPLIERS[u])
        return conv, Flag(code=FlagCode.UNIT_CONVERSION_NEEDED, severity=Severity.INFO,
                          message=f"{q} {unit_written} converted to {conv} {p.unit}")
    if u == "nos" and p.unit in PIECE_UNITS:
        return q, Flag(code=FlagCode.UNIT_CONVERSION_NEEDED, severity=Severity.INFO,
                       message=f"{q} {unit_written} read as {q} {p.unit}(s) (one piece = one {p.unit})")
    if u == "m" and p.unit == "roll" and p.attributes.get("roll_length_m"):
        per = Decimal(p.attributes["roll_length_m"])
        rolls = _tidy(q / per)
        if rolls == rolls.to_integral_value():
            return rolls, Flag(code=FlagCode.UNIT_CONVERSION_NEEDED, severity=Severity.INFO,
                               message=f"{q} m converted to {rolls} roll(s) of {per} m")
        return None, Flag(code=FlagCode.UNIT_CONVERSION_NEEDED, severity=Severity.BLOCK,
                          message=f"{q} m is not a whole number of {per} m rolls")
    return None, Flag(code=FlagCode.UNIT_CONVERSION_NEEDED, severity=Severity.BLOCK,
                      message=f"ordered in '{unit_written}', product is sold per '{p.unit}'")


def provisional_tax(taxable: Decimal, rate: Decimal, intra_state: bool):
    if intra_state:
        half = (taxable * rate / Decimal(200)).quantize(CENT, ROUND_HALF_UP)
        return half, half, None
    return None, None, (taxable * rate / Decimal(100)).quantize(CENT, ROUND_HALF_UP)


def cost_line(line: DraftLine, p: Product, q: Decimal | None, stock: StockProvider,
              intra: bool | None) -> list[Flag]:
    """Set qty, stock and provisional tax on a line priced from product p. Returns INFO flags."""
    flags = []
    line.qty = q
    line.taxable_value = line.cgst = line.sgst = line.igst = None
    st = stock.stock(p.sku)
    if st is not None and q is not None:
        line.stock_available = st.available
        line.shortfall = max(Decimal(0), q - st.available)
        if line.shortfall > 0:
            flags.append(Flag(code=FlagCode.SHORTFALL, severity=Severity.INFO,
                              message=f"short by {line.shortfall} {p.unit} (available {st.available})"))
    if q is not None:
        line.taxable_value = (q * p.price).quantize(CENT, ROUND_HALF_UP)
        if intra is not None:
            line.cgst, line.sgst, line.igst = provisional_tax(line.taxable_value, p.gst_rate, intra)
    return flags


def build_draft(c: CleanEmail, order: ExtractedOrder, inputs: list[LineInput], *, path: ExtractedBy | None,
                master: MasterData, stock: StockProvider, history: OrderHistory,
                verify_flags: list[Flag] | None = None, leftovers: list[str] | None = None) -> DraftSalesOrder:
    flags: list[Flag] = list(verify_flags or [])
    company = master.company()

    def add(code, sev, msg, i=None, **details):
        flags.append(Flag(code=code, severity=sev, message=msg, line_index=i, details=details))

    # ---- customer
    gstin = order.customer_gstin
    if gstin and gstin.strip().upper() == company.gstin.upper():
        # any extractor can pick up OUR GSTIN (quoted acknowledgement, "billed by ..."): never the buyer's
        add(FlagCode.CONFLICTING_VALUES, Severity.WARN, f"GSTIN {gstin} read from the email is our own; ignored")
        gstin = None
    cm = match_customer(gstin, order.customer_name, c.sender, master)
    cust = cm.customer
    if cust is None:
        msg = f"new customer: sender {c.sender} is not on file"
        hint = {}
        if cm.name_hint:
            msg += (f" (company name resembles {cm.name_hint.id} {cm.name_hint.name}; names can repeat, "
                    "link only after checking GSTIN/contact)")
            hint = {"name_hint": cm.name_hint.id}
        add(FlagCode.CUSTOMER_UNRESOLVED, Severity.BLOCK, msg, **hint)
    elif cm.method == "gstin" and (cm.sender_customer is None or cm.sender_customer.id != cust.id):
        # anyone can type a customer's GSTIN: without a registered sender this could be impersonation
        who = f"registered for {cm.sender_customer.id}" if cm.sender_customer else "not on file"
        add(FlagCode.CONFLICTING_VALUES, Severity.BLOCK,
            f"GSTIN in the email is {cust.id}'s, but sender {c.sender} is {who}: confirm with {cust.name} "
            "before approving")
    pos = cust.state_code if cust else None
    intra = pos == company.state_code if pos else None

    # ---- order-level checks
    po = order.customer_po_number
    if cust and po and history.by_po(cust.id, po):
        add(FlagCode.DUPLICATE_PO, Severity.WARN, f"PO {po} already exists for {cust.id}")
    if order.requested_delivery and not re.search(r"\b\d{4}\b", order.requested_delivery):
        add(FlagCode.DELIVERY_DATE_RELATIVE, Severity.INFO, f"'{order.requested_delivery}': confirm the date")
    for lo in leftovers or []:
        add(FlagCode.LEFTOVER_TEXT, Severity.WARN, f"item-like text not read: '{lo}'")
    if order.intent == Intent.ORDER and not inputs:
        add(FlagCode.ITEM_UNRESOLVED, Severity.BLOCK, "no items found in the email")

    # ---- lines
    matcher = None
    lines: list[DraftLine] = []
    for i, li in enumerate(inputs):
        it, m = li.item, li.match
        if m is None:
            matcher = matcher or ProductMatcher(master.products(), master.aliases(cust.id if cust else None))
            m = matcher.match(it.description_as_written, cust.id if cust else None)
        p = master.product(m.sku) if m.sku else None
        # match_method/confidence describe how the SKU ON THIS LINE was found. With no SKU there is
        # no method (an AMBIGUOUS match scores high but chose nothing): the candidates go in the flag.
        line = DraftLine(line_no=i + 1, source_text=it.source_text, source_ref=it.source_ref,
                         description_as_written=it.description_as_written, extracted_by=li.extracted_by,
                         match_method=m.method if p else MatchMethod.NONE,
                         match_confidence=round(m.confidence, 3) if p else 0.0)
        if p is None:
            reason = m.reason or "no product matched"
            add(FlagCode.ITEM_UNRESOLVED, Severity.BLOCK, f"pick the product: {reason}", i,
                candidates=[s for s, _ in m.candidates[:5]])
            line.qty = Decimal(it.quantity) if it.quantity is not None else None
            lines.append(line)
            continue
        if m.status == MatchStatus.RESOLVED and m.method == MatchMethod.FUZZY and m.confidence < LOW_CONF:
            add(FlagCode.LOW_MATCH_CONFIDENCE, Severity.WARN, f"product match {m.confidence:.2f}: confirm {p.sku}", i)
        line.sku, line.product_name, line.unit = p.sku, p.name, p.unit
        line.unit_price, line.hsn_sac, line.gst_rate = p.price, p.hsn, p.gst_rate
        q, uflag = to_master_qty(it.quantity, it.unit_as_written, p)
        if uflag:
            uflag.line_index = i
            flags.append(uflag)
        if it.price_as_written is not None and Decimal(it.price_as_written) != p.price:
            add(FlagCode.PRICE_DIFFERS_FROM_LIST, Severity.WARN,
                f"customer wrote Rs {it.price_as_written}, list price Rs {p.price} (list price used)", i,
                written=str(it.price_as_written), list=str(p.price))
        for f in cost_line(line, p, q, stock, intra):
            f.line_index = i
            flags.append(f)
        lines.append(line)

    return DraftSalesOrder(
        message_id=c.message_id, intent=order.intent, customer_id=cust.id if cust else None,
        customer_po_ref=po, seller_gstin=company.gstin,
        buyer_gstin=(cust.gstin if cust else None) or gstin, place_of_supply=pos,
        requested_delivery=order.requested_delivery, extraction_path=path, lines=lines, flags=flags,
        notes=order.notes,
    )


def needs_attention(flags: list[Flag], line_index: int | None) -> bool:
    """True if a WARN/BLOCK flag applies to this line (or to the whole order when line_index is None)."""
    return any(f.severity != Severity.INFO and f.line_index == line_index for f in flags)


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
        det = deterministic(c, tri, store, store, raw.date)
        print(f"===== {arg}\ntriage: P{int(tri.priority)} {tri.intent.value}   path: {det.path and det.path.value}   "
              f"gate: {'skip LLM' if det.gate.skip_llm else 'NEEDS LLM'} ({'; '.join(det.gate.reasons)})")
        if tri.intent != Intent.ORDER:
            continue
        d = finalise(c, tri, det, store, store, store)
        tot = sum((ln.taxable_value or 0) for ln in d.lines)
        tax = sum((ln.cgst or 0) + (ln.sgst or 0) + (ln.igst or 0) for ln in d.lines)
        print(f"customer: {d.customer_id}  PO: {d.customer_po_ref}  place of supply: {d.place_of_supply}  "
              f"delivery: {d.requested_delivery}")
        for ln in d.lines:
            print(f"  {ln.line_no:2d}. {ln.sku or '???':16s} qty={ln.qty} {ln.unit or '':6s} @ {ln.unit_price}  "
                  f"avail={ln.stock_available} short={ln.shortfall}  [{ln.extracted_by.value}/{ln.match_method.value} "
                  f"{ln.match_confidence}]  | {ln.source_text}")
        print(f"  taxable Rs {tot}   output GST (provisional) Rs {tax}")
        for f in d.flags:
            where = f"line {f.line_index + 1}" if f.line_index is not None else "order"
            print(f"  FLAG {f.severity.value:5s} {f.code.value:24s} {where:8s} {f.message}")
