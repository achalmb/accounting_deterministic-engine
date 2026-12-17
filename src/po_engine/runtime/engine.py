"""Engine: runs many emails concurrently with priorities.

    submit(raw) --intake (caller thread): dedupe, clean, triage -> base priority
       |
       v
    [det queue] --dispatcher--> det pool (ThreadPoolExecutor, N threads)
       |  DETERMINISTIC: non-order -> IGNORED
       |                 gate passed -> finalise -> DRAFTED
       |                 needs LLM   -> [llm queue]
       v
    [llm queue] --dispatcher--> LLM pool (N = Ollama NUM_PARALLEL, default 1)
       |  LLM: one llm_extract per hand-out; a transport error puts the job back with a
       |       not_before time (backoff, worker stays free); final failure -> BLOCK flag, not a lost email
       v
    [det queue] (stage FINALISE, keeps its original key so it runs next) -> verify, match, draft -> DRAFTED

Why a dispatcher per pool: ThreadPoolExecutor has its own FIFO queue. Submitting
everything up front would let THAT queue decide the order. The dispatcher only
submits when a worker is free (semaphore), always taking the best job from our
PriorityScheduler, so the executor's own queue stays empty and priority decides.

Clock: simulated seconds = real seconds / time_scale. The mock LLM sleeps
latency * time_scale, so a 10 s GPU call takes 0.2 s real at time_scale 0.02.
CPU work is real, so in simulated time it looks 1/time_scale slower; each event
also records real milliseconds for the CPU stages.

Every submitted email ends in exactly one terminal state: DRAFTED, IGNORED,
DUPLICATE or FAILED (dead letter: an unexpected exception; needs a human).
"""

from __future__ import annotations

import hashlib
import itertools
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

from ..models import (
    CleanEmail,
    EmailStatus,
    Event,
    EventKind,
    ExtractedBy,
    Flag,
    FlagCode,
    Intent,
    Job,
    RawEmail,
    Severity,
    Stage,
)
from ..ports import LLMClient, MasterData, OrderHistory, ResultSink, StockProvider
from ..preprocess import clean
from ..stages import DetResult, deterministic, finalise
from ..triage import Triage, triage
from .scheduler import PriorityScheduler

TERMINAL = {EmailStatus.DRAFTED, EmailStatus.IGNORED, EmailStatus.FAILED, EmailStatus.DUPLICATE}


@dataclass
class EngineConfig:
    det_workers: int = 2              # CPU stage: the GIL limits gains; 2 lets one wait on I/O (DB) while one works
    llm_workers: int = 1              # = OLLAMA_NUM_PARALLEL; more threads than server slots only queue at the server
    aging_step: float = 120.0         # simulated seconds per priority level
    scheduler: str = "priority"       # or "fifo" (comparison)
    time_scale: float = 1.0
    max_llm_attempts: int = 3
    backoff: float = 5.0              # simulated seconds, doubled per retry
    force_llm_share: float = 0.0      # DEMO ONLY: share of gate-passed free-text orders sent to the LLM anyway
    llm_p2_share_every: int = 4       # every 4th LLM call goes to the oldest waiting P2 order (0 = off)


@dataclass
class EmailState:
    raw: RawEmail
    clean: CleanEmail
    tri: Triage
    arrived: float
    status: EmailStatus = EmailStatus.QUEUED
    det: DetResult | None = None
    llm_order: Any = None
    llm_flags: list[Flag] = field(default_factory=list)
    path: str | None = None


class _Pool:
    """ThreadPoolExecutor fed by a dispatcher that pulls from a PriorityScheduler."""

    def __init__(self, name: str, workers: int, sched: PriorityScheduler, handler):
        self.name, self.sched, self.handler = name, sched, handler
        self.ex = ThreadPoolExecutor(max_workers=workers, thread_name_prefix=name)
        self.free = threading.Semaphore(workers)
        self.shared_picks: set[int] = set()     # job_ids handed out as fair-share picks (for events)
        self.thread = threading.Thread(target=self._dispatch, name=f"{name}-dispatch", daemon=True)
        self.thread.start()

    def _dispatch(self) -> None:
        while True:
            self.free.acquire()                 # wait for an idle worker FIRST ...
            job = self.sched.get()              # ... then take the best job at that moment
            if job is None:
                self.free.release()
                return
            if self.sched.last_pick_shared:     # only this thread calls get(): safe to read here
                self.shared_picks.add(job.job_id)
            self.ex.submit(self._run, job)

    def _run(self, job: Job) -> None:
        try:
            self.handler(job)
        finally:
            self.free.release()

    def shutdown(self) -> None:
        self.sched.close()
        self.thread.join()
        self.ex.shutdown(wait=True)


