"""The firm's delivery vehicles.

Gated by the `vehicle_stock` module permission, so a dispatch or warehouse role can
manage the fleet without being an Admin.
"""

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core import partner_scope
from app.core.database import get_db
from app.core.deps import require_any_permission, require_entitlement, require_permission, require_unlocked_org
from app.core.pagination import paginate
from app.core.sorting import apply_sorting
from app.models import Delivery, User, Vehicle, VehicleAssignmentHistory, VehicleLoading
from app.schemas.bulk import BulkDelete, BulkDeleteResult
from app.schemas.pagination import PaginatedResponse
from app.services import activity_service
from app.schemas.vehicle import (
    DeliveryPartnerBrief,
    VehicleActivityOut,
    VehicleAssignmentHistoryOut,
    VehicleCreate,
    VehicleOut,
    VehicleUpdate,
)

router = APIRouter(
    prefix="/vehicles",
    tags=["vehicles"],
    dependencies=[Depends(require_entitlement("sales.vehicles"))],
)

# Vehicles screen = `vehicles` module (was vehicle_stock until client points 1229). The
# list and detail also serve the Vehicle Loading screen's vehicle picker.
_view = require_permission("vehicles", "view")
_pick = require_any_permission(("vehicles", "view"), ("vehicle_loading", "view"))
_create = require_permission("vehicles", "create")
_edit = require_permission("vehicles", "edit")
_delete = require_permission("vehicles", "delete")

VEHICLE_SORTABLE_FIELDS = {
    "vehicle_number": Vehicle.vehicle_number,
    "number": Vehicle.vehicle_number,
    "vehicle_name": Vehicle.vehicle_type,
    "vehicle_type": Vehicle.vehicle_type,
    "type": Vehicle.vehicle_type,
    "capacity_kg": Vehicle.capacity_kg,
    "capacity": Vehicle.capacity_kg,
    "status": Vehicle.status,
    "is_active": Vehicle.is_active,
    "assigned_delivery_partner": select(User.name).where(User.id == Vehicle.default_driver_id).scalar_subquery(),
    "driver": select(User.name).where(User.id == Vehicle.default_driver_id).scalar_subquery(),
    "created_at": Vehicle.created_at,
    "updated_at": Vehicle.updated_at,
}


def _org_id(user: User) -> str:
    if not user.organization_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="No organization on this account"
        )
    return user.organization_id


def _no_partner(db: Session, user: User) -> None:
    """Vehicles are back-office records: a Delivery Partner never creates, edits or deletes
    one, whatever its role grants (the partner is chosen at Vehicle Loading). Checked before
    the vehicle is looked up, so an unknown id gives 403 too. Admin Access is unchanged."""
    from app.services import delivery_service, role_service
    if not role_service.is_full_access(user) and delivery_service.is_delivery_partner(db, user):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail="A delivery partner cannot create, edit or delete vehicles")


def _owned(db: Session, vehicle_id: str, org_id: str, user: User | None = None) -> Vehicle:
    vehicle = db.get(Vehicle, vehicle_id)
    if vehicle is None or vehicle.organization_id != org_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Vehicle not found")
    # An own-scope Delivery Partner reaches only the vehicles tied to them.
    if user is not None and partner_scope.applies(db, user) and not partner_scope.sees_vehicle(db, user, vehicle):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Vehicle not found")
    return vehicle


def _number_taken(db: Session, org_id: str, number: str, exclude_id: str | None = None) -> bool:
    query = db.query(Vehicle).filter(
        Vehicle.organization_id == org_id, Vehicle.vehicle_number == number
    )
    if exclude_id is not None:
        query = query.filter(Vehicle.id != exclude_id)
    return db.query(query.exists()).scalar()


def _vehicle_out(vehicle: Vehicle) -> VehicleOut:
    out = VehicleOut.model_validate(vehicle)
    if vehicle.default_driver:
        out.assigned_delivery_partner = DeliveryPartnerBrief.model_validate(vehicle.default_driver)
    else:
        out.assigned_delivery_partner = None
    return out


