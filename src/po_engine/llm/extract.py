"""The guarded LLM call: budget -> call -> truncation -> schema. Never trusts the output.

    llm_extract(c, client, settings) -> LLMOutcome(run, order | None, flags)

Steps, each with its own flag (all BLOCK: a human must read the email):
  1. token budget   estimate(prompt) x (1 + ctx_margin) + num_predict must fit num_ctx.
                    If not, the email is SPLIT between lines into parts that each fit
                    (prompt.build_chunk_prompts), every part is called and checked, and the
                    parts are merged (merge_parts) -> llm_chunked INFO. Any part failing fails
                    the whole email. A single line too long, or more than max_chunks parts
                    -> prompt_too_long (no call)
  2. call           client.extract(prompt, OUTPUT_SCHEMA)
                    (transport errors raise; the runtime retries, step 9)
  3. truncation     done_reason == "length" -> llm_output_truncated
                    prompt tokens reported >= num_ctx - num_predict -> llm_input_truncated
                    (the server cut the prompt: every line the model returns can be right
                    while the lines it never saw are missing; no per-line gate sees that)
  4. schema         JSON parses; only schema keys (an "sku" or "price" key the model
                    invents is rejected, not ignored); pydantic validates types
                    -> llm_schema_invalid
On success, `order` goes to stages.finalise(..., llm_order=order), which runs the
same verify gates as every other path (source_text, re-derivation, description,
coverage). On failure, the deterministic partial result is drafted with the flag.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field

from pydantic import ValidationError

from .. import SCHEMA_VERSION
from ..models import CleanEmail, ExtractedBy, ExtractedOrder, ExtractionRun, Flag, FlagCode, LLMResult, Severity
from ..ports import LLMClient
from .clients import LLMSettings
from .prompt import CHANGE_KEYS, ITEM_KEYS, ORDER_KEYS, OUTPUT_SCHEMA, build_chunk_prompts, build_prompt


@dataclass
class LLMOutcome:
    run: ExtractionRun
    order: ExtractedOrder | None
    flags: list[Flag] = field(default_factory=list)


def _schema_problems(data) -> list[str]:
    if not isinstance(data, dict):
        return ["output is not a JSON object"]
    probs = [f"unexpected key '{k}'" for k in set(data) - ORDER_KEYS]
    for i, it in enumerate(data.get("items") or []):
        if isinstance(it, dict):
            probs += [f"items[{i}]: unexpected key '{k}'" for k in set(it) - ITEM_KEYS]
    for i, ch in enumerate(data.get("changes") or []):
        if isinstance(ch, dict):
            probs += [f"changes[{i}]: unexpected key '{k}'" for k in set(ch) - CHANGE_KEYS]
    return probs


def _call(client: LLMClient, prompt: str, settings: LLMSettings) -> tuple[LLMResult, ExtractedOrder | None,
                                                                      tuple[FlagCode, str] | None]:
    """One guarded model call: truncation (output and input), JSON, schema keys, types."""
    res = client.extract(prompt, OUTPUT_SCHEMA)
    if res.done_reason == "length":
        return res, None, (FlagCode.LLM_OUTPUT_TRUNCATED, "model output was cut off at the token limit")
    if res.prompt_tokens is not None and res.prompt_tokens >= settings.input_limit:
        # prompt caching can only LOWER the reported count, so this never fires on a prompt that fit
        return res, None, (FlagCode.LLM_INPUT_TRUNCATED,
                           f"model read {res.prompt_tokens} prompt tokens = its input limit {settings.input_limit}: "
                           "the email was probably cut, items may be missing; read it manually")
    try:
        data = json.loads(res.raw_output)
    except json.JSONDecodeError as e:
        return res, None, (FlagCode.LLM_SCHEMA_INVALID, f"output is not JSON ({e.msg})")
    probs = _schema_problems(data)
    if probs:
        return res, None, (FlagCode.LLM_SCHEMA_INVALID, "; ".join(probs[:5]))
    try:
        return res, ExtractedOrder.model_validate(data), None
    except ValidationError as e:
        return res, None, (FlagCode.LLM_SCHEMA_INVALID, f"{e.error_count()} schema error(s): {e.errors()[0]['msg']}")


ORDER_FIELDS = ("customer_name", "customer_gstin", "customer_po_number", "requested_delivery", "notes")


def merge_parts(orders: list[ExtractedOrder]) -> tuple[ExtractedOrder, list[Flag]]:
    """Items and changes in part order. Intent and order fields: the first value given; a
    DIFFERENT value in a later part is not chosen silently, it becomes a WARN."""
    flags: list[Flag] = []
    first = orders[0]
    upd: dict = {"items": [it for o in orders for it in o.items],
                 "changes": [ch for o in orders for ch in o.changes]}
    for i, o in enumerate(orders[1:], start=2):
        if o.intent != first.intent and o.items + o.changes:
            flags.append(Flag(code=FlagCode.CONFLICTING_VALUES, severity=Severity.WARN,
                              message=f"part 1 read intent '{first.intent.value}', part {i} '{o.intent.value}'"))
    for f in ORDER_FIELDS:
        vals = [(i, getattr(o, f)) for i, o in enumerate(orders, start=1) if getattr(o, f)]
        if vals:
            upd[f] = vals[0][1]
            other = [(i, v) for i, v in vals[1:] if str(v).strip().lower() != str(vals[0][1]).strip().lower()]
            if other:
                flags.append(Flag(code=FlagCode.CONFLICTING_VALUES, severity=Severity.WARN,
                                  message=f"{f}: part {vals[0][0]} says '{vals[0][1]}', part {other[0][0]} says "
                                          f"'{other[0][1]}' (first used: confirm)"))
    return first.model_copy(update=upd), flags


def llm_extract(c: CleanEmail, client: LLMClient, settings: LLMSettings = LLMSettings()) -> LLMOutcome:
    p = build_prompt(c)
    run = ExtractionRun(message_id=c.message_id, path=ExtractedBy.LLM, prompt_hash=p.prefix_hash,
                        schema_version=SCHEMA_VERSION)

    def fail(code: FlagCode, msg: str) -> LLMOutcome:
        run.ok, run.error = False, msg
        return LLMOutcome(run, None, [Flag(code=code, severity=Severity.BLOCK, message=msg)])

    def budget(text: str) -> int:
        return math.ceil(client.count_tokens(text) * (1 + settings.ctx_margin))

    limit = settings.num_ctx - settings.num_predict
    prompts = [p]
    if budget(p.text) > limit:
        # too long for one call: read it in parts, split only between lines
        parts = build_chunk_prompts(c, limit, budget)
        if parts is None or len(parts) > settings.max_chunks:
            why = "one line alone is longer than the context" if parts is None else \
                f"it needs {len(parts)} parts (max {settings.max_chunks})"
            return fail(FlagCode.PROMPT_TOO_LONG,
                        f"prompt ~{budget(p.text)} tokens + {settings.num_predict} reserved > context "
                        f"{settings.num_ctx}, and {why}; read it manually")
        prompts = parts

    results, orders = [], []
    for i, pr in enumerate(prompts, start=1):
        res, order, err = _call(client, pr.text, settings)
        results.append(res)
        run.llm = run.llm or res
        if err:
            code, msg = err
            run.parts = results if len(prompts) > 1 else []
            # ANY part failing fails the whole email: a partly read order must never look complete
            return fail(code, f"part {i} of {len(prompts)}: {msg}" if len(prompts) > 1 else msg)
        orders.append(order)

    if len(prompts) == 1:
        run.output = orders[0]
        return LLMOutcome(run, orders[0], [])
    run.parts = results
    mistakes = [r.options.get("mock_error") for r in results if r.options.get("mock_error")]
    run.llm = results[0].model_copy(update={
        "latency_ms": sum(r.latency_ms for r in results),
        "options": {**results[0].options, "mock_error": mistakes[0] if mistakes else None, "parts": len(results)}})
    order, flags = merge_parts(orders)
    run.output = order
    flags.insert(0, Flag(code=FlagCode.LLM_CHUNKED, severity=Severity.INFO,
                         message=f"email too long for one model call: read in {len(prompts)} parts, split between "
                                 "lines; every quote is still checked against the whole email"))
    return LLMOutcome(run, order, flags)


if __name__ == "__main__":
    import argparse
    from pathlib import Path

    from ..fixtures import FixtureStore
    from ..models import Severity as Sev
    from ..preprocess import clean
    from ..sources import parse_eml
    from ..stages import deterministic, finalise
    from ..triage import triage
    from .clients import ERROR_KINDS, MockLLMClient

    ap = argparse.ArgumentParser(description="Run the LLM path on .eml files with the MOCK model.")
    ap.add_argument("eml", nargs="+")
    ap.add_argument("--error", choices=ERROR_KINDS, help="make the mock commit this mistake")
    a = ap.parse_args()
    store = FixtureStore("data/fixtures")
    client = MockLLMClient.from_dataset("data", force_error=a.error)
    for path in a.eml:
        raw = parse_eml(Path(path).read_bytes())
        c = clean(raw)
        tri = triage(c, store, store)
        det = deterministic(c, tri, store, store, raw.date)
        out = llm_extract(c, client)
        r = out.run.llm
        print(f"===== {path}\ngate said: {'skip LLM' if det.gate.skip_llm else 'NEEDS LLM'} "
              f"({'; '.join(det.gate.reasons)})   mock error: {r.options.get('mock_error') if r else None}")
        if out.run.parts:
            print(f"model calls: {len(out.run.parts)} parts (email too long for one call, split between lines)")
        if r:
            print(f"raw output{' of part 1' if out.run.parts else ''} ({r.done_reason}): "
                  f"{r.raw_output[:300]}{'...' if len(r.raw_output) > 300 else ''}")
        d = finalise(c, tri, det, store, store, store, llm_order=out.order, extra_flags=out.flags)
        print(f"draft path: {d.extraction_path and d.extraction_path.value}")
        for ln in d.lines:
            print(f"  {ln.line_no:2d}. {ln.sku or '???':18s} qty={ln.qty}  | {ln.source_text}")
        for f in d.flags:
            if f.severity != Sev.INFO or f.code == FlagCode.LLM_CHUNKED:
                where = f"line {f.line_index + 1}" if f.line_index is not None else "order"
                print(f"  FLAG {f.severity.value:5s} {f.code.value:26s} {where:8s} {f.message}")
