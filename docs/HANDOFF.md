# po_engine: integration handoff

**For:** the developer building the frontend/backend and the MCP server.
**State of the code:** 2026-12-16, package `po-engine` 0.1.0 (`pyproject.toml`), `SCHEMA_VERSION = "1"` (`src/po_engine/__init__.py`).

> **Read first: what does not exist.** There is **no database, no migrations, no HTTP API, no mailbox fetcher, no approval/correction code, no alias learning, no invoice generation and no automated test suite** in this repo. The engine is an in-process Python library. It reads master data and order history through Protocol "ports" (`src/po_engine/ports.py`) and writes results through a `ResultSink` port. Today those ports are backed by JSON fixtures and JSONL files. **Your backend is expected to implement the ports.** Sections 6, 7 and 10 therefore describe *contracts the code relies on*, not existing tables or endpoints. Anything not backed by code is marked **(proposal)**.

---

## 1. Overview

`po_engine` turns a customer's order email into a **draft sales order** (`DraftSalesOrder`, status `NEEDS_REVIEW`) for a human to review.

- **Starts at:** a `RawEmail`, built from MIME bytes by `sources.parse_eml(bytes)`, passed to `Engine.submit(raw)` (async, with queues) or through the stage functions (synchronous).
- **Pipeline:** clean the email, triage it (intent and priority), read it deterministically (table attachment, repeat order or free-text parser), then a gate decides whether the LLM is needed. The LLM only *copies* fields as written. Everything is then verified against the email text, resolved against master data (SKU, price, HSN, GST, customer), checked for stock and given provisional tax.
- **Ends at:** `ResultSink.save_draft(DraftSalesOrder)`, plus `save_extraction_run` (LLM path only) and `emit(Event)`.
- **Never confirms anything.** Confirmation (`APPROVED`, `order_ref`, `ack_message_id`) is the backend's job. Problems are attached as `Flag`s with severity INFO / WARN / BLOCK.
- **Amendments and cancellations** (replies to an approved order) produce a draft that *proposes* a new version of that order (`revises_order_ref`, `revision_changes`).

---

## 2. Architecture

### 2.1 Module map

| Path | Responsibility |
|---|---|
| `src/po_engine/models.py` | **All data contracts** (Pydantic v2 models and enums) |
| `src/po_engine/ports.py` | Protocols the integrator implements: `MailSource`, `LLMClient`, `MasterData`, `StockProvider`, `OrderHistory`, `ResultSink` |
| `src/po_engine/sources.py` | `parse_eml(bytes) -> RawEmail`; `EmlFolderSource` (demo `MailSource`) |
| `src/po_engine/preprocess.py` | `clean(RawEmail) -> CleanEmail`: HTML → text; strips quoted replies, signatures and disclaimers (kept in `stripped_text`) |
| `src/po_engine/triage.py` | `triage(clean, master, history) -> Triage`: intent, priority P0–P3, customer, linked order, injection and repeat hints |
| `src/po_engine/gstin.py` | GSTIN format and checksum |
| `src/po_engine/parse/fields.py` | PO number, GSTIN and delivery phrase regexes (`dateparser`) |
| `src/po_engine/parse/quantity.py` | quantity grammar (`derive`, `compare`, `check_change`) |
| `src/po_engine/parse/table.py` | CSV / XLSX (`openpyxl`) / digital PDF (`pdfplumber`) attachment reader |
| `src/po_engine/parse/catalogue.py` | free-text item reader anchored on catalogue mentions (`parse_free_text`) |
| `src/po_engine/match.py` | `ProductMatcher` (SKU → alias → fuzzy via `rapidfuzz`), `match_customer` |
| `src/po_engine/gate.py` | `decide(...)`: skip or call the LLM |
| `src/po_engine/verify.py` | checks any `ExtractedOrder` against the email text |
| `src/po_engine/draft.py` | `build_draft`: resolution, unit conversion, price, stock, provisional tax, customer flags |
| `src/po_engine/amend.py` | change reader and `build_revision` for amendments and cancellations |
| `src/po_engine/stages.py` | glue: `deterministic(...)`, `finalise(...)` |
| `src/po_engine/llm/prompt.py` | prompt, `OUTPUT_SCHEMA`, `PREFIX_HASH`, chunking |
| `src/po_engine/llm/clients.py` | `LLMSettings`, `MockLLMClient`, `OllamaClient` |
| `src/po_engine/llm/extract.py` | `llm_extract(clean, client, settings) -> LLMOutcome`, with guards |
| `src/po_engine/runtime/engine.py` | `Engine`, `EngineConfig`: two priority queues and two thread pools |
| `src/po_engine/runtime/scheduler.py` | `PriorityScheduler` (heap, aging, fair share, delayed retries) |
| `src/po_engine/runtime/sinks.py` | `MemorySink`, `JsonlSink` |
| `src/po_engine/runtime/metrics.py` | `summarize(events)`, latency statistics |
| `src/po_engine/fixtures.py` | `FixtureStore`: `MasterData` + `StockProvider` + `OrderHistory` over `data/fixtures/*.json` |
| `tools/` | `gen_dataset.py`, `run_eval.py`, `review_cases.py`, `load_demo.py`, `report.py` |
| `data/` | generated fixtures, 121 `.eml` files, 121 labels + `index.json` |

### 2.2 Data flow

```mermaid
flowchart TD
    M[Mailbox / MCP adapter<br/>NOT BUILT] -->|MIME bytes| P[sources.parse_eml]
    P -->|RawEmail| S[Engine.submit]
    S -->|dedupe by Message-ID| D{seen before?}
    D -->|yes| DUP[return DUPLICATE]
    D -->|no| C[preprocess.clean -> triage.triage]
    C --> Q1[(det queue<br/>priority + aging)]
    Q1 --> DET{intent}
    DET -->|other / inquiry| IGN[IGNORED]
    DET -->|order / amendment / cancellation| R[stages.deterministic<br/>table / repeat / parser / change reader]
    R --> G{gate.decide}
    G -->|skip LLM| F[stages.finalise<br/>verify + resolve + draft]
    G -->|needs LLM| Q2[(LLM queue<br/>priority + aging + P2 fair share)]
    Q2 --> L[llm.extract.llm_extract<br/>schema-only JSON]
    L -->|transport error| Q2
    L -->|order or BLOCK flag| Q1F[(det queue, stage FINALISE)]
    Q1F --> F
    F --> OUT[ResultSink.save_draft<br/>DraftSalesOrder NEEDS_REVIEW]
    OUT --> H[Human review / approve<br/>NOT BUILT]
    H --> HIST[(OrderHistory: APPROVED orders<br/>backend)]
    HIST -.read.-> C
    HIST -.read.-> R
```

### 2.3 Who decides what

| Decision | Deterministic | LLM | Human |
|---|---|---|---|
| intent and priority | ✅ `triage.py` | its intent is compared with triage's; triage wins, and a disagreement gives a WARN | |
| item text and quantity | ✅ first (parser, table, repeat) | fallback when the gate says so; reads "as written" only | corrects |
| SKU | ✅ `match.py` only | ❌ no field for it | picks for unresolved or ambiguous lines |
| price, HSN, GST rate | ✅ product master only | ❌ | ❌ via this flow (master data) |
| customer, buyer GSTIN, place of supply | ✅ `match_customer`, customer master | its `customer_name` is a hint only | links new customers |
| verification of every value | ✅ `verify.py` | | |
| approval / rejection | | | ✅ (not built) |

---

## 3. How to run it

### 3.1 Prerequisites and install

