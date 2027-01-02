"""Money received from a customer — one path, one row, one ledger.

Every surface that takes a payment goes through here: the customer's payment history
(`POST /customers/{id}/payments`), the receipts module (`POST /payment-receipts`) and
the cash taken at the counter with a quick bill (`POST /invoices`). All three write a
single `CustomerPayment` row carrying its own receipt number, which is why the
customer ledger, the ageing buckets and an invoice's paid figure can never disagree
about how much has actually come in.

Every payment applies to its invoice, the customer's running totals and the ledger in
the one transaction the caller commits.
"""

from datetime import datetime, timezone

from sqlalchemy.orm import Session, lazyload

from app.models import Customer, CustomerPayment, CustomerPaymentAllocation, Invoice, PaymentSplit, SalesOrder
from app.services import numbering_service


def _now() -> datetime:
    return datetime.now(timezone.utc)


def outstanding(invoice: Invoice) -> float:
    """What is still owed on an invoice."""
    return round((invoice.total or 0) - (invoice.amount_paid or 0), 2)


def payment_status(invoice: Invoice) -> str:
    """`unpaid`, `partial` or `paid`, from the figures rather than from a flag."""
    paid = invoice.amount_paid or 0
    if paid <= 0:
        return "unpaid"
    if paid + 0.01 >= (invoice.total or 0):
        return "paid"
    return "partial"


def apply_to_invoice(invoice: Invoice, amount: float) -> None:
    """Move an invoice's paid figure by `amount` (negative to void) and restate every
    status field that follows from it. Clamped at zero so voiding a payment can never
    push an invoice below nothing."""
    invoice.amount_paid = round(max((invoice.amount_paid or 0) + amount, 0), 2)
    invoice.status = payment_status(invoice)
    # The sheet's own status columns say the same thing in its own words.
    invoice.payment_status = invoice.status.title()
    if invoice.status == "paid":
        invoice.invoice_status = "Paid"
    elif invoice.invoice_status == "Paid":
        invoice.invoice_status = "Issued"


# An invoice in one of these states (or a credit note) never takes a normal payment.
UNPAYABLE_INVOICE_STATUSES = ("void", "cancelled", "returned")


def is_payable(invoice: Invoice) -> bool:
    """A normal invoice a payment can settle: not a credit note, not void / cancelled / returned."""
    return not invoice.is_credit_note and (invoice.status or "") not in UNPAYABLE_INVOICE_STATUSES


def order_invoices(db: Session, org_id: str, order_id: str) -> list[Invoice]:
    """The order's payable invoices, oldest first (invoice date, then created, then id) -- the
    order a payment against the order settles them in. Never another order's invoices."""
    return (
        db.query(Invoice)
        .filter(
            Invoice.organization_id == org_id,
            Invoice.order_id == order_id,
            Invoice.is_credit_note.is_(False),
            Invoice.status.notin_(UNPAYABLE_INVOICE_STATUSES),
        )
        .order_by(Invoice.invoice_date.asc(), Invoice.created_at.asc(), Invoice.id.asc())
        .all()
    )


def order_totals(invoices) -> tuple[float, float, str]:  # noqa: ANN001
    """(paid, remaining, status) of an order across its payable invoices -- the figures Order
    Detail shows, so they always add up to what the invoices themselves say."""
    rows = [i for i in invoices if is_payable(i)]
    total = round(sum(float(i.total or 0) for i in rows), 2)
    paid = round(sum(float(i.amount_paid or 0) for i in rows), 2)
    remaining = round(sum(max(outstanding(i), 0.0) for i in rows), 2)
    if paid <= 0:
        st = "unpaid"
    elif paid + 0.01 >= total:
        st = "paid"
    else:
        st = "partial"
    return paid, remaining, st


def split_over(invoices: list[Invoice], amount: float) -> list[tuple[Invoice, float]]:
    """Spread `amount` over `invoices` in the given order, each up to what it still owes.
    Whatever is left over is not allocated (it stays on the customer's account)."""
    out: list[tuple[Invoice, float]] = []
    remaining = round(amount, 2)
    for inv in invoices:
        if remaining <= 0:
            break
        due = outstanding(inv)
        if due <= 0:
            continue
        part = round(min(remaining, due), 2)
        out.append((inv, part))
        remaining = round(remaining - part, 2)
    return out


