# Project brief: Email Order to GST Invoice System

> Context for Claude Code. **Do not start implementing anything yet.** Read this, then reply with (1) your understanding of the project in your own words, (2) any contradictions or gaps you see, and (3) the questions you need answered before work begins. Wait for my go-ahead before you create files or run commands.

---

## 1. What we are building

An application for an Indian business that receives customer orders by email and turns them into **draft sales orders**. A store/stock manager reviews the draft against current stock. If approved, it becomes a confirmed sales order. Later phases add **GST-compliant tax invoices**, a **purchase side** (supplier POs, supplier invoices, Input Tax Credit) and **GST reconciliation**.

Why: purchase orders and invoicing are still done by hand in many firms. That causes errors and leaves room for accounting fraud, especially around GST. The system should make every number traceable: email → sales order → delivery → invoice → tax ledger.

Customers write orders in **free-form text** (formal, one-line, Hinglish, typos, "same as last time"). Sometimes they attach their own PO as PDF or Excel. **We cannot control the format customers use.**

---

## 2. Domain terms you must use correctly

- **Customer's Purchase Order (PO):** what the customer sends us. For us it is *incoming*. We record it; we don't "generate" it.
- **Sales Order (SO):** our internal record of a customer order we've accepted. The email becomes a *draft* SO.
- **Supplier PO:** what *we* send to *our* suppliers to cover a stock shortfall. This is the purchase side, a different entity from the SO.
- **Quotation:** our price offer, sent before a customer orders.
- **Order Acknowledgement:** our reply confirming what we understood from the customer's order.
- **Proforma Invoice:** a pre-supply estimate, often used to collect an advance. It is **not** a tax invoice.
- **Tax Invoice:** the legal demand for payment under GST (CGST Rules, Rule 46). Sequentially numbered, never deleted.
- **3-way match:** PO ↔ delivery ↔ invoice must agree before payment.

### GST essentials
- **Output GST:** tax we charge customers on sales invoices.
- **Input Tax Credit (ITC):** GST we paid suppliers. It can be offset against output GST, so it is *not* a cost (except blocked credits).
- **Net GST payable = Output GST − eligible ITC.** Sales invoices alone give only output GST.
- **Intra-state** sale → CGST + SGST (rate split in half). **Inter-state** → IGST. Decided by place of supply against the supplier's state.
- ITC is eligible only if the supplier has filed (it appears in **GSTR-2B**). Some ITC is **blocked** by law.
- Returns: **GSTR-1** (outward supplies), **GSTR-3B** (summary + payment), **GSTR-2B** (auto-drafted inward credit), **GSTR-9/9C** (annual).
- GSTIN is 15 characters with a checksum.

### Fraud the system must make visible
An accountant tells the owner GST on purchases "can't be claimed", collects full output GST in cash "for tax", claims the ITC on the portal anyway, pays only the net, and keeps the difference. Other patterns: fake vendors, gaps in the invoice series, diverted payments. Defence: compute net payable in the system, record every challan payment, and reconcile **computed payable vs challan vs bank outflow**. The UI must never show "Output GST" labelled as "GST payable".

---

## 3. Phases

1. **Phase 1 (current focus): Email → Draft Sales Order → Review → Confirmed SO**, with stock check and shortfall detection.
2. **Phase 2:** Tax invoice generation (Rule 46 fields, CGST/SGST/IGST, sequential numbering, cancellations not deletions).
3. **Phase 3:** Purchase side: supplier PO for shortfall, goods received, supplier invoice capture, ITC ledger (eligible / blocked / not-in-2B).
4. **Phase 4:** Net payable computation, challan/payment records, GSTR-2B import and match, GSTR-1 data export, owner dashboard.
5. **Later:** e-invoicing (IRN/QR via IRP/GSP), e-way bills, credit/debit notes, RCM, ITC reversal rules.

**Phase 1 must be designed for phases 2–4.** Store tax per line, place of supply and both GSTINs, immutable document numbers, ledger-style entries, and placeholder supplier / purchase-invoice entities, so later phases need no migration or backfill.

---

## 4. Architecture principles (non-negotiable)

1. **Deterministic-first, LLM as fallback.** Most emails should be resolved by deterministic parsers. The LLM runs only on what's left over.
2. **The LLM only reads; it is never trusted.** It converts text into a candidate JSON (`ExtractedOrder`). It never decides SKU, price, GST rate, tax or approval.
3. **Every LLM-extracted item carries `source_text`.** If that text isn't found in the cleaned email, reject or flag the line.
4. **SKU, price, HSN/SAC and GST rate come only from master data.** A price written in the email is recorded and flagged if it differs, never used directly.
5. **The email is untrusted input** (prompt injection). The LLM has no tools and outputs only schema-constrained JSON.
6. **Human approval is mandatory** in phase 1. Nothing is auto-approved.
7. **Append-only audit trail.** Every state change and every human edit is logged (who, when, before, after). No hard deletes of business documents.
8. **Provenance per line:** `extracted_by: parser | template | llm | human`.
9. **Local LLM only** (Ollama). Order and price data must not leave the premises.
10. **LLM calls are asynchronous** (job queue/worker). CPU inference is slow, so nothing user-facing blocks on it.

---

## 5. Phase 1 pipeline

