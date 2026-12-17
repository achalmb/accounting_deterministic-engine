#!/usr/bin/env python3
"""Manual check: the 7 cases found in the code review (2026-12-16). Run from the project root:
    .venv/bin/python tools/review_cases.py
Expected: every case shows the right lines or a flag; none says IGNORED.
  1, 2  two lines (attachment row + body item / row after a blank row)
  3, 7  WARN intent_uncertain     4  BLOCK conflicting_values
  5     BLOCK qty_mismatch        6  WARN leftover_text
Second round (smaller issues):
  8   retry: while email A waits out its backoff, the LLM worker serves other emails
  9   coverage: a fragment quote ("TP-Link") no longer covers a whole line
  10  our own GSTIN is never taken as the buyer's (regex path and LLM path)
  11  an amendment that adds a weakly matched product gets WARN low_match_confidence
  12  every attachment + every sheet read; unreadable order files get a WARN note
Paragraph orders (product-anchored parser):
  13  two sentences -> LAT5440-I5-16-512 x10, TL-SG1024D x5
  14  "with 16GB RAM and 512GB SSD" stays ONE laptop item x10; TP-Link x5 and Cisco x2 flagged (ambiguous product)
  15  quantity after the product -> Latitude x10 ("quantity ten"), switch x3 ("3 of them", flagged product)
  16  "around twenty" -> quantity NOT read (flagged); "a couple of" ProBook -> no quantity (flagged)
  17  "Latitude, 10, TP-Link switch" -> neither gets 10; "10" is a leftover (WARN)
  18  specs split by commas -> ONE item LAT5440-I5-16-512 x10
  19  price in prose -> Kingston RAM 2 dozen (= 24), PRICE_DIFFERS WARN
  20  model number in prose -> x15, not 5440
  21  "10 office chairs" -> leftover WARN; the laptop is read x10
  22  ordinary list -> unchanged (two items)
Items we do not stock (23-32): every unknown item is flagged and gets NO SKU; known items read:
  23-27  only unknown items (list, prose, "x" marker, known brand + unknown product, bare list line)
  28-32  mixed with known items (list, prose, ambiguous + unknown, near-miss model 7440, ink cartridge)
  each prints "check '<item>': flagged=yes  given a SKU=no"
Open-items round (2026-12-16):
  33  "Latitude ... and TP-Link ..., 5 each" -> both x5, WARN qty_shared on both lines
  34  "Latitude ... 10 nos and TP-Link ..., 5 each" -> Latitude x10, switch x5, NO qty_shared
  35  "... at Rs 5000 each" -> a price, not a shared quantity: no qty_shared, quantities not read (flagged)
  36  "HP Pro Tower 400 G9 i5 16GB 512GB - 400" -> HP400G9-I5-16-512 x400 (model number AS the quantity)
  37  unknown sender whose signature names an existing customer -> NO customer, BLOCK customer_unresolved
      "new customer ..."; on the LLM path (which reads the company name) also "... resembles C001 ..."
  38  lines without a SKU show match method 'none' and confidence 0 (not 'fuzzy 0.95')
  39  mock LLM whose prompt was cut at the context limit -> BLOCK llm_input_truncated
  40  OllamaClient refuses the LOCAL Ollama port 11434 and requires a URL (nothing is contacted)
Long emails (item 22):
  41  0121 (46 items) through the mock LLM -> INFO llm_chunked "read in 2 parts", all 46 lines with SKU + qty
  42  same, mock drops an item in one part -> WARN item_not_covered (the drop is caught across parts)
  43  one 9,000-character line -> BLOCK prompt_too_long (cannot be split between lines)
Uses fixtures and in-memory emails only; no model.
"""
import sys
from email.message import EmailMessage
from decimal import Decimal

sys.path.insert(0, "src")
from po_engine.fixtures import FixtureStore
from po_engine.preprocess import clean
from po_engine.sources import parse_eml
from po_engine.stages import deterministic, finalise
from po_engine.triage import triage
from po_engine.models import ExtractedOrder, ExtractedItem, ExtractedChange, Severity

