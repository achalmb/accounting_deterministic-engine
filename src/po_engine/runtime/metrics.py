"""Metrics from the event log. Pure functions: the same events always give the same numbers,
so a run can be re-analysed later from events.jsonl.

summarize(events, cfg) ->
    makespan           simulated seconds from first arrival to last terminal event
    status / paths     counts
    done_by_priority   arrival -> terminal (DRAFTED/IGNORED/FAILED): n, p50, p95, max
    wait_by_priority   arrival -> first det start (queue wait only)
    llm_wait           LLM_ENQUEUED -> first LLM_START, by priority
    utilisation        busy time / (workers x makespan) per pool
    llm_calls, retries, llm_calls_shared (fair-share picks for P2)
    stages_by_priority where each email's time went, per priority: mean and p95 of
                       det_wait, parse, llm_wait (incl. retry backoff), llm_call,
                       finalise_wait, finalise (see STAGES)
depth_series(events) -> {"det": [(t, {P0: n, ...}), ...], "llm": [...]}  queue depth over time
"""

from __future__ import annotations

from collections import Counter, defaultdict

from ..models import Event, EventKind


def _pct(xs: list[float], q: float) -> float:
    if not xs:
        return 0.0
    xs = sorted(xs)
    k = (len(xs) - 1) * q
    lo, hi = int(k), min(int(k) + 1, len(xs) - 1)
    return xs[lo] + (xs[hi] - xs[lo]) * (k - lo)


def _stats(xs: list[float]) -> dict:
    return {"n": len(xs), "p50": round(_pct(xs, 0.5), 2), "p95": round(_pct(xs, 0.95), 2),
            "max": round(max(xs), 2) if xs else 0.0}


def _prio(e: Event) -> str:
    return f"P{int(e.priority)}" if e.priority is not None else "?"


STAGES = ["det_wait", "parse", "llm_wait", "llm_call", "finalise_wait", "finalise"]
STAGE_LABELS = {"det_wait": "waiting: deterministic queue", "parse": "parse + gate (CPU)",
                "llm_wait": "waiting: LLM queue (incl. retry backoff)", "llm_call": "LLM call",
                "finalise_wait": "waiting: finalise", "finalise": "verify + draft (CPU)"}


def stage_times(events: list[Event]) -> dict[str, dict[str, float]]:
    """Per email: simulated seconds spent in each stage (STAGES). Only emails that reached a
    terminal state. The stages add up to arrival -> done."""
    out: dict[str, dict[str, float]] = {}
    mark: dict[tuple[str, str], float] = {}
    for e in sorted(events, key=lambda e: e.t):
        m = e.message_id
        st = out.setdefault(m, dict.fromkeys(STAGES, 0.0))
        k = e.kind
        if k == EventKind.ENQUEUED:
            mark[(m, "fin_q" if e.data.get("stage") == "finalise" else "det_q")] = e.t
        elif k == EventKind.DET_START:
            st["det_wait"] += e.t - mark.pop((m, "det_q"), e.t)
            mark[(m, "parse")] = e.t
        elif k == EventKind.DET_END:
            st["parse"] += e.t - mark.pop((m, "parse"), e.t)
            mark[(m, "after_det")] = e.t
        elif k == EventKind.LLM_ENQUEUED:
            mark.pop((m, "after_det"), None)
            mark[(m, "llm_q")] = e.t
        elif k == EventKind.LLM_START:
            st["llm_wait"] += e.t - mark.pop((m, "llm_q"), e.t)
            mark[(m, "llm")] = e.t
        elif k == EventKind.LLM_END:
            st["llm_call"] += e.t - mark.pop((m, "llm"), e.t)
            mark[(m, "llm_q")] = e.t            # a retry waits in the LLM queue again
        elif k == EventKind.FINALISE_START:
            mark.pop((m, "llm_q"), None)
            st["finalise_wait"] += e.t - mark.pop((m, "fin_q"), e.t)
            mark[(m, "after_det")] = e.t
        elif k in (EventKind.DRAFTED, EventKind.IGNORED, EventKind.FAILED):
            st["finalise"] += e.t - mark.pop((m, "after_det"), e.t)
            st["_done"] = 1.0
    return {m: {k: v for k, v in st.items() if k != "_done"} for m, st in out.items() if st.get("_done")}


