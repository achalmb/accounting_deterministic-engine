"""Table parser for attached POs: CSV, XLSX, digital (text) PDF.

Steps:
  1. Read the attachment into rows (CSV with encoding/delimiter sniffing,
     XLSX via openpyxl, PDF tables via pdfplumber).
  2. Find the header row in the first 20 rows: it needs a description column
     and a quantity column (unit and rate are optional).
  3. Read rows below it. "Total" rows are skipped. A blank row does NOT end the
     table (a spacer row would silently lose the items after it): after a gap,
     rows WITH a quantity are still read; rows without one are footer text
     ("Payment: 30 days") and are skipped.
  4. Each row -> ExtractedItem with source_text "description | qty | unit"
     and source_ref (attachment, sheet/page, row number).
  5. Every attachment and every sheet is read; each sheet finds its own header.
     An order-type file that yields nothing becomes a note (WARN on the draft).

Encodings: customer CSVs often have no declared charset. We try UTF-8 (with
BOM), then Windows-1252, then Latin-1 (which never fails).
Scanned (image) PDFs have no text layer and yield nothing; they go to a human.
"""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

from ..match import ProductMatcher
from ..models import Attachment, ExtractedBy, ExtractedItem, SourceKind, SourceRef
from .catalogue import ParsedLine
from .quantity import Status, derive

I = re.IGNORECASE
HEAD_DESC = re.compile(r"desc|particular|material|product|item\s*name|^item$", I)
HEAD_QTY = re.compile(r"^\s*(?:qty|quantity|qnty|quan\.?)\b", I)
HEAD_UOM = re.compile(r"^\s*(?:uom|unit|units|u\.o\.m\.?)\s*$", I)
HEAD_RATE = re.compile(r"rate|price", I)
TOTAL = re.compile(r"\btotal\b", I)
ORDER_FILE = re.compile(r"\.(?:csv|xlsx|xlsm|xls|pdf)$", I)   # files that may hold an order


@dataclass
class TableResult:
    lines: list[ParsedLine]
    leftovers: list[str]
    attachment: str | None = None
    notes: list[str] = field(default_factory=list)      # attachments not read (shown as WARN, no LLM)


def _decode(data: bytes) -> str:
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1", errors="replace")


def _cell(v) -> str:
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v).strip()


