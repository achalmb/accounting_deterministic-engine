"""GSTIN structure and checksum.

A GSTIN has 15 characters:
    2  state code (01-38, 97, 99)
    10 PAN of the business (5 letters, 4 digits, 1 letter)
    1  entity number for that PAN in that state (1-9, then A-Z)
    1  'Z' (default)
    1  checksum

Checksum: map each of the first 14 characters to 0-35 using CHARSET. Multiply
by 1 for even positions and 2 for odd positions (0-based). Add up
(product // 36) + (product % 36). The check character is
CHARSET[(36 - total % 36) % 36].
"""

from __future__ import annotations

import re

CHARSET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
GSTIN_RE = re.compile(r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$")
# for finding GSTIN-like tokens inside free text (checksum checked separately)
GSTIN_IN_TEXT_RE = re.compile(r"\b[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]\b", re.IGNORECASE)


def checksum_char(first14: str) -> str:
    total = 0
    for i, ch in enumerate(first14.upper()):
        product = CHARSET.index(ch) * (2 if i % 2 else 1)
        total += product // 36 + product % 36
    return CHARSET[(36 - total % 36) % 36]


def is_valid(gstin: str) -> bool:
    g = gstin.strip().upper()
    return bool(GSTIN_RE.match(g)) and checksum_char(g[:14]) == g[14]


def make(state_code: str, pan: str, entity: str = "1") -> str:
    """Build a GSTIN with a correct checksum (used for dummy data)."""
    first14 = f"{state_code}{pan.upper()}{entity}Z"
    if len(first14) != 14:
        raise ValueError(f"bad GSTIN parts: {first14!r}")
    return first14 + checksum_char(first14)


def state_code(gstin: str) -> str:
    return gstin.strip()[:2]


if __name__ == "__main__":
    import sys

    for arg in sys.argv[1:] or ["06EXDCG8935C1ZA", "06EXDCG8935C1ZB"]:   # C001 (valid), checksum broken
        print(f"{arg}: {'valid' if is_valid(arg) else 'INVALID'}")