store = FixtureStore("data/fixtures")


def eml(body, subject="Order", sender="purchase@gurugramtech.example", attach=None, in_reply_to=None, mid="<t@x>"):
    m = EmailMessage()
    m["From"], m["To"], m["Subject"], m["Message-ID"] = sender, "sales@javisystems.example", subject, mid
    m["Date"] = "Tue, 15 Dec 2026 10:00:00 +0530"
    if in_reply_to:
        m["In-Reply-To"] = in_reply_to
    m.set_content(body)
    if attach:
        name, data = attach
        m.add_attachment(data, maintype="text", subtype="csv", filename=name)
    return parse_eml(m.as_bytes())


def run(raw, llm_order=None):
    c = clean(raw)
    tri = triage(c, store, store)
    det = deterministic(c, tri, store, store, raw.date)
    if tri.intent.value in ("other", "inquiry"):
        return tri, det, None
    d = finalise(c, tri, det, store, store, store, llm_order=llm_order)
    return tri, det, d


def show(title, tri, det, d):
    print(f"\n=== {title}")
    print(f"triage P{int(tri.priority)} {tri.intent.value}; path {det.path and det.path.value}; "
          f"gate {'skip' if det.gate.skip_llm else 'LLM'} {det.gate.reasons}")
    if d is None:
        print("  -> IGNORED (no draft, nobody reviews it)")
        return
    print(f"  customer {d.customer_id}  lines: {[(l.sku, str(l.qty)) for l in d.lines]}")
    for f in d.flags:
        if f.severity != Severity.INFO:
            print(f"  FLAG {f.severity.value} {f.code.value}: {f.message[:170]}")


# 1. table attachment + an extra item in the body
csv = b"Description,Qty,UOM\nDell Latitude 5440 i5 16GB 512GB,10,nos\n"
show("1 attachment + body item", *run(eml("Please find our PO attached.\nAlso send 5 TP-Link TL-SG1024D switches.",
                                          attach=("po.csv", csv))))

# 2. blank spacer row inside the table
csv2 = b"Description,Qty,UOM\nDell Latitude 5440 i5 16GB 512GB,10,nos\n,,\nTP-Link TL-SG1024D,5,nos\n"
show("2 blank row in table", *run(eml("PO attached.", attach=("po.csv", csv2))))

# 3. reply in an acknowledged thread that places a NEW order
show("3 new order as reply to our ack", *run(eml("Thanks. Please send 10 more TP-Link TL-SG1024D switches.",
                                                 subject="Re: Order Acknowledgement ORD-0001",
                                                 in_reply_to="<ack-ORD-0001@javisystems.example>")))

# 4. unknown sender quoting a known customer's GSTIN
show("4 unknown sender + C001 GSTIN", *run(eml("Please send 10 TP-Link TL-SG1024D.\nGSTIN 06EXDCG8935C1ZA",
                                               sender="someone@freemail.example")))

# 5. LLM quotes the product but not the number, and invents a quantity
raw5 = eml("Please send Dell Latitude 5440 i5 16GB 512GB - 10 nos")
lo = ExtractedOrder(items=[ExtractedItem(source_text="Dell Latitude 5440 i5 16GB 512GB",
                                         description_as_written="Dell Latitude 5440 i5 16GB 512GB",
                                         quantity=Decimal(100))])
show("5 LLM qty not written in its quote", *run(raw5, lo))

# 6. amendment where the LLM puts a new item under items[] instead of changes[]
raw6 = eml("Please make it 50 instead of 40 for the Latitude.\nAlso please send 3 TP-Link TL-SG1024D.",
           subject="Re: Order Acknowledgement ORD-0001", in_reply_to="<ack-ORD-0001@javisystems.example>")
