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
from app.schemas.attendance import (
    AttendanceAdminCreate,
    AttendanceCorrection,
    AttendanceOut,
    AttendanceSummaryOut,
    AttendanceSummaryStaff,
    CheckInBody,
)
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


def _with_names(db: Session, rows):  # noqa: ANN001, ANN202
    """Set `user_name` on attendance rows (one query) for AttendanceOut. Returns rows."""
    items = [r for r in rows if r is not None]
    ids = {r.user_id for r in items}
    names = dict(db.query(User.id, User.name).filter(User.id.in_(ids)).all()) if ids else {}
    for r in items:
        r.user_name = names.get(r.user_id)
    return rows


def _one_day(day: str | None) -> date | None:
    if not day:
        return None
    try:
        return date.fromisoformat(day)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="date must be YYYY-MM-DD")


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
    row.user_name = user.name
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
    result = paginate(query, page=page, page_size=page_size)
    _with_names(db, result.items)
    return result


@router.get("", response_model=PaginatedResponse[AttendanceOut])
def all_attendance(
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=100),
    sort_by: str | None = Query(default=None, description="Field to sort by"),
    sort_order: str = Query(default="asc", description="Sort order: asc or desc"),
    admin: User = Depends(_ADMIN),
    user_id: str | None = Query(default=None),
    day: str | None = Query(
        default=None, alias="date",
        description="One day, YYYY-MM-DD (the firm's calendar day). Wins over date_from / date_to"),
    date_from: str | None = Query(default=None),
    date_to: str | None = Query(default=None),
    db: Session = Depends(get_db),
) -> PaginatedResponse[AttendanceOut]:
    """Admin monitoring view — attendance across the firm's staff. Each row has
    `user_name`. Rows are per firm calendar day (the day the check-in was recorded on)."""
    one_day = _one_day(day)
    d_from, d_to = (one_day, one_day) if one_day else _date_range(date_from, date_to)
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
    result = paginate(query, page=page, page_size=page_size)
    _with_names(db, result.items)
    return result


# Not counted as staff in the summary: the firm's admin (Company Admin) accounts.
_NOT_STAFF_ROLES = (SystemRole.ADMIN.value, SystemRole.SUPER_ADMIN.value)


@router.get("/summary", response_model=AttendanceSummaryOut)
def attendance_summary(
    day: str | None = Query(default=None, alias="date", description="YYYY-MM-DD; default today (firm timezone)"),
    admin: User = Depends(_ADMIN),
    db: Session = Depends(get_db),
) -> AttendanceSummaryOut:
    """Admin only (same guard and firm scope as GET /attendance): one day's totals.

    Total Staff = the firm's active accounts (is_active, i.e. able to log in) whose
    system role is not admin -- so the Company Admin is left out, while every staff
    role, delivery partners included, counts. Inactive / deactivated staff are not
    counted. Attended = distinct counted staff with a login (office_check_in) that
    day; Not Attended = Total - Attended; Percentage = Attended / Total x 100, rounded
    to 2 decimals, 0 when Total is 0."""
    if day:
        try:
            target_day = date.fromisoformat(day)
        except ValueError:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="date must be YYYY-MM-DD")
    else:
        target_day = business_time.today(business_time.org_timezone(db, admin.organization_id))

    staff = [
        u for u in db.query(User)
        .filter(User.organization_id == admin.organization_id, User.is_active.is_(True))
        .order_by(User.name, User.id)
        if u.effective_system_role not in _NOT_STAFF_ROLES
    ]
    staff_ids = {u.id for u in staff}
    rows = {
        r.user_id: r
        for r in db.query(Attendance).filter(
            Attendance.organization_id == admin.organization_id,
            Attendance.day == target_day,
            Attendance.office_check_in.isnot(None),
        )
        if r.user_id in staff_ids
    }

    def _entry(u: User) -> AttendanceSummaryStaff:
        row = rows.get(u.id)
        return AttendanceSummaryStaff(
            id=u.id, name=u.name, employee_id=u.employee_id,
            login=row.office_check_in if row else None,
            logout=row.final_check_out if row else None,
        )

    total = len(staff)
    attended = len(rows)
    return AttendanceSummaryOut(
        date=target_day,
        total_staff=total,
        attended=attended,
        not_attended=max(total - attended, 0),
        attendance_percentage=round(attended / total * 100, 2) if total else 0.0,
        attended_staff=[_entry(u) for u in staff if u.id in rows],
        not_attended_staff=[_entry(u) for u in staff if u.id not in rows],
    )


