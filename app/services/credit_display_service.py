"""Display-only use of a customer's unattached credit (Option A).

A customer can hold credit that sits on no invoice: an advance / on-account payment, the
part of a payment against an order beyond that order's invoices, or a credit note given
on an invoice that was already paid. The customer's ledger (`Customer.outstanding_balance`
= opening + billed - received) already nets that credit, but each invoice's own
`amount_paid` does not, so per-invoice and per-order "due" figures could add up to more
than the customer owes, and a delivery partner could be asked to collect it twice.

This module works out, AT READ TIME ONLY, what each invoice and order should SHOW as due:

1. Each open invoice's raw due = total - amount_paid - credit notes issued against it
   (never below 0). Open = not a credit note, not void / cancelled.
2. Unattached credit = max(sum of raw dues - outstanding_balance, 0). That makes the
   displayed invoice dues add up to at most the ledger outstanding (an opening-balance
   debt counts as the oldest item, so credit only reaches invoices once it is covered).
3. The credit is applied to the open invoices oldest first (invoice date, created, id).
4. Credit left after every invoice (the customer is in credit overall) then goes to the
   un-invoiced part of the customer's open orders, oldest first.

Nothing here writes: no allocation rows, no invoice amount_paid / status change, no
ledger change. `Customer.outstanding_balance`, payment recording, credit notes and the
"To Collect" collections view are untouched.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from typing import Iterable

from sqlalchemy.orm import Session, lazyload

from app.models import Customer, Invoice, SalesOrder

# Invoices that are not money owed (credit notes are excluded separately).
_CLOSED_INVOICE_STATUSES = ("void", "cancelled")
# Orders whose un-invoiced value is not owed.
_CLOSED_ORDER_STATUSES = ("cancelled", "rejected", "draft")


@dataclass
class CreditView:
    """One customer's display figures."""

    outstanding: float = 0.0
    credit: float = 0.0                                   # unattached credit applied
    invoice_due: dict[str, float] = field(default_factory=dict)   # invoice id -> shown due
    order_relief: dict[str, float] = field(default_factory=dict)  # order id -> amount to take off

    def due_for_invoice(self, invoice: Invoice) -> float | None:
        return self.invoice_due.get(invoice.id)

    def order_due(self, order_id: str | None, raw_due: float) -> float:
        """An order's raw due (order total - paid on its invoices) less its share of the
        credit notes and unattached credit. Never below 0."""
        if not order_id:
            return round(max(raw_due, 0.0), 2)
        return round(max(raw_due - self.order_relief.get(order_id, 0.0), 0.0), 2)


def _raw_due(invoice: Invoice, credited: dict[str, float]) -> float:
    return round(max((invoice.total or 0) - (invoice.amount_paid or 0) - credited.get(invoice.id, 0.0), 0.0), 2)