def split_customer_collection(db: Session, org_id: str, customer_id: str, invoices: list[Invoice],
                              amount: float) -> list[tuple[Invoice, float]]:
    """The split of a general customer collection (Collect Payment; no delivery, no order, no
    allocations given): `invoices` oldest first, each up to what it REALLY still owes -- the
    figure the order screen shows (credit_display_service: the customer's unattached credit
    and credit notes taken off oldest first) -- less what the customer's other collections
    still waiting for approval have already placed on it. An invoice the order screen shows
    as paid gets nothing. Whatever is left over is not allocated (as split_over).

    Without credit, credit notes or other waiting collections this is exactly split_over."""
    from sqlalchemy import func as _func

    from app.models import DeliveryCollection, DeliveryCollectionAllocation
    from app.services import credit_display_service

    view = credit_display_service.view(db, org_id, customer_id)
    waiting = dict(
        db.query(DeliveryCollectionAllocation.invoice_id, _func.coalesce(_func.sum(DeliveryCollectionAllocation.amount), 0.0))
        .join(DeliveryCollection, DeliveryCollection.id == DeliveryCollectionAllocation.delivery_collection_id)
        .filter(DeliveryCollection.organization_id == org_id,
                DeliveryCollection.customer_id == customer_id,
                DeliveryCollection.reconciliation_status == "recorded")
        .group_by(DeliveryCollectionAllocation.invoice_id)
        .all()
    )
    out: list[tuple[Invoice, float]] = []
    remaining = round(amount, 2)
    for inv in invoices:
        if remaining <= 0:
            break
        due = outstanding(inv)
        if view is not None and inv.id in view.invoice_due:
            due = min(due, view.invoice_due[inv.id])
        due = round(due - float(waiting.get(inv.id) or 0.0), 2)
        if due <= 0.009:
            continue
        part = round(min(remaining, due), 2)
        out.append((inv, part))
        remaining = round(remaining - part, 2)
    return out


def order_open_due(db: Session, org_id: str, order_id: str) -> tuple[bool, float]:
    """(has payable invoices, what they still owe in all) for an order."""
    invoices = order_invoices(db, org_id, order_id)
    return bool(invoices), round(sum(max(outstanding(i), 0.0) for i in invoices), 2)


def lock_for_payment(db: Session, customer_id: str | None, invoice_ids) -> None:  # noqa: ANN001
    """Row-lock the customer, then the invoices a payment moves (id order, so concurrent
    payments always lock in the same order), and re-read them under the lock.

    THE lock order for every payment path (customer payment, order payment, payment link,
    void, collection reconcile / void, direct invoice): the document row first if there is
    one (payment link, delivery collection), then this (customer, then invoices by id), and
    only then the number / journal counters (record() and void() call this before any).

    Their figures are moved in Python (total_received, amount_paid += x). Loaded before the
    lock, a payment that committed meanwhile would be overwritten when they are written
    back: two receipts of 40 and 60 left amount_paid at 60. The re-read (populate_existing)
    makes every check and update below work from the committed figures. Pending changes of
    this request are flushed first so they are not discarded. Customer first, before any
    number counter: order create takes the customer row before the journal counter too.
    lazyload("*"): eager joins would put outer joins into a FOR UPDATE, which PostgreSQL
    refuses on the nullable side."""
    db.flush()
    if customer_id:
        db.query(Customer).options(lazyload("*")).filter(Customer.id == customer_id)             .with_for_update(of=Customer).populate_existing().first()
    ids = sorted({i for i in invoice_ids if i})
    if ids:
        db.query(Invoice).options(lazyload("*")).filter(Invoice.id.in_(ids)).order_by(Invoice.id)             .with_for_update(of=Invoice).populate_existing().all()


def next_receipt_number(db: Session, org_id: str) -> str:
    """The next RCPT- number for this firm."""
    return numbering_service.next_number(db, org_id, CustomerPayment.receipt_number, "RCPT")


