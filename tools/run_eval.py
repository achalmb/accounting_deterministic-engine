#!/usr/bin/env python3
"""Evaluate the pipeline against the labelled emails.

Version 3 (step 7): scores the DRAFT sales orders (after verification, matching,
unit conversion, pricing and stock), including emails that go through the LLM.
No model is needed: the LLM is the MOCK client (labelled answers + optional mistakes).

Usage:
    .venv/bin/python tools/run_eval.py                 # summary
    .venv/bin/python tools/run_eval.py --show-errors   # every wrong/missing line
    .venv/bin/python tools/run_eval.py --show-flags    # every WARN/BLOCK flag raised
    .venv/bin/python tools/run_eval.py --tamper        # also attack the gates with corrupted extractions
    .venv/bin/python tools/run_eval.py --force-llm --mock-errors 0.5
                       # send every free-text order through the mock LLM; half its answers contain
                       # a mistake; every mistake must be caught and silent errors must stay 0
    .venv/bin/python tools/run_eval.py --llm none       # deterministic only (step-6 behaviour)

Definitions
-----------
correct       draft line has the expected SKU and quantity (master unit)
wrong-flagged wrong line, but a WARN/BLOCK flag sits on that line -> reviewer sees it
SILENT        wrong line with no WARN/BLOCK on it, an expected line missing with no
              order-level WARN/BLOCK, or a "held" fragment (label expected_held: an item we
              do not sell, a product fitting several SKUs, an uncommitted quantity) that is
              not flagged or not left undecided. Target: zero.
review rate   % of order drafts carrying at least one WARN/BLOCK (work for the reviewer)
false alarm   WARN/BLOCK flag on a line that was actually correct
flag recall   expected_flags in the label that the draft actually raised

--tamper simulates a lying/hallucinating extractor (what the LLM could do) by
feeding corrupted ExtractedOrders through the same finalise() path:
  qty      one item's quantity changed (x2 + 1)     -> must give qty_mismatch BLOCK
  invent   one item's source_text made up             -> must give source_text_missing BLOCK
  price    one item's price_as_written changed        -> must give price_mismatch WARN
Every tamper must be caught; an uncaught tamper is a hole in the gates.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter, defaultdict
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from po_engine.draft import needs_attention  # noqa: E402
from po_engine.fixtures import FixtureStore  # noqa: E402
from po_engine.llm.clients import MockLLMClient  # noqa: E402
from po_engine.llm.extract import llm_extract  # noqa: E402
from po_engine.models import ExtractedBy, FlagCode, Severity, SourceKind  # noqa: E402
from po_engine.preprocess import clean  # noqa: E402
from po_engine.sources import parse_eml  # noqa: E402
from po_engine.stages import deterministic, finalise  # noqa: E402
from po_engine.triage import triage  # noqa: E402


def compare_held(held: list[str], draft) -> tuple[dict, set[int]]:
    """Fragments that must be flagged and left undecided. A fragment is HELD if a flagged draft
    line quoting it has no SKU or no quantity, or if a WARN/BLOCK message names it (leftover text).
    Returns the counts and the line indices it accounts for (compare_lines skips those)."""
    out = {"held": 0, "held_silent": 0, "errors": []}
    used: set[int] = set()
    for h in held:
        hl = h.lower()
        lines = [i for i, ln in enumerate(draft.lines) if hl in ln.source_text.lower()
                 and (ln.sku is None or ln.qty is None)]
        ok_lines = [i for i in lines if needs_attention(draft.flags, i)]
        in_msg = any(hl in f.message.lower() for f in draft.flags if f.severity != Severity.INFO)
        used |= set(lines)
        if ok_lines or in_msg:
            out["held"] += 1
        else:
            out["held_silent"] += 1
            out["errors"].append(("held_silent", h, None, None))
    return out, used


def compare_lines(expected: list[dict], draft, expected_flags: set[str], skip: set[int] = frozenset()) -> dict:
    remaining = Counter((e["sku"], Decimal(e["qty"])) for e in expected)
    out = {"correct": 0, "wrong_flagged": 0, "wrong_silent": 0, "missing_flagged": 0, "missing_silent": 0,
           "false_alarm": 0, "errors": []}
    unmatched = []
    for i, ln in enumerate(draft.lines):
        if i in skip:
            continue
        key = (ln.sku, Decimal(ln.qty) if ln.qty is not None else None)
        if ln.sku and remaining[key] > 0:
            remaining[key] -= 1
            out["correct"] += 1
            # an alarm on a correct line is "false" unless the label expects that flag
            out["false_alarm"] += any(f.severity != Severity.INFO and f.line_index == i
                                      and f.code.value not in expected_flags for f in draft.flags)
        else:
            unmatched.append((i, ln))
    for i, ln in unmatched:
        # a wrong line for an expected SKU consumes that expectation (it is wrong, not also missing)
        # a wrong line stands for ONE expected item (it is wrong, not also missing):
        # prefer the same SKU, then the same quantity, then any still-unaccounted item
        q = Decimal(ln.qty) if ln.qty is not None else None
        open_ = [k for k in remaining if remaining[k] > 0]
        hit = next((k for k in open_ if k[0] == ln.sku), None) or next((k for k in open_ if k[1] == q), None) \
            or (open_[0] if open_ else None)
        if hit:
            remaining[hit] -= 1
        kind = "wrong_flagged" if needs_attention(draft.flags, i) else "wrong_silent"
        out[kind] += 1
        out["errors"].append((kind, ln.source_text, ln.sku, str(ln.qty)))
    order_flagged = needs_attention(draft.flags, None)
    for (sku, q), n in remaining.items():
        for _ in range(n):
            kind = "missing_flagged" if order_flagged else "missing_silent"
            out[kind] += 1
            out["errors"].append((kind, None, sku, str(q)))
    return out


def compare_changes(L: dict, draft) -> dict:
    """Amendments: each expected change must appear as a RevisionChange with the same action,
    target line, SKU, old and new quantity, on the right order. A wrong or missing change is
    'flagged' if the revision carries any WARN/BLOCK (a revision is reviewed as one unit)."""
    dec = lambda v: Decimal(v) if v is not None else None  # noqa: E731
    # an added item gets a NEW line number; the label leaves it empty, so it is not compared
    line = lambda action, n: None if action == "add_item" else n  # noqa: E731
    exp = Counter((e["action"], line(e["action"], e["target_line_no"]), e["sku"], dec(e["old_qty"]),
                   dec(e["new_qty"])) for e in L["expected_changes"])
    got = [(r.action.value, line(r.action.value, r.target_line_no), r.sku, dec(r.old_qty), dec(r.new_qty))
           for r in draft.revision_changes]
    flagged = any(f.severity != Severity.INFO for f in draft.flags)
    out = {"expected": sum(exp.values()), "correct": 0, "wrong_flagged": 0, "wrong_silent": 0, "errors": []}
    right_order = draft.revises_order_ref == L["revises_order_ref"]
    wrong = []
    for g in got:
        if right_order and exp[g] > 0:
            exp[g] -= 1
            out["correct"] += 1
        else:
            wrong.append(("got", g))
    wrong += [("expected", k) for k, n in exp.items() for _ in range(n)]
    n_wrong = max(sum(1 for w in wrong if w[0] == "got"), sum(1 for w in wrong if w[0] == "expected"))
    kind = "wrong_flagged" if flagged else "wrong_silent"
    out[kind] += n_wrong
    for side, k in wrong:
        out["errors"].append((kind, f"{side}: {k[0]} line={k[1]} sku={k[2]} {k[3]}->{k[4]} "
                              f"(order {draft.revises_order_ref})", k[2], str(k[4])))
    return out


def tamper_variants(order):
    """Yield (name, corrupted order, expected flag code) for the first body/attachment item."""
    idx = next((i for i, it in enumerate(order.items) if it.source_ref.kind != SourceKind.REPEAT
                and it.quantity is not None), None)
    if idx is None:
        return
    it = order.items[idx]

    def with_item(**upd):
        items = list(order.items)
        items[idx] = it.model_copy(update=upd)
        return order.model_copy(update={"items": items})

    yield "qty", with_item(quantity=Decimal(it.quantity) * 2 + 1), FlagCode.QTY_MISMATCH, idx
    yield "invent", with_item(source_text=f"{it.description_as_written} - 999 nos urgently"), \
        FlagCode.SOURCE_TEXT_MISSING, idx
    if it.source_ref.kind == SourceKind.BODY:
        yield "price", with_item(price_as_written=Decimal("12345.67")), FlagCode.PRICE_MISMATCH, idx


# which flag must appear when the mock makes each mistake
CATCH = {
    "qty": {FlagCode.QTY_MISMATCH}, "invent": {FlagCode.SOURCE_TEXT_MISSING},
    "description": {FlagCode.DESCRIPTION_NOT_IN_SOURCE}, "drop": {FlagCode.ITEM_NOT_COVERED},
    "unit": {FlagCode.UNIT_MISMATCH}, "price": {FlagCode.PRICE_MISMATCH}, "po": {FlagCode.FIELD_NOT_IN_EMAIL},
    "truncate": {FlagCode.LLM_OUTPUT_TRUNCATED}, "garbage": {FlagCode.LLM_SCHEMA_INVALID},
    "sku_field": {FlagCode.LLM_SCHEMA_INVALID}, "action": {FlagCode.CONFLICTING_VALUES, FlagCode.AMENDMENT_TARGET_AMBIGUOUS},
    "input_truncated": {FlagCode.LLM_INPUT_TRUNCATED},
}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data", default="data")
    ap.add_argument("--show-errors", action="store_true")
    ap.add_argument("--show-flags", action="store_true")
    ap.add_argument("--tamper", action="store_true")
    ap.add_argument("--llm", choices=["mock", "none"], default="mock")
    ap.add_argument("--force-llm", action="store_true", help="also send free-text emails the gate passed")
    ap.add_argument("--mock-errors", type=float, default=0.0, help="share of mock answers with a mistake")
    ap.add_argument("--mock-seed", type=int, default=7)
    a = ap.parse_args()
    data = Path(a.data)
    store = FixtureStore(data / "fixtures")
    client = MockLLMClient.from_dataset(data, error_rate=a.mock_errors, seed=a.mock_seed) if a.llm == "mock" else None
    injected = Counter()
    inj_holes = []

    per_cat = defaultdict(Counter)
    t = Counter()
    paths = Counter()
    flag_counts = Counter()
    recall = Counter()
    tamper = Counter()
    detail_err, detail_flags, detail_missed, tamper_holes = [], [], [], []

    for lf in sorted((data / "labels").glob("0*.json")):
        L = json.loads(lf.read_text())
        raw = parse_eml((data / "emails" / L["file"]).read_bytes())
        c = clean(raw)
        tri = triage(c, store, store)
        pc = per_cat[L["category"]]
        pc["emails"] += 1
        t["emails"] += 1

        if tri.intent.value in ("other", "inquiry"):
            paths["ignored (non-order)"] += 1
            continue
        is_amend = tri.intent.value in ("amendment", "cancellation")
        det = deterministic(c, tri, store, store, raw.date)
        use_llm = not det.gate.skip_llm or (a.force_llm and det.path == ExtractedBy.PARSER)
        if use_llm and client is None:
            paths["needs LLM (skipped: --llm none)"] += 1
            continue
        if use_llm:
            out = llm_extract(c, client)
            draft = finalise(c, tri, det, store, store, store, llm_order=out.order, extra_flags=out.flags)
            reason = "gate" if not det.gate.skip_llm else "forced"
            paths[f"LLM (mock, {reason})"] += 1
            pc["llm"] += 1
            kind = out.run.llm.options.get("mock_error") if out.run.llm else None
            if kind:
                caught = any(f.code in CATCH[kind] and f.severity != Severity.INFO for f in draft.flags)
                injected[(kind, caught)] += 1
                if not caught:
                    inj_holes.append((L["file"], kind, [f.code.value for f in draft.flags]))
        else:
            paths["deterministic: change reader" if is_amend else f"deterministic: {det.path.value}"] += 1
            draft = finalise(c, tri, det, store, store, store)
        t["drafts"] += 1
        pc["drafts"] += 1
        t["customer_ok"] += draft.customer_id == L["expected_customer_id"]
        t["po_ok"] += draft.customer_po_ref == L["extracted"]["customer_po_number"]

        if is_amend:
            r = compare_changes(L, draft)
            for k in ("expected", "correct", "wrong_flagged", "wrong_silent"):
                t[f"ch_{k}"] += r[k]
            if r["errors"]:
                detail_err.append((L["file"], r["errors"]))
        else:
            h, held_idx = compare_held(L.get("expected_held", []), draft)
            t["held_expected"] += len(L.get("expected_held", []))
            t["held"] += h["held"]
            t["held_silent"] += h["held_silent"]
            pc["held_silent"] += h["held_silent"]
            r = compare_lines(L["expected_lines"], draft, set(L.get("expected_flags", [])), held_idx)
            r["errors"] += h["errors"]
            t["lines_expected"] += len(L["expected_lines"])
            for k in ("correct", "wrong_flagged", "wrong_silent", "missing_flagged", "missing_silent", "false_alarm"):
                t[k] += r[k]
                pc[k] += r[k]
            if r["errors"]:
                detail_err.append((L["file"], r["errors"]))

        attention = [f for f in draft.flags if f.severity != Severity.INFO]
        if attention:
            t["review"] += 1
            pc["review"] += 1
        if any(f.severity == Severity.BLOCK for f in draft.flags):
            t["blocked"] += 1
        for f in draft.flags:
            flag_counts[(f.severity.value, f.code.value)] += 1
        if attention:
            detail_flags.append((L["file"], attention))
        got = {f.code.value for f in draft.flags}
        for ef in L.get("expected_flags", []):
            recall["expected"] += 1
            if ef in got:
                recall["raised"] += 1
            else:
                detail_missed.append((L["file"], ef))

        if a.tamper:
            for name, bad, code, idx in tamper_variants(det.order):
                d2 = finalise(c, tri, det, store, store, store, llm_order=bad)
                caught = any(f.code == code and f.line_index == idx for f in d2.flags)
                tamper[(name, caught)] += 1
                if not caught:
                    tamper_holes.append((L["file"], name, [f.code.value for f in d2.flags]))

    # ---- report
    print(f"\n=== Paths ({t['emails']} emails)")
    for k, v in paths.most_common():
        print(f"  {k:32s} {v:4d}")

    print("\n=== Draft lines per category")
    print(f"  {'category':22s} {'drafts':>6s} {'llm':>4s} {'review':>6s} {'ok':>4s} {'wrong+flag':>10s} {'SILENT':>6s} "
          f"{'miss+flag':>9s} {'MISS-SILENT':>11s} {'false-alarm':>11s}")
    for cat in sorted(per_cat):
        p = per_cat[cat]
        if not p["drafts"]:
            continue
        print(f"  {cat:22s} {p['drafts']:6d} {p['llm']:4d} {p['review']:6d} {p['correct']:4d} {p['wrong_flagged']:10d} "
              f"{p['wrong_silent'] + p['held_silent']:6d} {p['missing_flagged']:9d} {p['missing_silent']:11d} "
              f"{p['false_alarm']:11d}")

    n_lines = t["lines_expected"]
    silent = t["wrong_silent"] + t["missing_silent"] + t["ch_wrong_silent"] + t["held_silent"]
    print("\n=== Totals")
    print(f"  expected lines {n_lines}: correct {t['correct']}, wrong-but-flagged {t['wrong_flagged']}, "
          f"missing-but-flagged {t['missing_flagged']}")
    if silent == 0 and n_lines:
        print(f"  SILENT errors: 0  -> 95% upper bound on silent error rate: 3/{n_lines} = {300 / n_lines:.2f}%")
    else:
        print(f"  SILENT errors: {silent}   <-- must be 0")
    print(f"  review rate: {t['review']}/{t['drafts']} drafts need a look "
          f"({t['blocked']} blocked until fixed); false alarms on correct lines: {t['false_alarm']}")
    print(f"  flag recall: {recall['raised']}/{recall['expected']} expected flags raised")
    print(f"  items held for a human (not sold / fits several SKUs / qty not committed): "
          f"{t['held']}/{t['held_expected']}, SILENT {t['held_silent']}")
    print(f"  amendments: {t['ch_expected']} expected changes: correct {t['ch_correct']}, "
          f"wrong-but-flagged {t['ch_wrong_flagged']}, SILENT wrong {t['ch_wrong_silent']}")
    print(f"  customer: {t['customer_ok']}/{t['drafts']}   PO number: {t['po_ok']}/{t['drafts']}")

    print("\n=== Flags raised")
    for (sev, code), n in sorted(flag_counts.items(), key=lambda x: (x[0][0] != "block", x[0][0] != "warn", -x[1])):
        print(f"  {sev:5s} {code:26s} {n:4d}")

    if a.tamper:
        print("\n=== Tamper test (corrupted extractions through the same gates)")
        for name in ("qty", "invent", "price"):
            ok, bad = tamper[(name, True)], tamper[(name, False)]
            print(f"  {name:7s} caught {ok:3d}/{ok + bad:3d}")
        for f, name, codes in tamper_holes:
            print(f"  HOLE {f:34s} {name:7s} flags={codes}")

    if injected:
        print(f"\n=== Mistakes injected by the mock LLM (rate {a.mock_errors})")
        for kind in CATCH:
            ok, bad = injected[(kind, True)], injected[(kind, False)]
            if ok + bad:
                print(f"  {kind:12s} caught {ok:3d}/{ok + bad:3d}   by {', '.join(sorted(c.value for c in CATCH[kind]))}")
        for f, kind, codes in inj_holes:
            print(f"  HOLE {f:34s} {kind:12s} flags={codes}")

    if detail_missed:
        print("\n=== Expected flags NOT raised")
        for f, ef in detail_missed:
            print(f"  {f:34s} {ef}")
    if a.show_errors:
        print("\n=== Errors")
        for f, errs in detail_err:
            for kind, st, sku, q in errs:
                print(f"  {f:34s} {kind:15s} sku={sku} qty={q} | {st}")
    if a.show_flags:
        print("\n=== WARN/BLOCK flags")
        for f, fl in detail_flags:
            for x in fl:
                where = f"line {x.line_index + 1}" if x.line_index is not None else "order"
                print(f"  {f:34s} {x.severity.value:5s} {x.code.value:24s} {where:8s} {x.message}")


if __name__ == "__main__":
    main()
