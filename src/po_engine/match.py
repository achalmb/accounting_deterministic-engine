"""Product matching: free text -> SKU, deterministic. The LLM never does this.

Order of methods:
  1. SKU written in the text          -> MatchMethod.SKU,   confidence 1.0
  2. alias (customer-specific first)  -> MatchMethod.ALIAS, confidence 1.0
  3. fuzzy, with a hard NUMBER rule   -> MatchMethod.FUZZY, confidence = score

The number rule is the guard against wrong variants (i5 vs i7, 8 GB vs 16 GB,
8-port vs 24-port, Latitude 5440 vs 3540): every number in the text must exist
in the product's name. Words are matched fuzzily (typos allowed); numbers never are.

If several products score about the same, the words that tell them apart
(Kingston vs Crucial, laptop vs desktop, TP-Link vs D-Link) decide. If the text has none of those words,
the result is AMBIGUOUS and goes to a human. It is never guessed.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum

from rapidfuzz import fuzz
from rapidfuzz.distance import OSA

from . import gstin as gstin_mod
from .models import Alias, Customer, MatchMethod, Product
from .parse.quantity import ModelNumbers, normalise
from .ports import MasterData

SYNONYMS = [
    (re.compile(r"\bgiga\s*bytes?\b|\bgigs?\b"), " gb "),
    (re.compile(r"\btera\s*bytes?\b"), " tb "),
    (re.compile(r"\b(?:rams?|memory)\b"), " memory "),
    (re.compile(r"\bso-?dimms?\b|\bnotebooks?\b"), " laptop "),
    (re.compile(r"\bu-?dimms?\b"), " desktop "),
    (re.compile(r"\br-?dimms?\b|\bregistered\b"), " rdimm "),
    (re.compile(r"\bwi-?fi\b"), " wifi "),
    (re.compile(r"\bpoe\+?"), " poe "),
    (re.compile(r"\bno\.\s*(?=\d)"), " "),
]
STOP = {"nos", "no", "pcs", "pc", "piece", "qty", "quantity", "of", "the", "and", "please", "pls", "plz", "send",
        "need", "kindly", "dispatch", "supply", "arrange", "deliver", "each", "rs", "for", "with", "to", "from",
        "our", "we", "us", "required", "urgently", "asap", "x", "in", "is", "are", "also", "same", "hi", "it",
        "make", "unit", "units", "with", "new", "intel", "core",
        # prose fillers and vague amounts inside an item ("the 5440 Latitude ones", "a couple of HP ...")
        "ones", "one", "them", "those", "these", "couple", "few", "several", "some", "too", "around", "about"}
# CPU tiers (i3/i5/i7/i9) and M-sizes stay one token: "i5" must not become a bare 5 that a
# "Gen 5" elsewhere in a product name could satisfy.
_TOKEN = re.compile(r"(?<![a-z])[mi]\d+(?:\.\d+)?(?!\d)|\d+(?:\.\d+)?|[a-z]+")
_DIM = re.compile(r"(?<=\d)\s*[x*]\s*(?=m?\d)")
_PARENS = re.compile(r"\([^)]*\)")

# Catalogue words that describe a SPEC, not which product: "512GB SSD", "16GB RAM", "24 port".
# A piece of text with only these attaches to the product before it (parse/catalogue.py).
SPEC_VOCAB = {"gb", "tb", "mb", "ssd", "hdd", "nvme", "memory", "ram", "port", "ddr", "mhz", "ghz", "gen", "poe",
              "wifi", "core", "ecc"}
# Catalogue words that are also ordinary English ("for our business", "smart", "service"): never a product anchor.
GENERIC_VOCAB = {"pro", "business", "smart", "service", "dual", "multi", "integrated", "instant", "managed", "link",
                 "hex", "plu", "rack", "rackmount", "silver", "ethernet", "wan", "vpn", "sas"}
_CONTENT_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9\-]*")

RESOLVE_MIN = 0.6        # below: unresolved
CONTENDER_GAP = 0.08     # products within this of the best are "contenders"


class MatchStatus(str, Enum):
    RESOLVED = "resolved"
    AMBIGUOUS = "ambiguous"
    NONE = "none"


@dataclass
class MatchResult:
    status: MatchStatus
    sku: str | None = None
    method: MatchMethod = MatchMethod.NONE
    confidence: float = 0.0
    candidates: list[tuple[str, float]] = field(default_factory=list)   # top few (sku, score)
    reason: str = ""


def _num(tok: str) -> str:
    if tok[0] in "mi":
        return tok[0] + _num(tok[1:])
    return format(Decimal(tok).normalize(), "f")


def _word(w: str) -> str:
    if len(w) > 4 and w.endswith("ies"):
        return w[:-3] + "y"
    if len(w) > 3 and w.endswith("xes"):
        return w[:-2]
    if len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
        return w[:-1]
    return w


_SYN_WORDS = ("memory", "notebook", "gigabyte", "terabyte", "registered")


def _fix_synonym_typos(t: str) -> str:
    """'snigle pole' -> 'single pole' so the synonym rules below still fire."""
    def fix(m: re.Match) -> str:
        w = m.group(0)
        return next((v for v in _SYN_WORDS if v != w and word_like(w, v)), w)
    return re.sub(r"[a-z]+", fix, t)


def canon_text(text: str, strip_parens: bool = False) -> str:
    t = normalise(text).lower()
    if strip_parens:
        t = _PARENS.sub(" ", t)
    t = _fix_synonym_typos(t)
    for rx, rep in SYNONYMS:
        t = rx.sub(rep, t)
    return _DIM.sub(" ", t)


def features(text: str, strip_parens: bool = False) -> tuple[frozenset[str], tuple[str, ...]]:
    """(numbers, words) of a text, after synonyms. 'Kingston 16GB DDR4 laptop RAM' -> ({16, 4}, (kingston, gb, ddr, laptop, memory))."""
    nums, words = set(), []
    for tok in _TOKEN.findall(canon_text(text, strip_parens)):
        if tok[0].isdigit() or (tok[0] in "mi" and len(tok) > 1 and tok[1].isdigit()):
            nums.add(_num(tok))
        else:
            w = _word(tok)
            if len(w) >= 2 and w not in STOP:
                words.append(w)
    return frozenset(nums), tuple(dict.fromkeys(words))


def word_like(a: str, b: str) -> bool:
    """Equal, or one typo (two for long words). Short words must match exactly."""
    if a == b:
        return True
    if len(a) >= 4 and len(b) >= 4 and abs(len(a) - len(b)) <= 1:
        return OSA.distance(a, b) <= (1 if max(len(a), len(b)) <= 6 else 2)
    return False


def _score(seg: tuple[str, ...], prod: tuple[str, ...]) -> float:
    if not seg or not prod:
        return 0.0
    hit_seg = sum(any(word_like(w, p) for p in prod) for w in seg)
    hit_prod = sum(any(word_like(p, w) for w in seg) for p in prod)
    return 0.7 * hit_seg / len(seg) + 0.3 * hit_prod / len(prod)


class ProductMatcher:
    def __init__(self, products: list[Product], aliases: list[Alias]):
        self.products = [p for p in products if p.active]
        self.by_sku = {p.sku.upper(): p for p in self.products}
        self.feat = {p.sku: features(p.name, strip_parens=True) for p in self.products}
        self.aliases = [(canon_text(a.text).split(), a) for a in aliases]
        self.vocab = {w for _, ws in self.feat.values() for w in ws if len(w) >= 3}
        # brands, models, families; brand words of any length ("HP", "TP" of TP-Link) count too
        brands = {w for p in self.products for w in features(p.name.split()[0])[1]}
        self.head_vocab = (self.vocab | brands) - SPEC_VOCAB - GENERIC_VOCAB
        self.model_numbers = model_numbers(self.products)
        self._alias_rx = [(re.compile(r"\b" + r"\s+".join(map(re.escape, a.text.lower().split())) + r"\b"), a)
                          for a in aliases if a.text.split()]

    # -- helpers ---------------------------------------------------------------
    def _alias_hit(self, text: str, customer_id: str | None) -> Alias | None:
        toks = canon_text(text).split()
        best: tuple[int, int, Alias] | None = None
        for words, a in self.aliases:
            if a.customer_id not in (None, customer_id) or not words:
                continue
            n = len(words)
            if any(toks[i:i + n] == words for i in range(len(toks) - n + 1)):
                rank = (1 if a.customer_id else 0, n)   # customer-specific first, then longest
                if best is None or rank > best[:2]:
                    best = (*rank, a)
        return best[2] if best else None

    def _is_head_word(self, w: str) -> bool:
        if w in SPEC_VOCAB or w in GENERIC_VOCAB:
            return False
        if len(w) <= 4:                       # short words exact only: "deal" is not "dell"
            return w in self.head_vocab
        return any(word_like(w, v) for v in self.head_vocab)

    def content_spans(self, text: str, customer_id: str | None = None) -> list[tuple[int, int, bool]]:
        """(start, end, is_head) of the words in `text` that belong to a product mention.
        is_head: names WHICH product (brand, model, family, SKU, customer alias);
        otherwise a spec word (16GB, i5, SSD, RAM, 24 port). Positions refer to `text`."""
        out = []
        for mt in _CONTENT_TOKEN.finditer(text):
            tok = mt.group(0)
            if tok.upper() in self.by_sku:
                out.append((mt.start(), mt.end(), True))
                continue
            nums, words = features(tok)
            if any(self._is_head_word(w) for w in words):
                out.append((mt.start(), mt.end(), True))
            elif any(w in SPEC_VOCAB for w in words) or any(n[0] in "mi" for n in nums):
                out.append((mt.start(), mt.end(), False))
        low = text.lower()
        for rx, a in self._alias_rx:
            if a.customer_id in (None, customer_id):
                out += [(m.start(), m.end(), True) for m in rx.finditer(low)]
        return out

    def mentions_catalogue(self, text: str) -> bool:
        _, words = features(text)
        return any(word_like(w, v) for w in words for v in self.vocab)

    # -- main ---------------------------------------------------------------------
    def match(self, text: str, customer_id: str | None = None) -> MatchResult:
        for tok in re.findall(r"[A-Za-z0-9][A-Za-z0-9.\-]*[A-Za-z0-9]", text):
            p = self.by_sku.get(tok.upper())
            if p:
                return MatchResult(MatchStatus.RESOLVED, p.sku, MatchMethod.SKU, 1.0, [(p.sku, 1.0)], "SKU written")
        a = self._alias_hit(text, customer_id)
        # an alias may not overrule numbers the customer wrote ("server ram" -> 32GB, but text says 64 GB)
        if a and a.sku.upper() in self.by_sku and features(text)[0] <= self.feat[self.by_sku[a.sku.upper()].sku][0]:
            kind = "customer alias" if a.customer_id else "alias"
            return MatchResult(MatchStatus.RESOLVED, a.sku, MatchMethod.ALIAS, 1.0, [(a.sku, 1.0)], f"{kind} '{a.text}'")

        nums, words = features(text)
        if not words:
            return MatchResult(MatchStatus.NONE, reason="no product words")
        scored = []
        for p in self.products:
            pnums, pwords = self.feat[p.sku]
            if not nums <= pnums:                      # hard rule: no unexplained numbers
                continue
            s = _score(words, pwords) + (0.02 if nums == pnums else 0.0)
            if s > 0:
                scored.append((s, p.sku))
        scored.sort(reverse=True)
        top = [(sku, round(s, 3)) for s, sku in scored[:5]]
        if not scored or scored[0][0] < RESOLVE_MIN:
            return MatchResult(MatchStatus.NONE, candidates=top, reason="no product above threshold")
        best = scored[0][0]
        contenders = [sku for s, sku in scored if s >= best - CONTENDER_GAP]
        if len(contenders) == 1:
            return MatchResult(MatchStatus.RESOLVED, contenders[0], MatchMethod.FUZZY, min(best, 1.0), top, "fuzzy")
        # tie-break on the words that distinguish the contenders
        cwords = {sku: set(self.feat[sku][1]) for sku in contenders}
        common = set.intersection(*cwords.values())
        hits = [sku for sku in contenders
                if any(word_like(w, d) for w in words for d in cwords[sku] - common)]
        if len(hits) == 1:
            return MatchResult(MatchStatus.RESOLVED, hits[0], MatchMethod.FUZZY, min(best, 1.0), top,
                               "fuzzy, decided by distinguishing word")
        return MatchResult(MatchStatus.AMBIGUOUS, None, MatchMethod.FUZZY, min(best, 1.0), top,
                           f"{len(contenders)} products fit equally: {', '.join(contenders[:4])}")


def model_numbers(products: list[Product]) -> ModelNumbers:
    """Numbers of 3+ digits in product names (5440, 4314, 1008, 3200): model/spec numbers.
    The quantity grammar excludes them, so 'Latitude 5440 : 10' reads 10, not 5440.
    Also records the words touching each number in the names (400 -> {tower, g9}), so a
    model number written as the quantity ('Pro Tower 400 G9 - 400') can still be read."""
    out: set[str] = set()
    near: dict[str, set[str]] = {}
    for p in products:
        nums, _ = features(p.name)
        out |= {n for n in nums if n.isdigit() and len(n) >= 3}
        toks = re.findall(r"[a-z0-9]+", normalise(p.name).lower())
        for j, tok in enumerate(toks):
            if tok.isdigit():
                n = str(int(tok))
                near.setdefault(n, set()).update(toks[k] for k in (j - 1, j + 1) if 0 <= k < len(toks))
    return ModelNumbers(out, {n: frozenset(near.get(n, ())) for n in out})


# ----------------------------------------------------------------- customers

@dataclass
class CustomerMatch:
    customer: Customer | None
    method: str                 # gstin | sender | name | none
    confidence: float
    conflict: str | None = None
    sender_customer: Customer | None = None     # whom the sender address is registered for
    name_hint: Customer | None = None           # unresolved, but the company name resembles this customer


def match_customer(gstin: str | None, name: str | None, sender: str, master: MasterData) -> CustomerMatch:
    """GSTIN (valid) -> sender address -> unresolved (= a new customer).

    The GSTIN and the name come from the email TEXT, which anyone can write. So a match
    made by them is only trusted together with the sender: the caller must check
    sender_customer (draft.build_draft BLOCKs a GSTIN match the sender is not registered for).
    A company NAME never decides the customer: names repeat ("Shree Balaji Traders"), so an
    unknown sender is a new customer. A close name is only returned as name_hint, for the
    reviewer to check before linking."""
    by_g = master.customer_by_gstin(gstin) if gstin and gstin_mod.is_valid(gstin) else None
    by_s = master.customer_by_sender(sender)
    conflict = f"GSTIN belongs to {by_g.id}, sender belongs to {by_s.id}" if by_g and by_s and by_g.id != by_s.id else None
    if by_g:
        return CustomerMatch(by_g, "gstin", 1.0, conflict, by_s)
    if by_s:
        return CustomerMatch(by_s, "sender", 1.0, conflict, by_s)
    if name:
        scored = [(fuzz.token_set_ratio(name.lower(), cu.name.lower()) / 100, cu) for cu in master.customers()]
        if scored:
            s, best = max(scored, key=lambda x: x[0])
            if s >= 0.9:
                return CustomerMatch(None, "none", 0.0, name_hint=best)
    return CustomerMatch(None, "none", 0.0)


if __name__ == "__main__":
    import sys

    from .fixtures import FixtureStore

    store = FixtureStore("data/fixtures")
    cust = None
    args = sys.argv[1:]
    if args and args[0].startswith("--customer="):
        cust, args = args[0].split("=", 1)[1], args[1:]
    pm = ProductMatcher(store.products(), store.aliases(cust))
    text = " ".join(args)
    r = pm.match(text, cust)
    print(f"text:   {text}\nfeat:   {features(text)}\nresult: {r.status.value} sku={r.sku} method={r.method.value} "
          f"conf={r.confidence:.2f}  ({r.reason})")
    for sku, s in r.candidates:
        print(f"   {s:.3f}  {sku:16s} {store.product(sku).name}")