def summarize(events: list[Event], cfg=None) -> dict:
    ev = sorted(events, key=lambda e: e.t)
    arrived, prio, first_det, llm_enq, first_llm = {}, {}, {}, {}, {}
    done: dict[str, float] = {}
    status, paths = Counter(), Counter()
    busy = defaultdict(float)
    open_ = {}
    llm_calls = retries = shared_calls = 0
    for e in ev:
        m = e.message_id
        if e.kind == EventKind.ENQUEUED and e.data.get("stage") == "deterministic":
            arrived[m], prio[m] = e.t, _prio(e)
        elif e.kind == EventKind.DET_START:
            first_det.setdefault(m, e.t)
            open_[(m, "det")] = e.t
        elif e.kind == EventKind.DET_END:
            busy["det"] += e.t - open_.pop((m, "det"), e.t)
        elif e.kind == EventKind.FINALISE_START:
            open_[(m, "det")] = e.t
        elif e.kind == EventKind.LLM_ENQUEUED:
            llm_enq[m] = e.t
        elif e.kind == EventKind.LLM_START:
            first_llm.setdefault(m, e.t)
            open_[(m, "llm")] = e.t
            llm_calls += 1
            shared_calls += bool(e.data.get("shared"))
        elif e.kind == EventKind.LLM_END:
            busy["llm"] += e.t - open_.pop((m, "llm"), e.t)
        elif e.kind == EventKind.RETRY:
            retries += 1
        elif e.kind in (EventKind.DRAFTED, EventKind.IGNORED, EventKind.FAILED):
            done[m] = e.t
            status[e.kind.value] += 1
            paths[e.data.get("path") or e.kind.value] += 1
            if (m, "det") in open_:          # finalise/draft time counts as det busy time
                busy["det"] += e.t - open_.pop((m, "det"))
        elif e.kind == EventKind.DUPLICATE:
            status["duplicate"] += 1
    start = min(arrived.values(), default=0.0)
    makespan = max(done.values(), default=start) - start
    by_p_done, by_p_wait, by_p_llm = defaultdict(list), defaultdict(list), defaultdict(list)
    for m, t in arrived.items():
        if m in done:
            by_p_done[prio[m]].append(done[m] - t)
        if m in first_det:
            by_p_wait[prio[m]].append(first_det[m] - t)
        if m in first_llm and m in llm_enq:
            by_p_llm[prio[m]].append(first_llm[m] - llm_enq[m])
    by_p_stage: dict[str, dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))
    for m, st in stage_times(ev).items():
        if m in prio:
            for k, v in st.items():
                by_p_stage[prio[m]][k].append(v)
    stages = {p: {k: {"mean": round(sum(v[k]) / len(v[k]), 2), "p95": round(_pct(v[k], 0.95), 2)}
                  for k in STAGES} for p, v in sorted(by_p_stage.items())}
    workers = {"det": getattr(cfg, "det_workers", 1), "llm": getattr(cfg, "llm_workers", 1)}
    util = {k: round(busy[k] / (workers[k] * makespan), 3) if makespan else 0.0 for k in workers}
    return {
        "makespan": round(makespan, 2), "status": dict(status), "paths": dict(paths),
        "done_by_priority": {p: _stats(v) for p, v in sorted(by_p_done.items())},
        "wait_by_priority": {p: _stats(v) for p, v in sorted(by_p_wait.items())},
        "llm_wait": {p: _stats(v) for p, v in sorted(by_p_llm.items())},
        "utilisation": util, "llm_calls": llm_calls, "retries": retries, "llm_calls_shared": shared_calls,
        "stages_by_priority": stages,
    }


def depth_series(events: list[Event]) -> dict[str, list[tuple[float, dict[str, int]]]]:
    """Queue depth per priority after every change, for the det and LLM queues."""
    depth = {"det": Counter(), "llm": Counter()}
    out: dict[str, list] = {"det": [], "llm": []}
    for e in sorted(events, key=lambda e: e.t):
        p = _prio(e)
        if e.kind == EventKind.ENQUEUED:
            q, d = "det", +1
        elif e.kind in (EventKind.DET_START, EventKind.FINALISE_START):
            q, d = "det", -1
        elif e.kind == EventKind.LLM_ENQUEUED:
            q, d = "llm", +1
        elif e.kind == EventKind.LLM_START and e.data.get("attempt", 1) == 1:
            q, d = "llm", -1
        else:
            continue
        depth[q][p] += d
        out[q].append((e.t, dict(depth[q])))
    return out
