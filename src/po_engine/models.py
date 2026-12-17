"""All data shapes used by the engine. Single source of schema truth.

Conventions
-----------
* Money and quantities are Decimal, never float.
* "*_as_written" fields hold what the email literally says; resolution to our
  master data happens later (match.py) and lives in DraftLine.
* Models that receive untrusted input (LLM output) use extra="forbid", so
  unexpected keys are rejected instead of silently ignored.
* Email processing status and sales-order status are two separate state
  machines (EmailStatus vs SOStatus).
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from enum import Enum, IntEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


# --------------------------------------------------------------------------
# Enums
# --------------------------------------------------------------------------

class Priority(IntEnum):
    """Lower value = served first."""
    P0_AMENDMENT = 0      # amendment / cancellation of an existing order
    P1_KNOWN_ORDER = 1    # order-like email from a known customer
    P2_UNKNOWN_ORDER = 2  # order-like email from an unknown sender
    P3_NON_ORDER = 3      # auto-reply, newsletter, no order signals


class Intent(str, Enum):
    ORDER = "order"
    AMENDMENT = "amendment"
    CANCELLATION = "cancellation"
    INQUIRY = "inquiry"
    OTHER = "other"


class ExtractedBy(str, Enum):
    PARSER = "parser"        # catalogue-driven free-text parser
    TABLE = "table"          # CSV / XLSX / PDF table parser
    TEMPLATE = "template"    # per-sender saved template
    REPEAT = "repeat"        # copied from last approved order
    LLM = "llm"
    HUMAN = "human"


class MatchMethod(str, Enum):
    SKU = "sku"
    ALIAS = "alias"
    FUZZY = "fuzzy"
    SEMANTIC = "semantic"    # reserved: pgvector candidate, never auto-accepted
    HUMAN = "human"
    NONE = "none"


class ChangeAction(str, Enum):
    CHANGE_QTY = "change_qty"
    ADD_ITEM = "add_item"
    REMOVE_ITEM = "remove_item"
    REPLACE_ITEM = "replace_item"
    CANCEL_ORDER = "cancel_order"


class SourceKind(str, Enum):
    BODY = "body"
    ATTACHMENT = "attachment"
    REPEAT = "repeat"         # line copied from a previous order


class Severity(str, Enum):
    INFO = "info"        # shown, no action needed
    WARN = "warn"        # reviewer should look
    BLOCK = "block"      # cannot be approved until resolved


class FlagCode(str, Enum):
    # re-derivation gate
    QTY_MISMATCH = "qty_mismatch"
    QTY_AMBIGUOUS = "qty_ambiguous"
    QTY_SHARED = "qty_shared"                                 # one "5 each" applied to several items
    QTY_UNVERIFIED = "qty_unverified"
    UNIT_MISMATCH = "unit_mismatch"
    PRICE_MISMATCH = "price_mismatch"
    # source_text gate
    SOURCE_TEXT_MISSING = "source_text_missing"
    SOURCE_TEXT_TOO_BROAD = "source_text_too_broad"
    SOURCE_TEXT_OVERLAP = "source_text_overlap"
    DESCRIPTION_NOT_IN_SOURCE = "description_not_in_source"   # description words not in its own quote
    FIELD_NOT_IN_EMAIL = "field_not_in_email"                 # PO / GSTIN / delivery value not written in the email
    ITEM_NOT_COVERED = "item_not_covered"                     # item-like line no extracted item quotes
    # LLM run
    PROMPT_TOO_LONG = "prompt_too_long"
    LLM_OUTPUT_TRUNCATED = "llm_output_truncated"
    LLM_INPUT_TRUNCATED = "llm_input_truncated"               # prompt reached the context limit: model saw a cut email
    LLM_CHUNKED = "llm_chunked"                               # long email read in several parts (INFO)
    LLM_SCHEMA_INVALID = "llm_schema_invalid"
    LLM_FAILED = "llm_failed"
    # matching
    CUSTOMER_UNRESOLVED = "customer_unresolved"
    GSTIN_INVALID = "gstin_invalid"
    ITEM_UNRESOLVED = "item_unresolved"
    LOW_MATCH_CONFIDENCE = "low_match_confidence"
    ATTRIBUTE_MISMATCH = "attribute_mismatch"
    UNIT_CONVERSION_NEEDED = "unit_conversion_needed"
    # pricing / stock
    PRICE_DIFFERS_FROM_LIST = "price_differs_from_list"
    SHORTFALL = "shortfall"
    # order-level
    LEFTOVER_TEXT = "leftover_text"
    DELIVERY_DATE_RELATIVE = "delivery_date_relative"
    DUPLICATE_PO = "duplicate_po"
    CONFLICTING_VALUES = "conflicting_values"
    INJECTION_SUSPECTED = "injection_suspected"
    NON_ORDER = "non_order"
    INTENT_UNCERTAIN = "intent_uncertain"                     # read as an order, but it could be a reply/enquiry
    # amendments
    AMENDMENT_UNLINKED = "amendment_unlinked"
    AMENDMENT_TARGET_AMBIGUOUS = "amendment_target_ambiguous"
    AMENDMENT_OLD_QTY_MISMATCH = "amendment_old_qty_mismatch"


class EmailStatus(str, Enum):
    RECEIVED = "RECEIVED"
    QUEUED = "QUEUED"
    PROCESSING = "PROCESSING"
    PENDING_EXTRACTION = "PENDING_EXTRACTION"   # waiting for / in the LLM
    EXTRACTED = "EXTRACTED"
    DRAFTED = "DRAFTED"                         # draft SO produced
    IGNORED = "IGNORED"                         # non-order, recorded only
    FAILED = "FAILED"                           # dead-lettered, needs a human
    DUPLICATE = "DUPLICATE"


class SOStatus(str, Enum):
    NEEDS_REVIEW = "NEEDS_REVIEW"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    CANCELLED = "CANCELLED"


# --------------------------------------------------------------------------
# Flags
# --------------------------------------------------------------------------

class Flag(BaseModel):
    code: FlagCode
    severity: Severity = Severity.WARN
    message: str
    line_index: int | None = None          # None = applies to the whole order
    details: dict[str, Any] = Field(default_factory=dict)


# --------------------------------------------------------------------------
# Email
# --------------------------------------------------------------------------

class Attachment(BaseModel):
    filename: str
    content_type: str
    data: bytes = Field(repr=False)


class RawEmail(BaseModel):
    """Exactly what arrived. Kept unchanged as evidence."""
    message_id: str
    sender: str
    to: list[str] = Field(default_factory=list)
    subject: str = ""
    date: datetime | None = None
    in_reply_to: str | None = None
    references: list[str] = Field(default_factory=list)
    headers: dict[str, str] = Field(default_factory=dict)
    body_text: str | None = None
    body_html: str | None = None
    attachments: list[Attachment] = Field(default_factory=list)
    raw: bytes | None = Field(default=None, repr=False)


class CleanEmail(BaseModel):
    """Pre-processed text that parsers and the LLM read."""
    message_id: str
    sender: str
    subject: str
    text: str                               # cleaned body
    stripped_text: str = ""                 # what cleaning removed (kept for audit)
    thread_refs: list[str] = Field(default_factory=list)   # in_reply_to + references
    attachments: list[Attachment] = Field(default_factory=list)
    headers: dict[str, str] = Field(default_factory=dict)


# --------------------------------------------------------------------------
# ExtractedOrder: literal, "as written". Produced by ALL paths.
# --------------------------------------------------------------------------

class SourceRef(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: SourceKind = SourceKind.BODY
    attachment: str | None = None
    sheet: str | None = None
    row: int | None = None
    page: int | None = None
    order_ref: str | None = None            # for REPEAT: the order copied from


class ExtractedItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # source_text first: the model quotes the span before deriving values from it
    source_text: str
    description_as_written: str
    quantity: Decimal | None = None
    unit_as_written: str | None = None
    price_as_written: Decimal | None = None
    source_ref: SourceRef = Field(default_factory=SourceRef)


class ExtractedChange(BaseModel):
    """One literal change in an amendment email, e.g. 'I don't want 15, I want 25 pieces'."""
    model_config = ConfigDict(extra="forbid")
    source_text: str
    action: ChangeAction
    target_as_written: str | None = None
    old_qty_as_written: Decimal | None = None
    new_qty_as_written: Decimal | None = None
    unit_as_written: str | None = None


