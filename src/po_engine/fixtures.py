"""JSON-fixture implementations of MasterData, StockProvider and OrderHistory.

Used for development and the demo. In production these are replaced by
adapters over the backend's Postgres tables; the engine only sees the ports.

Expected files in the fixture directory (written by tools/gen_dataset.py):
    company.json, customers.json, products.json, aliases.json,
    stock.json, order_history.json
"""

from __future__ import annotations

import json
from pathlib import Path

from .models import Alias, Company, Customer, DraftSalesOrder, Product, SOStatus, StockLevel


def _load(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


class FixtureStore:
    """Implements MasterData, StockProvider and OrderHistory from one folder."""

    def __init__(self, folder: str | Path):
        folder = Path(folder)
        self._company = Company.model_validate(_load(folder / "company.json"))
        self._customers = [Customer.model_validate(c) for c in _load(folder / "customers.json")]
        self._products = [Product.model_validate(p) for p in _load(folder / "products.json")]
        self._aliases = [Alias.model_validate(a) for a in _load(folder / "aliases.json")]
        self._stock = {s["sku"]: StockLevel.model_validate(s) for s in _load(folder / "stock.json")}
        self._orders = [DraftSalesOrder.model_validate(o) for o in _load(folder / "order_history.json")]

        self._by_sku = {p.sku: p for p in self._products}
        self._by_gstin = {c.gstin.upper(): c for c in self._customers if c.gstin}
        self._by_sender = {e.lower(): c for c in self._customers for e in c.sender_emails}
        self._order_by_msg: dict[str, DraftSalesOrder] = {}
        for o in self._orders:
            self._order_by_msg[o.message_id] = o
            if o.ack_message_id:
                self._order_by_msg[o.ack_message_id] = o

    # ---- MasterData -----------------------------------------------------
    def company(self) -> Company:
        return self._company

    def customers(self) -> list[Customer]:
        return list(self._customers)

    def customer_by_gstin(self, gstin: str) -> Customer | None:
        return self._by_gstin.get(gstin.strip().upper())

    def customer_by_sender(self, email: str) -> Customer | None:
        return self._by_sender.get(email.strip().lower())

    def products(self) -> list[Product]:
        return list(self._products)

    def product(self, sku: str) -> Product | None:
        return self._by_sku.get(sku)

    def aliases(self, customer_id: str | None = None) -> list[Alias]:
        return [a for a in self._aliases if a.customer_id is None or a.customer_id == customer_id]

    # ---- StockProvider --------------------------------------------------
    def stock(self, sku: str) -> StockLevel | None:
        return self._stock.get(sku)

    # ---- OrderHistory ---------------------------------------------------
    def by_message_id(self, message_id: str) -> DraftSalesOrder | None:
        return self._order_by_msg.get(message_id)

    def by_ref(self, order_ref: str) -> DraftSalesOrder | None:
        return next((o for o in self._orders if o.order_ref == order_ref), None)

    def by_po(self, customer_id: str, po_ref: str) -> list[DraftSalesOrder]:
        return [o for o in self._orders if o.customer_id == customer_id and o.customer_po_ref == po_ref]

    def last_approved(self, customer_id: str) -> DraftSalesOrder | None:
        approved = [o for o in self._orders if o.customer_id == customer_id and o.status == SOStatus.APPROVED]
        return max(approved, key=lambda o: o.created_at, default=None)


if __name__ == "__main__":
    import sys

    from .ports import MasterData, OrderHistory, StockProvider

    store = FixtureStore(sys.argv[1] if len(sys.argv) > 1 else "data/fixtures")
    print("company:", store.company().name, store.company().gstin)
    print("customers:", len(store.customers()), "products:", len(store.products()),
          "aliases:", len(store.aliases()), "orders in history:", len(store._orders))
    print("satisfies ports:", all(isinstance(store, p) for p in (MasterData, StockProvider, OrderHistory)))