lo6 = ExtractedOrder(intent="amendment",
                     changes=[ExtractedChange(source_text="Please make it 50 instead of 40 for the Latitude",
                                              action="change_qty", target_as_written="Latitude",
                                              old_qty_as_written=40, new_qty_as_written=50)],
                     items=[ExtractedItem(source_text="Also please send 3 TP-Link TL-SG1024D",
                                          description_as_written="TP-Link TL-SG1024D", quantity=3)])
show("6 amendment, LLM item in items[]", *run(raw6, lo6))

# 7. price question that also orders
show("7 order phrased as a question", *run(eml("Can you supply 10 TP-Link TL-SG1024D switches? What is the price?")))


# ---------------------------------------------------------------- second round
import io  # noqa: E402

import openpyxl  # noqa: E402

from po_engine.llm.clients import MockLLMClient  # noqa: E402
from po_engine.runtime.engine import Engine, EngineConfig  # noqa: E402
from po_engine.runtime.sinks import MemorySink  # noqa: E402
from po_engine.verify import uncovered  # noqa: E402

# 8. retry backoff no longer blocks the LLM worker
class FlakyOnce(MockLLMClient):
    """First call for the FIRST email it sees fails; everything else answers normally."""
    first = None

    def extract(self, prompt, schema):
        if self.first is None:
            self.first = prompt
            raise ConnectionError("mock: connection reset")
        return super().extract(prompt, schema)


print("\n=== 8 retry backoff")
from pathlib import Path  # noqa: E402
sink = MemorySink()
eng = Engine(store, store, store, FlakyOnce.from_dataset("data"), sink,
             EngineConfig(time_scale=0.01, force_llm_share=1.0, backoff=20.0))
for f in sorted(Path("data/emails").glob("*.eml"))[:6]:
    eng.submit(parse_eml(f.read_bytes()))
eng.wait_idle(timeout=60)
eng.close()
seq = [(e.kind.value, e.message_id[1:5], e.data.get("attempt")) for e in sink.events
       if e.kind.value in ("llm_start", "retry")]
print("  LLM worker order:", seq)
retry_i = next(i for i, x in enumerate(seq) if x[0] == "retry")
failed_id = seq[retry_i][1]
second = next(i for i, x in enumerate(seq) if x[1] == failed_id and x[2] == 2)
print(f"  other emails served during the backoff: {second - retry_i - 1}; "
      f"all terminal: {all(st.value in ('DRAFTED', 'IGNORED') for st in eng.statuses().values())}")

# 9. coverage: a fragment quote does not cover a whole line
print("\n=== 9 coverage of dropped items")
frag = ExtractedOrder(items=[ExtractedItem(source_text="TP-Link", description_as_written="TP-Link", quantity=None)])
part = ExtractedOrder(items=[ExtractedItem(source_text="TP-Link TL-SG1024D x 5", description_as_written="x",
                                           quantity=5)])
print("  quote 'TP-Link' vs line 'TP-Link TL-SG1024D x 5 nos' -> uncovered:",
      uncovered(["TP-Link TL-SG1024D x 5 nos"], frag))
print("  quote 'TP-Link TL-SG1024D x 5' vs the same line     -> uncovered:",
      uncovered(["TP-Link TL-SG1024D x 5 nos"], part))

# 10. our own GSTIN
print("\n=== 10 our own GSTIN (06UDACJ4506H1Z6)")
raw10 = eml("Please send 10 TP-Link TL-SG1024D.\n\nOn Mon, Javi Systems wrote:\n> GSTIN 06UDACJ4506H1Z6",
            sender="newbuyer@freemail.example")
tri, det, d = run(raw10)
print(f"  regex path: customer_gstin read = {det.order.customer_gstin}, buyer_gstin = {d.buyer_gstin}")
lo10 = ExtractedOrder(customer_gstin="06UDACJ4506H1Z6",
                      items=[ExtractedItem(source_text="Please send 10 TP-Link TL-SG1024D",
                                           description_as_written="TP-Link TL-SG1024D", quantity=10)])
