"""Closing a vehicle run: the partner (or an Admin) submits, an Admin / Accountant approves.

    active ──submit──► pending_approval ──approve──► closed   (returned stock -> warehouse)
       ▲                     │
       └──────reject─────────┘   (corrected and resubmitted)

- Nothing closes a run by itself: also when loaded = delivered + returned the run waits
  for approval.
- Submit (POST /vehicle-stock/{id}/end-of-day): every line of the run gets its returned
  quantity -- the value sent for it, else what is left on the vehicle (loaded + extra -
  delivered, less what is still loaded for the partner's deliveries that are out). No line
  can be left out. Nothing moves in the warehouse yet; the run is frozen (no extra load,
  edit or delivery against it).
- Approve: the run closes and each line's returned quantity is added to the run's
  warehouse, once. The status change is a conditional UPDATE (pending_approval -> closed)
  made before any stock moves, on the row-locked run: of two approvals (repeated or
  concurrent) only the one that changed the row moves stock; the other gets 409.
- Reject: the run is active again, returned quantities back to 0; the submission is kept
  with its quantities and the reason.
- Resubmit after a reject: the run's closure row is reused (one record per run). The
  rejected submission is first copied into its `review_history`, then the row is pending
  again with the new figures.
- A run from an earlier day can always be submitted (today's Day-End does not block it:
  nothing moves in the warehouse on submit). A run started today follows today's Day-End
  lock as before (409 DAY_END_CLOSED once that Day-End is submitted / approved).
"""
from __future__ import annotations

from datetime import datetime, timezone

from fastapi import HTTPException, status
from sqlalchemy import func, update
from sqlalchemy.orm import Session

from app.core import business_time
from app.core.locking import lock_owned
from app.models import Delivery, DeliveryItem, User, VehicleLoading, VehicleLoadingClosure
from app.models.vehicle_loading_closure import CLOSURE_APPROVED, CLOSURE_PENDING, CLOSURE_REJECTED

RUN_ACTIVE = "active"
RUN_PENDING = "pending_approval"
RUN_CLOSED = "closed"

# Deliveries still out with the partner: their loaded goods stay on the vehicle.
_OUT_DELIVERY_STATUSES = ("loaded", "in_transit")

_TABLE_READY = False


def table_ready(db: Session) -> bool:
    """True once vehicle_loading_closures exists (only a positive answer is cached)."""
    global _TABLE_READY
    if not _TABLE_READY:
        from sqlalchemy import inspect
        try:
            _TABLE_READY = inspect(db.connection()).has_table("vehicle_loading_closures")
        except Exception:  # noqa: BLE001
            return False
    return _TABLE_READY


def _conflict(code: str, message: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_409_CONFLICT, detail={"code": code, "message": message})


def is_reviewer(db: Session, user: User) -> bool:
    """Admin (full access, Admin Access roles included), a role with Vehicle Closures >
    Approve, or the Accountant role (default or legacy). Never a Delivery Partner unless
    their role has Admin Access."""
    from app.models import UserRole
    from app.services import role_service
    from app.core.deps import has_permission

    if role_service.is_full_access(user):
        return True
    # A Delivery Partner never reviews closures, even with Deliveries > Approve (they would
    # approve their own runs' stock returns).
    from app.services import delivery_service
    if delivery_service.is_delivery_partner(db, user):
        return False
    if user.role == UserRole.ACCOUNTANT:
        return True
    role = role_service.role_for(db, user)
    if role is not None and (role.name or "").strip().lower() == "accountant":
        return True
    # Vehicle Closures > Approve (client points 1229); a role with no Vehicle Closures row
    # is judged by Deliveries > Approve, as before (app.core.permissions.LEGACY_ACTION_SOURCES).
    return has_permission(db, user, "vehicle_closures", "approve")


def require_reviewer(db: Session, user: User) -> None:
    if not is_reviewer(db, user):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail="Only an Admin or an Accountant can approve or reject a vehicle stock closure")


def latest(db: Session, loading_ids: list[str]) -> dict[str, VehicleLoadingClosure]:
    """The newest closure submission of each run (one query)."""
    if not loading_ids or not table_ready(db):
        return {}
    rows = (db.query(VehicleLoadingClosure)
            .filter(VehicleLoadingClosure.loading_id.in_(loading_ids))
            .order_by(VehicleLoadingClosure.submitted_at, VehicleLoadingClosure.id)
            .all())
    return {row.loading_id: row for row in rows}


def history(db: Session, loading_id: str) -> list[VehicleLoadingClosure]:
    if not table_ready(db):
        return []
    return (db.query(VehicleLoadingClosure)
            .filter(VehicleLoadingClosure.loading_id == loading_id)
            .order_by(VehicleLoadingClosure.submitted_at.desc(), VehicleLoadingClosure.id.desc())
            .all())


