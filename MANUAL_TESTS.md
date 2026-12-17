# Manual tests

Run these from the project root (`/home/achal/Documents/PO system`). None of them uses a model or contacts Ollama. The LLM is always the mock.

Each check gives the command, what to look at, and the expected result. The numbers are for the dataset with seed 42 (121 emails).

## A. Build health

**A1. Syntax**
```bash
.venv/bin/python -m compileall -q src tools && .venv/bin/python -m pyflakes src tools && echo SYNTAX-OK
```
Expect `SYNTAX-OK` and nothing else.

**A2. Dataset is reproducible**
```bash
rm -rf /tmp/po-data-check && .venv/bin/python tools/gen_dataset.py --out /tmp/po-data-check > /dev/null \
  && diff -r data /tmp/po-data-check && echo SAME
```
Expect `SAME`: regenerating gives the identical 121 emails, labels and fixtures.

## B. Single components

**B1. Quantity grammar**
```bash
.venv/bin/python -m po_engine.parse.quantity "Dell Latitude 5440 i5 16 GB 512 GB - 10 nos"
.venv/bin/python -m po_engine.parse.quantity "HP Pro Tower 400 G9 i5 16GB 512GB - 400"
.venv/bin/python -m po_engine.parse.quantity "around twenty i5 Latitude laptops"
.venv/bin/python -m po_engine.parse.quantity "Latitude 5440 - 10 nos" --qty 20
```
Expect, in order:
1. quantity 10 (5440, 16 and 512 excluded)
2. quantity 400 (the first 400 is the model, the second the quantity)
3. ambiguous, "approximate quantity"
4. mismatch, text says 10

**B2. GSTIN and fields**
```bash
.venv/bin/python -m po_engine.gstin
.venv/bin/python -m po_engine.parse.fields
```
Expect:
- `06EXDCG8935C1ZA: valid` and `06EXDCG8935C1ZB: INVALID`
- PO `4500012345`, the GSTIN as valid, delivery 2026-12-20

**B3. Product matcher**
```bash
.venv/bin/python -m po_engine.match "Latitude 5440 i5 16GB 512GB"
.venv/bin/python -m po_engine.match "TP-Link 24 port switch"
```
Expect:
- `resolved sku=LAT5440-I5-16-512`
- `ambiguous sku=None` with TL-SG1024D and TL-SG3428 as candidates

**B4. Triage on all emails**
```bash
.venv/bin/python -m po_engine.triage data/emails --labels data/labels | tail -1
```
Expect `priority+intent correct: 121/121`.

## C. One email end to end

**C1. Paragraph order → draft (parser path)**
```bash
.venv/bin/python -m po_engine.draft data/emails/0101_paragraph_order.eml
```
Expect `gate: skip LLM` and two lines, LAT5440-I5-16-512 ×10 and TL-SG1024D ×5, with no WARN/BLOCK.

**C2. Items we don't sell**
```bash
.venv/bin/python -m po_engine.draft data/emails/0117_unknown_items.eml
```
Expect:
- the Latitude ×10 with a SKU
- "laptop bags" and "wireless mice" either as lines **without** a SKU and with BLOCK item_unresolved, or as leftover WARNs
- never with a SKU

**C3. The LLM path with the mock, and a forced mistake**
```bash
.venv/bin/python -m po_engine.llm.extract data/emails/0003_multi_item_sentence.eml --error qty
.venv/bin/python -m po_engine.llm.extract data/emails/0003_multi_item_sentence.eml --error input_truncated
```
Expect:
- first: BLOCK qty_mismatch on the changed line
- second: BLOCK llm_input_truncated ("the email was probably cut")

**C5. A long email read in parts**
```bash
.venv/bin/python -m po_engine.llm.prompt data/emails/0121_long_order.eml | tail -2
.venv/bin/python -m po_engine.llm.extract data/emails/0121_long_order.eml
```
Expect:
- first: `TOO LONG for one call` and `-> read in 2 parts (split between lines)`
- second: INFO llm_chunked "read in 2 parts" and 46 lines, all with a SKU

**C4. The prompt the model would see (no model call)**
```bash
.venv/bin/python -m po_engine.llm.prompt data/emails/0101_paragraph_order.eml
```
Expect the email between `<email>` and `</email>`, plus a token estimate well below the budget.

