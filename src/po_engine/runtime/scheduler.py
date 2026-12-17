"""Thread-safe priority queue with aging.

Effective priority (lower runs first):

    eff(job, now) = base_priority - (now - arrived) / aging_step

Every waiting job ages at the same rate, so comparing two jobs' eff gives the same
answer at ANY time `now`:

    eff_a < eff_b   <=>   arrived_a + base_a * step  <  arrived_b + base_b * step

So the heap key is a fixed "virtual deadline" = arrived + base * aging_step; no
re-sorting as time passes. Ties: FIFO (a sequence number).

Starvation bound: a job's key is fixed, and a job arriving later than
(arrived + base * step) has a larger key. So a P3 job can only be overtaken by jobs
that arrived within 3 aging steps after it: a finite set. It cannot wait forever.

mode="fifo" ignores priority (key = arrival), for comparison in the demo.

Fair share (share_every=N, share_class=P2): aging cannot reorder jobs that ARRIVED TOGETHER
(a burst: every P1 key is smaller than every P2 key). So every N-th hand-out, if a job of
share_class is ready, the best-keyed job of THAT class is handed out instead of the overall
best. Bound: while a share_class job waits, at least 1 of every N hand-outs goes to that class.
Used on the LLM queue (the bottleneck); priority mode only.

Delayed jobs (retry backoff): a job with not_before in the future waits in a separate
heap ordered by not_before and joins the main heap once due. It keeps its original key,
so after the backoff it is served as if it had never left. No worker sleeps meanwhile.
"""

from __future__ import annotations

import heapq
import itertools
import threading
from collections import Counter
from collections.abc import Callable

from ..models import Job, Priority


class PriorityScheduler:
    def __init__(self, clock: Callable[[], float], aging_step: float = 120.0, mode: str = "priority",
                 real_per_clock: float = 1.0, share_every: int = 0, share_class: Priority = Priority.P2_UNKNOWN_ORDER):
        """real_per_clock: real seconds per clock second (the engine's time_scale), used only to
        know how long to wait for the next delayed job."""
        if mode not in ("priority", "fifo"):
            raise ValueError(mode)
        self.clock, self.step, self.mode, self.real_per_clock = clock, aging_step, mode, real_per_clock
        self._heap: list[tuple[float, int, Job]] = []
        self._delayed: list[tuple[float, int, Job]] = []
        self._seq = itertools.count()
        self._cv = threading.Condition()
        self._closed = False
        self.share_every = share_every if mode == "priority" else 0
        self.share_class = share_class
        self._handed = 0
        self.last_pick_shared = False       # was the last get() a fair-share pick?

    def key(self, job: Job) -> float:
        base = int(job.base_priority) if self.mode == "priority" else 0
        return job.enqueued_at + base * self.step

    def effective_priority(self, job: Job, now: float | None = None) -> float:
        now = self.clock() if now is None else now
        return int(job.base_priority) - (now - job.enqueued_at) / self.step

    def put(self, job: Job) -> None:
        with self._cv:
            if self._closed:
                raise RuntimeError("scheduler closed")
            if job.not_before > self.clock():
                heapq.heappush(self._delayed, (job.not_before, next(self._seq), job))
            else:
                heapq.heappush(self._heap, (self.key(job), next(self._seq), job))
            self._cv.notify()

    def _release_due(self) -> None:
        now = self.clock()
        while self._delayed and self._delayed[0][0] <= now:
            job = heapq.heappop(self._delayed)[2]
            heapq.heappush(self._heap, (self.key(job), next(self._seq), job))

    def get(self) -> Job | None:
        """Block until a job is available (delayed jobs count once due); None once closed and
        nothing is ready. close() is only called when the engine is idle, so nothing is lost."""
        with self._cv:
            while True:
                self._release_due()
                if self._heap:
                    self._handed += 1
                    self.last_pick_shared = False
                    if self.share_every and self._handed % self.share_every == 0:
                        mine = [i for i, (_, _, j) in enumerate(self._heap) if j.base_priority == self.share_class]
                        if mine and self._heap[0][2].base_priority != self.share_class:
                            i = min(mine, key=lambda k: self._heap[k][:2])
                            entry = self._heap[i]
                            self._heap[i] = self._heap[-1]
                            self._heap.pop()
                            heapq.heapify(self._heap)
                            self.last_pick_shared = True
                            return entry[2]
                    return heapq.heappop(self._heap)[2]
                if self._closed:
                    return None
                timeout = None
                if self._delayed:
                    timeout = max(0.0, (self._delayed[0][0] - self.clock()) * self.real_per_clock) + 0.001
                self._cv.wait(timeout)

    def close(self) -> None:
        with self._cv:
            self._closed = True
            self._cv.notify_all()

    def __len__(self) -> int:
        with self._cv:
            return len(self._heap) + len(self._delayed)

    def depth_by_priority(self) -> Counter:
        with self._cv:
            return Counter(f"P{int(j.base_priority)}" for _, _, j in self._heap + self._delayed)


if __name__ == "__main__":
    # Manual check: 3 P3 jobs arrive at t=0, then a P1 job every 50 s. With aging_step=120 the
    # P3 key is 0 + 3*120 = 360; a P1 key is arrival + 120, so P1 jobs arriving after t=240
    # (key > 360) queue behind the old P3 jobs. A P0 would need to arrive after t=360.

    now = [0.0]
    s = PriorityScheduler(lambda: now[0], aging_step=120)
    jid = itertools.count(1)
    for i in range(3):
        s.put(Job(job_id=next(jid), message_id=f"P3-{i}", base_priority=Priority.P3_NON_ORDER, enqueued_at=0))
    for t in range(0, 501, 50):
        s.put(Job(job_id=next(jid), message_id=f"P1@{t}", base_priority=Priority.P1_KNOWN_ORDER, enqueued_at=t))
    now[0] = 500
    order = []
    while len(s):
        j = s.get()
        order.append(f"{j.message_id}(key {s.key(j):.0f}, eff {s.effective_priority(j):+.2f})")
    print("served in this order:\n  " + "\n  ".join(order))

    # Fair share: a burst of 10 P1 and 3 P2 jobs at t=0. Pure priority serves all P1 first;
    # with share_every=4 the P2 jobs come out at hand-outs 4, 8 and 12.
    for every in (0, 4):
        s = PriorityScheduler(lambda: 0.0, aging_step=120, share_every=every)
        for i in range(10):
            s.put(Job(job_id=next(jid), message_id=f"P1-{i}", base_priority=Priority.P1_KNOWN_ORDER, enqueued_at=0))
        for i in range(3):
            s.put(Job(job_id=next(jid), message_id=f"P2-{i}", base_priority=Priority.P2_UNKNOWN_ORDER, enqueued_at=0))
        got = []
        while len(s):
            j = s.get()
            got.append(f"{j.message_id}{'*' if s.last_pick_shared else ''}")
        print(f"\nshare_every={every}: " + " ".join(f"{n}:{m}" for n, m in enumerate(got, 1))
              + ("   (* = fair-share pick)" if every else ""))
