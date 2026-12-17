"""Interfaces to everything outside the engine.

These are typing.Protocols (structural typing): any class with matching
methods satisfies them, with no inheritance needed. Colleagues' MCP and
backend code can therefore plug in by writing small adapters, and the engine
never imports their code directly.

Demo implementations (JSON fixtures, .eml folder, mock LLM) come in later steps.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any, Protocol, runtime_checkable

from .models import (
    Alias,
    Company,
    Customer,
    DraftSalesOrder,
    Event,
    ExtractionRun,
    LLMResult,
    Product,
    RawEmail,
    StockLevel,
)


@runtime_checkable
class MailSource(Protocol):
    """Where emails come from: .eml folder (demo), IMAP/Graph/Gmail, or an MCP adapter."""

    def fetch(self) -> Iterable[RawEmail]:
        """Yield new emails. Dedupe by Message-ID happens in the engine, not here."""
        ...


@runtime_checkable
class LLMClient(Protocol):
    """A model that turns text into JSON. It gets no tools, only a prompt and a schema."""

    def extract(self, prompt: str, schema: dict[str, Any]) -> LLMResult:
        """Return raw output plus run metadata. Must not raise on model errors:
        report them through LLMResult (done_reason) so verify.py can flag them.
        Network/transport failures may raise; the runtime retries those."""
        ...

    def count_tokens(self, text: str) -> int:
        """Token count with the model's own tokenizer (for the pre-call context check)."""
        ...


@runtime_checkable
class MasterData(Protocol):
    """Read-only master data. Owned by the backend; JSON fixtures in the demo."""

    def company(self) -> Company: ...

    def customers(self) -> list[Customer]: ...

    def customer_by_gstin(self, gstin: str) -> Customer | None: ...

    def customer_by_sender(self, email: str) -> Customer | None: ...

    def products(self) -> list[Product]: ...

    def product(self, sku: str) -> Product | None: ...

    def aliases(self, customer_id: str | None = None) -> list[Alias]:
        """Global aliases plus, if customer_id is given, that customer's own."""
        ...


@runtime_checkable
class StockProvider(Protocol):
    def stock(self, sku: str) -> StockLevel | None: ...


@runtime_checkable
class OrderHistory(Protocol):
    """Previous orders: needed for amendments, repeat orders and duplicate-PO checks."""

    def by_message_id(self, message_id: str) -> DraftSalesOrder | None:
        """Order created from a given email (used to link replies via In-Reply-To)."""
        ...

    def by_ref(self, order_ref: str) -> DraftSalesOrder | None:
        """Current version of a confirmed order by its number (ORD-0007)."""
        ...

    def by_po(self, customer_id: str, po_ref: str) -> list[DraftSalesOrder]: ...

    def last_approved(self, customer_id: str) -> DraftSalesOrder | None: ...


@runtime_checkable
class ResultSink(Protocol):
    """Where results go: in-memory/JSONL in the demo, pipeline tables later."""

    def save_extraction_run(self, run: ExtractionRun) -> None: ...

    def save_draft(self, draft: DraftSalesOrder) -> None: ...

    def emit(self, event: Event) -> None: ...


__all__ = [
    "MailSource",
    "LLMClient",
    "MasterData",
    "StockProvider",
    "OrderHistory",
    "ResultSink",
]