# ------------------------------ Admin corrections ------------------------------
_CHECKPOINTS = ("office_check_in", "departure", "return_to_office", "final_check_out")


def _validate_checkpoints(row: Attendance) -> None:
    """office_check_in must exist before any later checkpoint, and the times that are
    set must run in order: check-in <= departure <= return <= final check-out."""
    times = [(name, getattr(row, name)) for name in _CHECKPOINTS]
    if row.office_check_in is None and any(t is not None for _, t in times[1:]):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail="office_check_in is required before any other checkpoint")
    previous = None
    for name, value in times:
        if value is None:
            continue
        value = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        if previous is not None and value < previous[1]:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                                detail=f"'{name}' cannot be earlier than '{previous[0]}'")
        previous = (name, value)


def _owned_attendance(db: Session, attendance_id: str, admin: User) -> Attendance:
    row = db.get(Attendance, attendance_id)
    if row is None or row.organization_id != admin.organization_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Attendance record not found")
    return row


@router.post("", dependencies=[Depends(require_unlocked_org)], response_model=AttendanceOut,
             status_code=status.HTTP_201_CREATED)
def admin_create_attendance(
    payload: AttendanceAdminCreate, admin: User = Depends(_ADMIN), db: Session = Depends(get_db)
) -> Attendance:
    """Admin only: record a day a staff member of this firm missed. 409 when that
    user already has a row for the day (edit it with PATCH instead)."""
    target = db.get(User, payload.user_id)
    if target is None or target.organization_id != admin.organization_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found in this firm")
    if db.query(Attendance.id).filter(Attendance.user_id == target.id, Attendance.day == payload.date).first():
        raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                            detail="Attendance for this user and date already exists. Edit it instead.")
    row = Attendance(organization_id=admin.organization_id, user_id=target.id, day=payload.date)
    for name in _CHECKPOINTS:
        setattr(row, name, getattr(payload, name))
    _validate_checkpoints(row)
    db.add(row)
    db.commit()
    db.refresh(row)
    row.user_name = target.name
    return row


@router.patch("/{attendance_id}", dependencies=[Depends(require_unlocked_org)], response_model=AttendanceOut)
def admin_correct_attendance(
    attendance_id: str, payload: AttendanceCorrection, admin: User = Depends(_ADMIN), db: Session = Depends(get_db)
) -> Attendance:
    """Admin only: correct a day's checkpoint times (send null to clear one).

    Send times with an offset (`+05:30`) or `Z`; a time without one is taken as UTC.
    422 when final_check_out is in the future, or falls on a different day (firm
    timezone) than office_check_in. The response has `working_minutes`."""
    row = _owned_attendance(db, attendance_id, admin)
    sent = payload.model_dump(exclude_unset=True)
    for name, value in sent.items():
        setattr(row, name, value)
    _validate_checkpoints(row)
    if "final_check_out" in sent and row.final_check_out is not None:
        _check_logout(db, row)
    db.commit()
    db.refresh(row)
    _with_names(db, [row])
    return row


# A logout this far ahead of the server clock still counts as "now" (device clocks drift).
_CLOCK_SLACK_SECONDS = 120


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _check_logout(db: Session, row: Attendance) -> None:
    """final_check_out may not be in the future, nor on another firm day than the login."""
    logout = _aware(row.final_check_out)
    if (logout - _now()).total_seconds() > _CLOCK_SLACK_SECONDS:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                            detail="final_check_out cannot be in the future")
    if row.office_check_in is not None:
        tz = business_time.org_timezone(db, row.organization_id)
        login_day = business_time.local_date(_aware(row.office_check_in), tz)
        logout_day = business_time.local_date(logout, tz)
        if login_day != logout_day:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"final_check_out must be on the same day as office_check_in ({login_day.isoformat()})",
            )


@router.delete("/{attendance_id}", dependencies=[Depends(require_unlocked_org)],
               status_code=status.HTTP_204_NO_CONTENT)
def admin_delete_attendance(
    attendance_id: str, admin: User = Depends(_ADMIN), db: Session = Depends(get_db)
) -> None:
    """Admin only: delete one day's attendance record."""
    db.delete(_owned_attendance(db, attendance_id, admin))
    db.commit()
