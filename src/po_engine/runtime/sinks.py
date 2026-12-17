"""ResultSink implementations. Thread-safe: workers of both pools write concurrently.

MemorySink  keeps everything in lists (demo, tests by hand)
JsonlSink   MemorySink + appends each record as one JSON line (events.jsonl, drafts.jsonl, runs.jsonl)
The pipeline-table sink (Postgres) comes with the backend in step 11.
"""

from __future__ import annotations

import threading
from pathlib import Path

from ..models import DraftSalesOrder, Event, ExtractionRun


class MemorySink:
    def __init__(self):
        self.lock = threading.Lock()
        self.drafts: list[DraftSalesOrder] = []
        self.runs: list[ExtractionRun] = []
        self.events: list[Event] = []

    def save_extraction_run(self, run: ExtractionRun) -> None:
        with self.lock:
            self.runs.append(run)
            self._write("runs", run.model_dump_json())

    def save_draft(self, draft: DraftSalesOrder) -> None:
        with self.lock:
            self.drafts.append(draft)
            self._write("drafts", draft.model_dump_json())

    def emit(self, event: Event) -> None:
        with self.lock:
            self.events.append(event)
            self._write("events", event.model_dump_json())

    def _write(self, kind: str, line: str) -> None:
        pass


class JsonlSink(MemorySink):
    def __init__(self, folder: str | Path):
        super().__init__()
        self.folder = Path(folder)
        self.folder.mkdir(parents=True, exist_ok=True)
        self.files = {k: open(self.folder / f"{k}.jsonl", "w", encoding="utf-8") for k in ("events", "drafts", "runs")}

    def _write(self, kind: str, line: str) -> None:
        self.files[kind].write(line + "\n")

    def close(self) -> None:
        with self.lock:
            for f in self.files.values():
                f.close()
