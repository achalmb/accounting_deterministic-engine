"""Pre-processing: RawEmail -> CleanEmail.

What it does, in order:
  1. Body: text/plain if present, else HTML converted to text (our own small
     converter: no Markdown escaping, so source_text stays verbatim).
  2. Quoted history removed: everything from the first reply header
     ("On ... wrote:", "-----Original Message-----", Outlook "From:/Sent:")
     plus any remaining "> " lines. HTML <blockquote> / gmail_quote too.
  3. Signature removed: from a closing line ("Regards,", "Thanks,", "-- ")
     near the end, and from any "DISCLAIMER" line.
  4. Removed text is KEPT in stripped_text (audit; GSTIN/PO often live there).

Nothing is deleted from the RawEmail; this only builds the view parsers read.
Forwarded messages are NOT stripped: a forwarded PO is often the order itself.
"""

from __future__ import annotations

import re
import sys
from html.parser import HTMLParser

from .models import CleanEmail, RawEmail

I = re.IGNORECASE

# ---------------------------------------------------------------- HTML -> text

_BLOCK = {"p", "div", "li", "tr", "ul", "ol", "table", "h1", "h2", "h3", "h4", "h5", "h6",
          "section", "article", "header", "footer", "pre", "dl", "dt", "dd"}
_VOID = {"br", "img", "hr", "meta", "input", "link", "col", "area", "base", "wbr", "source"}
_QUOTE_CLASSES = ("gmail_quote", "yahoo_quoted", "moz-cite-prefix")
_QUOTE_IDS = ("divrplyfwdmsg", "appendonsend")


