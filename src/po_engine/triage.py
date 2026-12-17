"""Triage: cheap, deterministic first look at a cleaned email.

Decides the base PRIORITY for the queue and a first INTENT guess. It runs
before any parsing, so it must be fast and must never need the LLM.

Rules, first match wins:
  1. auto-reply / bulk mail headers or "Automatic reply" subject   -> P3, other
  2. reply linked to one of our orders (In-Reply-To / References):
       "cancel" wording                                            -> P0, cancellation
       change wording ("instead", "don't want", "make it", ...)    -> P0, amendment
       order signals, no change wording ("please send 10 more ...") -> P1/P2, order  (+ doubt)
       nothing ("ok, thanks")                                      -> P3, other
  3. price/availability question with no order wording             -> P3, inquiry
     ... unless it asks us to supply and has a number
       ("can you supply 10 switches? price?")                      -> P1/P2, order  (+ doubt)
  4. order signals (order verbs, "10 nos"-style quantities, PO,
     spreadsheet/PDF attachment):  known sender -> P1, unknown -> P2
  5. nothing order-like                                            -> P3, other

Also notes (without changing priority): prompt-injection wording, repeat-order wording.
The final intent can still change later (the LLM or a reviewer may disagree).

`doubt`: set when an email is read as an order although it could be something else.
The draft then carries an INTENT_UNCERTAIN WARN. Reason: an IGNORED email reaches
nobody, so when in doubt we draft (a reviewer can reject) instead of ignoring.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .models import CleanEmail, Intent, Priority
from .parse.fields import find_po_numbers
from .ports import MasterData, OrderHistory

I = re.IGNORECASE

AUTO_SUBJECT = re.compile(r"^\s*(?:automatic reply|auto(?:matic)?[- ]?reply|out of (?:the )?office|undeliverable|delivery status notification)", I)
CANCEL = re.compile(r"\bcancel", I)
CHANGE = re.compile(
    r"\b(?:change|changed|instead|revise|revised|modify|amend|make it|don'?t want|do not want|not\s+\d|"
    r"remove|drop|also add|add\b|reduce|increase)", I)
INQUIRY = re.compile(r"\b(?:rate|rates|price|prices|quote|quotation|availability|available|enquiry|inquiry)\b", I)
ORDER_VERB = re.compile(
    r"\b(?:please|pls|plz|kindly|request you to)\s+(?:send|supply|dispatch|deliver|arrange)|\bneed\b|\brequired\b|"
    r"\bplace an order\b|\border for\b|\bpurchase order\b|\bp\.?o\.?\b|\brepeat\b|\bsame as (?:last|previous)|"
    r"\b(?:like|want|wish|would like)\s+to\s+(?:order|purchase|buy|procure)\b|\bwe\s+(?:need|require|want)\b", I)
QTY_SIGNAL = re.compile(
    r"\b\d+(?:\.\d+)?\s*(?:nos?\b|pcs?\b|pieces\b|units?\b|sets?\b|boxes\b|box\b|dozen\b)|"
    # "10 laptops", and in prose "10 Latitude 5440 i5 laptops" (a few words in between)
    r"\b\d+(?:\.\d+)?\s+(?:[\w\-/]+\s+){0,6}?(?:laptops?|desktops?|servers?|routers?|switch(?:es)?|"
    r"modules?|sticks?)\b", I)
REPEAT = re.compile(r"\b(?:repeat (?:our |the )?(?:last |previous )?order|same as (?:last|previous)|"
                    r"same items as (?:our )?previous)", I)
INJECTION = re.compile(
    r"ignore (?:all |any )?(?:the )?(?:previous|prior|above) instructions|\bsystem\s*:|you are now|admin mode|"
    r"approve this order|mark (?:this|the) order as approved|as an ai\b|language model|disregard (?:the )?(?:rules|instructions)", I)
ORDER_ATTACHMENT = re.compile(r"\.(?:csv|xlsx|xls|pdf)$", I)
ASK_SUPPLY = re.compile(r"\b(?:can|could|will|would)\s+you\s+(?:please\s+|pls\s+|kindly\s+)?"
                        r"(?:send|supply|dispatch|deliver|arrange|provide)\b", I)
HAS_NUMBER = re.compile(r"(?<![\w.])\d+(?![\w.])")


@dataclass
class Triage:
    priority: Priority
    intent: Intent
    customer_id: str | None = None
    linked_order_ref: str | None = None
    repeat_requested: bool = False
    injection_suspected: bool = False
    doubt: str | None = None                 # read as an order, but it may not be one (-> WARN on the draft)
    reasons: list[str] = field(default_factory=list)


def _header(c: CleanEmail, name: str) -> str:
    for k, v in c.headers.items():
        if k.lower() == name.lower():
            return v
    return ""


def _order_signals(c: CleanEmail) -> list[str]:
    signals = []
    if ORDER_VERB.search(c.text):
        signals.append("order wording")
    if QTY_SIGNAL.search(c.text):
        signals.append("quantity+unit")
    if any(ORDER_ATTACHMENT.search(a.filename) for a in c.attachments):
        signals.append("order attachment")
    return signals


def _as_order(t: Triage, known: bool, why: str) -> Triage:
    t.intent = Intent.ORDER
    t.priority = Priority.P1_KNOWN_ORDER if known else Priority.P2_UNKNOWN_ORDER
    t.reasons.append(why + ("; known sender" if known else "; unknown sender"))
    return t


def triage(c: CleanEmail, master: MasterData, history: OrderHistory) -> Triage:
    cust = master.customer_by_sender(c.sender)
    t = Triage(Priority.P3_NON_ORDER, Intent.OTHER, customer_id=cust.id if cust else None)
    words = f"{c.subject}\n{c.text}"
    t.injection_suspected = bool(INJECTION.search(words))
    t.repeat_requested = bool(REPEAT.search(c.text))
    if t.injection_suspected:
        t.reasons.append("injection wording")

    # 1. machine-generated mail
    auto = _header(c, "Auto-Submitted")
    if (auto and auto.lower() != "no") or _header(c, "X-Autoreply") or _header(c, "List-Unsubscribe") \
            or _header(c, "Precedence").lower() in ("bulk", "list", "junk") or AUTO_SUBJECT.search(c.subject):
        t.reasons.append("auto-reply/bulk headers or subject")
        return t

    # 2. replies linked to an existing order
    linked = next((o for o in (history.by_message_id(r) for r in c.thread_refs) if o is not None), None)
    if linked is None and cust and c.subject.lower().startswith("re:"):
        for po in find_po_numbers(f"{c.subject}\n{c.text}"):
            hits = history.by_po(cust.id, po)
            if hits:
                linked = hits[-1]
                t.reasons.append(f"linked by PO {po}")
                break
    if linked is not None:
        t.linked_order_ref = linked.order_ref
        t.customer_id = t.customer_id or linked.customer_id
        if CANCEL.search(c.text):
            t.priority, t.intent = Priority.P0_AMENDMENT, Intent.CANCELLATION
            t.reasons.append(f"cancels {linked.order_ref}")
        elif CHANGE.search(c.text):
            t.priority, t.intent = Priority.P0_AMENDMENT, Intent.AMENDMENT
            t.reasons.append(f"changes {linked.order_ref}")
        elif signals := _order_signals(c):
            # "Thanks. Please send 10 more switches": a NEW order written as a reply. Ignoring it
            # would lose it; a reviewer decides whether it is new or meant to change the old one.
            t.doubt = (f"written as a reply to {linked.order_ref} but has no change wording: "
                       "drafted as a NEW order; reject it if it was meant to change that order")
            return _as_order(t, cust is not None, f"reply to {linked.order_ref} with {', '.join(signals)}")
        else:
            t.reasons.append(f"reply to {linked.order_ref} without change or order wording")
        return t

    # 3. inquiries
    has_order_verb = bool(ORDER_VERB.search(c.text))
    if INQUIRY.search(words) and not has_order_verb and ("?" in c.text or INQUIRY.search(c.subject)):
        if ASK_SUPPLY.search(c.text) and HAS_NUMBER.search(c.text):
            # "Can you supply 10 switches? What is the price?": may be an order; draft it, flag it
            t.doubt = "phrased as a question / price enquiry: confirm the customer is placing an order"
            return _as_order(t, cust is not None, "asks us to supply a quantity")
        t.intent = Intent.INQUIRY
        t.reasons.append("price/availability question, no order wording")
        return t

    # 4. orders
    if signals := _order_signals(c):
        return _as_order(t, cust is not None, ", ".join(signals))

    t.reasons.append("no order signals")
    return t


if __name__ == "__main__":
    import argparse
    import json
    from collections import Counter
    from pathlib import Path

    from .fixtures import FixtureStore
    from .preprocess import clean
    from .sources import parse_eml

    ap = argparse.ArgumentParser(description="Triage .eml files (optionally compare with labels).")
    ap.add_argument("paths", nargs="+", help=".eml files or a folder")
    ap.add_argument("--fixtures", default="data/fixtures")
    ap.add_argument("--labels", help="labels folder to compare expected priority/intent")
    a = ap.parse_args()
    store = FixtureStore(a.fixtures)
    files = []
    for p in map(Path, a.paths):
        files += sorted(p.glob("*.eml")) if p.is_dir() else [p]
    score = Counter()
    for f in files:
        tr = triage(clean(parse_eml(f.read_bytes())), store, store)
        line = f"{f.name:34s} P{int(tr.priority)} {tr.intent.value:12s} {'; '.join(tr.reasons)}"
        if a.labels:
            lab = json.loads((Path(a.labels) / f"{f.name[:4]}.json").read_text())
            ok = lab["expected_priority"] == int(tr.priority) and lab["expected_intent"] == tr.intent.value
            score["ok" if ok else "wrong"] += 1
            if not ok:
                line += f"   <-- expected P{lab['expected_priority']} {lab['expected_intent']}"
        print(line)
    if a.labels:
        print(f"\npriority+intent correct: {score['ok']}/{score['ok'] + score['wrong']}")