def _out_for_deliveries(db: Session, org_id: str, partner_id: str) -> dict[tuple[str, str | None], int]:
    rows = (
        db.query(DeliveryItem.product_id, DeliveryItem.variant_id,
                 func.sum(DeliveryItem.loaded_quantity - DeliveryItem.delivered_quantity))
        .join(Delivery, Delivery.id == DeliveryItem.delivery_id)
        .filter(Delivery.organization_id == org_id, Delivery.delivery_partner_id == partner_id,
                Delivery.status.in_(_OUT_DELIVERY_STATUSES))
        .group_by(DeliveryItem.product_id, DeliveryItem.variant_id)
        .all()
    )
    return {(p, v): max(int(round(float(q or 0))), 0) for p, v, q in rows if p}


def _remaining(line) -> int:  # noqa: ANN001
    return max((line.loaded_qty or 0) + (line.extra_qty or 0) - (line.delivered_qty or 0), 0)


def submit(db: Session, user: User, loading: VehicleLoading, items: list, note: str | None) -> VehicleLoading:
    """Submit the run for closure. `items`: EndOfDayItem-like objects (loading_item_id or
    product_id + variant_id, returned_qty or None). Commits."""
    if not table_ready(db):
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail="Vehicle stock closure is not available yet (database migration pending)")
    org_id = loading.organization_id
    loading = lock_owned(db, VehicleLoading, loading.id, org_id)
    if loading.status == RUN_PENDING:
        raise _conflict("CLOSURE_PENDING", "This vehicle run is already waiting for approval.")
    if loading.status != RUN_ACTIVE:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Loading session is not active")
    # A run started today follows today's Day-End lock (409 DAY_END_CLOSED once it is
    # submitted / approved), as before. A run from an earlier day can always be submitted.
    tz = business_time.org_timezone(db, org_id)
    if business_time.local_date(loading.date, tz) >= business_time.today(tz):
        from app.services import day_end_service
        day_end_service.require_stock_day_open(db, org_id, loading.delivery_partner_id)

    sent: dict[str, int | None] = {}
    for it in items or []:
        line = None
        if getattr(it, "loading_item_id", None):
            line = next((x for x in loading.items if x.id == it.loading_item_id), None)
        elif getattr(it, "product_id", None):
            line = next((x for x in loading.items
                         if x.product_id == it.product_id and x.variant_id == it.variant_id), None)
        if line is None:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                                detail="Item not found in this loading session.")
        sent[line.id] = it.returned_qty

    out = _out_for_deliveries(db, org_id, loading.delivery_partner_id)
    snapshot = []
    for line in loading.items:
        remaining = _remaining(line)
        held = min(out.get((line.product_id, line.variant_id), 0), remaining)
        value = sent.get(line.id)
        auto = value is None
        if auto:
            value = remaining - held
        elif value > remaining:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(f"Returned quantity ({value}) cannot exceed available vehicle stock ({remaining}) "
                        f"for {line.product_name}."),
            )
        line.returned_qty = int(value)
        snapshot.append({
            "loading_item_id": line.id, "product_id": line.product_id, "variant_id": line.variant_id,
            "product_name": line.product_name, "loaded_qty": line.loaded_qty or 0,
            "extra_qty": line.extra_qty or 0, "delivered_qty": line.delivered_qty or 0,
            "returned_qty": int(value), "auto_filled": auto,
            # For the approver: why returned_qty is what it is.
            "remaining_qty": remaining, "held_for_open_deliveries_qty": held,
            "expected_return_qty": remaining - held,
            "left_on_vehicle_qty": max(remaining - int(value), 0),
        })

    loading.status = RUN_PENDING
    clean_note = (note or "").strip() or None
    existing = _newest(db, loading.id)
    if existing is not None and existing.status == CLOSURE_REJECTED:
        # Resubmission after a reject: one reconciliation record per run. The rejected
        # submission moves into review_history; the row goes back to pending with the
        # new figures. (The run row is locked above, so two submits cannot race here.)
        past = list(existing.review_history or [])
        past.append({
            "items": existing.items or [], "note": existing.note,
            "submitted_by_id": existing.submitted_by_id,
            "submitted_at": _iso(existing.submitted_at),
            "reviewed_by_id": existing.reviewed_by_id,
            "reviewed_at": _iso(existing.reviewed_at),
            "rejection_reason": existing.rejection_reason,
        })
        existing.review_history = past
        existing.status = CLOSURE_PENDING
        existing.items = snapshot
        existing.note = clean_note
        existing.submitted_by_id = user.id
        existing.submitted_at = datetime.now(timezone.utc)
        existing.reviewed_by_id = None
        existing.reviewed_at = None
        existing.review_note = None
        existing.rejection_reason = None
    else:
        db.add(VehicleLoadingClosure(
            organization_id=org_id, loading_id=loading.id, status=CLOSURE_PENDING, items=snapshot,
            note=clean_note, submitted_by_id=user.id,
        ))
    db.commit()
    db.refresh(loading)
    return loading


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _newest(db: Session, loading_id: str) -> VehicleLoadingClosure | None:
    return (db.query(VehicleLoadingClosure)
            .filter(VehicleLoadingClosure.loading_id == loading_id)
            .order_by(VehicleLoadingClosure.submitted_at.desc(), VehicleLoadingClosure.id.desc())
            .first())