class _HtmlText(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.body: list[str] = []
        self.quoted: list[str] = []
        self.depth = 0
        self.quote_at: int | None = None     # depth where a quote block started
        self.skip_at: int | None = None      # inside <script>/<style>/<head>

    def _out(self) -> list[str]:
        return self.quoted if self.quote_at is not None else self.body

    def handle_starttag(self, tag, attrs):
        a = {k: (v or "") for k, v in attrs}
        if tag == "br":
            self._out().append("\n")
            return
        if tag in _VOID:
            return
        self.depth += 1
        if self.skip_at is None and tag in ("script", "style", "head", "title"):
            self.skip_at = self.depth
        if self.quote_at is None and (
                tag == "blockquote"
                or any(c in a.get("class", "").lower() for c in _QUOTE_CLASSES)
                or a.get("id", "").lower() in _QUOTE_IDS):
            self.quote_at = self.depth
        if tag in _BLOCK:
            self._out().append("\n")
        elif tag in ("td", "th"):
            self._out().append(" | ")

    def handle_endtag(self, tag):
        if tag in _VOID:
            return
        if tag in _BLOCK:
            self._out().append("\n")
        if self.skip_at is not None and self.depth == self.skip_at:
            self.skip_at = None
        if self.quote_at is not None and self.depth == self.quote_at:
            self.quote_at = None
        self.depth = max(0, self.depth - 1)

    def handle_data(self, data):
        if self.skip_at is None:
            self._out().append(data)


def _tidy_lines(text: str) -> str:
    lines = [" ".join(ln.split()).strip(" |") for ln in text.splitlines()]
    out: list[str] = []
    for ln in lines:
        if ln or (out and out[-1]):
            out.append(ln)
    return "\n".join(out).strip()


def html_to_text(html: str) -> tuple[str, str]:
    """Return (body_text, quoted_text)."""
    p = _HtmlText()
    p.feed(html)
    p.close()
    return _tidy_lines("".join(p.body)), _tidy_lines("".join(p.quoted))


# ------------------------------------------------------- quoted replies, signature

ON_WROTE_START = re.compile(r"^\s*On\s.+", I)
WROTE_END = re.compile(r"wrote:\s*$", I)
ORIGINAL_MSG = re.compile(r"^\s*-{2,}\s*Original Message\s*-{2,}", I)
OUTLOOK_SEP = re.compile(r"^\s*_{10,}\s*$")
OUTLOOK_FROM = re.compile(r"^\s*From:\s.+", I)
OUTLOOK_SENT = re.compile(r"^\s*(Sent|Date):\s.+", I)
CLOSING = re.compile(
    r"^\s*(?:regards|thanks|thank you|thanks\s*(?:&|and)\s*regards|best regards|warm regards|kind regards|"
    r"best|sincerely|yours (?:faithfully|sincerely|truly)|cheers)[\s,.!]*$", I)
SIG_DASHES = re.compile(r"^--\s*$")
DISCLAIMER = re.compile(r"^\s*(?:disclaimer|confidentiality notice)\b", I)
MOBILE_FOOTER = re.compile(r"^\s*(?:sent from my|get outlook for)\b", I)
SIG_MAX_LINES = 8   # a closing line counts as a signature start only this close to the end


def _quote_start(lines: list[str]) -> int | None:
    for i, ln in enumerate(lines):
        if ORIGINAL_MSG.match(ln) or OUTLOOK_SEP.match(ln):
            return i
        if ON_WROTE_START.match(ln) and (WROTE_END.search(ln) or (i + 1 < len(lines) and WROTE_END.search(lines[i + 1]))):
            return i
        if OUTLOOK_FROM.match(ln) and any(OUTLOOK_SENT.match(x) for x in lines[i + 1:i + 4]):
            return i
    return None


def _signature_start(lines: list[str]) -> int | None:
    content_seen = False
    for i, ln in enumerate(lines):
        if not ln.strip():
            continue
        if content_seen and (DISCLAIMER.match(ln) or MOBILE_FOOTER.match(ln) or SIG_DASHES.match(ln)):
            return i
        if content_seen and CLOSING.match(ln):
            remaining = sum(1 for x in lines[i + 1:] if x.strip())
            if remaining <= SIG_MAX_LINES:
                return i
        content_seen = True
    return None


def split_body(text: str) -> tuple[str, str, str]:
    """Return (kept, quoted, signature)."""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    q = _quote_start(lines)
    quoted = lines[q:] if q is not None else []
    lines = lines[:q] if q is not None else lines
    inline = [ln for ln in lines if ln.lstrip().startswith(">")]
    lines = [ln for ln in lines if not ln.lstrip().startswith(">")]
    s = _signature_start(lines)
    sig = lines[s:] if s is not None else []
    lines = lines[:s] if s is not None else lines
    return ("\n".join(lines).strip(), "\n".join(inline + quoted).strip(), "\n".join(sig).strip())


def clean(raw: RawEmail) -> CleanEmail:
    html_quoted = ""
    if raw.body_text is not None and raw.body_text.strip():
        body = raw.body_text
    elif raw.body_html:
        body, html_quoted = html_to_text(raw.body_html)
    else:
        body = ""
    kept, quoted, sig = split_body(body)
    stripped = "\n\n".join(x for x in (quoted, html_quoted, sig) if x)
    refs = ([raw.in_reply_to] if raw.in_reply_to else []) + [r for r in raw.references if r != raw.in_reply_to]
    return CleanEmail(
        message_id=raw.message_id, sender=raw.sender, subject=raw.subject, text=kept,
        stripped_text=stripped, thread_refs=refs, attachments=raw.attachments, headers=raw.headers,
    )


def fields_text(c: CleanEmail) -> str:
    """Text for PO/GSTIN/date regexes: subject + kept body + stripped parts (signature holds GSTIN)."""
    return f"{c.subject}\n{c.text}\n{c.stripped_text}"


if __name__ == "__main__":
    from pathlib import Path

    from .sources import parse_eml

    for arg in sys.argv[1:]:
        r = parse_eml(Path(arg).read_bytes())
        c = clean(r)
        print(f"===== {arg}\nfrom: {c.sender}   subject: {c.subject!r}\nthread_refs: {c.thread_refs}")
        print(f"attachments: {[a.filename for a in c.attachments]}")
        print("----- KEPT (what parsers and the LLM read)")
        print(c.text)
        print("----- STRIPPED (kept for audit)")
        print(c.stripped_text or "(nothing)")
