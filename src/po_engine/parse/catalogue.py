"""Catalogue-driven free-text parser: lists AND paragraphs.

We don't try to understand English. We look for OUR products in the text (brands,
models, families, SKUs, customer aliases) and for the quantity that belongs to each.

  1. Body -> lines -> sentences (split at . ! ? followed by a space; not after "Rs." etc.,
     not before a digit or a lowercase word).
  2. Sentence -> pieces at ", " "; " " and " " & " " along with " (never inside brackets).
  3. Each piece is classified: does it have a product HEAD word (Latitude, TP-Link switch,
     TL-SG1024D, a customer alias)? how many quantities?
  4. Pieces are grouped into items (product-anchored):
       spec attach      a piece with no head and no quantity ("512GB SSD", "for the lab")
                        joins the product before it
       quantity attach  a product with no quantity takes the quantity-only piece on its
                        RIGHT ("..., quantity ten", "..., 3 of them"), else on its LEFT
       contested        a quantity two products could claim ("Latitude, 10, TP-Link switch")
                        or "10 each" after two products: given to NEITHER -> leftover (never guessed)
  5. Each product group -> one item; filler words are trimmed from the ends of its quote
     ("We would like to order", "for the new branch"), never unknown words, and the quote
     is always a contiguous substring of the email.
  6. Text with no catalogue word but item-like (a quantity with a count unit, an "x"/"qty"
     marker, an order verb in its sentence, or a list line "<words> - 25") is a LEFTOVER:
     something the customer asked for that we cannot read or do not stock. Flagged, never
     dropped, never given a SKU. Leftovers send the email to the LLM / a reviewer.

Every source_text is a substring of the cleaned body.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from ..match import MatchResult, MatchStatus, ProductMatcher
from ..models import ExtractedBy, ExtractedItem, SourceRef
from .fields import DELIVERY_RE, PO_RE, URGENT_RE
from .quantity import COUNT_UNITS, Candidate, Derivation, Status, derive

I = re.IGNORECASE
NUMBERING = re.compile(r"^\s*(?:\(?\d{1,3}[.)]|[-*•])\s+")
SPLIT = re.compile(r",\s+|;\s*|\s+and\s+(?=\S)", I)
LEAD_IN = re.compile(r"^\s*(?:(?:please|pls|plz|kindly)\s+)?(?:also\s+)?(?:send|supply|dispatch|deliver|need)\s+", I)
TRAIL = re.compile(r"(?:\s+(?:urgently|asap|immediately|please))*[\s.,;:!]*$", I)
KEEP_DOT = re.compile(r"\b(?:nos?|pcs?)\.$", I)
DESC_TRIM = re.compile(r"^[\s:\-,]*(?:qty|quantity)?[\s:\-,]*|[\s:\-,]+$|\s+x\s*$", I)
BLANK_KINDS = {"price", "packaging", "date", "range"}   # identifiers (16GB, i5-1335U) and models stay: they name the product


@dataclass
class ParsedLine:
    item: ExtractedItem
    match: MatchResult
    qty_status: Status
    extracted_by: ExtractedBy = ExtractedBy.PARSER


def trim_segment(seg: str) -> str:
    s = NUMBERING.sub("", seg)
    s = LEAD_IN.sub("", s)
    if KEEP_DOT.search(s.rstrip()):
        return s.strip()
    return TRAIL.sub("", s).strip()


def matching_text(d: Derivation, only_quantity: bool = False) -> str:
    """The segment with quantities, prices, packaging, IDs and PO/date phrases blanked out.

    only_quantity (item parser): blank only THE quantity (or, if none was chosen, numbers
    with a unit/marker). Other numbers stay, so the matcher's number rule sees them:
    "Latitude 7440 i7 ... - 4 nos" must NOT match the Latitude 5440 just because 7440 was
    blanked as "another quantity". Default (amend.py): blank every candidate."""
    chars = list(d.text)

    def blank(s: int, e: int) -> None:
        for i in range(s, e):
            chars[i] = " "

    if only_quantity:
        cands = [d.quantity] if d.quantity else [c for c in d.candidates if c.unit or c.marker]
    else:
        cands = d.candidates
    for c in cands:
        blank(c.start, c.end)
    for sp in d.excluded:
        if sp.kind in BLANK_KINDS:
            blank(sp.start, sp.end)
    t = "".join(chars)
    for rx in (PO_RE, DELIVERY_RE):
        for mt in rx.finditer(t):
            blank(mt.start(), mt.end())
        t = "".join(chars)
    return t


def describe_as_written(d: Derivation) -> str:
    if d.quantity is None:
        return " ".join(d.text.split())
    q = d.quantity
    rest = d.text[:q.start] + " " + d.text[q.end:]
    for p in sorted((s for s in d.excluded if s.kind == "price"), key=lambda s: -s.start):
        rest = rest.replace(p.text, " ")
    return " ".join(DESC_TRIM.sub("", " ".join(rest.split())).split())


SPEC_KINDS = {"model", "measure", "identifier", "spec_no", "dimension"}


def looks_item_like(d: Derivation, mtext: str, matcher: ProductMatcher) -> bool:
    """Could this be an order line we failed to read? If yes it must NOT be dropped silently.
    Catalogue words plus a quantity, a count unit, or product spec numbers (16 GB, 840, i7) all count."""
    has_count_unit = any(c.unit in COUNT_UNITS for c in d.candidates)
    if has_count_unit:
        return True
    if not matcher.mentions_catalogue(mtext):
        return False
    return bool(d.candidates) or any(s.kind in SPEC_KINDS for s in d.excluded)


# ---------------------------------------------------------------- sentences and pieces

SENT_END = re.compile(r"[.!?]+(?=\s)")
NO_SPLIT_AFTER = {"rs", "mr", "ms", "mrs", "dr", "st", "pvt", "ltd", "co", "inc", "approx", "eg", "ie", "vs", "etc",
                  "sr", "qty"}
# "5 nos. Cisco switch": the dot after a count unit usually does NOT end the sentence. It does
# only when the next word clearly starts one ("10 nos. We also need ...").
UNIT_ABBREV = {"no", "nos", "pc", "pcs", "unit", "units", "pce", "ea"}
STARTERS = {"we", "please", "pls", "kindly", "also", "our", "thanks", "thank", "regards", "i", "it", "this", "the",
            "can", "could", "request", "need", "delivery", "let", "and", "further", "additionally", "plus", "hope"}
# no " plus ": it is part of product names ("ProLiant ML30 Gen10 Plus")
PIECE_SPLIT = re.compile(r",\s+|;\s*|\s+(?:and|&|along with|as well as)\s+(?=\S)", I)
EACH_RE = re.compile(r"\b(?:each|both|all)\b", I)
SHARE_RE = re.compile(r"\b(?:each|both)\b", I)      # "5 each", "5 of each", "5 of both": one qty, several items
ORDER_VERB = re.compile(r"\b(?:need|needs|needed|require|required|requirement|order|ordering|send|supply|"
                        r"purchase|buy|arrange|provide|want)\b", I)
LIST_QTY = re.compile(r"[-:=]\s*\d+(?:\.\d+)?\s*(?:nos?\.?|pcs?\.?|units?|sets?)?\s*$", I)
MAX_QTY = 100000        # 6+ digit numbers are phone numbers / codes, not order quantities


def sentences(line: str) -> list[str]:
    """Split one line into sentences: only where the next word starts with a capital letter,
    not after "Rs." "Mr." ..., and after a count unit ("5 nos. Cisco ...") only when the next
    word is a sentence starter ("10 nos. We also need ...")."""
    out, start = [], 0
    for m in SENT_END.finditer(line):
        rest = line[m.end():].lstrip()
        if not rest[:1].isupper():
            continue
        if m.group(0) == ".":
            w = re.search(r"([A-Za-z]+)\.?$", line[start:m.start()])
            before = w.group(1).lower() if w else ""
            nxt_word = re.match(r"[A-Za-z]+", rest)
            if before in NO_SPLIT_AFTER:
                continue
            if before in UNIT_ABBREV and not (nxt_word and nxt_word.group(0).lower() in STARTERS):
                continue
        out.append(line[start:m.end()])
        start = m.end()
    out.append(line[start:])
    return [x for x in out if x.strip()]


def _pieces(sent: str) -> list[tuple[int, int]]:
    depth, at = 0, []
    for ch in sent:
        at.append(depth)
        depth += (ch == "(") - (ch == ")")
    out, start = [], 0
    for m in PIECE_SPLIT.finditer(sent):
        if at[m.start()] > 0:
            continue                      # "(16 gig ram, 512 ssd)" stays with its product
        out.append((start, m.start()))
        start = m.end()
    out.append((start, len(sent)))
    return [(a, b) for a, b in out if sent[a:b].strip()]


def real_quantities(text: str, d: Derivation) -> list[Candidate]:
    """Quantity candidates that can be order quantities: not inside a delivery / PO phrase
    ("by 20 Dec", "within 3 days", "PO 4471") and not a 6+ digit number (phone, code)."""
    blocked = [m.span() for rx in (DELIVERY_RE, PO_RE, URGENT_RE) for m in rx.finditer(text)]
    return [c for c in d.candidates if c.value < MAX_QTY
            and not any(c.start < e and s < c.end for s, e in blocked)]


@dataclass
class _Piece:
    start: int
    end: int
    head: bool
    qty: int
    each: bool
    share: bool = False


def _group(sent: str, matcher: ProductMatcher, customer_id: str | None) -> list[tuple[str, str, str | None]]:
    """Sentence -> [(kind, text, own)]: kind "item" (has a product head), "contested" (a quantity
    two products could claim) or "other" (no product head: unknown item or filler).
    own: for a SHARED quantity ("Latitude ... and TP-Link ..., 5 each") the item's quote runs on
    to "5 each" (so it contains its quantity); own is the product's own text, used for matching."""
    P = []
    for a, b in _pieces(sent):
        t = sent[a:b]
        d = derive(t, matcher.model_numbers)
        P.append(_Piece(a, b, any(h for _, _, h in matcher.content_spans(t, customer_id)),
                        len(real_quantities(d.text, d)), bool(EACH_RE.search(t)), bool(SHARE_RE.search(t))))
    # pass 1: specs / filler join the product before them
    groups: list[list[int]] = []
    for i, p in enumerate(P):
        if not p.head and p.qty == 0 and groups and any(P[j].head for j in groups[-1]):
            groups[-1].append(i)
        else:
            groups.append([i])

    def head(g):
        return any(P[j].head for j in g)

    def qty(g):
        return sum(P[j].qty for j in g)

    def qonly(k):
        return 0 <= k < len(groups) and not head(groups[k]) and qty(groups[k]) > 0

    def needs(k):
        return 0 <= k < len(groups) and head(groups[k]) and qty(groups[k]) == 0

    # pass 1b: SHARED quantity. A quantity-only piece saying "each"/"both" ("5 each", "5 of both")
    # goes to the whole run of products right before it, if NONE of them has its own quantity
    # (the run stops at a product that has one). "both" needs exactly two products.
    share_runs: dict[int, list[int]] = {}   # quantity group -> product groups
    for r in range(len(groups)):
        g = groups[r]
        if not (qonly(r) and qty(g) == 1 and any(P[j].share for j in g)):
            continue
        run, k = [], r - 1
        while needs(k):
            run.insert(0, k)
            k -= 1
        both = re.search(r"\bboth\b", sent[P[g[0]].start:P[g[-1]].end], I)
        if len(run) >= 2 and (not both or len(run) == 2):
            share_runs[r] = run
    in_shared = {k for run in share_runs.values() for k in run} | set(share_runs)

    # pass 2: products without a quantity take the quantity-only piece next to them
    claimed: dict[int, int] = {}            # quantity group -> product group
    contested: set[int] = set()
    for k in range(len(groups)):
        if not needs(k) or k in in_shared:
            continue
        r, l = k + 1, k - 1
        if qonly(r) and r not in claimed and r not in contested and r not in in_shared:
            # the NEXT product could want it too, unless it has its own quantity on its right
            rival = needs(r + 1) and not qonly(r + 2)
            shared = any(P[j].each for j in groups[r]) and needs(l)
            if rival or shared:
                contested.add(r)
            else:
                claimed[r] = k
            continue
        if qonly(l) and l not in claimed and l not in contested and l not in in_shared:
            if needs(l - 1):
                contested.add(l)
            else:
                claimed[l] = k
    merged = {k: list(g) for k, g in enumerate(groups)}
    for q, k in claimed.items():
        merged[k] = sorted(merged[k] + merged.pop(q))
    share_end = {}                          # product group -> end of its shared "5 each"
    for q, run in share_runs.items():
        end = P[merged.pop(q)[-1]].end
        for k in run:
            share_end[k] = end
    out = []
    for k in sorted(merged):
        g = merged[k]
        text = sent[P[g[0]].start:P[g[-1]].end]
        if k in share_end:
            own = _content_trim(text, matcher, customer_id)
            quote = _content_trim(sent[P[g[0]].start:share_end[k]], matcher, customer_id, trail=False)
            out.append(("item", quote.rstrip(" ,.;:!?"), own))
            continue
        kind = "item" if head(g) else "contested" if k in contested else "other"
        out.append((kind, _content_trim(text, matcher, customer_id) if kind == "item" else text, None))
    return out