def record(
    db: Session,
    org_id: str,
    *,
    customer: Customer | None,
    invoice: Invoice | None = None,
    amount: float,
    payment_mode: str | None = None,
    reference: str | None = None,
    note: str | None = None,
    received_on: datetime | None = None,
    order_id: str | None = None,
    receipt_number: str | None = None,
    upi_id: str | None = None,
    card_type: str | None = None,
    card_last_four: str | None = None,
    collection_instructions: str | None = None,
    splits: list | None = None,
    allocations: list | None = None,
    collected_by_user_id: str | None = None,
    payment_proof_url: str | None = None,
) -> CustomerPayment:
    """Record one payment. Raises `ValueError` with a message fit to show a user.

    Naming an invoice settles that invoice: its paid figure and status move with the
    payment, and more than the invoice still owes is refused — an over-payment is
    almost always a typo. Money genuinely held on account is an advance, recorded
    with no invoice, which only moves the customer's running balance.

    The caller commits. Nothing here commits or rolls back, so an invoice, its stock
    movements and its payment all land together or not at all.
    """
    if amount is None or amount <= 0:
        raise ValueError("A payment must be more than zero")

    # Lock + re-read the customer and every invoice this payment will move BEFORE the checks
    # below (outstanding / overpayment) and the updates further down. See lock_for_payment.
    alloc_invoice_ids = [
        (getattr(a, "invoice_id", None) if hasattr(a, "invoice_id") else (a.get("invoice_id") if isinstance(a, dict) else None))
        for a in (allocations or [])
    ]
    # A payment for an order with no invoice / allocation named pays that order's own invoices
    # (see below): lock them too, before their figures are read.
    by_order = bool(order_id) and invoice is None and not allocations
    order_invoice_ids = [i.id for i in order_invoices(db, org_id, order_id)] if by_order else []
    lock_for_payment(
        db,
        customer.id if customer is not None else None,
        [invoice.id if invoice is not None else None, *alloc_invoice_ids, *order_invoice_ids],
    )

    if splits is not None:
        if len(splits) == 0:
            raise ValueError("Payment splits list cannot be empty")
        split_sum = 0.0
        for s in splits:
            s_amt = getattr(s, "amount", None) if hasattr(s, "amount") else (s.get("amount") if isinstance(s, dict) else None)
            s_mode = getattr(s, "payment_mode", None) or (s.get("payment_mode") if isinstance(s, dict) else None)
            if s_amt is None or s_amt <= 0:
                raise ValueError("Each split amount must be greater than zero")
            if not s_mode:
                raise ValueError("Each split must specify a payment_mode")
            split_sum += float(s_amt)
        if round(split_sum, 2) != round(amount, 2):
            raise ValueError(
                f"Sum of payment splits ({split_sum:.2f}) does not match total payment amount ({amount:.2f})"
            )

    # Validate multi-invoice allocations if provided
    resolved_allocations: list[tuple[Invoice, float]] = []
    if allocations:
        alloc_sum = 0.0
        for a in allocations:
            inv_id = getattr(a, "invoice_id", None) if hasattr(a, "invoice_id") else (a.get("invoice_id") if isinstance(a, dict) else None)
            a_amt = getattr(a, "amount", None) if hasattr(a, "amount") else (a.get("amount") if isinstance(a, dict) else None)
            if not inv_id:
                raise ValueError("Each allocation must specify an invoice_id")
            if a_amt is None or float(a_amt) <= 0:
                raise ValueError("Each allocation amount must be greater than zero")

            target_inv = db.get(Invoice, inv_id)
            if target_inv is None or target_inv.organization_id != org_id:
                raise ValueError(f"Invoice {inv_id} not found in this firm")
            if customer and target_inv.customer_id and target_inv.customer_id != customer.id:
                raise ValueError(f"Invoice {target_inv.invoice_number} does not belong to customer {customer.name}")
            if target_inv.is_credit_note:
                raise ValueError(f"Credit note {target_inv.invoice_number} is not payable")
            if not is_payable(target_inv):
                raise ValueError(f"Invoice {target_inv.invoice_number} is {target_inv.status} and cannot take a payment")

            due = outstanding(target_inv)
            if due <= 0:
                raise ValueError(f"Invoice {target_inv.invoice_number} is already fully paid")
            if round(float(a_amt), 2) > round(due + 0.01, 2):
                raise ValueError(
                    f"Allocation amount ({float(a_amt):.2f}) exceeds outstanding balance ({due:.2f}) for invoice {target_inv.invoice_number}"
                )

            alloc_sum += float(a_amt)
            resolved_allocations.append((target_inv, float(a_amt)))

        if round(alloc_sum, 2) > round(amount + 0.01, 2):
            raise ValueError(f"Sum of allocations ({alloc_sum:.2f}) exceeds total payment amount ({amount:.2f})")

    # Order-linked payment (order_id, no invoice, no allocations): it settles THAT order's
    # invoices, oldest first -- never another order's. More than they still owe stays on the
    # customer's account as an advance. An order with no invoice yet: an advance linked to it.
    if by_order:
        linked = db.get(SalesOrder, order_id)
        if linked is None or linked.organization_id != org_id:
            raise ValueError("Order not found in this firm")
        if customer is not None and linked.customer_id and linked.customer_id != customer.id:
            raise ValueError(f"Order {linked.order_number} does not belong to customer {customer.name}")
        auto = split_over(order_invoices(db, org_id, order_id), amount)
        if len(auto) == 1 and auto[0][1] + 0.001 >= round(amount, 2):
            invoice = auto[0][0]  # the whole payment settles one invoice: the plain invoice link
        else:
            resolved_allocations = auto

    if invoice is not None:
        if invoice.is_credit_note:
            raise ValueError("A credit note is not payable")
        if not is_payable(invoice):
            raise ValueError(f"Invoice {invoice.invoice_number} is {invoice.status} and cannot take a payment")
        due = outstanding(invoice)
        if due <= 0:
            raise ValueError(
                f"Invoice {invoice.invoice_number} is already fully paid. "
                "Record money held on account as an advance, with no invoice_id."
            )
        if round(amount, 2) > round(due + 0.01, 2):
            raise ValueError(
                f"That is more than invoice {invoice.invoice_number} still owes "
                f"({due:.2f}). Pay the balance, or record the extra as an advance "
                "with no invoice_id."
            )

    # 1. Capture customer receivable balance BEFORE this payment is recorded
    previous_pending = float(customer.outstanding_balance or 0.0) if customer is not None else 0.0

    # 2. Determine order_id and order_amount if linked to an order or invoice with order
    resolved_order_id = order_id or (invoice.order_id if invoice else None)
    resolved_order_amount = None
    if resolved_order_id:
        order = db.get(SalesOrder, resolved_order_id)
        if order is not None and order.organization_id == org_id:
            resolved_order_amount = float(order.total)

    effective_payment_mode = "split" if splits else (payment_mode or "cash")

    payment = CustomerPayment(
        organization_id=org_id,
        customer_id=customer.id if customer is not None else None,
        invoice_id=invoice.id if invoice is not None else None,
        order_id=resolved_order_id,
        receipt_number=receipt_number or next_receipt_number(db, org_id),
        amount=round(amount, 2),
        payment_mode=effective_payment_mode,
        reference=reference,
        note=note,
        received_on=received_on or _now(),
        order_amount=resolved_order_amount,
        previous_pending=previous_pending,
        upi_id=upi_id,
        card_type=card_type,
        card_last_four=card_last_four,
        collection_instructions=collection_instructions,
        collected_by_user_id=collected_by_user_id,
        payment_proof_url=payment_proof_url,
    )
    db.add(payment)
    db.flush()

    # Persist child splits if provided
    if splits:
        for s in splits:
            s_mode = getattr(s, "payment_mode", None) or (s.get("payment_mode") if isinstance(s, dict) else None)
            s_amt = getattr(s, "amount", None) if hasattr(s, "amount") else (s.get("amount") if isinstance(s, dict) else None)
            s_ref = getattr(s, "reference", None) if hasattr(s, "reference") else (s.get("reference") if isinstance(s, dict) else None)
            s_upi = getattr(s, "upi_id", None) if hasattr(s, "upi_id") else (s.get("upi_id") if isinstance(s, dict) else None)
            s_ctype = getattr(s, "card_type", None) if hasattr(s, "card_type") else (s.get("card_type") if isinstance(s, dict) else None)
            s_clast4 = getattr(s, "card_last_four", None) if hasattr(s, "card_last_four") else (s.get("card_last_four") if isinstance(s, dict) else None)
            s_cinst = getattr(s, "collection_instructions", None) if hasattr(s, "collection_instructions") else (s.get("collection_instructions") if isinstance(s, dict) else None)
            split_row = PaymentSplit(
                organization_id=org_id,
                payment_id=payment.id,
                payment_mode=str(s_mode),
                amount=round(float(s_amt), 2),
                reference=s_ref,
                upi_id=s_upi,
                card_type=s_ctype,
                card_last_four=s_clast4,
                collection_instructions=s_cinst,
            )
            db.add(split_row)
        db.flush()

    # Persist multi-invoice allocations if provided
    if resolved_allocations:
        for inv_obj, alloc_amt in resolved_allocations:
            alloc_row = CustomerPaymentAllocation(
                organization_id=org_id,
                customer_payment_id=payment.id,
                invoice_id=inv_obj.id,
                amount=round(alloc_amt, 2),
            )
            db.add(alloc_row)
            apply_to_invoice(inv_obj, alloc_amt)
        db.flush()
    elif invoice is not None:
        apply_to_invoice(invoice, payment.amount)

    if customer is not None:
        customer.total_received = round((customer.total_received or 0) + payment.amount, 2)
        customer.recompute_outstanding()
        # 3. Capture authoritative remaining receivable AFTER payment is applied
        payment.remaining_receivable = float(customer.outstanding_balance or 0.0)
    else:
        payment.remaining_receivable = 0.0

    try:
        from app.services import accounting_service
        accounting_service.post_operational_document(db, org_id, "customer_payment", payment.id)
    except Exception as exc:
        raise ValueError(f"Failed to post payment to general ledger: {exc}") from exc

    # WhatsApp receipt to the customer -- sent only after the caller's transaction commits.
    from app.services import whatsapp_service
    whatsapp_service.queue_receipt(db, payment)

    return payment