def _pending(db: Session, loading_id: str) -> VehicleLoadingClosure | None:
    return (db.query(VehicleLoadingClosure)
            .filter(VehicleLoadingClosure.loading_id == loading_id,
                    VehicleLoadingClosure.status == CLOSURE_PENDING)
            .order_by(VehicleLoadingClosure.submitted_at.desc())
            .first())


def _owned_run(db: Session, loading_id: str, org_id: str) -> VehicleLoading:
    loading = lock_owned(db, VehicleLoading, loading_id, org_id)
    if loading is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Vehicle loading session not found")
    return loading


def _move_status(db: Session, loading: VehicleLoading, to: str) -> None:
    """pending_approval -> `to`, only if the row still is pending (one winner)."""
    result = db.execute(
        update(VehicleLoading)
        .where(VehicleLoading.id == loading.id, VehicleLoading.organization_id == loading.organization_id,
               VehicleLoading.status == RUN_PENDING)
        .values(status=to, updated_at=datetime.now(timezone.utc))
        .execution_options(synchronize_session=False)
    )
    if result.rowcount != 1:
        db.rollback()
        raise _conflict("CLOSURE_NOT_PENDING", "This vehicle run is not waiting for approval (already reviewed?).")


def approve(db: Session, user: User, loading_id: str, org_id: str, note: str | None) -> VehicleLoading:
    """Close the run and return its returned quantities to the warehouse, once. Commits."""
    from app.services import stock_service
    from app.services.tracking_service import TrackingError

    require_reviewer(db, user)
    loading = _owned_run(db, loading_id, org_id)
    if loading.status != RUN_PENDING:
        raise _conflict("CLOSURE_NOT_PENDING", "This vehicle run is not waiting for approval (already reviewed?).")
    if loading.delivery_partner_id == user.id and not _is_full(user):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="You cannot approve your own vehicle run")

    wh_id = loading.warehouse_id or stock_service.default_warehouse(db, org_id).id
    warehouse = stock_service.owned_warehouse(db, wh_id, org_id, require_active=True)
    if warehouse is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid source warehouse for EOD return")

    _move_status(db, loading, RUN_CLOSED)   # first: a second approval stops here
    try:
        for line in loading.items:
            qty = int(line.returned_qty or 0)
            if qty <= 0 or not line.product_id:
                continue
            stock_service.adjust_on_hand(
                db, org_id, warehouse.id, line.product_id, line.variant_id, qty,
                movement_type="adjustment",
                note=f"Vehicle End-of-Day Return (Session: {loading.id[:8]})",
                created_by=user.id,
            )
    except TrackingError as exc:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    closure = _pending(db, loading.id)
    if closure is not None:
        closure.status = CLOSURE_APPROVED
        closure.reviewed_by_id = user.id
        closure.reviewed_at = datetime.now(timezone.utc)
        closure.review_note = (note or "").strip() or None
    db.commit()
    db.expire_all()
    return db.get(VehicleLoading, loading.id)


def reject(db: Session, user: User, loading_id: str, org_id: str, reason: str | None) -> VehicleLoading:
    """Back to active, returned quantities cleared; the submission keeps its figures. Commits."""
    require_reviewer(db, user)
    if not reason or not reason.strip():
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="A rejection reason is required")
    loading = _owned_run(db, loading_id, org_id)
    if loading.status != RUN_PENDING:
        raise _conflict("CLOSURE_NOT_PENDING", "This vehicle run is not waiting for approval (already reviewed?).")
    if loading.delivery_partner_id == user.id and not _is_full(user):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="You cannot review your own vehicle run")
    _move_status(db, loading, RUN_ACTIVE)
    for line in loading.items:
        line.returned_qty = 0
    closure = _pending(db, loading.id)
    if closure is not None:
        closure.status = CLOSURE_REJECTED
        closure.reviewed_by_id = user.id
        closure.reviewed_at = datetime.now(timezone.utc)
        closure.rejection_reason = reason.strip()
    db.commit()
    db.expire_all()
    return db.get(VehicleLoading, loading.id)


def _is_full(user: User) -> bool:
    from app.services import role_service
    return role_service.is_full_access(user)


def pending_runs(db: Session, org_id: str) -> list[VehicleLoading]:
    return (db.query(VehicleLoading)
            .filter(VehicleLoading.organization_id == org_id, VehicleLoading.status == RUN_PENDING)
            .order_by(VehicleLoading.date, VehicleLoading.id)
            .all())


def previous_day_runs(db: Session, org_id: str) -> list[VehicleLoading]:
    """Runs started before today (firm's timezone) that are still open or waiting for approval."""
    tz = business_time.org_timezone(db, org_id)
    start = business_time.day_start(business_time.today(tz), tz)
    return (db.query(VehicleLoading)
            .filter(VehicleLoading.organization_id == org_id,
                    VehicleLoading.status.in_((RUN_ACTIVE, RUN_PENDING)),
                    VehicleLoading.date < start)
            .order_by(VehicleLoading.date, VehicleLoading.id)
            .all())
