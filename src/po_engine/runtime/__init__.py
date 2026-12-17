"""Runtime: priority scheduling with aging, two thread pools, events and metrics.

    scheduler.py  PriorityScheduler: heap ordered by "virtual deadline" (aging)
    engine.py     Engine: intake -> deterministic pool -> LLM pool -> deterministic pool (finalise)
    sinks.py      where drafts, extraction runs and events go (memory / JSONL)
    metrics.py    queue depth, waits per priority, pool utilisation, from the event log
"""