# Words trimmed from the ENDS of an item's quote: prose around the item, never part of a product.
# Only these are cut; an unknown word stops the trim ("carry case for Latitude 5440" keeps
# "carry case for", so it can never be matched to the laptop itself).
LEAD_FILLER = {"hi", "hello", "dear", "sir", "madam", "team", "we", "i", "would", "like", "to", "order", "please",
               "pls", "plz", "kindly", "send", "supply", "dispatch", "deliver", "arrange", "provide", "need", "needs",
               "require", "required", "want", "also", "the", "a", "an", "for", "our", "new", "lab", "can", "could",
               "you", "us", "me", "following", "below", "of", "purchase", "buy", "place", "get", "and", "then",
               "further", "additionally", "in", "this", "these", "those", "is", "are", "be", "it", "as", "well"}
TRAIL_FILLER = {"for", "the", "new", "branch", "lab", "our", "too", "each", "only", "urgently", "asap", "please",
                "of", "them", "those", "ones", "as", "well", "also", "thanks", "thank", "you", "required", "needed",
                "at", "earliest", "immediately", "soon", "possible", "in", "to", "be", "delivered", "us", "it"}
_WORDTOK = re.compile(r"\S+")


def _content_trim(text: str, matcher: ProductMatcher, customer_id: str | None, trail: bool = True) -> str:
    """Cut filler words from both ends of an item's text:
    "We would like to order 10 Latitude 5440 i5 laptops for the new branch" -> "10 Latitude 5440 i5 laptops"."""
    toks = list(_WORDTOK.finditer(text))

    def filler(m, words):
        return m.group(0).strip(",.;:!?()'\"").lower() in words

    i, j = 0, len(toks)
    while i < j and filler(toks[i], LEAD_FILLER):
        i += 1
    while trail and j > i and filler(toks[j - 1], TRAIL_FILLER):
        j -= 1
    if i >= j:
        return text
    return text[toks[i].start():toks[j - 1].end()].rstrip(",.;:!?")