class ExtractedOrder(BaseModel):
    model_config = ConfigDict(extra="forbid")
    intent: Intent = Intent.ORDER
    customer_name: str | None = None
    customer_gstin: str | None = None
    customer_po_number: str | None = None
    requested_delivery: str | None = None
    items: list[ExtractedItem] = Field(default_factory=list)
    changes: list[ExtractedChange] = Field(default_factory=list)
    notes: str | None = None


# --------------------------------------------------------------------------
# LLM call record
# --------------------------------------------------------------------------

class LLMResult(BaseModel):
    """What an LLMClient returns. Raw text is kept; parsing happens in verify.py."""
    raw_output: str
    model: str
    model_digest: str | None = None
    prompt_tokens: int | None = None
    output_tokens: int | None = None
    done_reason: str | None = None          # "stop" | "length" | ...
    latency_ms: int = 0
    options: dict[str, Any] = Field(default_factory=dict)


class ExtractionRun(BaseModel):
    """One extraction attempt (any path). Stored for audit, eval and distillation data."""
    message_id: str
    path: ExtractedBy
    started_at: datetime = Field(default_factory=utcnow)
    ok: bool = True
    error: str | None = None
    prompt_hash: str | None = None
    schema_version: str | None = None
    llm: LLMResult | None = None
    parts: list[LLMResult] = Field(default_factory=list)   # one per chunk when a long email was split
    output: ExtractedOrder | None = None