tri, det, d = run(raw10, lo10)
print(f"  LLM path:   buyer_gstin = {d.buyer_gstin}; "
      f"{[f.message for f in d.flags if 'our own' in f.message]}")

# 11. amendment adds a weakly matched product
show("11 amendment adds a weak match", *run(eml("Please add 2 TP-Link managed switch box.",
                                                subject="Re: Order Acknowledgement ORD-0001",
                                                in_reply_to="<ack-ORD-0001@javisystems.example>")))


# 12. attachments
def eml_files(body, files, sender="purchase@gurugramtech.example"):
    m = EmailMessage()
    m["From"], m["To"], m["Subject"], m["Message-ID"] = sender, "sales@javisystems.example", "PO", "<t12@x>"
    m["Date"] = "Tue, 15 Dec 2026 10:00:00 +0530"
    m.set_content(body)
    for name, data in files:
        m.add_attachment(data, maintype="application", subtype="octet-stream", filename=name)
    return parse_eml(m.as_bytes())


wb = openpyxl.Workbook()
ws1 = wb.active
ws1.title = "Laptops"
ws1.append(["Sr", "Description", "Qty", "UOM"])
ws1.append([1, "Dell Latitude 5440 i5 16GB 512GB", 10, "nos"])
ws2 = wb.create_sheet("Network")
ws2.append(["Qty", "Item name", "Remarks"])                  # different column order
ws2.append([5, "TP-Link TL-SG1024D", "urgent"])
buf = io.BytesIO()
wb.save(buf)
files = [("laptops.xlsx", buf.getvalue()),
         ("extra.csv", b"Description,Qty\nTP-Link TL-SG3428,2\n"),
         ("scan.pdf", b"%PDF-1.4 not really a pdf"),
         ("old.xls", b"\xd0\xcf\x11\xe0 legacy excel"),
         ("logo.png", b"\x89PNG")]
show("12 two sheets + second file + unreadable files", *run(eml_files("PO attached.", files)))


# ---------------------------------------------------------------- paragraph orders (13-22)
from po_engine.draft import needs_attention  # noqa: E402

P = "purchase@gurugramtech.example"
show("13 two sentences", *run(eml(
    "Hi, please send 10 Dell Latitude 5440 i5 16GB 512GB laptops. We also need 5 TP-Link TL-SG1024D switches "
    "for the new branch. Thanks.", mid="<p13@x>")))
show("14 specs joined by 'and'", *run(eml(
    "We would like to order 10 Latitude 5440 i5 laptops with 16GB RAM and 512GB SSD, 5 TP-Link 24 port switches "
    "and 2 Cisco routers.", mid="<p14@x>")))
show("15 quantity after the product", *run(eml(
    "For the new lab we need Dell Latitude 5440 i5 16GB 512GB, quantity ten, and the 24 port TP-Link switch, "
    "3 of them.", mid="<p15@x>")))
show("16 vague quantities", *run(eml(
    "Please arrange around twenty i5 Latitude laptops (16 gig ram, 512 ssd). Also a couple of HP ProBook 440 i5 too.",
    mid="<p16@x>")))
show("17 contested quantity", *run(eml(
    "Please send Dell Latitude 5440 i5 16GB 512GB, 10, TP-Link TL-SG1024D.", mid="<p17@x>")))
show("18 specs split by commas", *run(eml(
    "Please send:\nLatitude 5440 i5, 16GB RAM, 512GB SSD - 10 nos", mid="<p18@x>")))
show("19 price in prose", *run(eml(
    "Please send 2 dozen Kingston 16 GB DDR4 laptop RAM at Rs 3100 each.", mid="<p19@x>")))
show("20 model number in prose", *run(eml(
    "Hi, we need the 5440 Latitude i5 16GB 512GB ones, 15 of them.", mid="<p20@x>")))
show("21 known item + office chairs", *run(eml(
    "Please send 10 Dell Latitude 5440 i5 16GB 512GB. We also need 10 office chairs.", mid="<p21@x>")))