- Python ≥ 3.12 (`pyproject.toml`); developed on 3.14.
- Dependencies: `pydantic>=2.7`, `rapidfuzz`, `dateparser`, `openpyxl`, `pdfplumber`, `httpx`, `jinja2`, `matplotlib`; dev: `pyflakes`.

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
```
Run every command from the repo root. The data paths are relative.

### 3.2 Environment variables

The only two read anywhere in the code (`grep os.environ`):

| Variable | Read in | Effect | Safe default |
|---|---|---|---|
| `PO_OLLAMA_URL` | `OllamaClient.__init__` (`src/po_engine/llm/clients.py`) | Ollama base URL if `base_url` isn't passed. **No default:** the constructor raises `ValueError` if neither is given. | unset; pass the URL of the IVMS tunnel, e.g. `http://127.0.0.1:11435` |
| `PO_ALLOW_LOCAL_OLLAMA` | same | unless `=1`, a URL on `127.0.0.1` / `localhost` / `::1` port 11434 raises `ValueError` (that port is a different local Ollama that must not be used) | unset |

### 3.3 Configuration objects (code, no config files)

`EngineConfig` (`src/po_engine/runtime/engine.py`):

| Field | Default | Meaning |
|---|---|---|
| `det_workers` | 2 | deterministic pool threads |
| `llm_workers` | 1 | LLM pool threads; set to Ollama's `NUM_PARALLEL` |
| `aging_step` | 120.0 | clock seconds per priority level of aging |
| `scheduler` | `"priority"` | or `"fifo"` (comparison only) |
| `time_scale` | 1.0 | clock = real seconds / time_scale. **Use 1.0 in production.** |
| `max_llm_attempts` | 3 | attempts per email on transport errors |
| `backoff` | 5.0 | seconds, doubled per retry |
| `force_llm_share` | 0.0 | **demo only**; keep 0 |
| `llm_p2_share_every` | 4 | every Nth LLM hand-out goes to the oldest waiting P2 (0 = off) |

`LLMSettings` (`src/po_engine/llm/clients.py`), frozen dataclass:

| Field | Default | Meaning |
|---|---|---|
| `model` | `"qwen3:14b"` | **placeholder**: no model has been chosen or run |
| `num_ctx` / `num_predict` | 4096 / 2048 | context / output reserve; input limit = 2048 tokens |
| `temperature` / `seed` | 0.0 / 42 | determinism |
| `repeat_penalty` | 1.0 | |
| `think` | False | `None` = don't send the field |
| `keep_alive` / `timeout_s` | `"30m"` / 300 | |
| `ctx_margin` | 0.10 | safety margin on the token estimate |
| `max_chunks` | 8 | max calls for one long email, else `prompt_too_long` BLOCK |

Thresholds in code: `RESOLVE_MIN = 0.6`, `CONTENDER_GAP = 0.08` (`match.py`); `LOW_CONF = 0.75` (`draft.py`).

### 3.4 Database, migrations and seed data

- **No database or migrations exist.** Postgres tables are planned work with the backend (see section 6).
- **Seed data:** `.venv/bin/python tools/gen_dataset.py [--seed 42 --out data]` regenerates `data/fixtures/*.json`, 121 emails and labels. It's deterministic: the same seed gives byte-identical output.

### 3.5 Running the pipeline

```bash
# whole dataset through the Engine (mock LLM, in-memory sink), prints a summary
.venv/bin/python -m po_engine.runtime.engine --time-scale 0.1
# same, writing a run folder (config/summary/events/drafts/runs) and an HTML report
.venv/bin/python tools/load_demo.py --scheduler priority --out /tmp/run1 && .venv/bin/python tools/report.py /tmp/run1/priority
# one email, deterministic only / with the mock LLM
.venv/bin/python -m po_engine.draft data/emails/0068_price_in_email.eml
.venv/bin/python -m po_engine.llm.extract data/emails/0104_paragraph_order.eml
```
No real model has been run. Every LLM result comes from `MockLLMClient`, which replays the labelled answers.

### 3.6 Tests and eval

There are no pytest tests. The checks are:
```bash
.venv/bin/python -m compileall -q src tools && .venv/bin/python -m pyflakes src tools && echo SYNTAX-OK
.venv/bin/python tools/run_eval.py                # score drafts against labels
.venv/bin/python tools/run_eval.py --tamper       # corrupted extractions must be caught
.venv/bin/python tools/run_eval.py --force-llm --mock-errors 0.5
.venv/bin/python tools/review_cases.py            # 43 targeted cases, each prints its result
```
`MANUAL_TESTS.md` lists the expected outputs.

---

## 4. Integration surface

There are **no HTTP endpoints and no external queues**. The surface is the Python API below plus the ports you implement.

### 4.1 Ports you implement (`src/po_engine/ports.py`)

All are `@runtime_checkable` Protocols. Structural typing applies, so no inheritance is needed. **Your adapters are called concurrently** from the engine's worker threads (2 det + 1 LLM by default), so they must be thread-safe.

| Port | Methods | Contract notes |
|---|---|---|
| `MailSource` | `fetch() -> Iterable[RawEmail]` | Yields new emails. The engine dedupes, not the source. Not used by `Engine` itself; the caller loops over it and calls `submit`. |
| `LLMClient` | `extract(prompt: str, schema: dict) -> LLMResult`; `count_tokens(text) -> int` | Must **not** raise on model-side problems; report them via `LLMResult.done_reason`/`raw_output`. Transport errors **should raise**; the engine retries them. |
| `MasterData` | `company() -> Company`; `customers() -> list[Customer]`; `customer_by_gstin(gstin) -> Customer \| None`; `customer_by_sender(email) -> Customer \| None`; `products() -> list[Product]`; `product(sku) -> Product \| None`; `aliases(customer_id=None) -> list[Alias]` | read-only. `aliases(cid)` = global aliases **plus** that customer's own. `customer_by_sender` gets a lower-cased address; the fixture does an exact lower-case match. `products()` may include inactive ones; the matcher filters on `active`. |
| `StockProvider` | `stock(sku) -> StockLevel \| None` | read live at draft time; `available = on_hand - reserved` |
| `OrderHistory` | `by_message_id(mid) -> DraftSalesOrder \| None`; `by_ref(order_ref) -> DraftSalesOrder \| None`; `by_po(customer_id, po_ref) -> list[DraftSalesOrder]`; `last_approved(customer_id) -> DraftSalesOrder \| None` | **`by_message_id` must also resolve our acknowledgement's Message-ID** (`ack_message_id`) to its order; that's how replies get linked (`fixtures.py` indexes both). `by_message_id` is also used for **dedupe** at intake. `by_ref` must return the *current* version. Amendments require `status == APPROVED`. |
| `ResultSink` | `save_extraction_run(ExtractionRun)`; `save_draft(DraftSalesOrder)`; `emit(Event)` | called from worker threads. An exception here dead-letters the email (`FAILED`). |

Reference implementations: `FixtureStore` (`src/po_engine/fixtures.py`) for the three read ports; `MemorySink` and `JsonlSink` (`src/po_engine/runtime/sinks.py`).

### 4.2 `Engine` (asynchronous, in-process): `src/po_engine/runtime/engine.py`

