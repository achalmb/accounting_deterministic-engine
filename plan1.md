# Plan: Order-processing engine (`po_engine`) + 100-email priority-queue demo

## Context

The project folder has only two documents (`claude-code-project-brief.md`, `order-to-invoice-system-design.md`); no code exists yet. Work is split:
- **Colleague A: MCP server.** Its scope isn't defined yet (mail, LLM access or data access are all possible).
- **Colleague B: backend API + frontend** (review UI, master-data screens).
- **Left for us: the processing engine.** It takes a raw email and produces a verified `DraftSalesOrder`. It covers pre-processing, triage, deterministic parsers, confidence gate, LLM fallback, verification gates (including re-derivation), matching, amendment resolution, draft assembly with a stock check, plus dummy data, the labelled eval set and the eval script.

We also need a **demo showing how the system behaves when 100 emails arrive at once** (now 120, plus a spread-arrival mode), using a **priority queue with aging** and **thread pools**.

Decisions taken: the engine is a Python package with its own pipeline tables, imported by the backend. Priority is rule-based with aging. The demo is a CLI run that writes an HTML report.

Constraints carried over from the conversation:
- English-only orders, plus amendment replies ("I don't want 15, I want 25").
- The LLM gets no tools and its output is never trusted. It runs on a GPU target (Qwen3-14B Q4 class); IVMS is used for development.
- Temperature 0, `repeat_penalty` 1.0, `think:false`, `num_ctx` 4096 with a token pre-count.

Working agreement: explain each concept before building it, give complete files, check a file's current contents before changing it, and end each step with a self-check question.

## Interfaces (so the MCP and backend work can plug in later)

All external dependencies sit behind `Protocol`s in `src/po_engine/ports.py`:
- `MailSource`: `fetch() -> Iterable[RawEmail]`. Demo implementation: `EmlFolderSource` (a folder of `.eml` files). Later an MCP or IMAP adapter.
- `LLMClient`: `extract(prompt, schema) -> LLMResult`. Two implementations:
  - `OllamaClient` (httpx)
  - `MockLLMClient`, which returns the labelled answer after a simulated latency (GPU profile 8–15 s, CPU profile 35–60 s), sometimes injecting errors so the gates can be shown catching them.
  - An MCP adapter can be added later; the LLM itself still gets no tools.
- `MasterData` (customers, products, aliases) and `StockProvider` (available/reserved per SKU). Demo implementation: JSON fixtures. Later: colleague B's Postgres tables.
- `ResultSink`: where drafts, extraction runs and events go. Demo: in-memory + JSONL. Later: pipeline tables.

## Package layout (new)

```
pyproject.toml                      # python 3.12; pydantic, rapidfuzz, dateparser, html2text,
                                    # openpyxl, pdfplumber, httpx, jinja2, matplotlib; dev: pyflakes
src/po_engine/
  models.py        RawEmail, CleanEmail, ExtractedOrder (+ intent, changes[]), DraftSalesOrder,
                   DraftLine, Flag, Job, Event — the single source of schema truth
  ports.py         Protocols listed above
  preprocess.py    HTML→text, quote/signature strip (raw kept), thread headers (In-Reply-To/References)
  triage.py        cheap intent hints + base priority (P0..P3), non-order detection
  parse/quantity.py  shared qty/unit grammar: numbers, 1,00,000, word numbers, dozen/gross,
                     ranges→ambiguous, specs (16 GB, 24 port, 3200 MHz, model numbers like 5440) excluded from qty
  parse/fields.py    PO no., GSTIN + checksum, dates (dateparser)
  parse/catalogue.py alias/SKU scan → rapidfuzz fuzzy; uses parse/quantity.py
  parse/table.py     CSV/XLSX (openpyxl), digital PDF tables (pdfplumber)
  gate.py          confidence gate: all items resolved + no leftover item-like text → skip LLM
  llm/prompt.py    fixed prefix (rules, schema, examples) + delimited email; token pre-count
  llm/clients.py   OllamaClient, MockLLMClient
  verify.py        schema → done_reason/length → source_text substring (NFKC-normalised) →
                   single-item span rule → RE-DERIVATION via parse/quantity.py → flags
  match.py         customer (GSTIN→sender→fuzzy); items (SKU→alias→trigram/fuzzy + attribute check)
  amend.py         link reply to original order by headers/PO no.; resolve target line by old_qty
                   / target text; produce revision proposal or flag
  draft.py         DraftSalesOrder assembly, price from master data (email price → flag), stock check
  runtime/scheduler.py  PriorityScheduler: heap keyed by effective priority
                        = base − wait/aging_step, FIFO tiebreak; thread-safe; aging re-key on pop
  runtime/engine.py     two ThreadPoolExecutors:
                        • deterministic pool (N = cores) — preprocess, parse, verify, match, draft
                        • LLM pool (N = Ollama NUM_PARALLEL, default 1) fed by its own
                          PriorityScheduler; result re-enters deterministic pool for verify/match
                        retries with backoff, dead-letter, Message-ID dedupe, event emission
  runtime/metrics.py    event log → queue depth series, waits, utilisation, per-path stats
tools/
  gen_dataset.py   dummy catalogue + customers + stock fixtures; 100 synthetic .eml + label JSON
                   from a coverage matrix (formal, one-liner, multi-item sentences, typos, CSV/XLSX
                   attachment, repeat order, amendments, cancellation, non-orders, out-of-office,
                   prompt injection, price-in-email, unknown sender)
  run_eval.py      field-level accuracy per path, silent-error vs flagged, flag & false-flag rate,
                   LLM fallback rate, rule-of-three bound
  load_demo.py     feed the emails (burst at t=0, or --arrivals spread) → engine → events.jsonl; flags: --llm mock|none,
                   --profile gpu|cpu, --time-scale, --scheduler priority|fifo, --det-workers, --llm-workers
  report.py        self-contained HTML (jinja2 + inline matplotlib PNGs)
data/fixtures/  data/emails/  data/labels/
```