show("22 ordinary list", *run(eml(
    "Please send:\n1. Dell Latitude 5440 i5 16GB 512GB - 10 nos\n2. TP-Link TL-SG1024D - 5 nos", mid="<p22@x>")))


# ---------------------------------------------------------------- items we do not stock (23-32)
def unknown(title, body, names, mid):
    tri, det, d = run(eml(body, mid=mid))
    show(title, tri, det, d)
    for n in names:
        if d is None:
            print(f"  check '{n}': EMAIL IGNORED")
            continue
        in_flag = any(n.lower() in f.message.lower() for f in d.flags if f.severity != Severity.INFO)
        on_line = [i for i, ln in enumerate(d.lines) if n.lower() in ln.source_text.lower()]
        flagged = in_flag or any(needs_attention(d.flags, i) for i in on_line)
        sku = any(d.lines[i].sku for i in on_line)
        print(f"  check '{n}': flagged={'yes' if flagged else 'NO'}  given a SKU={'YES' if sku else 'no'}")


unknown("23 only unknown: list with units",
        "Please supply:\n1. Logitech MK270 keyboard mouse combo - 20 nos\n2. Office chair - 10 nos",
        ["Logitech MK270", "Office chair"], "<u23@x>")
unknown("24 only unknown: prose", "We need 15 office chairs and 4 whiteboards for the new lab.",
        ["office chairs", "whiteboards"], "<u24@x>")
unknown("25 only unknown: x marker", "Please send: Epson L3250 printer x 3, A4 paper x 50",
        ["Epson L3250", "A4 paper"], "<u25@x>")
unknown("26 only unknown: known brands, unknown products",
        "Please send 5 Dell P2422H monitors and 2 HP LaserJet printers.",
        ["P2422H", "LaserJet"], "<u26@x>")
unknown("27 only unknown: bare list line", "Please supply:\nLogitech M235 wireless mouse - 25",
        ["M235"], "<u27@x>")
unknown("28 mixed: list",
        "Please supply:\n1. Dell Latitude 5440 i5 16GB 512GB - 10 nos\n2. Logitech MK270 combo - 10 nos\n"
        "3. TP-Link TL-SG1024D - 2 nos", ["MK270"], "<u28@x>")
unknown("29 mixed: prose",
        "Please send 10 Latitude 5440 i5 16GB 512GB laptops along with 10 laptop bags and 10 wireless mice.",
        ["laptop bags", "wireless mice"], "<u29@x>")
unknown("30 mixed: ambiguous product + unknown", "Please send 5 Cisco routers and 5 UPS units.",
        ["UPS"], "<u30@x>")
unknown("31 mixed: near-miss model",
        "Please supply:\n1. Dell Latitude 7440 i7 16GB 512GB - 4 nos\n2. TP-Link TL-SG1024D - 2 nos",
        ["7440"], "<u31@x>")
unknown("32 mixed: unknown item with spec-like numbers",
        "Please send HP 680 ink cartridge x 12 and Kingston 8GB DDR4 laptop RAM x 4.",
        ["ink cartridge"], "<u32@x>")


# ---------------------------------------------------------------- open-items round (33-40)
show("33 shared quantity '5 each'", *run(eml(
    "Please send Dell Latitude 5440 i5 16GB 512GB and TP-Link TL-SG1024D, 5 each.", mid="<o33@x>")))
show("34 '5 each' after a product that has its own quantity", *run(eml(
    "Please send Dell Latitude 5440 i5 16GB 512GB 10 nos and TP-Link TL-SG1024D, 5 each.", mid="<o34@x>")))
show("35 price 'each' is not a shared quantity", *run(eml(
    "Please send Dell Latitude 5440 i5 16GB 512GB and TP-Link TL-SG1024D at Rs 5000 each.", mid="<o35@x>")))
show("36 model number written as the quantity", *run(eml(
    "Please send:\nHP Pro Tower 400 G9 i5 16GB 512GB - 400", mid="<o36@x>")))