def _rows_csv(data: bytes) -> list[tuple[str | None, int | None, list[str]]]:
    text = _decode(data)
    try:
        dialect = csv.Sniffer().sniff(text[:2048], delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    return [(None, None, [c.strip() for c in row]) for row in csv.reader(io.StringIO(text), dialect)]


def _rows_xlsx(data: bytes):
    import openpyxl

    wb = openpyxl.load_workbook(io.BytesIO(data), data_only=True)
    out = []
    for ws in wb.worksheets:
        for row in ws.iter_rows(min_row=1, max_row=ws.max_row, values_only=True):
            out.append((ws.title, None, [_cell(v) for v in row]))
    return out


def _rows_pdf(data: bytes):
    import pdfplumber

    out = []
    with pdfplumber.open(io.BytesIO(data)) as pdf:
        for pno, page in enumerate(pdf.pages, start=1):
            for table in page.extract_tables():
                for row in table:
                    out.append((None, pno, [_cell(v) for v in row]))
    return out


def _to_decimal(s: str) -> Decimal | None:
    try:
        return Decimal(s.replace(",", "")) if s else None
    except InvalidOperation:
        return None


def _find_header(rows) -> tuple[int, dict] | None:
    """Index (within `rows`) and columns of the header row: needs a description and a quantity column."""
    for i, (_, _, cells) in enumerate(rows[:20]):
        desc = next((j for j, c in enumerate(cells) if HEAD_DESC.search(c)), None)
        qty = next((j for j, c in enumerate(cells) if HEAD_QTY.search(c)), None)
        if desc is not None and qty is not None:
            uom = next((j for j, c in enumerate(cells) if HEAD_UOM.match(c)), None)
            rate = next((j for j, c in enumerate(cells) if HEAD_RATE.search(c) and j not in (desc, qty)), None)
            return i, {"desc": desc, "qty": qty, "uom": uom, "rate": rate}
    return None


def parse_table_rows(rows, fname: str, matcher: ProductMatcher, customer_id: str | None) -> TableResult:
    """Each sheet finds its OWN header row (sheets can lay out columns differently; a sheet
    without one, e.g. "Terms", is skipped). PDF pages share one group (sheet None), so a table
    continuing on page 2 uses page 1's header; a header repeated on a new page is skipped.
    Row numbers are 1-based within the sheet (or the whole CSV/PDF), as verify.py counts them."""
    groups: dict[str | None, list[tuple[int, tuple]]] = {}
    for sheet, page, cells in rows:
        g = groups.setdefault(sheet, [])
        g.append((len(g) + 1, (sheet, page, cells)))

    lines, leftovers, notes = [], [], []
    tables_found = 0
    for sheet, numbered in groups.items():
        found = _find_header([r for _, r in numbered])
        if found is None:
            continue
        tables_found += 1
        header_i, cols = found
        after_gap = False
        for k, (row_no, (_, page, cells)) in enumerate(numbered):
            if k <= header_i:
                continue

            def get(key):
                j = cols.get(key)
                return cells[j] if j is not None and j < len(cells) else ""

            desc, qty_s, uom, rate = get("desc"), get("qty"), get("uom"), get("rate")
            if not any(cells):
                after_gap = True
                continue
            if TOTAL.search(" ".join(cells)) or not desc:
                continue
            if HEAD_DESC.search(desc) and HEAD_QTY.search(qty_s):
                continue                      # header repeated on a new page
            if after_gap and not qty_s.strip():
                continue                      # footer text below the table, not an item
            qd = _to_decimal(qty_s)
            status = Status.OK
            if qd is None:
                d = derive(qty_s)
                status = d.status
                qd = d.quantity.value if d.quantity else None
            src = " | ".join([desc, qty_s] + ([uom] if cols["uom"] is not None else []))
            ref = SourceRef(kind=SourceKind.ATTACHMENT, attachment=fname, sheet=sheet, page=page, row=row_no)
            item = ExtractedItem(source_text=src, description_as_written=desc, quantity=qd,
                                 unit_as_written=uom or None, price_as_written=_to_decimal(rate), source_ref=ref)
            m = matcher.match(desc, customer_id)
            lines.append(ParsedLine(item, m, status, ExtractedBy.TABLE))
    if not tables_found:
        notes.append(f"attachment {fname}: no item table found (no header with description + quantity); read it")
    return TableResult(lines, leftovers, fname, notes)


def read_rows(a: Attachment) -> list[tuple[str | None, int | None, list[str]]] | None:
    """(sheet, page, cells) rows of a tabular attachment; None if not tabular or unreadable."""
    name = a.filename.lower()
    try:
        if name.endswith(".csv") or "csv" in a.content_type:
            return _rows_csv(a.data)
        if name.endswith((".xlsx", ".xlsm")):
            return _rows_xlsx(a.data)
        if name.endswith(".pdf"):
            return _rows_pdf(a.data)
    except Exception:          # corrupt/unsupported file: leave it for a human
        return None
    return None


def parse_attachments(attachments: list[Attachment], matcher: ProductMatcher, customer_id: str | None) -> TableResult:
    """EVERY attachment is read (a customer may send two PO files). An order-type file that
    yields no lines (scanned PDF, old .xls, corrupt file, no table) is never dropped silently:
    it becomes a note, which the draft shows as a WARN. Notes do not call the LLM: it cannot
    see attachments either."""
    lines, leftovers, notes, names = [], [], [], []
    for a in attachments:
        if not (ORDER_FILE.search(a.filename) or "csv" in a.content_type.lower()):
            continue                   # logos, signatures, other files
        rows = read_rows(a)
        if not rows:
            what = "could not be read (unsupported, corrupt or scanned)" if rows is None else "has no text (scanned?)"
            notes.append(f"attachment {a.filename} {what}; read it by hand")
            continue
        res = parse_table_rows(rows, a.filename, matcher, customer_id)
        lines += res.lines
        leftovers += res.leftovers
        notes += res.notes
        if res.lines:
            names.append(a.filename)
    return TableResult(lines, leftovers, ", ".join(names) or None, notes)
