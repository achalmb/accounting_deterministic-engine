"""Mail sources: turn stored/received messages into RawEmail.

EmlFolderSource reads a folder of .eml files (demo, eval). An IMAP / Graph /
MCP adapter only has to yield RawEmail objects too; parse_eml() can be reused
by any source that receives raw MIME bytes.
"""

from __future__ import annotations

import email
import hashlib
from collections.abc import Iterable
from email import policy
from email.message import EmailMessage
from email.utils import getaddresses, parseaddr, parsedate_to_datetime
from pathlib import Path

from .models import Attachment, RawEmail


def _part_text(part: EmailMessage) -> str:
    try:
        return part.get_content()
    except (LookupError, UnicodeDecodeError):      # unknown or wrong charset
        payload = part.get_payload(decode=True) or b""
        return payload.decode("utf-8", errors="replace")


def parse_eml(data: bytes) -> RawEmail:
    m = email.message_from_bytes(data, policy=policy.default)
    _, sender = parseaddr(str(m.get("From", "")))
    to = [addr for _, addr in getaddresses([str(v) for v in m.get_all("To", [])])]
    try:
        date = parsedate_to_datetime(str(m["Date"])) if m["Date"] else None
    except (TypeError, ValueError):
        date = None
    msg_id = str(m.get("Message-ID", "")).strip() or f"<no-id-{hashlib.sha1(data).hexdigest()[:16]}>"
    in_reply_to = str(m["In-Reply-To"]).strip() if m["In-Reply-To"] else None
    references = str(m.get("References", "")).split()

    plain = m.get_body(("plain",))
    html = m.get_body(("html",))
    attachments = []
    for part in m.iter_attachments():
        attachments.append(Attachment(
            filename=part.get_filename() or "unnamed",
            content_type=str(part.get("Content-Type", "application/octet-stream")),
            data=part.get_payload(decode=True) or b"",
        ))
    return RawEmail(
        message_id=msg_id,
        sender=sender.lower(),
        to=to,
        subject=str(m.get("Subject", "")),
        date=date,
        in_reply_to=in_reply_to,
        references=references,
        headers={k: str(v) for k, v in m.items()},
        body_text=_part_text(plain) if plain is not None else None,
        body_html=_part_text(html) if html is not None else None,
        attachments=attachments,
        raw=data,
    )


class EmlFolderSource:
    """MailSource over a folder of .eml files, in filename order."""

    def __init__(self, folder: str | Path):
        self.folder = Path(folder)

    def fetch(self) -> Iterable[RawEmail]:
        for path in sorted(self.folder.glob("*.eml")):
            yield parse_eml(path.read_bytes())