@router.get("", response_model=PaginatedResponse[VehicleOut])
def list_vehicles(
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=100),
    sort_by: str | None = Query(default=None, description="Field to sort by"),
    sort_order: str = Query(default="asc", description="Sort order: asc or desc"),
    search: str | None = Query(default=None),
    is_active: bool | None = Query(default=None),
    status_filter: str | None = Query(default=None, alias="status"),
    default_driver_id: str | None = Query(default=None),
    user: User = Depends(_pick),
    db: Session = Depends(get_db),
) -> PaginatedResponse[VehicleOut]:
    query = db.query(Vehicle).filter(Vehicle.organization_id == _org_id(user))
    if partner_scope.applies(db, user):
        query = query.filter(partner_scope.vehicle_condition(user))
    if is_active is not None:
        query = query.filter(Vehicle.is_active == is_active)
    if status_filter:
        query = query.filter(Vehicle.status == status_filter)
    if default_driver_id:
        query = query.filter(Vehicle.default_driver_id == default_driver_id)
    if search:
        s = f"%{search.strip()}%"
        query = query.filter(
            or_(
                Vehicle.vehicle_number.ilike(s),
                Vehicle.vehicle_type.ilike(s),
            )
        )
    query = apply_sorting(
        query,
        sort_by=sort_by,
        sort_order=sort_order,
        sortable_fields=VEHICLE_SORTABLE_FIELDS,
        default_order=[Vehicle.vehicle_number.asc(), Vehicle.id.asc()],
        secondary_key=Vehicle.id.asc(),
    )
    p = paginate(query, page=page, page_size=page_size)
    return PaginatedResponse(
        items=[_vehicle_out(v) for v in p.items],
        total=p.total,
        page=p.page,
        page_size=p.page_size,
        total_pages=p.total_pages,
    )


@router.post("", response_model=VehicleOut, status_code=status.HTTP_201_CREATED)
def create_vehicle(
    payload: VehicleCreate,
    user: User = Depends(_create),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> VehicleOut:
    _no_partner(db, user)
    org_id = _org_id(user)
    if _number_taken(db, org_id, payload.vehicle_number):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="A vehicle with this number already exists"
        )

    # Compute status and is_active alignment
    vehicle_status = payload.status or ("active" if payload.is_active else "inactive")
    is_active = (vehicle_status == "active")

    if payload.default_driver_id:
        driver = db.get(User, payload.default_driver_id)
        if driver is None or driver.organization_id != org_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="default_driver_id is not an employee in your firm",
            )
        # Operational restriction: only active vehicles can be assigned a driver
        if vehicle_status != "active":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Cannot assign a driver to a vehicle in '{vehicle_status}' status. Vehicle must be active.",
            )

    vehicle = Vehicle(
        organization_id=org_id,
        vehicle_number=payload.vehicle_number,
        vehicle_type=payload.vehicle_type,
        capacity_kg=payload.capacity_kg,
        make=payload.make,
        model=payload.model,
        year=payload.year,
        notes=payload.notes,
        default_driver_id=payload.default_driver_id,
        status=vehicle_status,
        is_active=is_active,
    )
    db.add(vehicle)
    db.flush()

    if vehicle.default_driver_id:
        _clear_runs_for_reassignment(db, user, org_id, vehicle.id, vehicle.default_driver_id, None)
        assignment = VehicleAssignmentHistory(
            organization_id=org_id,
            vehicle_id=vehicle.id,
            delivery_partner_id=vehicle.default_driver_id,
            assigned_by_id=user.id,
            assigned_at=datetime.now(timezone.utc),
        )
        db.add(assignment)

    db.commit()
    db.refresh(vehicle)
    return _vehicle_out(vehicle)