class Engine:
    def __init__(self, master: MasterData, stock: StockProvider, history: OrderHistory,
                 llm: LLMClient | None, sink: ResultSink, cfg: EngineConfig = EngineConfig()):
        self.master, self.stock, self.history, self.llm, self.sink, self.cfg = master, stock, history, llm, sink, cfg
        self.t0 = time.monotonic()
        self.det_q = PriorityScheduler(self.clock, cfg.aging_step, cfg.scheduler, cfg.time_scale)
        self.llm_q = PriorityScheduler(self.clock, cfg.aging_step, cfg.scheduler, cfg.time_scale,
                                       share_every=cfg.llm_p2_share_every)
        self.state: dict[str, EmailState] = {}
        self._seen: set[str] = set()         # every Message-ID ever submitted (dedupe, reserved under the lock)
        self.dead_letters: list[tuple[str, str]] = []
        self._ids = itertools.count(1)
        self._lock = threading.Lock()
        self._idle = threading.Condition(self._lock)
        self._open = 0
        self.det_pool = _Pool("det", cfg.det_workers, self.det_q, self._det_handler)
        self.llm_pool = _Pool("llm", cfg.llm_workers, self.llm_q, self._llm_handler)

    # ------------------------------------------------------------ plumbing
    def clock(self) -> float:
        return (time.monotonic() - self.t0) / self.cfg.time_scale

    def _emit(self, kind: EventKind, st: EmailState | None, msg_id: str, **data) -> None:
        job_prio = st.tri.priority if st else None
        self.sink.emit(Event(t=round(self.clock(), 4), kind=kind, message_id=msg_id, priority=job_prio,
                             worker=threading.current_thread().name, data=data))

    def _finish(self, msg_id: str, status: EmailStatus) -> None:
        with self._lock:
            self.state[msg_id].status = status
            self._open -= 1
            if self._open == 0:
                self._idle.notify_all()

    # ------------------------------------------------------------ intake
    def submit(self, raw: RawEmail) -> EmailStatus:
        """Dedupe, pre-process and triage (cheap, in the caller's thread), then queue.
        Safe to call from several threads: the Message-ID is reserved under the lock."""
        with self._lock:
            dup = raw.message_id in self._seen or self.history.by_message_id(raw.message_id) is not None
            if not dup:
                self._seen.add(raw.message_id)
        if dup:
            self._emit(EventKind.DUPLICATE, None, raw.message_id)
            return EmailStatus.DUPLICATE
        try:
            c = clean(raw)
            tri = triage(c, self.master, self.history)
        except Exception as e:                       # unreadable email: dead letter, the caller carries on
            self.dead_letters.append((raw.message_id, traceback.format_exc()))
            self._emit(EventKind.FAILED, None, raw.message_id, stage="intake", error=f"{type(e).__name__}: {e}")
            return EmailStatus.FAILED
        st = EmailState(raw, c, tri, arrived=self.clock())
        with self._lock:
            self.state[raw.message_id] = st
            self._open += 1
        job = Job(job_id=next(self._ids), message_id=raw.message_id, base_priority=tri.priority,
                  enqueued_at=st.arrived)
        self._emit(EventKind.ENQUEUED, st, raw.message_id, queue="det", stage="deterministic", intent=tri.intent.value)
        self.det_q.put(job)
        return EmailStatus.QUEUED

    # ------------------------------------------------------------ det pool
    def _det_handler(self, job: Job) -> None:
        st = self.state[job.message_id]
        try:
            if job.stage == Stage.FINALISE:
                self._finalise(job, st)
            else:
                self._deterministic(job, st)
        except Exception as e:                       # a bug or bad input: dead letter, never silent
            self.dead_letters.append((job.message_id, traceback.format_exc()))
            self._emit(EventKind.FAILED, st, job.message_id, error=f"{type(e).__name__}: {e}")
            self._finish(job.message_id, EmailStatus.FAILED)

    def _forced(self, msg_id: str) -> bool:
        if self.cfg.force_llm_share <= 0:
            return False
        h = int(hashlib.sha256(msg_id.encode()).hexdigest()[:8], 16) / 0xFFFFFFFF
        return h < self.cfg.force_llm_share

    def _deterministic(self, job: Job, st: EmailState) -> None:
        r0 = time.perf_counter()
        self._emit(EventKind.DET_START, st, job.message_id,
                   eff=round(self.det_q.effective_priority(job), 3))
        tri = st.tri
        if tri.intent in (Intent.OTHER, Intent.INQUIRY):
            self._emit(EventKind.DET_END, st, job.message_id, real_ms=round((time.perf_counter() - r0) * 1000, 2))
            self._emit(EventKind.IGNORED, st, job.message_id, intent=tri.intent.value)
            st.path = "ignored"
            self._finish(job.message_id, EmailStatus.IGNORED)
            return
        det = deterministic(st.clean, tri, self.master, self.history, st.raw.date)
        st.det = det
        need_llm = not det.gate.skip_llm or (det.path == ExtractedBy.PARSER and self._forced(job.message_id))
        self._emit(EventKind.DET_END, st, job.message_id, real_ms=round((time.perf_counter() - r0) * 1000, 2),
                   gate="skip" if det.gate.skip_llm else "llm", forced=need_llm and det.gate.skip_llm)
        if need_llm and self.llm is not None:
            st.status = EmailStatus.PENDING_EXTRACTION
            self._emit(EventKind.LLM_ENQUEUED, st, job.message_id, queue="llm")
            self.llm_q.put(job.model_copy(update={"stage": Stage.LLM}))
            return
        if need_llm:      # no LLM configured: draft what we have, a human reads the email
            st.llm_flags = [Flag(code=FlagCode.LLM_FAILED, severity=Severity.BLOCK,
                                 message="LLM needed but not available; read the email")]
        self._draft(job, st)

    def _finalise(self, job: Job, st: EmailState) -> None:
        self._emit(EventKind.FINALISE_START, st, job.message_id)
        self._draft(job, st)

    def _draft(self, job: Job, st: EmailState) -> None:
        r0 = time.perf_counter()
        d = finalise(st.clean, st.tri, st.det, self.master, self.stock, self.history,
                     llm_order=st.llm_order, extra_flags=st.llm_flags)
        st.path = d.extraction_path.value if d.extraction_path else None
        self.sink.save_draft(d)
        self._emit(EventKind.DRAFTED, st, job.message_id, path=st.path,
                   real_ms=round((time.perf_counter() - r0) * 1000, 2),
                   block=sum(f.severity == Severity.BLOCK for f in d.flags),
                   warn=sum(f.severity == Severity.WARN for f in d.flags))
        self._finish(job.message_id, EmailStatus.DRAFTED)

    # ------------------------------------------------------------ LLM pool
    def _llm_handler(self, job: Job) -> None:
        st = self.state[job.message_id]
        try:
            self._llm_work(job, st)
        except Exception as e:      # e.g. saving the run failed: dead letter, never a stuck email
            self.dead_letters.append((job.message_id, traceback.format_exc()))
            self._emit(EventKind.FAILED, st, job.message_id, stage="llm", error=f"{type(e).__name__}: {e}")
            self._finish(job.message_id, EmailStatus.FAILED)

    def _llm_work(self, job: Job, st: EmailState) -> None:
        """ONE attempt. On a transport error the job goes back to the LLM queue with a
        not_before time (exponential backoff) instead of sleeping here: the worker is free
        for other emails meanwhile, and the retried job keeps its original priority key."""
        from ..llm.extract import llm_extract
        out, last_err = None, None
        attempt = job.attempts + 1
        shared = job.job_id in self.llm_pool.shared_picks
        self.llm_pool.shared_picks.discard(job.job_id)
        self._emit(EventKind.LLM_START, st, job.message_id, attempt=attempt,
                   eff=round(self.llm_q.effective_priority(job), 3), shared=shared)
        try:
            out = llm_extract(st.clean, self.llm)
            r = out.run.llm
            self._emit(EventKind.LLM_END, st, job.message_id, attempt=attempt, ok=out.order is not None,
                       latency_ms=r.latency_ms if r else None, mock_error=r.options.get("mock_error") if r else None)
        except Exception as e:          # transport errors (connection, timeout, HTTP 5xx): retry later
            last_err = f"{type(e).__name__}: {e}"
            self._emit(EventKind.LLM_END, st, job.message_id, attempt=attempt, ok=False, error=last_err)
            if attempt < self.cfg.max_llm_attempts:
                wait = self.cfg.backoff * 2 ** (attempt - 1)
                self._emit(EventKind.RETRY, st, job.message_id, attempt=attempt, wait_s=wait)
                self.llm_q.put(job.model_copy(update={"attempts": attempt, "not_before": self.clock() + wait}))
                return
        if out is not None:
            self.sink.save_extraction_run(out.run)
            st.llm_order, st.llm_flags = out.order, out.flags
        else:
            st.llm_flags = [Flag(code=FlagCode.LLM_FAILED, severity=Severity.BLOCK,
                                 message=f"LLM failed after {self.cfg.max_llm_attempts} attempts ({last_err}); "
                                         "read the email")]
        st.status = EmailStatus.EXTRACTED
        # back to the det pool; same arrival time -> same key, so it is served ahead of newer work
        self._emit(EventKind.ENQUEUED, st, job.message_id, queue="det", stage="finalise")
        self.det_q.put(job.model_copy(update={"stage": Stage.FINALISE}))

    # ------------------------------------------------------------ control
    def wait_idle(self, timeout: float | None = None) -> bool:
        with self._idle:
            return self._idle.wait_for(lambda: self._open == 0, timeout)

    def close(self) -> None:
        self.llm_pool.shutdown()
        self.det_pool.shutdown()

    def statuses(self) -> dict[str, EmailStatus]:
        with self._lock:
            return {k: v.status for k, v in self.state.items()}


