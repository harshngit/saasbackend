from datetime import date, datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core import business_time
from app.core.database import get_db
from app.core.deps import (
    get_current_user,
    require_entitlement,
    require_permission,
    require_system_role,
    require_unlocked_org,
)
from app.core.pagination import paginate
from app.core.sorting import apply_sorting
from app.models import ATTENDANCE_TYPES, Attendance, SystemRole, User
from app.schemas.attendance import AttendanceOut, CheckInBody
from app.schemas.pagination import PaginatedResponse


router = APIRouter(
    prefix="/attendance",
    tags=["attendance"],
    dependencies=[Depends(require_entitlement("employee.attendance"))],
)

_mark = require_permission("attendance", "create")
_view = require_permission("attendance", "view")
_ADMIN = require_system_role(SystemRole.ADMIN)

ATTENDANCE_SORTABLE_FIELDS = {
    "day": Attendance.day,
    "date": Attendance.day,
    "office_check_in": Attendance.office_check_in,
    "check_in": Attendance.office_check_in,
    "final_check_out": Attendance.final_check_out,
    "check_out": Attendance.final_check_out,
    "employee": select(User.name).where(User.id == Attendance.user_id).scalar_subquery(),
    "employee_name": select(User.name).where(User.id == Attendance.user_id).scalar_subquery(),
    "user": select(User.name).where(User.id == Attendance.user_id).scalar_subquery(),
    "name": select(User.name).where(User.id == Attendance.user_id).scalar_subquery(),
    "created_at": Attendance.created_at,
}


def _date_range(date_from: str | None, date_to: str | None) -> tuple[date | None, date | None]:
    try:
        d_from = date.fromisoformat(date_from) if date_from else None
        d_to = date.fromisoformat(date_to) if date_to else None
    except ValueError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Dates must be YYYY-MM-DD")
    if d_from and d_to and d_from > d_to:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="date_from cannot be after date_to")
    return d_from, d_to


@router.post("/check-in", dependencies=[Depends(require_unlocked_org)], response_model=AttendanceOut, status_code=status.HTTP_201_CREATED)
def check_in(payload: CheckInBody, user: User = Depends(_mark), db: Session = Depends(get_db)) -> Attendance:
    """Record one of the four daily checkpoints for the logged-in user. The day is the
    organization's calendar day (a 01:00 IST check-in belongs to that IST date)."""
    today = business_time.today(business_time.org_timezone(db, user.organization_id))
    row = (
        db.query(Attendance)
        .filter(Attendance.user_id == user.id, Attendance.day == today)
        .first()
    )
    if row is None:
        row = Attendance(organization_id=user.organization_id, user_id=user.id, day=today)
        db.add(row)

    if getattr(row, payload.type) is not None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"'{payload.type}' already recorded today")

    # Enforce order: office_check_in is required before any subsequent checkpoint.
    # departure and return_to_office are optional for subsequent checkpoints / logout.
    if payload.type != "office_check_in" and row.office_check_in is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Record 'office_check_in' before '{payload.type}'",
        )

    setattr(row, payload.type, datetime.now(timezone.utc))
    db.commit()
    db.refresh(row)
    return row


@router.get("/me", response_model=PaginatedResponse[AttendanceOut])
def my_attendance(
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=100),
    sort_by: str | None = Query(default=None, description="Field to sort by"),
    sort_order: str = Query(default="asc", description="Sort order: asc or desc"),
    user: User = Depends(_view),
    date_from: str | None = Query(default=None),
    date_to: str | None = Query(default=None),
    db: Session = Depends(get_db),
) -> PaginatedResponse[AttendanceOut]:
    d_from, d_to = _date_range(date_from, date_to)
    query = db.query(Attendance).filter(Attendance.user_id == user.id)
    if d_from:
        query = query.filter(Attendance.day >= d_from)
    if d_to:
        query = query.filter(Attendance.day <= d_to)
    query = apply_sorting(
        query,
        sort_by=sort_by,
        sort_order=sort_order,
        sortable_fields=ATTENDANCE_SORTABLE_FIELDS,
        default_order=[Attendance.day.desc(), Attendance.id.desc()],
        secondary_key=Attendance.id.desc(),
    )
    return paginate(query, page=page, page_size=page_size)


@router.get("", response_model=PaginatedResponse[AttendanceOut])
def all_attendance(
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=100),
    sort_by: str | None = Query(default=None, description="Field to sort by"),
    sort_order: str = Query(default="asc", description="Sort order: asc or desc"),
    admin: User = Depends(_ADMIN),
    user_id: str | None = Query(default=None),
    date_from: str | None = Query(default=None),
    date_to: str | None = Query(default=None),
    db: Session = Depends(get_db),
) -> PaginatedResponse[AttendanceOut]:
    """Admin monitoring view — attendance across the firm's staff."""
    d_from, d_to = _date_range(date_from, date_to)
    query = db.query(Attendance).filter(Attendance.organization_id == admin.organization_id)
    if user_id:
        query = query.filter(Attendance.user_id == user_id)
    if d_from:
        query = query.filter(Attendance.day >= d_from)
    if d_to:
        query = query.filter(Attendance.day <= d_to)
    query = apply_sorting(
        query,
        sort_by=sort_by,
        sort_order=sort_order,
        sortable_fields=ATTENDANCE_SORTABLE_FIELDS,
        default_order=[Attendance.day.desc(), Attendance.id.desc()],
        secondary_key=Attendance.id.desc(),
    )
    return paginate(query, page=page, page_size=page_size)