def _clear_runs_for_reassignment(db: Session, user: User, org_id: str, vehicle_id: str | None,
                                 new_driver_id: str | None, old_driver_id: str | None) -> None:
    """A partner's assigned vehicle is about to change. Their open run on the vehicle they
    lose is closed automatically when settled (nothing left on it, no delivery out); one
    still holding stock or with deliveries out refuses the change with 409
    VEHICLE_SESSION_CONFLICT naming it. Stock is never moved between vehicles."""
    from app.services import vehicle_closure_service as vcs

    def _message(partner_id: str, run) -> str:  # noqa: ANN001
        partner = db.get(User, partner_id)
        who = partner.name if partner is not None else "This delivery partner"
        return (f"{who} still has an open vehicle run (session {run.id}) with "
                f"{vcs.remaining_units(run)} unit(s) on the vehicle and "
                f"{vcs.open_delivery_count(db, run)} delivery(ies) out. Close that run "
                f"(end of day + approval) before changing their vehicle.")

    if new_driver_id:
        run = vcs.active_run(db, org_id, new_driver_id)
        if run is not None and run.vehicle_id and run.vehicle_id != vehicle_id:
            if not vcs.is_settled(db, run):
                raise vcs.session_conflict(db, run, vehicle_id, _message(new_driver_id, run))
            vcs.auto_close_settled(db, user, run, "the partner's vehicle was changed")
    if old_driver_id and vehicle_id and old_driver_id != new_driver_id:
        run = vcs.active_run(db, org_id, old_driver_id)
        if run is not None and run.vehicle_id == vehicle_id:
            if not vcs.is_settled(db, run):
                raise vcs.session_conflict(db, run, None, _message(old_driver_id, run))
            vcs.auto_close_settled(db, user, run, "the vehicle was taken off the partner")


@router.get("/{vehicle_id}", response_model=VehicleOut)
def get_vehicle(
    vehicle_id: str, user: User = Depends(_pick), db: Session = Depends(get_db)
) -> VehicleOut:
    vehicle = _owned(db, vehicle_id, _org_id(user), user)
    return _vehicle_out(vehicle)


@router.patch("/{vehicle_id}", response_model=VehicleOut)
def update_vehicle(
    vehicle_id: str,
    payload: VehicleUpdate,
    user: User = Depends(_edit),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> VehicleOut:
    _no_partner(db, user)
    org_id = _org_id(user)
    vehicle = _owned(db, vehicle_id, org_id, user)
    data = payload.model_dump(exclude_unset=True)

    if data.get("vehicle_number") and _number_taken(
        db, org_id, data["vehicle_number"], exclude_id=vehicle.id
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="A vehicle with this number already exists"
        )

    # Resolve new status and is_active alignment
    new_status = vehicle.status
    if "status" in data and data["status"] is not None:
        new_status = data["status"]
    elif "is_active" in data and data["is_active"] is not None:
        new_status = "active" if data["is_active"] else "inactive"

    new_is_active = (new_status == "active")

    # Safety check: block status change to maintenance/inactive if an active loading session exists
    if new_status in ("maintenance", "inactive") and vehicle.status == "active":
        active_loading = (
            db.query(VehicleLoading)
            .filter(
                VehicleLoading.vehicle_id == vehicle.id,
                VehicleLoading.organization_id == org_id,
                VehicleLoading.status == "active",
            )
            .first()
        )
        if active_loading:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Cannot set vehicle to '{new_status}' status while it has an active loading session. Complete EOD return first.",
            )

    # Driver assignment handling
    driver_changed = False
    old_driver_id = vehicle.default_driver_id
    new_driver_id = old_driver_id

    if "default_driver_id" in data:
        new_driver_id = data["default_driver_id"]
        if new_driver_id is not None:
            driver = db.get(User, new_driver_id)
            if driver is None or driver.organization_id != org_id:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="default_driver_id is not an employee in your firm",
                )
            # Operational restriction: only active vehicles can be assigned a driver
            if new_status != "active":
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Cannot assign a driver to a vehicle in '{new_status}' status. Vehicle must be active.",
                )
        if new_driver_id != old_driver_id:
            driver_changed = True

    if driver_changed:
        _clear_runs_for_reassignment(db, user, org_id, vehicle.id, new_driver_id, old_driver_id)

    # Update model attributes
    for field, value in data.items():
        setattr(vehicle, field, value)

    vehicle.status = new_status
    vehicle.is_active = new_is_active

    # Record assignment history if driver changed
    if driver_changed:
        now = datetime.now(timezone.utc)
        # Close existing active assignment
        open_assignments = (
            db.query(VehicleAssignmentHistory)
            .filter(
                VehicleAssignmentHistory.vehicle_id == vehicle.id,
                VehicleAssignmentHistory.organization_id == org_id,
                VehicleAssignmentHistory.unassigned_at.is_(None),
            )
            .all()
        )
        for open_a in open_assignments:
            open_a.unassigned_at = now

        # Create new active assignment if driver is set
        if new_driver_id:
            db.add(
                VehicleAssignmentHistory(
                    organization_id=org_id,
                    vehicle_id=vehicle.id,
                    delivery_partner_id=new_driver_id,
                    assigned_by_id=user.id,
                    assigned_at=now,
                )
            )

    db.commit()
    db.refresh(vehicle)
    return _vehicle_out(vehicle)