if __name__ == "__main__":
    import argparse
    from pathlib import Path

    from ..fixtures import FixtureStore
    from ..llm.clients import MockLLMClient
    from ..sources import parse_eml
    from .metrics import summarize
    from .sinks import MemorySink

    ap = argparse.ArgumentParser(description="Run all emails of a folder through the engine at once (mock LLM).")
    ap.add_argument("--data", default="data")
    ap.add_argument("--scheduler", choices=["priority", "fifo"], default="priority")
    ap.add_argument("--profile", choices=["gpu", "cpu"], default="gpu")
    ap.add_argument("--time-scale", type=float, default=0.1)
    ap.add_argument("--det-workers", type=int, default=2)
    ap.add_argument("--llm-workers", type=int, default=1)
    ap.add_argument("--aging-step", type=float, default=120.0)
    ap.add_argument("--force-llm-share", type=float, default=0.3)
    ap.add_argument("--mock-errors", type=float, default=0.1)
    ap.add_argument("--transport-fail", type=float, default=0.05)
    a = ap.parse_args()
    data = Path(a.data)
    store = FixtureStore(data / "fixtures")
    client = MockLLMClient.from_dataset(data, error_rate=a.mock_errors, profile=a.profile, time_scale=a.time_scale,
                                        transport_fail_rate=a.transport_fail)
    sink = MemorySink()
    cfg = EngineConfig(det_workers=a.det_workers, llm_workers=a.llm_workers, aging_step=a.aging_step,
                       scheduler=a.scheduler, time_scale=a.time_scale, force_llm_share=a.force_llm_share)
    eng = Engine(store, store, store, client, sink, cfg)
    raws = [parse_eml(p.read_bytes()) for p in sorted((data / "emails").glob("*.eml"))]
    for raw in raws:                     # all arrive "at once"
        eng.submit(raw)
    eng.wait_idle()
    eng.close()
    s = summarize(sink.events, cfg)
    print(f"{len(raws)} emails, scheduler={a.scheduler}, profile={a.profile}, det={a.det_workers} llm={a.llm_workers}, "
          f"time_scale={a.time_scale}")
    print(f"all done after {s['makespan']:.0f} simulated s; statuses {s['status']}; paths {s['paths']}")
    print(f"LLM calls {s['llm_calls']} (retries {s['retries']}), pool utilisation {s['utilisation']}")
    print("time from arrival to draft, by priority (simulated s):")
    for p, w in s["done_by_priority"].items():
        print(f"  {p}: n={w['n']:3d}  p50 {w['p50']:7.1f}  p95 {w['p95']:7.1f}  max {w['max']:7.1f}")
    if eng.dead_letters:
        print(f"DEAD LETTERS: {len(eng.dead_letters)}")
        print(eng.dead_letters[0][1])
