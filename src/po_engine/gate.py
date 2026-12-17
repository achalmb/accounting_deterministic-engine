"""Confidence gate: does this email need the LLM?

The LLM's only job is READING (finding items and quantities in text). So the
gate asks: did the deterministic readers read everything, unambiguously?

Skip the LLM only if ALL hold:
  * at least one item was read
  * every item's quantity was derived unambiguously (grammar status OK)
  * no leftover item-like text (a quantity+unit with no product next to it)
  * the email is an order (amendments/cancellations have their own path)

Note what is NOT a reason to call the LLM: a product that matched ambiguously
(e.g. "Latitude 5440" without saying i5 or i7) or not at all. The LLM is never allowed to
choose a SKU, so it cannot fix that. A human picks, via a flag.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .models import Intent
from .parse.catalogue import ParsedLine
from .parse.quantity import Status


@dataclass
class GateDecision:
    skip_llm: bool
    reasons: list[str] = field(default_factory=list)


def decide(lines: list[ParsedLine], leftovers: list[str], intent: Intent) -> GateDecision:
    reasons = []
    if intent != Intent.ORDER:
        reasons.append(f"intent {intent.value}: handled by its own path")
    if not lines:
        reasons.append("no items read")
    bad_qty = [ln for ln in lines if ln.qty_status != Status.OK]
    if bad_qty:
        reasons.append(f"{len(bad_qty)} item(s) with unclear quantity")
    if leftovers:
        reasons.append(f"{len(leftovers)} leftover item-like segment(s)")
    return GateDecision(skip_llm=not reasons, reasons=reasons or ["all items read deterministically"])