r37 = eml("Please send:\n1. Dell Latitude 5440 i5 16GB 512GB - 10 nos\n\nRegards,\nAmit\nGurugram Tech Solutions Pvt Ltd",
          sender="amit@gurugram-tech-solutions.example", mid="<o37@x>")
show("37a company name only, parser path (reads no company name)", *run(r37))
show("37b company name only, LLM path (reads the name from the signature)", *run(r37, ExtractedOrder(
    intent="order", customer_name="Gurugram Tech Solutions Pvt Ltd", items=[ExtractedItem(
        source_text="Dell Latitude 5440 i5 16GB 512GB - 10 nos", description_as_written="Dell Latitude 5440 i5 16GB 512GB",
        quantity=Decimal(10), unit_as_written="nos")])))

tri, det, d = run(eml("We would like to order 10 Latitude 5440 i5 laptops with 16GB RAM and 512GB SSD, "
                      "5 TP-Link 24 port switches and 2 Cisco routers.", mid="<o38@x>"))
print("\n=== 38 match method on lines without a SKU")
for ln in d.lines:
    print(f"  {ln.source_text[:45]:45s} sku={ln.sku}  method={ln.match_method.value}  conf={ln.match_confidence}")

from pathlib import Path  # noqa: E402

from po_engine.llm.clients import MockLLMClient, OllamaClient  # noqa: E402
from po_engine.llm.extract import llm_extract  # noqa: E402

print("\n=== 39 prompt cut at the context limit (mock)")
mock = MockLLMClient.from_dataset("data", force_error="input_truncated")
c39 = clean(parse_eml(Path("data/emails/0003_multi_item_sentence.eml").read_bytes()))
out = llm_extract(c39, mock)
print(f"  order returned: {out.order is not None}; flags: {[(f.severity.value, f.code.value) for f in out.flags]}")
print(f"  {out.flags[0].message if out.flags else ''}")

print("\n=== 40 Ollama URL guard (no request is sent)")
for url in ("http://127.0.0.1:11434", "http://localhost:11434", None):
    try:
        OllamaClient(url)
        print(f"  {url}: accepted  <-- WRONG")
    except ValueError as e:
        print(f"  {url}: refused ({str(e)[:70]}...)")
ok = OllamaClient("http://127.0.0.1:11435")
print(f"  http://127.0.0.1:11435: accepted (client created, nothing contacted: {type(ok).__name__})")


# ---------------------------------------------------------------- long emails (41-43)
def long_case(title, raw_bytes, mock):
    raw = parse_eml(raw_bytes)
    c = clean(raw)
    tri = triage(c, store, store)
    det = deterministic(c, tri, store, store, raw.date)
    out = llm_extract(c, mock)
    d = finalise(c, tri, det, store, store, store, llm_order=out.order, extra_flags=out.flags)
    print(f"\n=== {title}")
    print(f"  model calls: {len(out.run.parts) or 1}   lines: {len(d.lines)}   with SKU and qty: "
          f"{sum(1 for ln in d.lines if ln.sku and ln.qty)}")
    for f in d.flags:
        if f.code.value in ("llm_chunked", "item_not_covered", "prompt_too_long") or f.severity.value == "block":
            print(f"  FLAG {f.severity.value} {f.code.value}: {f.message[:150]}")


long_bytes = Path("data/emails/0121_long_order.eml").read_bytes()
long_case("41 long email read in parts", long_bytes, MockLLMClient.from_dataset("data"))
long_case("42 long email, mock drops an item", long_bytes, MockLLMClient.from_dataset("data", force_error="drop"))
huge = EmailMessage()
huge["From"], huge["To"], huge["Subject"], huge["Message-ID"] = P, "sales@javisystems.example", "Order", "<o43@x>"
huge.set_content("Please send " + ", ".join(f"{i % 9 + 2} nos Dell Latitude 5440 i5 16GB 512GB" for i in range(250)))
long_case("43 one line longer than the context", huge.as_bytes(), MockLLMClient.from_dataset("data"))