## D. Review cases (each one prints its own result)

**D1.**
```bash
.venv/bin/python tools/review_cases.py
```
Compare with the header of `tools/review_cases.py`. The newest cases:
- **33:** both lines ×5 + two WARN qty_shared
- **34:** ×10 and ×5, no qty_shared
- **35:** no qty_shared, quantities flagged
- **36:** HP400G9-I5-16-512 ×400
- **37a/b:** customer None + BLOCK "new customer"; 37b also "resembles C001"
- **38:** lines without a SKU show `method=none conf=0.0`
- **39:** BLOCK llm_input_truncated
- **40:** ports 11434 refused, no URL refused, 11435 accepted
- **41:** 2 model calls, 46 lines, all with SKU and qty, INFO llm_chunked
- **42:** WARN item_not_covered for each dropped item
- **43:** BLOCK prompt_too_long ("one line alone is longer than the context")

## E. Whole dataset

**E1. Eval**
```bash
.venv/bin/python tools/run_eval.py
```
Expect:
- `SILENT errors: 0`
- `items held for a human ... 23/23, SILENT 0`
- `flag recall: 16/16`
- `amendments: ... correct 14`
- `customer: 112/112   PO number: 112/112`

**E2. Tamper (a lying extractor)**
```bash
.venv/bin/python tools/run_eval.py --tamper | tail -4
```
Expect qty 88/88, invent 88/88, price 77/77, and no `HOLE` lines.

**E3. Stress test of the mock LLM (60% wrong answers), seeds 1–10**
```bash
for s in 1 2 3 4 5 6 7 8 9 10; do
  .venv/bin/python tools/run_eval.py --force-llm --mock-errors 0.6 --mock-seed $s \
    | grep -E "SILENT errors|HOLE"; done
```
Expect `SILENT errors: 0` ten times and no `HOLE` lines.

**E4. Mock LLM with no mistakes: no new false alarms**
```bash
.venv/bin/python tools/run_eval.py --force-llm --mock-errors 0 | grep -E "SILENT|review rate"
```
Expect `SILENT errors: 0`.

## F. Load demo (priority queue + thread pools)

**F1. Burst: all emails at once**
```bash
.venv/bin/python tools/load_demo.py --out runs/manual-burst && .venv/bin/python tools/report.py runs/manual-burst
```
Expect:
- `finished=True` for both schedulers
- `terminal 121/121`
- `same drafts under both schedulers: yes`

Open `runs/manual-burst/report.html`: P0 p95 is lower under priority than under fifo.

**F2. Spread: emails through the day**
```bash
.venv/bin/python tools/load_demo.py --arrivals spread --out runs/manual-spread \
  && .venv/bin/python tools/report.py runs/manual-spread
```
Takes about 2 minutes. Expect:
- `terminal 121/121`
- same drafts under both schedulers
- every priority's p95 far below the burst run's

**F3. Fair share for P2 (new customers' orders) in a burst**
```bash
.venv/bin/python tools/load_demo.py --scheduler priority --p2-share-every 0 --out runs/manual-share0 | grep -E "P[0-3]:|fair"
.venv/bin/python tools/load_demo.py --scheduler priority --out runs/manual-share4 | grep -E "P[0-3]:|fair"
```
Expect:
- P2 p95 drops sharply with the share (measured: 348 s without it, 35 s with it)
- P1 p95 changes only a little (390 s → 403 s)
- the second run shows `fair-share picks` ≥ 1

**F4. Where the time goes**

Open `runs/manual-burst/report.html`, section **4b**. The bar for P1 and P2 is mostly orange (waiting for the LLM) and blue (LLM call), and the CPU (green) is a sliver. The table under it gives mean and p95 per stage.

## G. Safety (must hold before any real-model run)

**G1. The local Ollama can't be used by accident**
```bash
.venv/bin/python -c "import sys; sys.path.insert(0,'src'); from po_engine.llm.clients import OllamaClient as O; O('http://127.0.0.1:11434')"
```
Expect `ValueError: ... is the LOCAL Ollama on this machine, not IVMS; refusing`. Nothing is sent to it.
