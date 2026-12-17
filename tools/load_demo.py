#!/usr/bin/env python3
"""Load demo: the emails of data/emails go through the Engine.

Arrivals (--arrivals):
    burst   all emails arrive at t=0 (worst case: shows queueing and priorities)
    spread  each email arrives at its own Date header time, the 9-hour working day squeezed
            by --spread-scale (default 54: 9 h -> 10 simulated minutes). Closer to a real day.

Writes one folder per run, which tools/report.py turns into an HTML report:

    runs/<stamp>/priority/  config.json  summary.json  events.jsonl  drafts.jsonl  runs.jsonl
    runs/<stamp>/fifo/      (same, with --scheduler both or fifo)

Both schedulers get the SAME input and the SAME mock LLM behaviour (latencies, mistakes
and transport failures are seeded per email), so the only difference is the queue order.

Usage:
    .venv/bin/python tools/load_demo.py                       # priority + fifo, mock GPU profile
    .venv/bin/python tools/load_demo.py --profile cpu         # slower LLM (35-60 s per call)
    .venv/bin/python tools/load_demo.py --scheduler priority --llm-workers 2
    .venv/bin/python tools/load_demo.py --llm none            # no LLM: those emails get an LLM_FAILED BLOCK
    .venv/bin/python tools/load_demo.py --arrivals spread     # emails arrive through the day, not all at once
    .venv/bin/python tools/load_demo.py --p2-share-every 0    # pure priority (no fair share for P2)

Only the MOCK LLM is wired here. A real-model run (OllamaClient) is a later, explicit step.

Simulated time: the clock runs at real_seconds / time_scale. The mock LLM sleeps
latency * time_scale. CPU work (parsing, matching) is real, so in simulated time it
looks 1/time_scale slower (x10 at the default 0.1); this is stated in the report.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from po_engine.fixtures import FixtureStore  # noqa: E402
from po_engine.llm.clients import MockLLMClient  # noqa: E402
from po_engine.runtime.engine import TERMINAL, Engine, EngineConfig  # noqa: E402
from po_engine.runtime.metrics import summarize  # noqa: E402
from po_engine.runtime.sinks import JsonlSink  # noqa: E402
from po_engine.sources import parse_eml  # noqa: E402


def run_once(a, scheduler: str, out: Path) -> dict:
    data = Path(a.data)
    store = FixtureStore(data / "fixtures")
    client = None
    if a.llm == "mock":
        client = MockLLMClient.from_dataset(data, error_rate=a.mock_errors, profile=a.profile,
                                            time_scale=a.time_scale, transport_fail_rate=a.transport_fail,
                                            seed=a.mock_seed)
    cfg = EngineConfig(det_workers=a.det_workers, llm_workers=a.llm_workers, aging_step=a.aging_step,
                       scheduler=scheduler, time_scale=a.time_scale, max_llm_attempts=a.max_attempts,
                       backoff=a.backoff, force_llm_share=a.force_llm_share if client else 0.0,
                       llm_p2_share_every=a.p2_share_every)
    sink = JsonlSink(out)
    raws = [parse_eml(p.read_bytes()) for p in sorted((data / "emails").glob("*.eml"))]
    if a.arrivals == "spread":
        raws.sort(key=lambda r: r.date)
    eng = Engine(store, store, store, client, sink, cfg)
    r0 = time.perf_counter()
    first = raws[0].date if raws else None
    for raw in raws:
        if a.arrivals == "spread":           # wait (real time) until this email's arrival
            due = (raw.date - first).total_seconds() / a.spread_scale * a.time_scale
            time.sleep(max(0.0, r0 + due - time.perf_counter()))
        eng.submit(raw)                      # burst: all arrive "at once"
    finished = eng.wait_idle(timeout=a.timeout)
    eng.close()
    real_s = time.perf_counter() - r0
    sink.close()

    s = summarize(sink.events, cfg)
    s["real_seconds"] = round(real_s, 2)
    s["emails"] = len(raws)
    s["finished"] = finished
    s["dead_letters"] = [{"message_id": m, "trace": tb} for m, tb in eng.dead_letters]
    s["not_terminal"] = [m for m, st in eng.statuses().items() if st not in TERMINAL]
    meta = {"engine": asdict(cfg), "llm": a.llm, "profile": a.profile, "mock_errors": a.mock_errors,
            "arrivals": a.arrivals, "spread_scale": a.spread_scale if a.arrivals == "spread" else None,
            "emails": len(raws),
            "transport_fail": a.transport_fail, "mock_seed": a.mock_seed, "data": str(data),
            "started": datetime.now().isoformat(timespec="seconds")}
    (out / "config.json").write_text(json.dumps(meta, indent=2))
    (out / "summary.json").write_text(json.dumps(s, indent=2))
    return s


def print_summary(name: str, s: dict) -> None:
    print(f"\n[{name}] {s['emails']} emails  makespan {s['makespan']:.0f} simulated s  "
          f"(real {s['real_seconds']:.1f} s)  finished={s['finished']}")
    print(f"  statuses {s['status']}")
    print(f"  paths    {s['paths']}")
    print(f"  LLM calls {s['llm_calls']} (retries {s['retries']}, fair-share picks {s['llm_calls_shared']}); "
          f"utilisation {s['utilisation']}")
    print("  arrival -> done, simulated s:")
    for p, w in s["done_by_priority"].items():
        print(f"    {p}: n={w['n']:3d}  p50 {w['p50']:7.1f}  p95 {w['p95']:7.1f}  max {w['max']:7.1f}")
    if s["dead_letters"]:
        print(f"  DEAD LETTERS: {len(s['dead_letters'])} (see summary.json)")
    if s["not_terminal"]:
        print(f"  NOT TERMINAL: {len(s['not_terminal'])}  e.g. {s['not_terminal'][:3]}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data", default=str(ROOT / "data"))
    ap.add_argument("--out", default=None, help="run folder (default runs/<timestamp>)")
    ap.add_argument("--scheduler", choices=["priority", "fifo", "both"], default="both")
    ap.add_argument("--llm", choices=["mock", "none"], default="mock")
    ap.add_argument("--profile", choices=["gpu", "cpu"], default="gpu")
    ap.add_argument("--time-scale", type=float, default=0.1)
    ap.add_argument("--det-workers", type=int, default=2)
    ap.add_argument("--llm-workers", type=int, default=1)
    ap.add_argument("--aging-step", type=float, default=120.0)
    ap.add_argument("--max-attempts", type=int, default=3)
    ap.add_argument("--backoff", type=float, default=5.0)
    ap.add_argument("--force-llm-share", type=float, default=0.3,
                    help="DEMO ONLY: share of parser-solved orders sent to the LLM anyway (shows queueing)")
    ap.add_argument("--mock-errors", type=float, default=0.1, help="share of mock answers with a mistake")
    ap.add_argument("--transport-fail", type=float, default=0.1, help="share of mock calls that fail (retry)")
    ap.add_argument("--mock-seed", type=int, default=7)
    ap.add_argument("--timeout", type=float, default=900.0, help="real seconds to wait before giving up")
    ap.add_argument("--arrivals", choices=["burst", "spread"], default="burst")
    ap.add_argument("--p2-share-every", type=int, default=4,
                    help="every N-th LLM call goes to the oldest waiting P2 order (0 = pure priority)")
    ap.add_argument("--spread-scale", type=float, default=54.0,
                    help="spread: real-day seconds per simulated second (54: 9 h -> 10 min)")
    a = ap.parse_args()

    folder = Path(a.out) if a.out else ROOT / "runs" / datetime.now().strftime("%Y%m%d-%H%M%S")
    scheds = ["priority", "fifo"] if a.scheduler == "both" else [a.scheduler]
    print(f"run folder: {folder}")
    print(f"llm={a.llm} profile={a.profile} time_scale={a.time_scale} det={a.det_workers} llm_workers="
          f"{a.llm_workers} aging={a.aging_step}s force_llm_share={a.force_llm_share} "
          f"mock_errors={a.mock_errors} transport_fail={a.transport_fail} arrivals={a.arrivals} "
          f"p2_share_every={a.p2_share_every}")
    for sch in scheds:
        print_summary(sch, run_once(a, sch, folder / sch))
    print(f"\nnext: .venv/bin/python tools/report.py {folder}")


if __name__ == "__main__":
    main()