@router.get("/{vehicle_id}/assignments", response_model=list[VehicleAssignmentHistoryOut])
def list_vehicle_assignments(
    vehicle_id: str,
    user: User = Depends(_view),
    db: Session = Depends(get_db),
) -> list[VehicleAssignmentHistoryOut]:
    """Retrieve historical driver assignments for a vehicle."""
    org_id = _org_id(user)
    vehicle = _owned(db, vehicle_id, org_id, user)

    history = (
        db.query(VehicleAssignmentHistory)
        .filter(
            VehicleAssignmentHistory.vehicle_id == vehicle.id,
            VehicleAssignmentHistory.organization_id == org_id,
        )
        .order_by(VehicleAssignmentHistory.assigned_at.desc())
        .all()
    )

    results = []
    for h in history:
        out = VehicleAssignmentHistoryOut.model_validate(h)
        if h.delivery_partner:
            out.assigned_delivery_partner = DeliveryPartnerBrief.model_validate(h.delivery_partner)
        else:
            out.assigned_delivery_partner = None
        results.append(out)
    return results


@router.get("/{vehicle_id}/activity", response_model=list[VehicleActivityOut])
def get_vehicle_activity(
    vehicle_id: str,
    user: User = Depends(_view),
    db: Session = Depends(get_db),
) -> list[VehicleActivityOut]:
    """Lightweight aggregation API for Vehicle Detail Activity timeline."""
    org_id = _org_id(user)
    vehicle = _owned(db, vehicle_id, org_id, user)
    activities = []

    # 1. Driver Assignments / Unassignments
    assignments = (
        db.query(VehicleAssignmentHistory)
        .filter(
            VehicleAssignmentHistory.vehicle_id == vehicle.id,
            VehicleAssignmentHistory.organization_id == org_id,
        )
        .all()
    )
    for a in assignments:
        driver_name = a.delivery_partner.name if a.delivery_partner else "Driver"
        activities.append(
            VehicleActivityOut(
                type="vehicle_assigned",
                timestamp=a.assigned_at,
                description=f"Assigned driver: {driver_name}",
                reference_type="user",
                reference_id=a.delivery_partner_id,
            )
        )
        if a.unassigned_at:
            activities.append(
                VehicleActivityOut(
                    type="vehicle_unassigned",
                    timestamp=a.unassigned_at,
                    description=f"Unassigned driver: {driver_name}",
                    reference_type="user",
                    reference_id=a.delivery_partner_id,
                )
            )

    # 2. Vehicle Loading Sessions
    loadings = (
        db.query(VehicleLoading)
        .filter(
            VehicleLoading.vehicle_id == vehicle.id,
            VehicleLoading.organization_id == org_id,
        )
        .all()
    )
    for l in loadings:
        dp_name = l.delivery_partner.name if l.delivery_partner else "Partner"
        activities.append(
            VehicleActivityOut(
                type="vehicle_loaded",
                timestamp=l.date or l.created_at,
                description=f"Vehicle loading session ({l.status}) for {dp_name}",
                reference_type="vehicle_loading",
                reference_id=l.id,
            )
        )

    # 3. Linked Deliveries
    deliveries = (
        db.query(Delivery)
        .filter(
            Delivery.vehicle_id == vehicle.id,
            Delivery.organization_id == org_id,
        )
        .all()
    )
    for d in deliveries:
        activities.append(
            VehicleActivityOut(
                type="delivery_linked",
                timestamp=d.created_at,
                description=f"Delivery {d.delivery_note_number} linked ({d.status})",
                reference_type="delivery",
                reference_id=d.id,
            )
        )

    activities.sort(key=lambda x: x.timestamp, reverse=True)
    return activities


