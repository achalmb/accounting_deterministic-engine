#!/usr/bin/env python3
"""Turn a load-demo run folder into one self-contained HTML file (charts embedded as PNG).

Usage:
    .venv/bin/python tools/report.py                    # newest folder under runs/
    .venv/bin/python tools/report.py runs/20261216-101500
    .venv/bin/python tools/report.py runs/... --out /some/where/report.html

Sections
    1 Summary            makespan, throughput, paths, LLM fallback share, terminal states
    2 Queue depth        det and LLM queue over time, stacked by priority, per scheduler
    3 Time to done       every email's arrival -> done time, by priority, priority vs FIFO
    4 Timeline           one bar per email: waiting / LLM queue / LLM call, per scheduler
    5 Pool utilisation   busy share of the deterministic and LLM pools
    6 Correctness        drafts scored against the labels (tools/run_eval.py rules),
                         mock LLM mistakes and whether a gate caught each one
    7 Per-email table

Nothing is sent anywhere: the HTML is written next to the run.
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tools"))

import matplotlib  # noqa: E402

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
from jinja2 import Environment  # noqa: E402

from po_engine.models import DraftSalesOrder, Event, EventKind, Severity  # noqa: E402
from po_engine.runtime.metrics import STAGE_LABELS, STAGES, depth_series, summarize  # noqa: E402
from run_eval import CATCH, compare_changes, compare_held, compare_lines  # noqa: E402

# ---------------------------------------------------------------- palette (validated, light surface)
SURFACE, INK, INK2, GRID = "#ffffff", "#191919", "#666666", "#e6e6e6"
PRIO = ["P0", "P1", "P2", "P3"]
PRIO_COLOR = {"P0": "#257de0", "P1": "#f47230", "P2": "#00b894", "P3": "#f2a600"}   # slots 1-4, fixed order
SCHED_COLOR = {"priority": "#257de0", "fifo": "#f47230"}                              # slots 1-2
PHASE_COLOR = {"waiting for a worker": "#c9c9c9", "waiting for the LLM": "#f47230", "LLM call": "#257de0"}
# stage breakdown: waiting = neutral grey (context); the three kinds of work are validated
# categorical slots (dataviz validator: CPU/LLM-wait/LLM-call pass CVD + normal-vision checks)
STAGE_GROUP = {"det_wait": "waiting for a worker", "finalise_wait": "waiting for a worker",
               "parse": "CPU work (parse, verify, draft)", "finalise": "CPU work (parse, verify, draft)",
               "llm_wait": "waiting for the LLM", "llm_call": "LLM call"}
GROUP_COLOR = {"waiting for a worker": "#c9c9c9", "CPU work (parse, verify, draft)": "#00b894",
               "waiting for the LLM": "#f47230", "LLM call": "#257de0"}

plt.rcParams.update({
    "font.size": 9, "text.color": INK, "axes.labelcolor": INK2, "axes.edgecolor": GRID,
    "xtick.color": INK2, "ytick.color": INK2, "axes.spines.top": False, "axes.spines.right": False,
    "axes.grid": True, "grid.color": GRID, "grid.linewidth": 0.6, "axes.axisbelow": True,
    "figure.facecolor": SURFACE, "axes.facecolor": SURFACE, "legend.frameon": False,
})


# ---------------------------------------------------------------- loading
def load_run(folder: Path) -> dict:
    events = [Event.model_validate_json(x) for x in (folder / "events.jsonl").read_text().splitlines() if x]
    drafts = [DraftSalesOrder.model_validate_json(x) for x in (folder / "drafts.jsonl").read_text().splitlines() if x]
    return {"name": folder.name, "config": json.loads((folder / "config.json").read_text()),
            "summary": json.loads((folder / "summary.json").read_text()),
            "events": sorted(events, key=lambda e: e.t), "drafts": {d.message_id: d for d in drafts}}


def load_labels(data: Path) -> dict[str, dict]:
    out = {}
    for lf in sorted((data / "labels").glob("0*.json")):
        L = json.loads(lf.read_text())
        out[L["message_id"]] = L
    return out


# ---------------------------------------------------------------- per-email timeline + scoring
def timelines(run: dict) -> dict[str, dict]:
    tl: dict[str, dict] = defaultdict(lambda: {"attempts": 0, "mock_error": None})
    for e in run["events"]:
        r = tl[e.message_id]
        k = e.kind
        if k == EventKind.ENQUEUED and e.data.get("stage") == "deterministic":
            r.update(arrived=e.t, prio=f"P{int(e.priority)}", intent=e.data.get("intent"))
        elif k == EventKind.DET_START:
            r.setdefault("det_start", e.t)
        elif k == EventKind.LLM_ENQUEUED:
            r["llm_enq"] = e.t
        elif k == EventKind.LLM_START:
            r.setdefault("llm_start", e.t)
            r["attempts"] += 1
        elif k == EventKind.LLM_END:
            r["llm_end"] = e.t
            if e.data.get("ok"):
                r["mock_error"] = e.data.get("mock_error")
        elif k in (EventKind.DRAFTED, EventKind.IGNORED, EventKind.FAILED):
            r.update(done=e.t, status=k.value, path=e.data.get("path") or k.value,
                     block=e.data.get("block", 0), warn=e.data.get("warn", 0))
        elif k == EventKind.DUPLICATE:
            r.update(status="duplicate", path="duplicate")
    return dict(tl)


def score(run: dict, labels: dict[str, dict], tl: dict[str, dict]) -> dict:
    t = Counter()
    injected = Counter()
    holes = []
    for m, r in tl.items():
        L = labels.get(m)
        d = run["drafts"].get(m)
        r["file"] = L["file"] if L else "?"
        r["category"] = L["category"] if L else "?"
        if L is None:
            r["verdict"] = "no label"
            continue
        if r.get("status") == "ignored":
            ok = L["expected_intent"] in ("other", "inquiry")
            t["ignored_ok" if ok else "ignored_wrong"] += 1
            r["verdict"] = "ignored (correct)" if ok else "IGNORED BUT IS AN ORDER"
            continue
        if r.get("status") == "failed" or d is None:
            t["failed"] += 1
            r["verdict"] = "dead letter (human)"
            continue
        if L["expected_intent"] in ("amendment", "cancellation"):
            c = compare_changes(L, d)
            t["ch_expected"] += c["expected"]
            t["ch_correct"] += c["correct"]
            t["ch_wrong_flagged"] += c["wrong_flagged"]
            t["ch_wrong_silent"] += c["wrong_silent"]
            silent, caught = c["wrong_silent"], c["wrong_flagged"]
        else:
            h, held_idx = compare_held(L.get("expected_held", []), d)
            c = compare_lines(L["expected_lines"], d, set(L.get("expected_flags", [])), held_idx)
            t["lines_expected"] += len(L["expected_lines"])
            for k in ("correct", "wrong_flagged", "wrong_silent", "missing_flagged", "missing_silent"):
                t[k] += c[k]
            t["held"] += h["held"]
            t["held_silent"] += h["held_silent"]
            silent = c["wrong_silent"] + c["missing_silent"] + h["held_silent"]
            caught = c["wrong_flagged"] + c["missing_flagged"]
        attention = any(f.severity != Severity.INFO for f in d.flags)
        t["drafts"] += 1
        t["review"] += attention
        r["verdict"] = ("SILENT ERROR" if silent else "error caught by a flag" if caught
                        else "correct, flagged for review" if attention else "correct")
        kind = r.get("mock_error")
        if kind:
            got = any(f.code in CATCH[kind] and f.severity != Severity.INFO for f in d.flags)
            injected[(kind, got)] += 1
            if not got:
                holes.append((r["file"], kind))
    t["silent"] = t["wrong_silent"] + t["missing_silent"] + t["ch_wrong_silent"] + t["held_silent"]
    by_kind = [{"kind": k, "caught": injected[(k, True)], "total": injected[(k, True)] + injected[(k, False)],
                "by": ", ".join(sorted(c.value for c in CATCH[k]))}
               for k in CATCH if injected[(k, True)] + injected[(k, False)]]
    return {"t": dict(t), "injected": by_kind, "holes": holes}


def fingerprint(d: DraftSalesOrder) -> tuple:
    """What a reviewer would see; equal fingerprints = the scheduler did not change the result."""
    return (d.customer_id, d.customer_po_ref, tuple((ln.sku, str(ln.qty)) for ln in d.lines),
            tuple(sorted((f.code.value, f.severity.value) for f in d.flags)),
            tuple((c.action.value, c.sku, str(c.old_qty), str(c.new_qty)) for c in d.revision_changes))


# ---------------------------------------------------------------- charts
def png(fig) -> str:
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=144, bbox_inches="tight")
    plt.close(fig)
    return base64.b64encode(buf.getvalue()).decode()


def chart_depth(runs: list[dict]) -> str:
    xmax = max(r["summary"]["makespan"] for r in runs) * 1.02
    fig, axes = plt.subplots(len(runs), 2, figsize=(11, 2.6 * len(runs)), squeeze=False, sharex=True)
    for row, run in enumerate(runs):
        series = depth_series(run["events"])
        for col, q in enumerate(("det", "llm")):
            ax = axes[row][col]
            pts = series[q]
            if not pts:
                ax.text(0.5, 0.5, "queue never used", transform=ax.transAxes, ha="center", color=INK2)
                continue
            ts = [p[0] for p in pts] + [xmax]
            base = [0.0] * len(ts)
            for p in PRIO:
                vals = [d.get(p, 0) for _, d in pts]
                vals.append(vals[-1])
                top = [b + v for b, v in zip(base, vals)]
                ax.fill_between(ts, base, top, step="post", color=PRIO_COLOR[p], linewidth=0, label=p)
                ax.step(ts, top, where="post", color=SURFACE, linewidth=1.0)   # surface gap between layers
                base = top
            ax.set_ylim(0, max(base + [1]) * 1.08)
            ax.set_xlim(0, xmax)
            ax.set_title(f"{run['name']} scheduler: {'deterministic' if q == 'det' else 'LLM'} queue",
                         loc="left", fontsize=10, color=INK)
            ax.set_ylabel("emails waiting")
            if row == len(runs) - 1:
                ax.set_xlabel("simulated seconds since all emails arrived")
    h, lab = axes[0][0].get_legend_handles_labels()
    if not h:
        h, lab = axes[0][1].get_legend_handles_labels()
    fig.legend(h, lab, loc="upper right", ncol=4, title="base priority", bbox_to_anchor=(1.0, 1.10))
    fig.tight_layout()
    return png(fig)


def chart_done(runs: list[dict], tls: dict[str, dict]) -> str:
    fig, ax = plt.subplots(figsize=(11, 3.4))
    offs = {"priority": -0.17, "fifo": 0.17}
    for run in runs:
        tl = tls[run["name"]]
        off = offs.get(run["name"], 0.0)
        for yi, p in enumerate(PRIO):
            xs = sorted(r["done"] - r["arrived"] for r in tl.values() if r.get("prio") == p and "done" in r)
            if not xs:
                continue
            jitter = [((i * 7919) % 13 - 6) / 6 * 0.06 for i in range(len(xs))]
            ax.scatter(xs, [yi + off + j for j in jitter], s=30, color=SCHED_COLOR.get(run["name"], INK2),
                       edgecolors=SURFACE, linewidths=1.0, zorder=3,
                       label=f"{run['name']} scheduler" if yi == 0 or p == "P1" else None)
            p95 = run["summary"]["done_by_priority"].get(p, {}).get("p95")
            if p95 is not None:
                ax.plot([p95, p95], [yi + off - 0.13, yi + off + 0.13], color=INK, linewidth=2, zorder=4)
    ax.set_yticks(range(len(PRIO)), PRIO)
    ax.invert_yaxis()
    ax.set_xlabel("simulated seconds from arrival to draft (or ignore)")
    ax.grid(axis="y", visible=False)
    h, lab = ax.get_legend_handles_labels()
    seen = dict(zip(lab, h))
    ax.legend(seen.values(), seen.keys(), loc="lower right")
    ax.set_title("Time to done per email; black tick = p95, values in the table below (mock LLM, simulated)", loc="left",
                 fontsize=10)
    fig.tight_layout()
    return png(fig)


def chart_gantt(runs: list[dict], tls: dict[str, dict]) -> str:
    fig, axes = plt.subplots(1, len(runs), figsize=(11, 9), squeeze=False, sharex=True)
    xmax = max(r["summary"]["makespan"] for r in runs) * 1.02
    for col, run in enumerate(runs):
        ax = axes[0][col]
        tl = tls[run["name"]]
        rows = sorted((r for r in tl.values() if "done" in r and "arrived" in r),
                      key=lambda r: (r["prio"], r["arrived"], r["file"]))
        for y, r in enumerate(rows):
            a, done = r["arrived"], r["done"]
            segs = []
            if "llm_enq" in r:
                ls, le = r.get("llm_start", done), r.get("llm_end", done)
                segs += [(a, r["llm_enq"], "waiting for a worker"), (r["llm_enq"], ls, "waiting for the LLM"),
                         (ls, le, "LLM call"), (le, done, "waiting for a worker")]
            else:
                segs.append((a, done, "waiting for a worker"))
            for s0, s1, ph in segs:
                if s1 > s0:
                    ax.barh(y, s1 - s0, left=s0, height=0.72, color=PHASE_COLOR[ph], linewidth=0,
                            label=ph)
        # priority group separators and labels
        bounds = Counter(r["prio"] for r in rows)
        y0 = 0
        ticks, names = [], []
        for p in PRIO:
            n = bounds.get(p, 0)
            if n:
                ticks.append(y0 + (n - 1) / 2)
                names.append(f"{p} ({n})")
                ax.axhline(y0 - 0.5, color=INK2, linewidth=0.6)
            y0 += n
        ax.set_yticks(ticks, names)
        ax.set_ylim(len(rows) - 0.5, -0.5)
        ax.set_xlim(0, xmax)
        ax.grid(axis="y", visible=False)
        ax.set_title(f"{run['name']} scheduler", loc="left", fontsize=10)
        ax.set_xlabel("simulated seconds")
    h, lab = axes[0][0].get_legend_handles_labels()
    seen = dict(zip(lab, h))
    fig.legend(seen.values(), seen.keys(), loc="upper right", ncol=3, bbox_to_anchor=(1.0, 1.03))
    fig.tight_layout()
    return png(fig)


def chart_stages(runs: list[dict]) -> str:
    """Mean seconds per stage, one bar per priority x scheduler, stages grouped by kind."""
    rows = []
    for p in PRIO:                       # schedulers side by side within each priority
        for run in runs:
            st = run["stages"].get(p)
            if st:
                rows.append((f"{p}  {run['name']}", st))
    fig, ax = plt.subplots(figsize=(11, 0.42 * len(rows) + 1.2))
    for y, (_, st) in enumerate(rows):
        left = 0.0
        for k in STAGES:
            w = st[k]["mean"]
            if w > 0:
                g = STAGE_GROUP[k]
                ax.barh(y, w, left=left, height=0.66, color=GROUP_COLOR[g], edgecolor=SURFACE, linewidth=2,
                        label=g)
                left += w
        ax.text(left, y, f"  {left:.0f} s", va="center", fontsize=9, color=INK)
    ax.set_yticks(range(len(rows)), [r[0] for r in rows])
    ax.invert_yaxis()
    ax.grid(axis="y", visible=False)
    ax.set_xlabel("mean simulated seconds, arrival to done")
    h, lab = ax.get_legend_handles_labels()
    seen = dict(zip(lab, h))
    order = [g for g in GROUP_COLOR if g in seen]
    ax.legend([seen[g] for g in order], order, loc="lower right", fontsize=9)
    ax.set_title("Where the time goes (mean per email; p95 in the table below)", loc="left", fontsize=10)
    fig.tight_layout()
    return png(fig)


# ---------------------------------------------------------------- HTML
TEMPLATE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>Load demo report</title>
<style>
:root { --ink:#191919; --ink2:#666666; --line:#e6e6e6; --bg:#ffffff; --soft:#f6f6f6; --bad:#b42318; }
body { font: 14px/1.5 system-ui, sans-serif; color: var(--ink); background: var(--bg); max-width: 1180px;
       margin: 24px auto; padding: 0 20px; }
h1 { font-size: 22px; margin-bottom: 4px; } h2 { font-size: 17px; margin-top: 36px; border-bottom: 1px solid var(--line); padding-bottom: 4px; }
.sub { color: var(--ink2); }
.note { background: var(--soft); border-left: 3px solid var(--ink2); padding: 8px 12px; color: var(--ink); }
.tiles { display: grid; grid-template-columns: repeat(auto-fill, minmax(170px, 1fr)); gap: 10px; }
.tile { border: 1px solid var(--line); border-radius: 6px; padding: 10px 12px; }
.tile .v { font-size: 22px; font-weight: 600; } .tile .k { color: var(--ink2); font-size: 12px; }
table { border-collapse: collapse; margin: 8px 0; font-size: 13px; }
th, td { border-bottom: 1px solid var(--line); padding: 4px 10px; text-align: right; }
th { color: var(--ink2); font-weight: 600; } td.l, th.l { text-align: left; }
img { max-width: 100%; }
.bar { display:inline-block; height:8px; background:#257de0; border-radius: 0 4px 4px 0; vertical-align: middle; }
.bad { color: var(--bad); font-weight: 600; }
details summary { cursor: pointer; color: var(--ink2); }
</style></head><body>
<h1>{{ cfg.get('emails', '') }} emails{{ ' arriving through the day' if cfg.get('arrivals') == 'spread' else ' at once' }}: priority queue + thread pools</h1>
<div class="sub">Run folder <code>{{ folder }}</code> &middot; generated {{ generated }}</div>

<h2>How to read this</h2>
<div class="note">
<b>All times are simulated seconds.</b> The clock runs at real time / time_scale ({{ cfg.engine.time_scale }}).
<ul>
<li><b>LLM latency is simulated</b> by the mock client ({{ cfg.profile }} profile{% if cfg.profile == 'gpu' %}, 8–15 s per call{% else %}, 35–60 s per call{% endif %}); no model was run. Mock answers carry injected mistakes ({{ cfg.mock_errors }} of calls) and transport failures ({{ cfg.transport_fail }} of calls) to exercise the gates and the retries.</li>
<li><b>CPU work is real</b>, so in simulated time it looks {{ inflation }}&times; slower than it is (parsing ≈ 10 ms per email real ≈ {{ (10 * inflation / 1000) | round(2) }} s here).</li>
<li><b>force_llm_share = {{ cfg.engine.force_llm_share }}</b>: a demo-only setting that sends that share of parser-solved orders to the LLM anyway, so the LLM queue has enough work to show queueing. Real traffic sends only gate failures.</li>
<li>Workers: deterministic pool {{ cfg.engine.det_workers }}, LLM pool {{ cfg.engine.llm_workers }}; aging step {{ cfg.engine.aging_step }} s per priority level.</li>
</ul></div>

<h2>1. Summary</h2>
{% for r in runs %}
<h3>{{ r.name }} scheduler</h3>
<div class="tiles">
 <div class="tile"><div class="v">{{ r.summary.makespan | round(0) | int }} s</div><div class="k">all emails done (makespan)</div></div>
 <div class="tile"><div class="v">{{ r.throughput }}</div><div class="k">emails finished per simulated minute</div></div>
 <div class="tile"><div class="v">{{ r.llm_share }} %</div><div class="k">orders that went to the LLM ({{ r.llm_emails }})</div></div>
 <div class="tile"><div class="v">{{ r.summary.llm_calls }}</div><div class="k">LLM calls, of which {{ r.summary.retries }} retries</div></div>
 <div class="tile"><div class="v">{{ r.terminal }}/{{ r.summary.emails }}</div><div class="k">emails in a terminal state</div></div>
 <div class="tile"><div class="v {% if r.score.t.silent %}bad{% endif %}">{{ r.score.t.silent or 0 }}</div><div class="k">silent errors (target 0)</div></div>
</div>
<table><tr><th class="l">status</th>{% for k, v in r.summary.status.items() %}<th>{{ k }}</th>{% endfor %}</tr>
<tr><td class="l">emails</td>{% for k, v in r.summary.status.items() %}<td>{{ v }}</td>{% endfor %}</tr></table>
<table><tr><th class="l">path</th>{% for k, v in r.summary.paths.items() %}<th>{{ k }}</th>{% endfor %}</tr>
<tr><td class="l">emails</td>{% for k, v in r.summary.paths.items() %}<td>{{ v }}</td>{% endfor %}</tr></table>
{% if r.summary.dead_letters %}<p class="bad">{{ r.summary.dead_letters | length }} dead letters: see summary.json</p>{% endif %}
{% endfor %}
{% if same is not none %}<p>Same drafts under both schedulers (lines, flags, changes): <b>{{ 'yes' if same else 'NO' }}</b>{% if not same %} <span class="bad">({{ diff | length }} differ: {{ diff[:5] | join(', ') }})</span>{% endif %}. The scheduler should change <i>when</i> an email is done, never <i>what</i> the draft says.</p>{% endif %}

<h2>2. Queue depth over time</h2>
<p>How many emails are waiting in each queue, stacked by base priority. The deterministic queue empties almost at once; the LLM queue is the backlog. Under the priority scheduler the P0 (amendment) layer drains first.</p>
<img alt="Queue depth over time, deterministic and LLM queues, stacked by priority" src="data:image/png;base64,{{ img_depth }}">
<table><tr><th class="l">scheduler</th><th class="l">queue</th>{% for p in prio %}<th>peak {{ p }}</th>{% endfor %}<th>peak total</th><th>empty at (s)</th></tr>
{% for row in depth_rows %}<tr><td class="l">{{ row.run }}</td><td class="l">{{ row.q }}</td>{% for p in prio %}<td>{{ row.peak[p] }}</td>{% endfor %}<td>{{ row.total }}</td><td>{{ row.empty_at }}</td></tr>{% endfor %}</table>

<h2>3. Time from arrival to done, by priority</h2>
<p>Each dot is one email. Priority scheduling should pull P0 to the left; aging (one level per {{ cfg.engine.aging_step }} s) stops P2/P3 from waiting forever.</p>
<img alt="Time to done per email by priority, priority vs FIFO" src="data:image/png;base64,{{ img_done }}">
<table><tr><th class="l">priority</th>{% for r in runs %}<th>{{ r.name }} n</th><th>p50</th><th>p95</th><th>max</th>{% endfor %}</tr>
{% for p in prio %}<tr><td class="l">{{ p }}</td>{% for r in runs %}{% set w = r.summary.done_by_priority.get(p) %}{% if w %}<td>{{ w.n }}</td><td>{{ w.p50 }}</td><td>{{ w.p95 }}</td><td>{{ w.max }}</td>{% else %}<td colspan="4">–</td>{% endif %}{% endfor %}</tr>{% endfor %}</table>
<table><tr><th class="l">LLM queue wait</th>{% for r in runs %}<th>{{ r.name }} n</th><th>p50</th><th>p95</th><th>max</th>{% endfor %}</tr>
{% for p in prio %}<tr><td class="l">{{ p }}</td>{% for r in runs %}{% set w = r.summary.llm_wait.get(p) %}{% if w %}<td>{{ w.n }}</td><td>{{ w.p50 }}</td><td>{{ w.p95 }}</td><td>{{ w.max }}</td>{% else %}<td colspan="4">–</td>{% endif %}{% endfor %}</tr>{% endfor %}</table>

<h2>4. Timeline per email</h2>
<p>One row per email, grouped by priority, in arrival order inside each group. Grey: waiting for a worker; orange: waiting in the LLM queue; blue: the LLM call (retries included). Emails solved by the parsers are a sliver at the left.</p>
<img alt="Per-email timeline (Gantt) per scheduler" src="data:image/png;base64,{{ img_gantt }}">

<h2>4b. Where the time goes</h2>
<p>Each email's time from arrival to done, split by stage (from the event log). If almost all of it is "waiting for the LLM" and "LLM call", the LLM stage is the bottleneck of the pipeline: faster parsing or more deterministic threads would not help; fewer LLM calls (better parsers) or a faster/parallel LLM would.{% if cfg.engine.llm_p2_share_every %} Fair share: every {{ cfg.engine.llm_p2_share_every }}th LLM call goes to the oldest waiting P2 order{% for r in runs %}; {{ r.name }}: {{ r.shared_calls }} such calls{% endfor %}.{% endif %}</p>
<img alt="Stacked bars: mean seconds per stage for each priority and scheduler" src="data:image/png;base64,{{ img_stages }}">
<table><tr><th class="l">priority</th><th class="l">scheduler</th>{% for k in stages %}<th>{{ stage_labels[k] }}<br>mean / p95</th>{% endfor %}</tr>
{% for p in prio %}{% for r in runs %}{% set st = r.stages.get(p) %}{% if st %}<tr><td class="l">{{ p }}</td><td class="l">{{ r.name }}</td>{% for k in stages %}<td>{{ st[k].mean }} / {{ st[k].p95 }}</td>{% endfor %}</tr>{% endif %}{% endfor %}{% endfor %}</table>

<h2>5. Pool utilisation</h2>
<p>Busy time ÷ (workers × makespan). The LLM pool near 100 % and the deterministic pool near 0 % means the LLM is the bottleneck; more deterministic threads would not help (the GIL, and there is no work for them).</p>
<table><tr><th class="l">scheduler</th><th class="l">pool</th><th>workers</th><th>utilisation</th><th class="l"></th></tr>
{% for r in runs %}{% for pool, u in r.summary.utilisation.items() %}<tr><td class="l">{{ r.name }}</td><td class="l">{{ 'deterministic' if pool == 'det' else 'LLM' }}</td><td>{{ cfg.engine[pool ~ '_workers'] }}</td><td>{{ (u * 100) | round(1) }} %</td><td class="l"><span class="bar" style="width: {{ (u * 200) | round(0) | int }}px"></span></td></tr>{% endfor %}{% endfor %}</table>

<h2>6. Correctness against the labels</h2>
<p>Same rules as <code>tools/run_eval.py</code>. "Caught" means the wrong line carries a WARN/BLOCK, so the reviewer sees it. A silent error is a wrong line nobody is told about.</p>
<table><tr><th class="l">scheduler</th><th>drafts</th><th>need review</th><th>lines expected</th><th>correct</th><th>wrong, flagged</th><th>missing, flagged</th><th>SILENT</th><th>changes correct</th><th>changes flagged</th><th>ignored correctly</th><th>dead letters</th></tr>
{% for r in runs %}{% set t = r.score.t %}<tr><td class="l">{{ r.name }}</td><td>{{ t.drafts or 0 }}</td><td>{{ t.review or 0 }}</td><td>{{ t.lines_expected or 0 }}</td><td>{{ t.correct or 0 }}</td><td>{{ t.wrong_flagged or 0 }}</td><td>{{ t.missing_flagged or 0 }}</td><td class="{% if t.silent %}bad{% endif %}">{{ t.silent or 0 }}</td><td>{{ t.ch_correct or 0 }}/{{ t.ch_expected or 0 }}</td><td>{{ t.ch_wrong_flagged or 0 }}</td><td>{{ t.ignored_ok or 0 }}</td><td>{{ t.failed or 0 }}</td></tr>{% endfor %}</table>
<h3>Mistakes injected by the mock LLM</h3>
{% for r in runs %}<p><b>{{ r.name }}</b>: {% if r.score.injected %}{% for k in r.score.injected %}{{ k.kind }} {{ k.caught }}/{{ k.total }} (by {{ k.by }}){% if not loop.last %}; {% endif %}{% endfor %}{% else %}none injected{% endif %}
{% if r.score.holes %}<br><span class="bad">NOT CAUGHT: {{ r.score.holes }}</span>{% endif %}</p>{% endfor %}

<h2>7. Per-email table</h2>
{% for r in runs %}
<details {% if loop.first %}open{% endif %}><summary>{{ r.name }} scheduler: {{ r.rows | length }} emails (sorted by time to done)</summary>
<table><tr><th class="l">file</th><th class="l">category</th><th class="l">prio</th><th class="l">path</th><th>det start</th><th>LLM queued</th><th>LLM start</th><th>LLM end</th><th>tries</th><th>done</th><th>B/W flags</th><th class="l">mock mistake</th><th class="l">verdict</th></tr>
{% for e in r.rows %}<tr><td class="l">{{ e.file }}</td><td class="l">{{ e.category }}</td><td class="l">{{ e.prio }}</td><td class="l">{{ e.path }}</td><td>{{ e.det_start | fmt }}</td><td>{{ e.llm_enq | fmt }}</td><td>{{ e.llm_start | fmt }}</td><td>{{ e.llm_end | fmt }}</td><td>{{ e.attempts or '' }}</td><td>{{ e.done | fmt }}</td><td>{{ e.block or 0 }}/{{ e.warn or 0 }}</td><td class="l">{{ e.mock_error or '' }}</td><td class="l {% if 'SILENT' in e.verdict or 'BUT' in e.verdict %}bad{% endif %}">{{ e.verdict }}</td></tr>{% endfor %}
</table></details>
{% endfor %}
</body></html>
"""