def _unknown_item(core: str, sent: str, list_line: bool, matcher: ProductMatcher) -> bool:
    """No catalogue product here: is it still something the customer is ordering?
    Yes if a real quantity has a count unit or a qty/x marker, if the line is a list line, if an
    order verb is in this piece, or if the piece STARTS with its quantity in a sentence with an
    order verb ("We need 15 office chairs and 4 whiteboards"). Not: "change all prices to 0"."""
    d = derive(core, matcher.model_numbers)
    qs = [c for c in real_quantities(d.text, d) if c.value > 0]
    if not qs:
        return False
    qty_led = d.text.lstrip()[:1].isdigit() or qs[0].start <= len(d.text) - len(d.text.lstrip()) + 1
    return (any(c.unit in COUNT_UNITS for c in qs) or any(c.marker for c in qs) or list_line
            or bool(ORDER_VERB.search(core)) or (qty_led and bool(ORDER_VERB.search(sent))))


# ---------------------------------------------------------------- main

def parse_free_text(text: str, matcher: ProductMatcher, customer_id: str | None = None
                    ) -> tuple[list[ParsedLine], list[str]]:
    lines: list[ParsedLine] = []
    leftovers: list[str] = []
    for raw in text.split("\n"):
        line = NUMBERING.sub("", raw).strip()
        if not line:
            continue
        list_line = bool(NUMBERING.match(raw)) or bool(LIST_QTY.search(line))
        for sent in sentences(line):
            for kind, seg, own in _group(sent, matcher, customer_id):
                core = trim_segment(seg) if own is None else seg
                if not core:
                    continue
                if kind == "contested":
                    leftovers.append(core)
                    continue
                if kind == "other":
                    if _unknown_item(core, sent, list_line, matcher):
                        leftovers.append(_content_trim(core, matcher, customer_id))
                    continue
                d = derive(core, matcher.model_numbers)
                d_own = d if own is None else derive(trim_segment(own), matcher.model_numbers)
                mtext = matching_text(d_own, only_quantity=True)
                m = matcher.match(mtext, customer_id)
                if m.status == MatchStatus.NONE:
                    # Quantity read cleanly and it names catalogue words: it IS an item, we just
                    # can't pick the product. That is a human decision (flag), not an LLM one.
                    if not (d.status == Status.OK and matcher.mentions_catalogue(mtext)):
                        if looks_item_like(d, mtext, matcher) or real_quantities(d.text, d):
                            leftovers.append(core)
                        continue
                q = d.quantity
                item = ExtractedItem(
                    source_text=core,
                    description_as_written=describe_as_written(d_own),
                    quantity=q.value if q else None,
                    unit_as_written=q.unit_text if q else None,
                    price_as_written=d.prices[0] if d.prices else None,
                    source_ref=SourceRef(),
                )
                lines.append(ParsedLine(item, m, d.status))
    return lines, leftovers


if __name__ == "__main__":
    import sys
    from pathlib import Path

    from ..fixtures import FixtureStore
    from ..preprocess import clean
    from ..sources import parse_eml

    store = FixtureStore("data/fixtures")
    for arg in sys.argv[1:]:
        c = clean(parse_eml(Path(arg).read_bytes()))
        cust = store.customer_by_sender(c.sender)
        pm = ProductMatcher(store.products(), store.aliases(cust.id if cust else None))
        lines, left = parse_free_text(c.text, pm, cust.id if cust else None)
        print(f"===== {arg}  customer={cust.id if cust else None}")
        for ln in lines:
            it, m = ln.item, ln.match
            print(f"  qty={it.quantity} {it.unit_as_written or '':7s} [{ln.qty_status.value:9s}] "
                  f"-> {m.status.value:9s} {m.sku or '-':16s} {m.method.value:5s} {m.confidence:.2f}  | {it.source_text}")
        for lo in left:
            print(f"  LEFTOVER: {lo}")