# --------------------------------------------------------------------------
# Master data (owned by the backend; these are the shapes the engine reads)
# --------------------------------------------------------------------------

class Company(BaseModel):
    """Us, the seller. One row per install."""
    name: str
    gstin: str
    state_code: str                         # e.g. "06" (Haryana)


class Customer(BaseModel):
    id: str
    name: str
    gstin: str | None = None
    state_code: str | None = None
    sender_emails: list[str] = Field(default_factory=list)
    billing_address: str | None = None
    shipping_address: str | None = None


class Product(BaseModel):
    sku: str
    name: str
    unit: str                               # master unit, e.g. "nos", "m", "kg"
    hsn: str
    gst_rate: Decimal
    price: Decimal
    attributes: dict[str, str] = Field(default_factory=dict)   # size/rating/colour; used by attribute check
    active: bool = True


class Alias(BaseModel):
    text: str
    sku: str
    customer_id: str | None = None          # None = global alias
    source: str = "seed"                    # seed | human


class StockLevel(BaseModel):
    sku: str
    on_hand: Decimal
    reserved: Decimal = Decimal(0)

    @property
    def available(self) -> Decimal:
        return self.on_hand - self.reserved


# --------------------------------------------------------------------------
# Draft sales order: resolved, "what it means for us"
# --------------------------------------------------------------------------

class DraftLine(BaseModel):
    line_no: int
    source_text: str
    source_ref: SourceRef = Field(default_factory=SourceRef)
    description_as_written: str
    extracted_by: ExtractedBy
    # resolution (null when unresolved -> flagged, never guessed)
    sku: str | None = None
    product_name: str | None = None
    qty: Decimal | None = None
    unit: str | None = None
    unit_price: Decimal | None = None       # from price list only
    hsn_sac: str | None = None
    gst_rate: Decimal | None = None
    match_method: MatchMethod = MatchMethod.NONE
    match_confidence: float = 0.0
    # stock
    stock_available: Decimal | None = None
    shortfall: Decimal | None = None
    # tax (phase 2 fills these; stored per line)
    taxable_value: Decimal | None = None
    cgst: Decimal | None = None
    sgst: Decimal | None = None
    igst: Decimal | None = None


class RevisionChange(BaseModel):
    """An amendment resolved against a specific line of an existing order."""
    action: ChangeAction
    source_text: str
    target_line_no: int | None = None
    sku: str | None = None
    old_qty: Decimal | None = None
    new_qty: Decimal | None = None


class DraftSalesOrder(BaseModel):
    message_id: str                         # the email this order came from
    intent: Intent
    status: SOStatus = SOStatus.NEEDS_REVIEW
    order_ref: str | None = None            # confirmed SO number, set on approval (e.g. ORD-0007)
    ack_message_id: str | None = None       # Message-ID of our acknowledgement email; replies point here
    customer_id: str | None = None
    customer_po_ref: str | None = None
    seller_gstin: str | None = None
    buyer_gstin: str | None = None
    place_of_supply: str | None = None      # state code
    requested_delivery: str | None = None
    extraction_path: ExtractedBy | None = None
    lines: list[DraftLine] = Field(default_factory=list)
    # amendments: which order this revises and the proposed changes
    revises_order_ref: str | None = None
    revision_changes: list[RevisionChange] = Field(default_factory=list)
    flags: list[Flag] = Field(default_factory=list)
    notes: str | None = None
    created_at: datetime = Field(default_factory=utcnow)


# --------------------------------------------------------------------------
# Runtime: jobs and events (priority queue + thread pools)
# --------------------------------------------------------------------------

class Stage(str, Enum):
    DETERMINISTIC = "deterministic"    # preprocess, parse, gate
    LLM = "llm"
    FINALISE = "finalise"              # verify, match, draft (after LLM)


class Job(BaseModel):
    job_id: int
    message_id: str
    base_priority: Priority
    stage: Stage = Stage.DETERMINISTIC
    enqueued_at: float                  # scheduler clock (seconds)
    attempts: int = 0                   # LLM attempts already made (transport failures)
    not_before: float = 0.0             # scheduler clock: not handed out before this (retry backoff)


class EventKind(str, Enum):
    ENQUEUED = "enqueued"
    DET_START = "det_start"
    DET_END = "det_end"
    LLM_ENQUEUED = "llm_enqueued"
    LLM_START = "llm_start"
    LLM_END = "llm_end"
    FINALISE_START = "finalise_start"
    DRAFTED = "drafted"
    IGNORED = "ignored"
    RETRY = "retry"
    FAILED = "failed"
    DUPLICATE = "duplicate"


class Event(BaseModel):
    t: float                            # scheduler clock (seconds since run start)
    kind: EventKind
    message_id: str
    priority: Priority | None = None
    effective_priority: float | None = None
    worker: str | None = None
    data: dict[str, Any] = Field(default_factory=dict)