def depth_rows(runs: list[dict]) -> list[dict]:
    rows = []
    for run in runs:
        series = depth_series(run["events"])
        for q in ("det", "llm"):
            pts = series[q]
            peak = {p: max((d.get(p, 0) for _, d in pts), default=0) for p in PRIO}
            total = max((sum(d.values()) for _, d in pts), default=0)
            # the last change is the last job leaving, i.e. the moment the queue is empty for good
            empty_at = round(pts[-1][0], 1) if pts and sum(pts[-1][1].values()) == 0 else "–"
            rows.append({"run": run["name"], "q": "deterministic" if q == "det" else "LLM", "peak": peak,
                         "total": total, "empty_at": empty_at})
    return rows


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("folder", nargs="?", help="run folder from load_demo.py (default: newest under runs/)")
    ap.add_argument("--data", default=str(ROOT / "data"))
    ap.add_argument("--out", default=None, help="HTML path (default <folder>/report.html)")
    a = ap.parse_args()

    if a.folder:
        folder = Path(a.folder)
    else:
        cands = sorted(p for p in (ROOT / "runs").glob("*") if p.is_dir())
        if not cands:
            sys.exit("no run folders under runs/; run tools/load_demo.py first")
        folder = cands[-1]
    subs = [folder / s for s in ("priority", "fifo") if (folder / s / "events.jsonl").exists()]
    if not subs:
        sys.exit(f"{folder} has no priority/ or fifo/ run")
    runs = [load_run(s) for s in subs]
    labels = load_labels(Path(a.data))
    tls = {}
    for run in runs:
        tl = timelines(run)
        run["score"] = score(run, labels, tl)
        tls[run["name"]] = tl
        s = run["summary"]
        terminal = sum(s["status"].values())
        run["terminal"] = terminal
        run["throughput"] = round(terminal / (s["makespan"] / 60), 1) if s["makespan"] else "–"
        fresh = summarize(run["events"])            # recomputed: older summary.json files lack these
        run["stages"] = fresh["stages_by_priority"]
        run["shared_calls"] = fresh["llm_calls_shared"]
        orders = sum(1 for r in tl.values() if r.get("status") in ("drafted", "failed"))
        run["llm_emails"] = sum(1 for r in tl.values() if "llm_enq" in r)
        run["llm_share"] = round(100 * run["llm_emails"] / orders, 1) if orders else 0
        run["rows"] = sorted(tl.values(), key=lambda r: (r.get("done", 1e18) - r.get("arrived", 0), r["file"]))

    same, diff = None, []
    if len(runs) == 2:
        a_, b_ = runs[0]["drafts"], runs[1]["drafts"]
        diff = sorted(labels[m]["file"] if m in labels else m for m in set(a_) | set(b_)
                      if m not in a_ or m not in b_ or fingerprint(a_[m]) != fingerprint(b_[m]))
        same = not diff

    cfg = runs[0]["config"]
    env = Environment(autoescape=True)
    env.filters["fmt"] = lambda v: f"{v:.1f}" if isinstance(v, (int, float)) else ""
    html = env.from_string(TEMPLATE).render(
        folder=str(folder), generated=cfg.get("started", ""), cfg=cfg, runs=runs, prio=PRIO,
        inflation=round(1 / cfg["engine"]["time_scale"], 1), same=same, diff=diff,
        img_depth=chart_depth(runs), img_done=chart_done(runs, tls), img_gantt=chart_gantt(runs, tls),
        img_stages=chart_stages(runs), stages=STAGES, stage_labels=STAGE_LABELS,
        depth_rows=depth_rows(runs))
    out = Path(a.out) if a.out else folder / "report.html"
    out.write_text(html, encoding="utf-8")
    print(f"report: {out}")
    for run in runs:
        t = run["score"]["t"]
        inj = run["score"]["injected"]
        print(f"  {run['name']:8s} makespan {run['summary']['makespan']:.0f}s  terminal {run['terminal']}/"
              f"{run['summary']['emails']}  silent {t.get('silent', 0)}  mock mistakes caught "
              f"{sum(k['caught'] for k in inj)}/{sum(k['total'] for k in inj)}")
    if same is not None:
        print(f"  same drafts under both schedulers: {'yes' if same else 'NO ' + str(diff[:5])}")


if __name__ == "__main__":
    main()
