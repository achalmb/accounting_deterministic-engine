"""Quantity / unit grammar.

ONE module, used in two places:
  * the catalogue parser, to read the quantity next to a matched product;
  * the re-derivation gate, to check an extracted quantity against its own
    source_text.
Because both use the same code, an improvement to one improves both.

Core idea: an item line is full of numbers, and most of them are not
quantities. "Dell Latitude 5440 i5 16 GB 512 GB SSD - 10 nos" has five numbers,
but only 10 is the quantity. So we first classify and REMOVE numbers that are
something else:

    dates / identifiers   24-12-2026, 77/2026-27, PO-2291, i5-1335U, 16GB, TL-SG1024D
    prices                @ Rs 52,000, Rs.120/-, rate 45
    model numbers         Latitude 5440, ProBook 440, Silver 4314   (from the CATALOGUE)
    spec words            Wi-Fi 6, Gen 4, DDR 4, Cat 6, USB 3.0
    dimensions            2 x 16, 4 x 4
    measures              16 GB, 1 TB, 3200 MHz, 24 port, 1 Gbps, 8 core
    pack contents         pack of 10, box of 100
    ranges                10-12 nos, 10 to 12 nos      -> always ambiguous
    approximate           around 20, about ten, ~50    -> always ambiguous (never guessed)

Model numbers are the one exclusion that needs master data: "5440" looks like
any other number. Callers pass the catalogue's model numbers (match.model_numbers);
a listed number is excluded unless a count unit follows it or a qty marker
precedes it ("5440 nos", "qty 5440"). When the caller also knows the words that
sit next to each model number in product names (ModelNumbers.context: 400 ->
{tower, g9}), a listed number with NO such neighbour that stands after a list
separator is a quantity: "HP Pro Tower 400 G9 i5 - 400" reads 400 (the first
400 touches "tower", the second follows " - ").

Whatever numbers remain are quantity CANDIDATES. Each one picks up a unit
written right after it ("100 nos", "2 rolls", "2 dozen").

Decision:
    0 candidates                          -> NONE  (not derivable)
    1 candidate                           -> OK
    >1, exactly one has a unit or a       -> OK
        qty marker ("qty", "x")
    otherwise, or any range               -> AMBIGUOUS
    the chosen one is approximate         -> AMBIGUOUS ("around 20": the customer did not commit)

As-written convention: "2 dozen" -> value 2, unit "dozen". The x12 happens
later in matching, never here.

Spans refer to the NFKC-normalised text (2.5mm² becomes 2.5mm2; same length).
"""

from __future__ import annotations

import re
import sys
import unicodedata
from dataclasses import dataclass, field, replace
from decimal import Decimal
from enum import Enum

# --------------------------------------------------------------------------
# Vocabulary
# --------------------------------------------------------------------------

COUNT_UNITS: dict[str, list[str]] = {
    "nos": ["nos", "no", "nos.", "no.", "pcs", "pc", "pcs.", "piece", "pieces", "pce", "unit", "units", "ea", "qty"],
    "roll": ["roll", "rolls", "coil", "coils"],
    "pack": ["pack", "packs", "packet", "packets", "pkt", "pkts"],
    "box": ["box", "boxes", "bx"],
    "length": ["length", "lengths", "len"],
    "pair": ["pair", "pairs", "pr", "prs"],
    "set": ["set", "sets"],
    "dozen": ["dozen", "dozens", "doz", "dz"],
    "kg": ["kg", "kgs", "kilo", "kilos"],
    "m": ["m", "mtr", "mtrs", "meter", "meters", "metre", "metres"],
    "ltr": ["ltr", "ltrs", "litre", "litres", "liter", "liters"],
}
UNIT_CANON: dict[str, str] = {v: k for k, vs in COUNT_UNITS.items() for v in vs}
# table UOM codes seen in customer POs
UNIT_CANON.update({"len": "length", "pkt": "pack", "nos": "nos"})