_ARCHIVE_READY = False


def voided_archive_available(db: Session) -> bool:
    """True once the voided_customer_payments table exists (alembic/pending migration). Only a
    positive answer is cached, so the archive starts working as soon as the table appears."""
    global _ARCHIVE_READY
    if not _ARCHIVE_READY:
        from sqlalchemy import inspect
        try:
            _ARCHIVE_READY = inspect(db.connection()).has_table("voided_customer_payments")
        except Exception:
            return False
    return _ARCHIVE_READY


def _archive_voided(db: Session, payment: CustomerPayment, voided_by_id: str | None, source: str | None) -> None:
    """Keep the voided receipt (number and all) in voided_customer_payments. Nothing that
    reads payments looks at that table, so totals and balances are as if it never happened."""
    if not voided_archive_available(db):
        return
    from app.models import VoidedCustomerPayment

    def _iso(v):  # noqa: ANN001, ANN202
        return v.isoformat() if hasattr(v, "isoformat") else v

    snapshot = {c.name: _iso(getattr(payment, c.key, None)) for c in CustomerPayment.__table__.columns}
    snapshot["allocations"] = [{"invoice_id": a.invoice_id, "amount": a.amount} for a in (payment.allocations or [])]
    snapshot["splits"] = [{"method": getattr(sp, "method", None), "amount": getattr(sp, "amount", None),
                           "reference": getattr(sp, "reference", None)}
                          for sp in (getattr(payment, "splits", None) or [])]
    db.add(VoidedCustomerPayment(
        id=payment.id, organization_id=payment.organization_id, customer_id=payment.customer_id,
        receipt_number=payment.receipt_number, amount=payment.amount, payment_mode=payment.payment_mode,
        reference=payment.reference, note=payment.note, invoice_id=payment.invoice_id, order_id=payment.order_id,
        received_on=payment.received_on or datetime.now(timezone.utc),
        created_at=payment.created_at or datetime.now(timezone.utc),
        voided_at=datetime.now(timezone.utc), voided_by_id=voided_by_id, void_source=source, snapshot=snapshot,
    ))