def views(db: Session, org_id: str, customer_ids: Iterable[str | None],
          loaded: Iterable[Customer | None] = ()) -> dict[str, CreditView]:
    """customer id -> CreditView, for every given customer of `org_id`. At most three
    queries; customers already loaded (`loaded`, e.g. a joined relationship) are not read again."""
    ids = {cid for cid in customer_ids if cid}
    if not ids:
        return {}
    customers = {c.id: c for c in loaded if c is not None and c.id in ids and c.organization_id == org_id}
    missing = ids - set(customers)
    if missing:
        customers.update({
            c.id: c for c in db.query(Customer).options(lazyload("*"))
            .filter(Customer.organization_id == org_id, Customer.id.in_(missing))
        })
    if not customers:
        return {}
    invoices = (
        db.query(Invoice).options(lazyload("*"))
        .filter(Invoice.organization_id == org_id, Invoice.customer_id.in_(list(customers)))
        .order_by(Invoice.invoice_date.asc(), Invoice.created_at.asc(), Invoice.id.asc())
        .all()
    )
    credited: dict[str, float] = defaultdict(float)
    bills: dict[str, list[Invoice]] = defaultdict(list)
    invoiced_by_order: dict[str, float] = defaultdict(float)
    for inv in invoices:
        if inv.is_credit_note:
            if inv.credit_note_for_invoice_id:
                credited[inv.credit_note_for_invoice_id] += float(inv.total or 0)
            continue
        if (inv.status or "") in _CLOSED_INVOICE_STATUSES:
            continue
        bills[inv.customer_id].append(inv)
        if inv.order_id:
            invoiced_by_order[inv.order_id] += float(inv.total or 0)

    result: dict[str, CreditView] = {}
    needs_orders: dict[str, float] = {}
    for cid, customer in customers.items():
        outstanding = round(float(customer.outstanding_balance or 0), 2)
        rows = bills.get(cid, [])
        raw = {inv.id: _raw_due(inv, credited) for inv in rows}
        credit = round(max(sum(raw.values()) - outstanding, 0.0), 2)
        view = CreditView(outstanding=outstanding, credit=credit)
        left = credit
        relief: dict[str, float] = defaultdict(float)
        for inv in rows:
            use = min(left, raw[inv.id])
            left = round(left - use, 2)
            shown = round(raw[inv.id] - use, 2)
            view.invoice_due[inv.id] = shown
            if inv.order_id:
                # Everything taken off this invoice beyond its payments: credit notes + credit.
                relief[inv.order_id] += max(round((inv.total or 0) - (inv.amount_paid or 0) - shown, 2), 0.0)
        view.order_relief = relief
        if left > 0.005:
            needs_orders[cid] = left
        result[cid] = view

    if needs_orders:
        orders = (
            db.query(SalesOrder.id, SalesOrder.customer_id, SalesOrder.total)
            .filter(
                SalesOrder.organization_id == org_id,
                SalesOrder.customer_id.in_(list(needs_orders)),
                SalesOrder.status.notin_(_CLOSED_ORDER_STATUSES),
            )
            .order_by(SalesOrder.created_at.asc(), SalesOrder.id.asc())
            .all()
        )
        for order_id, cid, total in orders:
            left = needs_orders.get(cid, 0.0)
            if left <= 0.005:
                continue
            remainder = round(max(float(total or 0) - invoiced_by_order.get(order_id, 0.0), 0.0), 2)
            use = min(left, remainder)
            if use > 0:
                result[cid].order_relief[order_id] = round(result[cid].order_relief.get(order_id, 0.0) + use, 2)
                needs_orders[cid] = round(left - use, 2)
    return result


def view(db: Session, org_id: str, customer_id: str | None) -> CreditView | None:
    if not customer_id:
        return None
    return views(db, org_id, [customer_id]).get(customer_id)


def order_due(db: Session, order: SalesOrder | None, raw_due: float,
              cache: dict[str, CreditView] | None = None) -> float:
    """`raw_due` for one order, with the customer's credit applied (display only)."""
    if order is None or not getattr(order, "customer_id", None):
        return round(max(raw_due, 0.0), 2)
    v = cache.get(order.customer_id) if cache is not None else None
    if v is None:
        v = view(db, order.organization_id, order.customer_id)
        if cache is not None and v is not None:
            cache[order.customer_id] = v
    return v.order_due(order.id, raw_due) if v is not None else round(max(raw_due, 0.0), 2)


def shown_order_due(db: Session, order: SalesOrder, invoices: list | None = None,
                    cache: dict[str, CreditView] | None = None) -> float:
    """What the order screen shows the order still owes (GET /orders/{id} remaining_balance,
    app/routers/sales_orders.py): its payable invoices' due, or its total without invoices,
    lowered by the customer's credit notes and unattached credit (oldest first). Read only.
    `invoices` / `cache`: the order's invoices and credit views preloaded for a list page."""
    from app.services import payment_service

    invs = [i for i in (order.invoices if invoices is None else invoices) or []
            if i.organization_id == order.organization_id and payment_service.is_payable(i)]
    total = round(float(order.total or 0.0), 2)
    remaining = payment_service.order_totals(invs)[1] if invs else total
    v = None
    if order.customer_id:
        v = cache.get(order.customer_id) if cache is not None else None
        if v is None:
            v = view(db, order.organization_id, order.customer_id)
            if cache is not None and v is not None:
                cache[order.customer_id] = v
    if v is not None:
        if invs:
            shown = round(sum(v.invoice_due.get(i.id, max(payment_service.outstanding(i), 0.0)) for i in invs), 2)
        else:
            shown = v.order_due(order.id, total)
        remaining = min(remaining, shown)
    return round(max(remaining, 0.0), 2)