ONES = {"zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
        "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15,
        "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19}
TENS = {"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90}
SCALES = {"hundred": 100, "thousand": 1000, "lakh": 100000, "lakhs": 100000}
NUMBER_WORDS = set(ONES) | set(TENS) | set(SCALES)

# a plain number: Indian grouping 1,00,000 | western 1,000 | 2.5 | .5
NUM = r"(?:\d{1,2}(?:,\d{2})+,\d{3}|\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?|\.\d+)"
B = r"(?<![\w.])"          # left boundary: not glued to a word char or a decimal point
I = re.IGNORECASE

DATE_RE = re.compile(r"(?<!\d)\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4}(?!\d)")
FY_RE = re.compile(r"(?<!\d)\d+/\d{4}-\d{2}(?!\d)")
PRICE_RE = re.compile(rf"(?:(?:\brs\.?|\binr|₹|@|\brate\s*:?)\s*)+(?P<n>{NUM})(?:\s*/-)?|(?P<n2>{NUM})\s*/-", I)
SPEC_WORD_RE = re.compile(rf"\b(?:wi-?fi|gen|generation|ddr|cat|usb|pcie|ipv)\s*-?\s*{NUM}(?![\w.])", I)
DIM_RE = re.compile(rf"{B}m?{NUM}\s*[x*]\s*{NUM}(?:\s*(?:mm|cm|inch|in)\b)?", I)
THREAD_RE = re.compile(rf"{B}m{NUM}(?![\w.])", I)
SPEC_NO_RE = re.compile(r"\bno\.?\s*(\d+)", I)
MEASURE_SPACED_RE = re.compile(
    rf"{B}(?P<n>{NUM})\s*(?P<u>sq\.?\s*mm|sqmm|mm2|sq\.?\s*cm|mm|cm|inch(?:es)?|amps?|ampere|watts?|volts?|kva|kv|"
    r"gb|tb|mb|gbps|mbps|ghz|mhz|gigs?|ram|ssd|hdd|nvme|ports?|cores?|threads?|bays?|slots?)(?![a-z0-9])", I)
MEASURE_GLUED_RE = re.compile(rf"{B}(?P<n>{NUM})(?P<u>a|w|v)(?![a-z0-9])", I)
METRE_RE = re.compile(rf"{B}(?P<n>{NUM})\s*(?P<u>m|mtrs?|meters?|metres?)(?![a-z0-9])", I)
PACKAGING_LEFT_RE = re.compile(r"(?:rolls?|coils?|lengths?|bundles?|drums?)\s+of\s*\(?$", I)
PACK_OF_RE = re.compile(rf"\b(?:pack|packet|box|bag|bundle|carton)s?\s+of\s+(?P<n>{NUM})\b", I)
DOZEN_RE = re.compile(
    rf"{B}(?:(?P<n>{NUM}|an?|half(?:\s+a)?|one|two|three|four|five|six|ten|twelve)\s+)?(?P<u>dozens?|doz|dz)\b", I)
RANGE_RE = re.compile(rf"{B}(?P<a>{NUM})\s*(?:-|–|to)\s*(?P<b>{NUM})(?![\w.])", I)
FROM_LEFT_RE = re.compile(r"\bfrom\s*$", I)
GLUED_COUNT_RE = re.compile(
    rf"{B}(?P<n>{NUM})(?P<u>nos?\.?|pcs?\.?|pieces?|kgs?|rolls?|coils?|pkts?|packs?|packets?|boxes|box|pairs?|sets?|lengths?|ltrs?)(?![a-z])", I)
X_GLUED_RE = re.compile(rf"{B}x(?P<n>{NUM})(?![\w.])", I)
K_SUFFIX_RE = re.compile(rf"{B}(?P<n>{NUM})k(?![a-z0-9])", I)
TOKEN_RE = re.compile(r"[^\s,;()\[\]]+")
WORD_RE = re.compile(r"[a-z]+", I)
PLAIN_RE = re.compile(rf"{B}(?P<n>{NUM})(?![\w])", I)
UNIT_AFTER_RE = re.compile(r"\s*(?P<u>[a-z]+\.?)", I)
MARKER_LEFT_RE = re.compile(r"(?:\bqty|\bquantity|(?<![\w])x)\s*[:.\-]?\s*$", I)
APPROX_LEFT_RE = re.compile(r"(?:\baround|\babout|\bapprox\.?|\bapproximately|\broughly|\bnearly|\balmost|"
                            r"\bup\s*to|\bupto|\bat\s*least|\batleast|~)\s*$", I)


# --------------------------------------------------------------------------
# Result types
# --------------------------------------------------------------------------

class ModelNumbers(frozenset):
    """Catalogue model numbers (a frozenset, so old callers still work) plus, per number,
    the words next to it in product names: context["400"] = {"tower", "g9"}."""
    context: dict[str, frozenset[str]]

    def __new__(cls, nums=(), context: dict[str, frozenset[str]] | None = None):
        obj = super().__new__(cls, nums)
        obj.context = dict(context or {})
        return obj


_LEFT_TOUCH = re.compile(r"([a-z0-9]+)(?:\s+|-)$")      # "tower 400", "tower-400"; not "g10 - 400"
_RIGHT_TOUCH = re.compile(r"^(?:\s+|-)([a-z0-9]+)")
_SEP_LEFT = re.compile(r"(?:(?:^|\s)-|[:=])\s*$")        # "... - 400", "...: 400", "= 400"

class Status(str, Enum):
    OK = "ok"
    AMBIGUOUS = "ambiguous"
    NONE = "none"


@dataclass(frozen=True)
class Candidate:
    value: Decimal              # as written ("2 dozen" -> 2)
    unit: str | None            # canonical unit key ("nos", "roll", "dozen", ...)
    unit_text: str | None       # unit as written
    start: int
    end: int
    text: str
    marker: bool = False        # preceded by "qty", "quantity" or "x"
    approx: bool = False        # preceded by "around", "about", "approx", "up to", "~" ...


@dataclass(frozen=True)
class Span:
    kind: str                   # date | identifier | price | model | dimension | thread | spec_no | measure | packaging | range
    text: str
    start: int
    end: int
    value: Decimal | None = None


@dataclass
class Derivation:
    text: str                   # normalised text the spans refer to
    status: Status
    quantity: Candidate | None
    candidates: list[Candidate] = field(default_factory=list)
    excluded: list[Span] = field(default_factory=list)
    prices: list[Decimal] = field(default_factory=list)
    reason: str = ""

    def values(self) -> list[Decimal]:
        return [c.value for c in self.candidates]


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------

def normalise(text: str) -> str:
    """NFKC (mm² -> mm2, full-width digits -> ASCII) plus a few same-length swaps."""
    t = unicodedata.normalize("NFKC", text)
    return t.replace("×", "x").replace(" ", " ").replace("–", "-")


def parse_num(s: str) -> Decimal:
    return Decimal(s.replace(",", ""))


def _tidy(d: Decimal) -> Decimal:
    """1500.0 -> 1500 (value unchanged, display only)."""
    return d.quantize(Decimal(1)) if d == d.to_integral_value() else d


def canon_unit(u: str | None) -> str | None:
    if not u:
        return None
    key = u.strip().lower()
    if key in UNIT_CANON:
        return UNIT_CANON[key]
    return UNIT_CANON.get(key.rstrip("."), key.rstrip("."))


def _words_value(words: list[str]) -> Decimal:
    total, current = 0, 0
    for w in words:
        if w in ONES:
            current += ONES[w]
        elif w in TENS:
            current += TENS[w]
        elif w == "hundred":
            current = max(current, 1) * 100
        elif w in SCALES:
            total += max(current, 1) * SCALES[w]
            current = 0
    return Decimal(total + current)


class _Mask:
    def __init__(self, n: int):
        self.taken = [False] * n

    def free(self, s: int, e: int) -> bool:
        return not any(self.taken[s:e])

    def take(self, s: int, e: int) -> None:
        for i in range(s, e):
            self.taken[i] = True


# --------------------------------------------------------------------------
# Main entry points
# --------------------------------------------------------------------------

def derive(source_text: str, models: frozenset[str] = frozenset()) -> Derivation:
    """Find the quantity (and unit) written in one item line/clause.
    models: catalogue model numbers ('5440', '4314') that are never quantities by themselves."""
    t = normalise(source_text)
    m = _Mask(len(t))
    excluded: list[Span] = []
    prices: list[Decimal] = []
    cands: list[Candidate] = []
    ranges: list[Span] = []

    def exclude(kind: str, s: int, e: int, value: Decimal | None = None) -> None:
        m.take(s, e)
        excluded.append(Span(kind, t[s:e], s, e, value))

    def unit_after(end: int) -> tuple[str | None, str | None, int]:
        um = UNIT_AFTER_RE.match(t, end)
        if um and canon_unit(um.group("u")) in COUNT_UNITS and m.free(um.start("u"), um.end("u")):
            return canon_unit(um.group("u")), um.group("u"), um.end()
        return None, None, end

    def has_marker(start: int) -> bool:
        return bool(MARKER_LEFT_RE.search(t[:start]))

    # 1. dates and financial-year style identifiers
    for rx in (DATE_RE, FY_RE):
        for mt in rx.finditer(t):
            if m.free(*mt.span()):
                exclude("date" if rx is DATE_RE else "identifier", *mt.span())
    # 2. prices
    for mt in PRICE_RE.finditer(t):
        if m.free(*mt.span()):
            n = mt.group("n") or mt.group("n2")
            exclude("price", *mt.span(), parse_num(n))
            prices.append(parse_num(n))
    # 2b. catalogue model numbers and spec words ("Latitude 5440", "Wi-Fi 6", "Gen 4")
    if models:
        ctx = getattr(models, "context", None)
        low = t.lower()
        for mt in PLAIN_RE.finditer(t):
            n = format(parse_num(mt.group("n")).normalize(), "f")
            if n in models and m.free(*mt.span()) and unit_after(mt.end())[0] is None \
                    and not has_marker(mt.start()):
                if ctx is not None and _SEP_LEFT.search(low[:mt.start()]):
                    near = ctx.get(n, frozenset())
                    lt, rt = _LEFT_TOUCH.search(low[:mt.start()]), _RIGHT_TOUCH.search(low[mt.end():])
                    if not ((lt and lt.group(1) in near) or (rt and rt.group(1) in near)):
                        continue        # "... - 400" with no model word touching it: a quantity
                exclude("model", *mt.span())
    for mt in SPEC_WORD_RE.finditer(t):
        if m.free(*mt.span()):
            exclude("spec_no", *mt.span())
    # 3. dimensions, 4. thread sizes
    for kind, rx in (("dimension", DIM_RE), ("thread", THREAD_RE)):
        for mt in rx.finditer(t):
            if m.free(*mt.span()):
                exclude(kind, *mt.span())
    # 5. "No.8" style specs (but "10 no." is a quantity + unit)
    for mt in SPEC_NO_RE.finditer(t):
        before = t[:mt.start()].rstrip()
        if m.free(*mt.span()) and not (before and before[-1].isdigit()):
            exclude("spec_no", *mt.span())
    # 6. measures: 16 GB, 512 ssd, 3200 MHz, 24 port (also generic units: 150mm, 32 amp, 20W)
    for rx in (MEASURE_SPACED_RE, MEASURE_GLUED_RE):
        for mt in rx.finditer(t):
            if m.free(*mt.span()):
                exclude("measure", *mt.span())
    # 7. metres: attribute when it describes packaging ("rolls of 90 m", "(90 m)"), else a quantity unit
    for mt in METRE_RE.finditer(t):
        if not m.free(*mt.span()):
            continue
        left = t[:mt.start()]
        if PACKAGING_LEFT_RE.search(left) or left.rstrip().endswith("("):
            exclude("packaging", *mt.span())
        else:
            cands.append(Candidate(parse_num(mt.group("n")), "m", mt.group("u"), *mt.span(), mt.group(0),
                                   has_marker(mt.start())))
            m.take(*mt.span())
    # 8. pack contents: "pack of 100"
    for mt in PACK_OF_RE.finditer(t):
        if m.free(mt.start("n"), mt.end("n")):
            exclude("packaging", mt.start("n"), mt.end("n"))
    # 9. dozens: "2 dozen", "a dozen", "half dozen"
    for mt in DOZEN_RE.finditer(t):
        if not m.free(*mt.span()):
            continue
        n = (mt.group("n") or "").lower()
        if not n or n in ("a", "an"):
            val = Decimal(1)
        elif n.startswith("half"):
            val = Decimal("0.5")
        elif n in ONES:
            val = Decimal(ONES[n])
        else:
            val = parse_num(n)
        cands.append(Candidate(val, "dozen", mt.group("u"), *mt.span(), mt.group(0), has_marker(mt.start())))
        m.take(*mt.span())
    # 10. ranges: always ambiguous. "from 15 to 25" is a change (amendment), not a range.
    for mt in RANGE_RE.finditer(t):
        if m.free(*mt.span()) and not FROM_LEFT_RE.search(t[:mt.start()]):
            sp = Span("range", mt.group(0), *mt.span())
            ranges.append(sp)
            excluded.append(sp)
            m.take(*mt.span())
    # 11. glued count units: 200nos, 5pkts, x100
    for mt in GLUED_COUNT_RE.finditer(t):
        if m.free(*mt.span()):
            cands.append(Candidate(parse_num(mt.group("n")), canon_unit(mt.group("u")), mt.group("u"),
                                   *mt.span(), mt.group(0), has_marker(mt.start())))
            m.take(*mt.span())
    for mt in K_SUFFIX_RE.finditer(t):          # 1.5k -> 1500
        if m.free(*mt.span()):
            unit, utext, uend = unit_after(mt.end())
            cands.append(Candidate(_tidy(parse_num(mt.group("n")) * 1000), unit, utext, mt.start(), uend,
                                   t[mt.start():uend], has_marker(mt.start())))
            m.take(mt.start(), uend)
    for mt in X_GLUED_RE.finditer(t):
        if m.free(*mt.span()):
            unit, utext, uend = unit_after(mt.end())
            cands.append(Candidate(parse_num(mt.group("n")), unit, utext, mt.start(), uend, t[mt.start():uend], True))
            m.take(mt.start(), uend)
    # 12. identifiers: any remaining token mixing letters and digits (PO-2291, A-1182)
    for mt in TOKEN_RE.finditer(t):
        tok = mt.group(0)
        if any(ch.isalpha() for ch in tok) and any(ch.isdigit() for ch in tok) and m.free(*mt.span()):
            exclude("identifier", *mt.span())
    # 13. number words: "ten", "twenty five", "one hundred"
    words = [w for w in WORD_RE.finditer(t) if m.free(*w.span())]
    i = 0
    while i < len(words):
        if words[i].group(0).lower() not in NUMBER_WORDS:
            i += 1
            continue
        j = i
        run = [words[i]]
        while j + 1 < len(words):
            nxt = words[j + 1].group(0).lower()
            gap = t[words[j].end():words[j + 1].start()]
            if gap.strip(" -") == "" and (nxt in NUMBER_WORDS or (nxt == "and" and j + 2 < len(words)
                                                                  and words[j + 2].group(0).lower() in NUMBER_WORDS)):
                j += 1
                if nxt != "and":
                    run.append(words[j])
            else:
                break
        s, e = run[0].start(), run[-1].end()
        unit, utext, uend = unit_after(e)
        cands.append(Candidate(_words_value([w.group(0).lower() for w in run]), unit, utext, s, uend,
                               t[s:uend], has_marker(s)))
        m.take(s, uend)
        i = j + 1
    # 14. plain numbers
    for mt in PLAIN_RE.finditer(t):
        if not m.free(*mt.span()):
            continue
        val = parse_num(mt.group("n"))
        unit, utext, uend = unit_after(mt.end())
        cands.append(Candidate(val, unit, utext, mt.start(), uend, t[mt.start():uend], has_marker(mt.start())))
        m.take(mt.start(), uend)

    cands = [replace(c, approx=True) if APPROX_LEFT_RE.search(t[:c.start]) else c for c in cands]
    cands.sort(key=lambda c: c.start)
    excluded.sort(key=lambda s: s.start)

    # decision
    if ranges:
        return Derivation(t, Status.AMBIGUOUS, None, cands, excluded, prices, "range written")
    if not cands:
        return Derivation(t, Status.NONE, None, cands, excluded, prices, "no quantity found")
    if len(cands) == 1:
        if cands[0].approx:
            return Derivation(t, Status.AMBIGUOUS, None, cands, excluded, prices, "approximate quantity")
        return Derivation(t, Status.OK, cands[0], cands, excluded, prices, "single candidate")
    strong = [c for c in cands if c.unit or c.marker]
    if len(strong) == 1:
        if strong[0].approx:
            return Derivation(t, Status.AMBIGUOUS, None, cands, excluded, prices, "approximate quantity")
        return Derivation(t, Status.OK, strong[0], cands, excluded, prices, "only candidate with unit/marker")
    return Derivation(t, Status.AMBIGUOUS, None, cands, excluded, prices,
                      f"{len(cands)} candidates, {len(strong)} with unit/marker")


class Outcome(str, Enum):
    MATCH = "match"
    MISMATCH = "mismatch"
    AMBIGUOUS = "ambiguous"
    NOT_DERIVABLE = "not_derivable"


@dataclass
class Check:
    outcome: Outcome
    unit_ok: bool
    derived: Candidate | None
    derivation: Derivation
    price_ok: bool = True


def compare(source_text: str, quantity: Decimal | None, unit_as_written: str | None,
            price_as_written: Decimal | None = None, models: frozenset[str] = frozenset()) -> Check:
    """Re-derive qty/unit (and price) from source_text and compare with extracted values.

    It is NOT enough for the extracted number to appear somewhere in the span:
    the grammar must identify that number as THE quantity.
    """
    d = derive(source_text, models)
    price_ok = (price_as_written in d.prices) if price_as_written is not None else not d.prices
    if d.status is Status.NONE:
        return Check(Outcome.NOT_DERIVABLE, True, None, d, price_ok)
    if d.status is Status.AMBIGUOUS:
        # if the extractor picked one of the candidates, its unit must be THAT candidate's unit
        picked = [c for c in d.candidates if quantity is not None and c.value == Decimal(quantity)]
        unit_ok = not picked or any(canon_unit(unit_as_written) == c.unit for c in picked)
        return Check(Outcome.AMBIGUOUS, unit_ok, picked[0] if picked else None, d, price_ok)
    q = d.quantity
    assert q is not None
    outcome = Outcome.MATCH if quantity is not None and Decimal(quantity) == q.value else Outcome.MISMATCH
    return Check(outcome, canon_unit(unit_as_written) == q.unit, q, d, price_ok)


@dataclass
class ChangeCheck:
    new_ok: bool
    old_ok: bool
    derivation: Derivation


def check_change(source_text: str, old_qty: Decimal | None, new_qty: Decimal | None,
                 models: frozenset[str] = frozenset()) -> ChangeCheck:
    """For amendments ('I don't want 15, I want 25'): both numbers must be written in the span.
    Which one is old and which is new is checked later against the order (amend.py)."""
    d = derive(source_text, models)
    vals = d.values()
    new_ok = new_qty is None or Decimal(new_qty) in vals
    old_ok = old_qty is None or Decimal(old_qty) in vals
    return ChangeCheck(new_ok, old_ok, d)


# --------------------------------------------------------------------------
# CLI for manual checks
# --------------------------------------------------------------------------

def _describe(d: Derivation) -> str:
    lines = [f"text:      {d.text}", f"status:    {d.status.value}  ({d.reason})"]
    if d.quantity:
        q = d.quantity
        lines.append(f"quantity:  {q.value}  unit={q.unit} (as written: {q.unit_text!r})")
    for c in d.candidates:
        lines.append(f"  candidate {c.value} unit={c.unit} marker={c.marker}  <- {c.text!r}")
    for s in d.excluded:
        lines.append(f"  excluded  {s.kind:10s} {s.text!r}")
    if d.prices:
        lines.append(f"prices:    {[str(p) for p in d.prices]}")
    return "\n".join(lines)


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="Derive quantity/unit from an item line.")
    ap.add_argument("text", nargs="+")
    ap.add_argument("--qty", type=Decimal, help="extracted quantity to compare against")
    ap.add_argument("--unit", help="extracted unit to compare against")
    ap.add_argument("--price", type=Decimal, help="extracted price to compare against")
    ap.add_argument("--fixtures", default="data/fixtures", help="catalogue for model numbers")
    ap.add_argument("--no-catalogue", action="store_true", help="ignore catalogue model numbers")
    a = ap.parse_args()
    text = " ".join(a.text)
    models: frozenset[str] = frozenset()
    if not a.no_catalogue:
        from pathlib import Path

        from ..fixtures import FixtureStore
        from ..match import model_numbers
        if Path(a.fixtures).exists():
            models = model_numbers(FixtureStore(a.fixtures).products())
    if a.qty is not None or a.unit or a.price is not None:
        c = compare(text, a.qty, a.unit, a.price, models)
        print(_describe(c.derivation))
        print(f"compare:   {c.outcome.value}  unit_ok={c.unit_ok}  price_ok={c.price_ok}")
    else:
        print(_describe(derive(text, models)))
    sys.exit(0)