@router.post("/bulk-delete", response_model=BulkDeleteResult)
@router.delete("/bulk-delete", response_model=BulkDeleteResult)
def bulk_delete_vehicles(
    payload: BulkDelete,
    user: User = Depends(_delete),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> BulkDeleteResult:
    """Bulk delete delivery vehicles.

    Refused if any vehicle is referenced in delivery records or has an active loading session.
    Atomic (all-or-nothing).
    """
    _no_partner(db, user)
    org_id = _org_id(user)
    unique_ids = list(dict.fromkeys(payload.ids))
    vehicles = (
        db.query(Vehicle)
        .filter(Vehicle.id.in_(unique_ids), Vehicle.organization_id == org_id)
        .all()
    )
    if len(vehicles) != len(unique_ids):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="One or more vehicles not found in your organization",
        )
    for v in vehicles:
        used = db.query(Delivery).filter(Delivery.vehicle_id == v.id).count()
        if used > 0:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Vehicle '{v.vehicle_number}' cannot be deleted because it is referenced by delivery records. Set is_active false instead.",
            )
        active_loading = (
            db.query(VehicleLoading)
            .filter(
                VehicleLoading.vehicle_id == v.id,
                VehicleLoading.organization_id == org_id,
                VehicleLoading.status == "active",
            )
            .first()
        )
        if active_loading:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Vehicle '{v.vehicle_number}' has an active loading session. Complete EOD return first.",
            )

    try:
        # Audit trail: one entry per vehicle, written in the same transaction as the
        # delete, so it exists exactly when the delete happened (a refused or failed
        # batch leaves neither).
        for v in vehicles:
            activity_service.record(
                db, org_id, user, "vehicle", "Vehicle deleted",
                f"{v.vehicle_number} deleted (bulk delete of {len(vehicles)})",
                entity_type="vehicle", entity_id=v.id, action="deleted",
            )
            db.delete(v)
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Cannot delete vehicles due to database integrity constraints: {exc.orig}",
        ) from exc
    return BulkDeleteResult(deleted=len(unique_ids))


@router.delete("/{vehicle_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_vehicle(
    vehicle_id: str,
    user: User = Depends(_delete),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> None:
    """Remove a vehicle. Refused while a delivery still names it — a challan already
    records that this van carried the goods. Deactivate it instead."""
    _no_partner(db, user)
    org_id = _org_id(user)
    vehicle = _owned(db, vehicle_id, org_id, user)
    used = db.query(Delivery).filter(Delivery.vehicle_id == vehicle.id).count()
    if used:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"{used} delivery(s) name this vehicle. Set is_active false instead.",
        )
    # Audit trail, in the same transaction as the delete (see bulk_delete_vehicles).
    activity_service.record(
        db, org_id, user, "vehicle", "Vehicle deleted", f"{vehicle.vehicle_number} deleted",
        entity_type="vehicle", entity_id=vehicle.id, action="deleted",
    )
    db.delete(vehicle)
    db.commit()