Business (updated 2026-12-16): **Javi Systems, an IT hardware reseller in Haryana (state code 06)**, selling desktops, laptops, servers, routers, switches and memory. The dummy catalogue has 64 SKUs of real brands and models (Dell, HP, Lenovo, HPE, Cisco, TP-Link, D-Link, Netgear, Aruba, MikroTik, Kingston, Crucial, Samsung) with dummy prices. These products exercise the spec-number trap: model numbers (5440), capacities (16 GB), port counts (24 port). The first draft of this plan used an electrical trader in Maharashtra; that is superseded.

## Priority rules

| Base | Condition |
|---|---|
| P0 | Amendment or cancellation: `In-Reply-To`/`References` points to a known order email, or a reply with change wording |
| P1 | Order-like email from a known customer sender |
| P2 | Order-like email from an unknown sender |
| P3 | Likely not an order: auto-reply, `List-Unsubscribe` header, no item or quantity patterns |

Aging: the effective priority improves one level per `aging_step` (default 120 s of simulated time), so P3 emails can't starve. Ties are broken FIFO. The LLM queue uses the same effective priority.

Fair share (added 2026-12-16): aging can't reorder jobs that arrive together, so in a burst every P1 order beat every P2 order to the LLM. The LLM queue now gives every 4th call to the oldest waiting P2 order (`EngineConfig.llm_p2_share_every`, 0 = off). Long emails (added 2026-12-16): an email too long for one model call is split between lines into at most 8 parts; each part is checked, any failing part fails the whole email, and the merged result goes through the same gates against the whole email.

## What the load demo shows (report sections)

1. Summary: total time, throughput, emails per path (table / template / catalogue / LLM / human-only), LLM fallback %.
2. **Queue depth over time**, deterministic and LLM queues, stacked by priority.
3. **Wait time per priority** (p50/p95), **priority vs FIFO** on the same input. This shows P0 amendments finishing first and aging bounding P3 waits.
4. Worker utilisation per pool. It shows the LLM pool as the bottleneck and the deterministic pool idling.
5. Correctness against labels: correct / flagged / **silent errors**. Mock-injected LLM errors appear as caught by re-derivation.
6. Per-email timeline table (enqueue → det → LLM queue → LLM → verify → draft).

## Build order (each step: concept → complete files → run → self-check)

1. **Skeleton + models**: `pyproject.toml`, `models.py`, `ports.py`.
2. **Dataset generator**: fixtures + 120 emails + labels (100 generated, 20 hand-written paragraph and unknown-item orders). You test everything else manually against these.
3. **Quantity grammar + fields** (`parse/quantity.py`, `parse/fields.py`), with a `__main__` entry point for manual edge-case checks.
4. **Pre-process + triage**.
5. **Deterministic parsers + confidence gate**, then measure coverage with the first `run_eval.py`. This is the M2 checkpoint: how much LLM work is needed.
6. **Verification gates** (including re-derivation) + **matching** + **draft/stock**.
7. **LLM layer**: prompt, token pre-count, `MockLLMClient`, then `OllamaClient` against IVMS (SSH tunnel on local port 11435; port 11434 on the dev machine is a separate local Ollama that must not be used).
8. **Amendments** (`amend.py`).
9. **Runtime**: scheduler, engine with two pools, metrics.
10. **`load_demo.py` + `report.py`**: priority vs FIFO, mock GPU and CPU profiles, then real Ollama.
11. Later, coordinated with colleague B: pipeline Postgres tables + Alembic, and the `ResultSink`/`MasterData` adapters. With colleague A: the MCP adapters once their scope is fixed.

Threading note, to be taught at step 9: Python threads give real parallelism for I/O (Ollama HTTP, database) but limited parallelism for pure-Python CPU work, because of the GIL. rapidfuzz releases the GIL. If parsing becomes the bottleneck, the deterministic pool can switch to a `ProcessPoolExecutor` behind the same interface.

## Verification (no automated test suite: syntax checks by me, manual testing by you)

**What I run after every step:**
- `python -m compileall -q src tools`: every file compiles.
- `python -c "import po_engine, <each new module>"`: imports resolve, no circular imports, Pydantic models build.
- `python -m pyflakes src tools`: catches undefined names and unused imports without running anything.

**What I hand you at the end of each step, for manual testing:** the exact commands to run and what you should see. For example:
- Step 3: `python -m po_engine.parse.quantity "Dell Latitude 5440 i5 16 GB 512 GB - 10 nos"` → quantity 10 (5440, 16, 512 excluded).
- Step 5: `python tools/run_eval.py`, which prints the per-path accuracy table, flags and silent errors. The target is **zero silent errors**.
- Step 10: `python tools/load_demo.py --llm mock --profile gpu --time-scale 0.05 --scheduler priority`, then `--scheduler fifo`, then `python tools/report.py`. In the HTML, check:
  - P0 p95 wait is below P2 p95 wait under priority scheduling
  - no P3 wait exceeds the aging bound
  - all emails (120) reach a terminal state
  - every injected LLM error appears as flagged
- Then, only with your explicit go-ahead, once against the IVMS model (SSH tunnel to local port 11435) to record real latencies. Never the local Ollama on port 11434.

Small `__main__` entry points on the parser, gate and scheduler modules make manual checks one-liners.

## Open (not blocking step 1)

MCP server scope (colleague A), mailbox type, the real business and catalogue, minimum GPU tier, and the table and API contract with colleague B (needed by step 11).