```
1. Ingest        IMAP/Gmail/Graph poll → dedupe by Message-ID → store raw email + attachments (status RECEIVED)
2. Pre-process   HTML→text, strip quoted replies/signatures/disclaimers, identify customer from sender
3. Route         a) structured attachment (xlsx/csv/pdf table) → table parser
                 b) known sender with saved template → template parser
                 c) free text → catalogue-driven parser:
                    - alias/SKU match against product catalogue (exact, then fuzzy e.g. rapidfuzz)
                    - quantity + unit regex near each match; word numbers ("dozen"=12)
                    - regex for PO number, GSTIN (+checksum); dateparser for dates
                    - "same as last time"/"repeat order" → copy last approved order
4. Confidence    all lines resolved and no leftover item-like text → skip LLM
   gate          else → LLM extraction on the email (status PENDING_EXTRACTION → EXTRACTED)
5. Verify        Pydantic schema validation; source_text must exist in email; qty > 0
6. Match         customer: GSTIN → sender email → fuzzy name → unresolved
                 items: SKU → alias → fuzzy (threshold) → unresolved
                 price: from price list; email price only flagged
7. Draft SO      status NEEDS_REVIEW, with flags list and per-line provenance/confidence
8. Stock check   available / reserved / shortfall per line (shortfall recorded for future supplier PO)
9. Review UI     original email (source_text highlighted) beside editable draft; approve / correct / reject
                 corrections → new aliases (per customer) and sender templates
10. Acknowledge  order acknowledgement email to customer listing what was understood
11. Confirmed SO status APPROVED; stock reserved
```

Both the deterministic paths and the LLM path produce the **same `ExtractedOrder` structure**, so everything downstream doesn't depend on which path ran.

---

## 6. Schemas (starting point, refine with me)

**ExtractedOrder** (literal, "as written"):
```json
{
  "customer_name": "string|null",
  "customer_gstin": "string|null",
  "customer_po_number": "string|null",
  "requested_delivery": "string|null",
  "items": [
    {
      "description_as_written": "string",
      "quantity": "number|null",
      "unit_as_written": "string|null",
      "price_as_written": "number|null",
      "source_text": "string"
    }
  ],
  "notes": "string|null"
}
```

**DraftSalesOrder** (resolved):
```json
{
  "customer_id": "string|null",
  "customer_po_ref": "string|null",
  "email_id": "string",
  "lines": [
    {
      "sku": "string|null",
      "qty": "number",
      "unit_price": "number",
      "hsn_sac": "string",
      "gst_rate": "number",
      "match_method": "sku|alias|fuzzy|human",
      "match_confidence": "number",
      "extracted_by": "parser|template|llm|human",
      "source_text": "string",
      "stock_available": "number",
      "shortfall": "number"
    }
  ],
  "place_of_supply": "string|null",
  "status": "RECEIVED|PENDING_EXTRACTION|EXTRACTED|NEEDS_REVIEW|APPROVED|REJECTED",
  "flags": ["string"]
}
```

---

## 7. Data model requirements

**Master data:** customers (id, name, GSTIN, state, billing/shipping address, known sender emails), products (SKU, name, unit, HSN/SAC, GST rate, price), product aliases (global and per customer), suppliers (placeholder in phase 1), sender templates.

**Transactional:** emails (raw, cleaned, Message-ID, attachments), extraction runs (path, prompt, raw LLM output, model version, latency), draft/confirmed sales orders and lines, stock movements (inward with optional supplier and supplier-invoice fields, reservation, outward), audit log (append-only).

**Phase-2+ readiness:** tax stored per line (taxable value, rate, CGST, SGST, IGST); a ledger table where business events create entries (output GST, later ITC, payments); immutable document numbers with a status (cancelled ≠ deleted).

---

## 8. Quality and evaluation

- A labelled sample set of 20–50 real (anonymised) order emails with hand-written correct outputs.
- An eval script that runs the pipeline on the set and reports **field-level accuracy** (customer, each SKU, each quantity, PO ref), **per path** (parser / template / llm), plus the **LLM fallback rate**.
- Target: zero *silent* errors. A wrong field is acceptable only if it was flagged for review.
- Re-run the eval before any parser, prompt or model change. Pin model versions.

---

## 9. Environment and constraints

- Developer machine: Ubuntu Linux, VS Code, NVIDIA Quadro T2000 Max-Q (4 GB VRAM), 32 GB RAM.
- An Ollama setup already exists in the organisation, and the developer has run Qwen3-Coder-30B-A3B on CPU. For extraction, **evaluate smaller instruct models first**: extraction is a narrow task, and CPU latency matters.
- Use Ollama structured outputs (JSON schema passed as `format`), temperature 0.

### Open decisions (ask me; don't assume)
- Language/framework (leaning Python + FastAPI + Pydantic)
- Database (Postgres preferred for transactional/ledger integrity; I have also used MongoDB)
- Mailbox type (IMAP vs Gmail API vs Microsoft Graph)
- Review UI technology
- Queue/worker mechanism for LLM jobs
- Which extraction model

---

## 10. Working agreement

- **Explain the concept before implementing it.** Derive from first principles and tie it to this system, not generic examples.
- Teach and build in **dependency order**, with explicit tiers: *need to know / nice to know / learn later*.
- Give an **orientation and inventory** of what a step contains before diving in.
- **Give complete file contents**, not partial patches. **Ask for the current contents of a file before changing it**, because I edit files by hand between sessions.
- End each step with a short **self-check question** that I answer before moving on.
- I'm terse and will say "next" or "continue". Avoid busywork and theory that isn't tied to this project.
- Don't make architecture decisions silently. Propose, give the trade-off, and wait for my choice.

**Your first reply:** summarise your understanding, list gaps or contradictions, and ask your questions. No code yet.