| Member | Signature | Returns / side effects | Raises |
|---|---|---|---|
| constructor | `Engine(master, stock, history, llm: LLMClient \| None, sink: ResultSink, cfg=EngineConfig())` | starts 2 dispatcher threads and 2 thread pools | |
| `submit` | `submit(raw: RawEmail) -> EmailStatus` | **`QUEUED`**: cleaned, triaged and queued. **`DUPLICATE`**: Message-ID already submitted to this engine or found by `history.by_message_id`; `duplicate` event, nothing else. **`FAILED`**: clean/triage raised; `failed` event plus an entry in `dead_letters`. Runs clean+triage **in the caller's thread**. Thread-safe. | `RuntimeError("scheduler closed")` if called after `close()` (from `PriorityScheduler.put`) |
| `wait_idle` | `wait_idle(timeout: float \| None = None) -> bool` | True when every queued email has reached a terminal state | |
| `close` | `close() -> None` | shuts down both pools | |
| `statuses` | `statuses() -> dict[str, EmailStatus]` | per Message-ID, **only for emails that were QUEUED** (duplicates and intake failures aren't included) | |
| `dead_letters` | `list[tuple[message_id, traceback_str]]` | emails that ended `FAILED` | |
| `sink` | your sink | receives drafts, runs and events | |

`llm=None` is allowed. Emails that need the LLM are then drafted from the deterministic result with an `llm_failed` **BLOCK**.

**Idempotency:** dedupe is by Message-ID, via the in-memory `_seen` set **plus** `history.by_message_id`. `_seen` is lost on restart, so cross-restart dedupe depends on your `OrderHistory.by_message_id` knowing every processed email (see section 14). A message without a Message-ID gets `<no-id-{sha1(bytes)[:16]}>` (`parse_eml`), so identical bytes dedupe.

**Example** (real output from this repo, mock LLM, `MemorySink`):
```python
from pathlib import Path
from po_engine.fixtures import FixtureStore
from po_engine.sources import parse_eml
from po_engine.llm.clients import MockLLMClient
from po_engine.runtime.engine import Engine, EngineConfig
from po_engine.runtime.sinks import MemorySink

store = FixtureStore("data/fixtures"); sink = MemorySink()
eng = Engine(store, store, store, MockLLMClient.from_dataset("data"), sink, EngineConfig())
raw = parse_eml(Path("data/emails/0068_price_in_email.eml").read_bytes())
eng.submit(raw)          # EmailStatus.QUEUED
eng.submit(raw)          # EmailStatus.DUPLICATE
eng.wait_idle(60)        # True
eng.statuses()           # {'<0068.164311845@mail.panipattextiles.example>': EmailStatus.DRAFTED}
sink.drafts[0]           # DraftSalesOrder (JSON in section 5.3)
eng.close()
```
Submitting 0068, 0104 and 0040 plus one duplicate gave: 3 × `DRAFTED`, 1 `ExtractionRun` (0104, LLM path), 18 events, no dead letters.

### 4.3 Synchronous single-email path (no threads)

Use this for an MCP tool or an API endpoint that processes one email on request. It's exactly what the engine calls:

```python
from po_engine.preprocess import clean
from po_engine.triage import triage
from po_engine.stages import deterministic, finalise
from po_engine.llm.extract import llm_extract

c   = clean(raw)                                    # CleanEmail
tri = triage(c, master, history)                    # Triage
if tri.intent.value in ("other", "inquiry"): ...    # engine marks IGNORED, no draft
det = deterministic(c, tri, master, history, raw.date)   # DetResult (.path, .order, .gate.skip_llm, .gate.reasons)
out = None if det.gate.skip_llm else llm_extract(c, llm_client)     # LLMOutcome(run, order, flags)
draft = finalise(c, tri, det, master, stock, history,
                 llm_order=out.order if out else None, extra_flags=out.flags if out else None)
```
Real result for `0104_paragraph_order.eml` with the mock:
```
triage: P1_KNOWN_ORDER order C006 ['order wording; known sender']
gate: False ['2 item(s) with unclear quantity']
draft: llm C006 [(1,'LAT5440-I5-16-512','20','fuzzy',0.8), (2,'PB440G10-I5-16-512','None','fuzzy',0.82)]
  warn qty_ambiguous 0 text has several numbers {20}; extractor chose 20: confirm
  warn qty_unverified 1 no quantity found in the quoted text
```

| Function | Signature | Output | Raises / notes |
|---|---|---|---|
| `sources.parse_eml` | `(data: bytes) -> RawEmail` | sender lower-cased; bad charsets decoded with replacement | stdlib `email` errors on malformed input are not caught |
| `preprocess.clean` | `(raw: RawEmail) -> CleanEmail` | | |
| `triage.triage` | `(c, master: MasterData, history: OrderHistory) -> Triage` | dataclass: `priority, intent, customer_id, linked_order_ref, repeat_requested, injection_suspected, doubt, reasons` | |
| `stages.deterministic` | `(c, tri, master, history, received_at: datetime \| None = None) -> DetResult` | `received_at` is the base for relative dates | |
| `llm.extract.llm_extract` | `(c, client: LLMClient, settings=LLMSettings()) -> LLMOutcome` | `run: ExtractionRun`, `order: ExtractedOrder \| None`, `flags: list[Flag]`. On model problems: `order=None` + one BLOCK flag. | **Transport errors from `client.extract` propagate.** The engine catches and retries them; synchronous callers must handle them. |
| `stages.finalise` | `(c, tri, det, master, stock, history, llm_order=None, extra_flags=None) -> DraftSalesOrder` | a new order, or a revision for amendments and cancellations | **pure**: writes nothing, reserves nothing |

No synchronous function writes anything. Persisting is the caller's job, which the engine does through `ResultSink`.

### 4.4 Helpers a review UI or backend can reuse (no dedicated API)

| Function | Use |
|---|---|
| `match.ProductMatcher(products, aliases).match(text, customer_id) -> MatchResult` | candidates for a "pick the product" dropdown: `.status` (resolved / ambiguous / none), `.sku`, `.method`, `.confidence`, `.candidates: list[(sku, score)]`, `.reason` |
| `match.match_customer(gstin, name, sender, master) -> CustomerMatch` | `customer, method (gstin\|sender\|name\|none), confidence, conflict, sender_customer, name_hint` |
| `gstin.is_valid(gstin) -> bool` | validating a GSTIN typed by a user |
| `draft.to_master_qty(qty, unit_written, product) -> (qty, Flag \| None)` | unit conversion after a correction |
| `draft.cost_line(line, product, qty, stock, intra) -> list[Flag]` | **mutates** `line`: qty, stock, provisional tax |
| `draft.needs_attention(flags, line_index) -> bool` | whether a line (or the whole order, with `None`) has a WARN/BLOCK |
| `llm.prompt.PREFIX_HASH` | the current prompt version, to compare with `ExtractionRun.prompt_hash` |

### 4.5 CLIs (debugging, not integration)

`python -m po_engine.<module> ...` for `preprocess`, `triage`, `gstin`, `parse.fields`, `parse.quantity`, `parse.catalogue`, `match`, `draft`, `amend`, `llm.prompt`, `llm.extract`, `fixtures`, `runtime.scheduler`, `runtime.engine`. All read `data/`, use the mock LLM and print to stdout.

---

## 5. Data contracts

All in `src/po_engine/models.py`. Serialisation is `model_dump_json()`:
- `Decimal` is serialised as a **string** (`"3400.00"`).
- `datetime` is ISO 8601 UTC with `Z`.
- Enums are serialised as their string values: lower-case, except `EmailStatus` and `SOStatus`, which are UPPER-case.
- Models marked `extra=forbid` reject unknown keys.

### 5.1 Enums

| Enum | Values |
|---|---|
| `Priority` (IntEnum) | 0 `P0_AMENDMENT`, 1 `P1_KNOWN_ORDER`, 2 `P2_UNKNOWN_ORDER`, 3 `P3_NON_ORDER` |
| `Intent` | `order`, `amendment`, `cancellation`, `inquiry`, `other` |
| `ExtractedBy` | `parser`, `table`, `template`*, `repeat`, `llm`, `human`* |
| `MatchMethod` | `sku`, `alias`, `fuzzy`, `semantic`*, `human`*, `none` |
| `ChangeAction` | `change_qty`, `add_item`, `remove_item`, `replace_item`, `cancel_order` |
| `SourceKind` | `body`, `attachment`, `repeat` |
| `Severity` | `info`, `warn`, `block` |
| `EmailStatus` | `RECEIVED`*, `QUEUED`, `PROCESSING`*, `PENDING_EXTRACTION`, `EXTRACTED`, `DRAFTED`, `IGNORED`, `FAILED`, `DUPLICATE` |
| `SOStatus` | `NEEDS_REVIEW`, `APPROVED`, `REJECTED`*, `CANCELLED`* |
| `Stage` | `deterministic`, `llm`, `finalise` |
| `EventKind` | `enqueued`, `det_start`, `det_end`, `llm_enqueued`, `llm_start`, `llm_end`, `finalise_start`, `drafted`, `ignored`, `retry`, `failed`, `duplicate` |
| `FlagCode` | 36 codes; see 5.6 |

\* defined but never produced by the engine (verified by grep). Reserved for the backend or later work.

### 5.2 Extraction models ("as written": from readers and the LLM, `extra="forbid"`)

| Model | Fields (type, default) |
|---|---|
| `SourceRef` | `kind: SourceKind = body`; `attachment, sheet: str\|None`; `row, page: int\|None`; `order_ref: str\|None` (repeat source) |
| `ExtractedItem` | `source_text: str`; `description_as_written: str`; `quantity: Decimal\|None`; `unit_as_written: str\|None`; `price_as_written: Decimal\|None`; `source_ref: SourceRef` |
| `ExtractedChange` | `source_text: str`; `action: ChangeAction`; `target_as_written, unit_as_written: str\|None`; `old_qty_as_written, new_qty_as_written: Decimal\|None` |
| `ExtractedOrder` | `intent: Intent = order`; `customer_name, customer_gstin, customer_po_number, requested_delivery, notes: str\|None`; `items: list[ExtractedItem]`; `changes: list[ExtractedChange]` |

There is no SKU, price, HSN or tax field: by design (section 9). The LLM's JSON schema (`OUTPUT_SCHEMA`, `src/po_engine/llm/prompt.py`) mirrors these minus `source_ref`, and its `action` enum **excludes** `replace_item`.

### 5.3 `DraftSalesOrder` and `DraftLine`: the engine's output

`DraftSalesOrder`:

| Field | Type | Null? | Set by |
|---|---|---|---|
| `message_id` | str | no | source email |
| `intent` | Intent | no | triage |
| `status` | SOStatus | no, default `NEEDS_REVIEW` | engine always leaves it at the default |
| `order_ref` | str | yes | **backend on approval** (e.g. `ORD-0013`) |
| `ack_message_id` | str | yes | **backend** when the acknowledgement is sent |
| `customer_id` | str | yes: null = unresolved (BLOCK) | `match_customer` |
| `customer_po_ref` | str | yes | the customer's PO number as written |
| `seller_gstin` | str | yes | `Company.gstin` |
| `buyer_gstin` | str | yes | `Customer.gstin` (master data, not the email) |
| `place_of_supply` | str (state code) | yes | `Customer.state_code` |
| `requested_delivery` | str | yes | **as written** ("by 20 Dec"), not a date |
| `extraction_path` | ExtractedBy | yes | which reader produced the lines |
| `lines` | list[DraftLine] | | |
| `revises_order_ref` | str | yes | amendments: the order being changed |
| `revision_changes` | list[RevisionChange] | | amendments |
| `flags` | list[Flag] | | every stage |
| `notes` | str | yes | |
| `created_at` | datetime (UTC) | no | |

There are no order totals. Sum `taxable_value`, `cgst`, `sgst` and `igst` over the lines.

`DraftLine`:

| Group | Fields |
|---|---|
| evidence | `line_no: int` (**1-based**), `source_text: str`, `source_ref: SourceRef`, `description_as_written: str`, `extracted_by: ExtractedBy` |
| resolution (null = unresolved, flagged) | `sku, product_name, unit, hsn_sac: str\|None`; `qty, unit_price, gst_rate: Decimal\|None`; `match_method: MatchMethod = none`; `match_confidence: float = 0.0` |
| stock | `stock_available, shortfall: Decimal\|None` |
| provisional tax | `taxable_value, cgst, sgst, igst: Decimal\|None`. CGST+SGST if place of supply = seller state, else IGST; all null when there's no customer or no qty. |

`RevisionChange`: `action`, `source_text` (the email's words), `target_line_no: int|None`, `sku`, `old_qty` (**ours**, from the order), `new_qty`.

`Flag`: `code: FlagCode`, `severity: Severity = warn`, `message: str`, `line_index: int|None` (**0-based** index into `lines`; `null` = whole order), `details: dict`.

**Example: new order** (0068, real, `drafts.jsonl`; lines 1, 3 and 4 trimmed):
```json
{"message_id": "<0068.164311845@mail.panipattextiles.example>", "intent": "order", "status": "NEEDS_REVIEW",
 "order_ref": null, "ack_message_id": null, "customer_id": "C004", "customer_po_ref": "A-9755",
 "seller_gstin": "06UDACJ4506H1Z6", "buyer_gstin": "06KIEFP3527Y1ZN", "place_of_supply": "06",
 "requested_delivery": "by 20 Dec", "extraction_path": "parser",
 "lines": [{"line_no": 2, "source_text": "100 pcs Kingston 16GB DDR4 laptop RAM @ Rs 3060.00",
   "source_ref": {"kind": "body", "attachment": null, "sheet": null, "row": null, "page": null, "order_ref": null},
   "description_as_written": "Kingston 16GB DDR4 laptop RAM", "extracted_by": "parser",
   "sku": "KIN-DDR4-16-L", "product_name": "Kingston ValueRAM 16GB DDR4 3200MHz Laptop Memory",
   "qty": "100", "unit": "nos", "unit_price": "3400.00", "hsn_sac": "8473", "gst_rate": "18",
   "match_method": "fuzzy", "match_confidence": 0.914, "stock_available": "84", "shortfall": "16",
   "taxable_value": "340000.00", "cgst": "30600.00", "sgst": "30600.00", "igst": null}],
 "revises_order_ref": null, "revision_changes": [],
 "flags": [
  {"code": "delivery_date_relative", "severity": "info", "message": "'by 20 Dec': confirm the date", "line_index": null, "details": {}},
  {"code": "price_differs_from_list", "severity": "warn", "message": "customer wrote Rs 3060.00, list price Rs 3400.00 (list price used)", "line_index": 1, "details": {"written": "3060.00", "list": "3400.00"}},
  {"code": "shortfall", "severity": "info", "message": "short by 16 nos (available 84)", "line_index": 1, "details": {}}],
 "notes": null, "created_at": "2026-12-16T11:55:49.967091Z"}
```

**Example: amendment** (0040 against ORD-0013, real; `source_ref` trimmed):
```json
{"message_id": "<0040.686863518@mail.noidasoft.example>", "intent": "amendment", "status": "NEEDS_REVIEW",
 "customer_id": "C007", "customer_po_ref": "4500010221", "buyer_gstin": "09BVHCN4741C1ZC", "place_of_supply": "09",
 "extraction_path": "parser", "revises_order_ref": "ORD-0013",
 "lines": [
  {"line_no": 1, "source_text": "Kingston ValueRAM 16GB DDR5 4800MHz Desktop Memory - 10 nos", "sku": "KIN-DDR5-16-D",
   "qty": "100", "unit_price": "4500.00", "match_method": "sku", "stock_available": "2", "shortfall": "98",
   "taxable_value": "450000.00", "cgst": null, "sgst": null, "igst": "81000.00"},
  {"line_no": 2, "source_text": "HPE ProLiant DL380 Gen10 Plus … - 1 nos", "sku": "DL380-G10P", "qty": "1",
   "unit_price": "520000.00", "stock_available": null, "taxable_value": null, "igst": null}],
 "revision_changes": [{"action": "change_qty", "source_text": "Please change the Kingston 16GB DDR5 desktop RAM from 15 to 100 units",
   "target_line_no": 1, "sku": "KIN-DDR5-16-D", "old_qty": "10", "new_qty": "100"}],
 "flags": [
  {"code": "amendment_old_qty_mismatch", "severity": "warn", "message": "change 1: customer says current qty is 15, line 1 has 10", "line_index": null, "details": {}},
  {"code": "shortfall", "severity": "info", "message": "short by 98 nos (available 2)", "line_index": 0, "details": {}}]}
```
In a revision, `lines` is the **proposed new version** of the order. Line numbers are kept, removed lines are omitted, and added lines are appended. Unchanged lines are deep copies of the original's lines (`amend._line`), including the original's `source_text` and its (possibly null) stock and tax fields. Only changed or added lines are re-costed. The email's own words are in `revision_changes[].source_text`.

### 5.4 Audit and runtime records

`ExtractionRun` (LLM path only): `message_id`, `path`, `started_at`, `ok: bool`, `error: str|None`, `prompt_hash` (= `PREFIX_HASH`), `schema_version`, `llm: LLMResult|None`, `parts: list[LLMResult]` (when chunked), `output: ExtractedOrder|None`.
`LLMResult`: `raw_output: str`, `model`, `model_digest`, `prompt_tokens`, `output_tokens`, `done_reason` (`stop` / `length` / …), `latency_ms`, `options: dict`.

Real example (0104, mock; trimmed):
```json
{"message_id": "<0104.707996364@mail.hisaragro.example>", "path": "llm", "ok": true, "error": null,
 "prompt_hash": "d9c0b0ee2dca159b", "schema_version": "1",
 "llm": {"raw_output": "{\"intent\": \"order\", …}", "model": "mock", "model_digest": null,
         "prompt_tokens": 1257, "output_tokens": 189, "done_reason": "stop", "latency_ms": 0, "options": {"mock_error": null}},
 "parts": [],
 "output": {"intent": "order", "customer_name": "Hisar Agro Industries", "items": [
   {"source_text": "around twenty i5 Latitude laptops (16 gig ram, 512 ssd)", "description_as_written": "i5 Latitude laptops (16 gig ram, 512 ssd)",
    "quantity": "20", "unit_as_written": null, "price_as_written": null, "source_ref": {"kind": "body"}}], "changes": []}}
```

`Event`: `t: float` (engine clock seconds since start), `kind: EventKind`, `message_id`, `priority`, `effective_priority`, `worker` (thread name), `data: dict`. Real:
```json
{"t":0.1429,"kind":"drafted","message_id":"<0068.164311845@mail.panipattextiles.example>","priority":1,
 "effective_priority":null,"worker":"det_0","data":{"path":"parser","real_ms":3.28,"block":0,"warn":2}}
```
`Job` (internal): `job_id, message_id, base_priority, stage, enqueued_at, attempts, not_before`.

### 5.5 Master data models (what your `MasterData` returns)

| Model | Fields |
|---|---|
| `Company` | `name, gstin, state_code` |
| `Customer` | `id, name: str`; `gstin, state_code, billing_address, shipping_address: str\|None`; `sender_emails: list[str]` |
| `Product` | `sku, name, unit, hsn: str`; `gst_rate, price: Decimal`; `attributes: dict[str,str]`; `active: bool = True` |
| `Alias` | `text, sku: str`; `customer_id: str\|None` (None = global); `source: str = "seed"` (`seed` \| `human`) |
| `StockLevel` | `sku`; `on_hand, reserved: Decimal`; property `available` |

Fixture samples are in `data/fixtures/`: 1 company, 10 customers, 64 products (all `unit: "nos"`, GST 18), 69 aliases (5 `human`, customer-specific), 64 stock rows, 20 history orders (all `APPROVED`).

### 5.6 Flag codes

| Code | Severity | Meaning |
|---|---|---|
| `qty_mismatch` | BLOCK | quantity not what its quote says (or ≤ 0) |
| `qty_ambiguous` | WARN/BLOCK | several possible quantities in the quote |
| `qty_shared` | WARN | one "5 each" applied to several items |
| `qty_unverified` | WARN | no quantity could be derived from the quote |
| `unit_mismatch` / `price_mismatch` | WARN | unit / written price differs from the quote |
| `source_text_missing` | BLOCK | quote not found in the email |
| `source_text_too_broad` / `source_text_overlap` | WARN | quote is a paragraph / quote reused |
| `description_not_in_source` | BLOCK | description words not in its quote |
| `field_not_in_email` | WARN | PO / GSTIN / delivery not written in the email |
| `item_not_covered` | WARN | an item-like line that no item quotes |
| `prompt_too_long`, `llm_output_truncated`, `llm_input_truncated`, `llm_schema_invalid`, `llm_failed` | BLOCK | LLM could not produce a usable reading |
| `llm_chunked` | INFO | long email read in parts |
| `customer_unresolved` | BLOCK | sender not on file (new customer); `details.name_hint` may hold a customer id |
| `gstin_invalid` | WARN | bad format or checksum |
| `item_unresolved` | BLOCK | no product / ambiguous product / no items; `details.candidates` = SKUs |
| `low_match_confidence` | WARN | fuzzy match < 0.75 |
| `unit_conversion_needed` | INFO/BLOCK | converted (INFO) or not convertible (BLOCK) |
| `price_differs_from_list` | WARN | customer's price ≠ list price; `details.written`, `details.list` |
| `shortfall` | INFO | not enough stock available |
| `leftover_text` | WARN | text no reader used; unreadable attachment |
| `delivery_date_relative` | INFO | delivery phrase has no year |
| `duplicate_po` | WARN | PO already exists for this customer (`history.by_po`) |
| `conflicting_values` | WARN/BLOCK | sources disagree: our own GSTIN in the email (WARN); **GSTIN of customer X from a sender not registered to X (BLOCK)**; amendment target not APPROVED (BLOCK); and others |
| `injection_suspected` | WARN | instructions aimed at software |
| `intent_uncertain` | WARN | read as an order, but it may be a reply or enquiry |
| `amendment_unlinked` / `amendment_target_ambiguous` | BLOCK | can't tell which order / line |
| `amendment_old_qty_mismatch` | WARN/BLOCK | customer's "current qty" ≠ ours |
| `attribute_mismatch`, `non_order` | — | defined, **never raised** |

---

## 6. Database

**No tables, collections, migrations or DB client exist.** Persistence today:

| Store | Written by | Read by |
|---|---|---|
| `data/fixtures/*.json` | `tools/gen_dataset.py` | `FixtureStore` |
| `events.jsonl`, `drafts.jsonl`, `runs.jsonl` | `JsonlSink` (opened with mode `"w"`, so **each run overwrites**) | `tools/report.py`, humans |
| in-memory lists | `MemorySink` | `metrics.summarize`, tests by hand |

**(Proposal)** The tables below are derived from the ports and models above plus the design doc's §10 (`order-to-invoice-system-design.md`). Nothing is implemented. The engine needs exactly what the ports return; how you store it is your choice.

```mermaid
erDiagram
    COMPANY ||--o{ SALES_ORDERS : seller
    CUSTOMERS ||--o{ CUSTOMER_SENDER_EMAILS : "known senders (unique address)"
    CUSTOMERS ||--o{ PRODUCT_ALIASES : "customer-specific (nullable)"
    PRODUCTS ||--o{ PRODUCT_ALIASES : "alias for"
    PRODUCTS ||--|| STOCK_LEVELS : "on_hand, reserved"
    EMAILS ||--o{ EXTRACTION_RUNS : "LLM attempts"
    EMAILS ||--o{ PIPELINE_EVENTS : events
    EMAILS ||--o| SALES_ORDERS : "drafted into"
    CUSTOMERS ||--o{ SALES_ORDERS : buyer
    SALES_ORDERS ||--|{ SALES_ORDER_LINES : lines
    SALES_ORDERS ||--o{ ORDER_FLAGS : flags
    SALES_ORDERS ||--o{ SALES_ORDERS : "revises (order_ref versions)"
    SALES_ORDERS ||--o{ AUDIT_LOG : "append-only"
```

| Table (proposal) | Key / indexes the engine's access pattern needs | Writer | Reader |
|---|---|---|---|
| `customers` | PK `id`; unique `gstin` (`customer_by_gstin`) | backend | engine (`MasterData`) |
| `customer_sender_emails` | unique lower(`email`) (`customer_by_sender`) | backend | engine |
| `products` | PK `sku`; `active` | backend | engine |
| `product_aliases` | (`customer_id` nullable, `text`); `source` seed\|human | backend (review UI corrections) | engine (`aliases(cid)`) |
| `stock_levels` | PK `sku` | backend (reservation at approval) | engine (`stock`) |
| `emails` | unique `message_id` (cross-restart dedupe) | mail fetcher (not built) | engine via `OrderHistory.by_message_id` (proposal) |
| `sales_orders` | unique `message_id`; unique `ack_message_id`; `order_ref` + version; index (`customer_id`, `customer_po_ref`); status | `ResultSink.save_draft` (NEEDS_REVIEW); backend on approve/reject | engine via `OrderHistory` |
| `sales_order_lines` | (`order`, `line_no`) | same | same |
| `extraction_runs` | FK `message_id` | `ResultSink.save_extraction_run` | audit, eval |
| `pipeline_events` | FK `message_id`, `t` | `ResultSink.emit` | ops dashboards |
| `audit_log` | append-only | backend | auditors |

---

## 7. Status lifecycle

### 7.1 `EmailStatus` (engine-internal; `Engine.statuses()`)

| From | To | Trigger (`runtime/engine.py`) |
|---|---|---|
| (submit) | `DUPLICATE` | Message-ID in `_seen` or `history.by_message_id` (returned only; not in `statuses()`) |
| (submit) | `FAILED` | `clean` or `triage` raised (returned only) |
| (submit) | `QUEUED` | accepted |
| `QUEUED` | `IGNORED` | intent `other` / `inquiry` (no draft) |
| `QUEUED` | `DRAFTED` | gate skipped the LLM, or the LLM is needed but `llm is None` (draft with `llm_failed` BLOCK) |
| `QUEUED` | `PENDING_EXTRACTION` | gate needs the LLM |
| `PENDING_EXTRACTION` | `PENDING_EXTRACTION` | transport error, attempt < 3: re-queued with backoff 5 s, 10 s |
| `PENDING_EXTRACTION` | `EXTRACTED` | LLM answered, or failed 3 times (then an `llm_failed` BLOCK) |
| `EXTRACTED` | `DRAFTED` | finalise in the det pool |
| any non-terminal | `FAILED` | an exception in a worker, including from your ports or sink; traceback in `dead_letters` |

Terminal states: `DRAFTED`, `IGNORED`, `FAILED`, `DUPLICATE`. `RECEIVED` and `PROCESSING` are never set.

### 7.2 `SOStatus` (the draft / order)

| Status | Set by | FE should show | FE should allow |
|---|---|---|---|
| `NEEDS_REVIEW` | engine (every draft) | lines with evidence next to resolution, flags by severity, provisional totals; for revisions, original vs proposed + `revision_changes` | edit lines; resolve flags; approve **only when no BLOCK flag remains open (proposal: enforce in the backend)**; reject |
| `APPROVED` | **backend (not built)** | confirmed order with `order_ref` | (via a new amendment email or a manual amendment) |
| `REJECTED` | **backend (not built)** | read-only, with a reason (proposal) | nothing |
| `CANCELLED` | **backend (not built)**: approving a cancellation revision | read-only | nothing |

Only `NEEDS_REVIEW` is ever written by the engine. The other transitions, and what an approved revision does to the original order ("stored as a new version, old one kept, append-only": `amend.py` docstring), are backend work.

---

## 8. Queues, jobs and ordering

| Aspect | Behaviour (`runtime/engine.py`, `runtime/scheduler.py`) |
|---|---|
| Queues | two in-memory `PriorityScheduler` heaps: **det** (CPU stages) and **LLM**. A dispatcher thread per pool takes the best job only when a worker is free, so `ThreadPoolExecutor`'s FIFO is never used for ordering. |
| Priority | P0 amendment/cancellation, P1 known-sender order, P2 unknown-sender order, P3 non-order (`triage.py`). Lower runs first. |
| Aging | key = `enqueued_at + base_priority × aging_step` (fixed virtual deadline). A job can only be overtaken by jobs that arrived within `base × aging_step` after it, so nothing starves. |
| Fair share | LLM queue only: every `llm_p2_share_every`-th hand-out goes to the best P2 job if one is waiting. Can delay a P0 by one LLM call. |
| Retries | LLM transport errors only. Up to `max_llm_attempts` (3), with backoff `backoff × 2^(n-1)` held in a delayed heap (no sleeping worker). The job keeps its original key. Then the email is drafted with an `llm_failed` BLOCK. |
| Model-side LLM errors | not retried: BLOCK flag (bad JSON, schema, truncation) |
| After the LLM | the job re-enters the det queue (`FINALISE`) with its original key, so it runs ahead of newer work |
| Timeouts | per HTTP call `LLMSettings.timeout_s` (300 s); no overall per-email timeout |
| Ordering guarantees | priority order *within a queue* only. There's no per-customer ordering: two emails from one customer can finish in any order, and an amendment isn't held back behind its original. |
| Durability | **none**. A crash loses queued and in-flight emails (in-memory heaps, `_seen` set). |
| Duplicates | dedupe by Message-ID at `submit`, under a lock. A `FAILED` email's id stays in `_seen`, so it **can't be resubmitted to the same Engine instance**. |
| Stock | **read only; never reserved.** Two drafts can both see the same available stock. Reservation is meant to happen at approval, in the backend (`draft.py` docstring). |
| Concurrency of your code | ports and sink are called from several threads at once |

---

## 9. Business rules the integrator must not break

1. **Money and tax come from master data only.** SKU, product name, unit, unit price, HSN, GST rate → `Product`. Buyer GSTIN and place of supply → `Customer`. Seller GSTIN → `Company`. A price written in the email is only compared (`price_differs_from_list`) and never used (`draft.py` docstring). Don't let a reviewer edit `unit_price`, `gst_rate` or `hsn_sac` on a line (proposal); change the master data instead.
2. **The LLM only reads.** No tools; schema-constrained JSON (`OUTPUT_SCHEMA`) with unknown keys rejected; email text sits inside defused `<email>` delimiters. Don't give the extraction model any tool, master data or write access.
3. **Customer identity:** valid GSTIN → sender address → unresolved. A company **name never links a customer** (`match_customer` docstring), and a GSTIN match from a sender not registered to that customer is a BLOCK. Our own GSTIN in an email is ignored.
4. **Human approval is required.** Every draft is `NEEDS_REVIEW`. BLOCK means "cannot approve until fixed" (`draft.py` docstring). **Enforcement is yours:** nothing in this repo prevents approving a draft with an open BLOCK.
5. **Provenance must survive.** Keep `source_text`, `source_ref`, `description_as_written`, `extracted_by`, `match_method` and `match_confidence` on every line, and `revision_changes[].source_text`. Keep the original email bytes (`RawEmail.raw`) and `CleanEmail.stripped_text` (both in memory only today).
6. **Audit and immutability (proposal from the design doc and the `amend.py` docstring):**
   - The audit log is append-only.
   - An approved order is never edited in place: an amendment produces a new version and the old one is kept.
   - Store `ExtractionRun` records (`prompt_hash`, `raw_output`, `model_digest`).
7. **Linking replies needs `ack_message_id`.** When you send the acknowledgement for an approved order, store its Message-ID on the order and make `OrderHistory.by_message_id` find the order by it. Otherwise amendments can only link through the fallback ("Re:" subject + a known PO number).
8. **Only the IVMS model.** `OllamaClient` refuses `localhost:11434`. Point it at the IVMS tunnel.

---

## 10. Review-UI requirements

Nothing for review exists in this repo. The data is all in `DraftSalesOrder`, and the required actions follow from the ports.

### 10.1 Data the screen needs

| Area | Source |
|---|---|
| header | `customer_id` (+ `Customer`), `customer_po_ref`, `buyer_gstin`, `place_of_supply`, `requested_delivery` (as written), `extraction_path`, `intent`, `created_at` |
| the email | original email (bytes or text: you must store it), plus what was stripped (`CleanEmail.stripped_text`: you must store it) |
| per line | evidence (`source_text`, `source_ref`, `description_as_written`, `extracted_by`) next to resolution (`sku`, `product_name`, `qty`, `unit`, `unit_price`, `match_method`, `match_confidence`), stock (`stock_available`, `shortfall`), tax |
| flags | grouped by severity; **map `Flag.line_index` (0-based) to `lines[line_index]` (whose `line_no` is 1-based)**; `line_index: null` = header-level |
| candidates | `item_unresolved.details.candidates` (SKUs), or call `ProductMatcher.match` |
| new customer | `customer_unresolved.details.name_hint` (customer id) |
| revisions | `revises_order_ref` → `OrderHistory.by_ref` for the current version; show it next to `lines` (proposed) and `revision_changes` |
| LLM lines | `extracted_by == "llm"`: mark visually; `ExtractionRun` for the raw output |

### 10.2 Actions (all proposal: no code exists)

| Action | Must do |
|---|---|
| **Correct a product** | set `sku` + `match_method = "human"`. Re-price and re-cost from master data (`draft.cost_line`); don't take a price from the UI. **Optionally learn an alias:** write `Alias(text=description_as_written, sku, customer_id, source="human")` so `MasterData.aliases(cid)` returns it next time (customer-specific aliases are preferred by `_alias_hit`). Audit-log it. |
| **Correct a quantity / unit** | `draft.to_master_qty` + `cost_line`; keep `source_text`; audit-log old → new |
| **Link a new customer** | only after a GSTIN or contact check; add the sender to `sender_emails` so future emails resolve; audit-log |
| **Resolve a flag** | record who and why (the `Flag` model has no "resolved" field, so you need your own) |
| **Approve** | refuse while any BLOCK is unresolved; set `status = APPROVED`, assign `order_ref`, record `approved_by` / `approved_at`; **reserve stock**; for revisions, store a new version of `revises_order_ref` and keep the old one; make the order visible to `OrderHistory` (`by_ref`, `by_po`, `last_approved`, `by_message_id`). Send the acknowledgement and store `ack_message_id`. Audit-log. |
| **Reject** | `status = REJECTED` + reason; keep `message_id` known to `OrderHistory.by_message_id` (or your dedupe table) so a re-delivery isn't processed again; audit-log |
| **Re-run** | not supported for the same Message-ID within one `Engine` (see section 8); use the synchronous path (4.3) |

There's no sender-template feature (`ExtractedBy.TEMPLATE` is never produced), so nothing to update there.

---

## 11. Suggested MCP tools (proposal)

| Tool | Backed by | Exposure |
|---|---|---|
| `submit_email(mime_bytes)` → status | `parse_eml` + `Engine.submit` | for the **mail-ingest** side only, not for a chat LLM |
| `get_draft(message_id)` | your `sales_orders` store | read-only, OK for an LLM |
| `list_drafts(status, has_block, customer_id)` | your store | read-only |
| `get_email_events(message_id)` | events store | read-only |
| `get_extraction_run(message_id)` | runs store | read-only |
| `search_products(text, customer_id)` → candidates | `ProductMatcher.match` | read-only; *suggests*, never sets |
| `check_gstin(gstin)` | `gstin.is_valid` | read-only |
| `get_stock(sku)` | `StockProvider` | read-only |
| `explain_flags(message_id)` | draft flags | read-only |
| `propose_line_correction(...)` | writes a *suggestion* for a human to accept | write to a suggestions area only |

**Never expose to an LLM:**
- approve / reject / cancel
- set `status`, `order_ref` or `ack_message_id`
- any change to price, GST rate, HSN or master data (products, customers, sender emails)
- alias writes with `source="human"`
- stock reservation
- deleting or editing audit, run or event records
- `PO_ALLOW_LOCAL_OLLAMA` or the LLM URL

The extraction LLM must keep zero tools (`ports.LLMClient` docstring).

---

## 12. Error handling and logging

| Failure | Where caught | Result |
|---|---|---|
| clean/triage exception | `Engine.submit` | returns `FAILED`; `failed` event (`data.stage = "intake"`); `dead_letters` |
| exception in deterministic/finalise, ports or sink | `_det_handler` | `FAILED`; `failed` event with `error`; `dead_letters` (traceback) |
| LLM transport error (raised by `LLMClient.extract`) | `_llm_work` | `llm_end ok=false` + `retry` events; after 3 attempts the draft gets an `llm_failed` BLOCK |
| LLM model-side problem | `llm_extract` guards | BLOCK flag, `ExtractionRun.ok = false`, `error` set; drafted from the deterministic result |
| exception in the LLM worker outside the call (e.g. `save_extraction_run`) | `_llm_handler` | `FAILED`; dead letter |
| `OllamaClient` misconfiguration | constructor | `ValueError` |
| `submit` after `close` | scheduler | `RuntimeError` |

**Logging:** the package doesn't use `logging` (verified: no imports). All observability is through `ResultSink.emit(Event)` and `Engine.dead_letters`. Route events into your log pipeline in your sink.

**Debugging one email end to end:**
```bash
F=data/emails/0034_typos.eml
.venv/bin/python -m po_engine.preprocess $F          # KEPT vs STRIPPED text
.venv/bin/python -m po_engine.triage $F              # priority, intent, reasons
.venv/bin/python -m po_engine.parse.catalogue $F     # items, matches, LEFTOVERs
.venv/bin/python -m po_engine.match --customer=C008 "dev machien"
.venv/bin/python -m po_engine.draft $F               # deterministic draft + gate decision
.venv/bin/python -m po_engine.llm.prompt $F          # exact prompt + token estimate (no call)
.venv/bin/python -m po_engine.llm.extract $F         # mock LLM path + final draft
```
In a run folder, filter `events.jsonl` by `message_id`. `summary.json` has `dead_letters` and `not_terminal`, and both should be empty.

---

## 13. Testing

| What | Command | Covers |
|---|---|---|
| syntax/static | `compileall` + `pyflakes` | every file in `src/` and `tools/` |
| eval | `tools/run_eval.py` | 121 emails, scored on SILENT errors (wrong or missing with no WARN/BLOCK), correct, flagged, held items, flag recall, amendments, customer, PO. Last run: 364 lines, 363 correct, 1 wrong-but-flagged, **0 silent**, 16/16 flags, 14/14 changes, customer and PO 112/112. |
| tamper | `run_eval.py --tamper` | corrupted qty / invented quote / changed price must be caught: 88/88, 88/88, 77/77 |
| mock-LLM stress | `run_eval.py --force-llm --mock-errors 0.5 [--mock-seed N]` | every free-text order through the mock, half with one of 12 mistake kinds; all caught, 0 silent |
| review cases | `tools/review_cases.py` | 43 hand-made regression cases with expected output in its header |
| load | `tools/load_demo.py`, `tools/report.py` | queues, priorities, retries under a burst |

**Not covered:**
- `OllamaClient` against a real server, and real-model quality (everything uses `MockLLMClient`)
- digital PDF tables (no PDF in the dataset)
- real customer emails: the dataset is generated by `tools/gen_dataset.py`

**Adding a case:**
- *Regression check:* add a block to `tools/review_cases.py`. It has helpers that build an email from a body string and print the triage, lines and flags; document the expected output in the header.
- *Eval case:* emails and labels are **generated**. Add it to `tools/gen_dataset.py` (e.g. the hand-written `PARAGRAPHS` list), then regenerate (`gen_dataset.py --out data`). Hand-editing `data/` breaks the reproducibility check in `MANUAL_TESTS.md` A2, and the mock LLM answers from `labels/*.json["extracted"]`.

**Label format** (`data/labels/NNNN.json`; `index.json` is a summary list):

| Key | Content |
|---|---|
| `n`, `file`, `message_id`, `category`, `received_at` | identity |
| `expected_priority`, `expected_intent`, `expected_customer_id` | triage and customer truth |
| `extracted` | the ideal `ExtractedOrder` (also the mock LLM's answer) |
| `expected_lines` | `[{sku, qty, unit}]` in master units |
| `expected_changes`, `revises_order_ref` | amendments, e.g. `[{"action":"change_qty","target_line_no":1,"sku":"KIN-DDR5-16-D","old_qty":"10","new_qty":"100"}]`, `"ORD-0013"` |
| `expected_flags` | codes that must be raised, e.g. `["amendment_old_qty_mismatch"]` |
| `expected_held` | fragments that must stay undecided (not sold, several SKUs, no committed qty) |

---

## 14. Open questions / known gaps

**Contract questions for you (backend):**
1. **Which drafts does `OrderHistory` return?** `by_message_id` is used for dedupe (it should know every processed email) and for reply linking (approved orders by `ack_message_id`). `by_po` drives `duplicate_po`, so should NEEDS_REVIEW and REJECTED drafts count? `last_approved` filters APPROVED itself in the fixture, but the port doesn't say so.
2. **BLOCK enforcement at approval** isn't implemented anywhere.
3. **Stock reservation** isn't implemented. Concurrent drafts see the same stock.
4. **Versioning of approved orders after an amendment** is described only in the `amend.py` docstring. The model has no version field.
5. **Flag resolution:** `Flag` has no resolved/resolver fields.
6. **Who assigns `order_ref` and `ack_message_id`?** The engine never sets them.

**Silent risks in the engine** (reproduced with test emails; no flag is raised):
7. A known customer's email that is only a bare item list (no "please send", no unit like "nos") is triaged `P3 other` → `IGNORED`, with no draft (`triage.py` order-signal regexes).
8. Item lines written after a closing line ("Regards,") are stripped as signature when at most 8 non-empty lines follow that closing line (`preprocess._signature_start`, `SIG_MAX_LINES = 8`). They're kept in `stripped_text` only.

**Behaviour to be aware of:**
9. A line with **no quantity** (`qty: null`) carries only `qty_unverified` **WARN**, not a BLOCK (0104 line 2). Decide whether approval should require a qty.
10. No customer → no place of supply → **all tax fields null** (no GST shown).
11. Revision drafts: unchanged lines are copied verbatim from the original order (`source_text` from the old order, possibly null stock and tax); only changed lines are re-costed.
12. A cancellation sent as a fresh email (not a reply, no "Re:" + known PO) is read as a new order → `item_unresolved` BLOCK.
13. Customer-specific aliases match exact word sequences only: a typo ("dev machien") → `item_unresolved` BLOCK.
14. `FAILED` emails can't be resubmitted to the same `Engine` (the Message-ID stays in `_seen`).
15. No durable queue: a crash loses queued work. `JsonlSink` truncates its files on open.
16. `ExtractionRun` is saved for the LLM path only (its docstring says "any path").
17. The injection detector is a regex tripwire (`triage.INJECTION`). Protection comes from the schema and verification, not detection.
18. The local-Ollama guard checks only `127.0.0.1` / `localhost` / `::1`, not other addresses of the same host.

**Inconsistencies and unused code:**
19. `Flag.line_index` is 0-based; `DraftLine.line_no` is 1-based.
20. Never produced: `EmailStatus.RECEIVED`, `PROCESSING`; `SOStatus.REJECTED`, `CANCELLED`; `ExtractedBy.TEMPLATE`, `HUMAN`; `MatchMethod.SEMANTIC`, `HUMAN`; `FlagCode.ATTRIBUTE_MISMATCH`, `NON_ORDER`.
21. `amend.py` comment says the LLM "may return" `replace_item`, but `OUTPUT_SCHEMA` excludes it. If it appears anyway, it's a BLOCK ("needs a manual edit").
22. `LLMSettings.model = "qwen3:14b"` is a placeholder. `CharEstimate` (chars/3) stands in for a tokenizer. **No real model has been run.**
23. `PO_OLLAMA_URL` has no `.env` or config file; configuration is constructor arguments only.
24. No `TODO`/`FIXME` markers exist in `src/` or `tools/`.

---

## 15. Glossary

| Term | Meaning in this code |
|---|---|
| **PO** | the *customer's* purchase order (number); incoming. Stored as `customer_po_ref` / `customer_po_number`. |
| **SO** | our sales order: `DraftSalesOrder`; `order_ref` (e.g. `ORD-0013`) once approved |
| **Draft** | an SO in `NEEDS_REVIEW` produced by the engine |
| **Revision** | a draft with `revises_order_ref`: proposed new version of an approved SO |
| **Ack** | our acknowledgement email; its Message-ID (`ack_message_id`) links customer replies |
| **SKU** | our product code (`Product.sku`) |
| **Alias** | alternative product text → SKU, global or per customer; `source` seed/human |
| **GSTIN** | 15-char GST registration: 2-digit state code + PAN + entity + `Z` + check character (`gstin.py`) |
| **State code / place of supply** | 2-digit GST state (06 = Haryana). Seller and buyer in the same state → CGST + SGST; otherwise IGST. |
| **HSN / SAC** | tax classification code of goods / services (`Product.hsn`, `DraftLine.hsn_sac`) |
| **CGST / SGST / IGST** | central / state / integrated GST components |
| **ITC** | input tax credit: GST paid on purchases, offset against output GST. Not used in this code (design doc, later phase). |
| **Provisional tax** | tax computed on the draft for display; the invoice (not built) owns final numbers |
| **Master data** | company, customers, products, aliases, stock: read through `MasterData` / `StockProvider` |
| **Triage** | first classification: intent + priority P0–P3 |
| **Gate** | decides whether the deterministic reading suffices or the LLM is needed |
| **Leftover** | item-like text no reader could use |
| **Held item** | a fragment deliberately left without a SKU (not sold, ambiguous, no committed qty) |
| **Provenance** | `source_text` + `source_ref`: where a value came from |
| **Flag** | issue on a draft; severity INFO (context) / WARN (look) / BLOCK (can't approve) |
| **Dead letter** | an email that ended `FAILED` due to an exception; in `Engine.dead_letters` |
| **IVMS** | the separate machine hosting the production Ollama model |
| **Mock LLM** | `MockLLMClient`: replays labelled answers, optionally injecting mistakes; no model |