def void(db: Session, payment: CustomerPayment, *, voided_by_id: str | None = None, source: str | None = None) -> None:
    """Reverse a payment and delete it, leaving every balance as if it never happened. The
    receipt itself is kept in voided_customer_payments (when that table exists)."""
    # Same locks as record(), first: the customer and the invoices whose figures move back.
    lock_for_payment(
        db, payment.customer_id,
        [a.invoice_id for a in (payment.allocations or [])] + [payment.invoice_id],
    )
    try:
        from app.models.accounting import JournalEntry
        from app.services import accounting_service
        entry = (
            db.query(JournalEntry)
            .filter(
                JournalEntry.organization_id == payment.organization_id,
                JournalEntry.source_type == "customer_payment",
                JournalEntry.source_id == payment.id,
                JournalEntry.status == "posted",
            )
            .first()
        )
        if entry:
            accounting_service.reverse_journal_entry(
                db, payment.organization_id, entry.id, reason=f"Voided payment {payment.receipt_number}"
            )
    except Exception:
        pass

    if payment.allocations:
        for alloc in payment.allocations:
            inv = db.get(Invoice, alloc.invoice_id)
            if inv is not None:
                apply_to_invoice(inv, -alloc.amount)
    elif payment.invoice_id:
        invoice = db.get(Invoice, payment.invoice_id)
        if invoice is not None:
            apply_to_invoice(invoice, -payment.amount)

    if payment.customer_id:
        customer = db.get(Customer, payment.customer_id)
        if customer is not None:
            customer.total_received = round((customer.total_received or 0) - payment.amount, 2)
            customer.recompute_outstanding()

    _archive_voided(db, payment, voided_by_id, source)
    db.delete(payment)

