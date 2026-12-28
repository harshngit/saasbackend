"""Demo requests from the landing page, worked by platform staff like support tickets.

Reused from the ticket module and the rest of the app (none of them changed):
- who is who: support_service.is_platform_user / is_super_admin (no organization, active,
  platform role on the stored system_role);
- numbering: the platform-wide counter the TKT series uses (numbering_service), series
  DEMO -> DEMO-YYYY-NNNN, atomic UPDATE ... RETURNING, so concurrent submits never share
  a number;
- rate limits: rate_limit_service (DB events, advisory lock per key on PostgreSQL);
- notifications: notification_service.notify, created in a savepoint like the ticket ones;
- email: email_service.send_email, after the commit, best effort;
- pagination: app.core.pagination.paginate; dates: business_time (Asia/Kolkata).

Access (mirrors tickets: Super Admin runs everything, platform staff work their own):
- Super Admin: every request, assign / re-assign, priority, stats.
- Platform staff (Sales Manager): only the requests assigned to them -- list, view,
  comment, change status. Anything else is 404 (not theirs) or 403 (Super Admin only).
"""

import logging
from datetime import date, datetime, timedelta, timezone

from fastapi import HTTPException, status
from sqlalchemy import func, or_
from sqlalchemy.orm import Session, selectinload

from app.core import business_time
from app.core.pagination import paginate
from app.core.phone import normalize_indian_mobile
from app.models import SystemRole, User
from app.models.demo_request import (
    BUSINESS_TYPES,
    DEMO_STATUSES,
    USER_AGENT_MAX,
    DemoRequest,
    DemoRequestComment,
    DemoRequestEvent,
)
from app.schemas.demo_request import (
    DemoAssign,
    DemoCommentCreate,
    DemoPriorityUpdate,
    DemoRequestCommentOut,
    DemoRequestCreate,
    DemoRequestEventOut,
    DemoRequestListItem,
    DemoRequestOut,
    DemoRequestPage,
    DemoStatsOut,
    DemoStatusUpdate,
    DemoUserBrief,
)
from app.services import notification_service, numbering_service, rate_limit_service
from app.services.support_service import is_platform_user, is_super_admin

logger = logging.getLogger("crm.demo_requests")

SERIES = "DEMO"
DUPLICATE_WINDOW = timedelta(hours=24)
SCOPE_IP = "demo_request_ip"
SCOPE_EMAIL = "demo_request_email"
SCOPE_PHONE = "demo_request_phone"
LIMIT_IP: rate_limit_service.Rules = ((5, timedelta(hours=1)),)
LIMIT_EMAIL: rate_limit_service.Rules = ((3, timedelta(days=1)),)
TERMINAL = ("resolved", "closed")
THANK_YOU = "Thank you! Our team will contact you shortly to schedule your demo."
_NOT_FOUND = "Demo request not found"

# Allowed moves. Reopening (resolved / closed -> in_progress) is allowed, like tickets.
TRANSITIONS: dict[str, tuple[str, ...]] = {
    "new": ("contacted", "demo_scheduled", "in_progress", "resolved", "closed"),
    "contacted": ("demo_scheduled", "in_progress", "resolved", "closed"),
    "demo_scheduled": ("contacted", "in_progress", "resolved", "closed"),
    "in_progress": ("contacted", "demo_scheduled", "resolved", "closed"),
    "resolved": ("in_progress", "closed"),
    "closed": ("in_progress",),
}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _http(code: int, detail: str) -> HTTPException:
    return HTTPException(status_code=code, detail=detail)


def _safe_notify(db: Session, fn, *args) -> None:  # noqa: ANN001
    """As in support_service: the request's own rows are flushed first, then the
    notification goes in a savepoint, so a notification failure never loses the request."""
    db.flush()
    try:
        with db.begin_nested():
            fn(db, *args)
    except Exception:  # noqa: BLE001
        logger.exception("Demo request notification failed (%s)", getattr(fn, "__name__", fn))


def super_admins(db: Session) -> list[User]:
    return (
        db.query(User)
        .filter(User.organization_id.is_(None), User.is_active.is_(True),
                User.system_role == SystemRole.SUPER_ADMIN.value)
        .order_by(User.id)
        .all()
    )


def _link(req: DemoRequest) -> str:
    return f"/admin/demo-requests/{req.id}"


def _notify_created(db: Session, req: DemoRequest) -> None:
    for admin in super_admins(db):
        notification_service.notify(
            db, admin.id, f"New demo request {req.request_number}",
            f"{req.name}{' (' + req.company_name + ')' if req.company_name else ''} asked for a demo.",
            type="platform", link=_link(req), dedupe_key=f"demo_request_created:{req.id}",
        )


def _notify_assigned(db: Session, req: DemoRequest, actor_id: str) -> None:
    if not req.assigned_to_user_id or req.assigned_to_user_id == actor_id:
        return
    notification_service.notify(
        db, req.assigned_to_user_id, f"Demo request {req.request_number} assigned to you",
        f"{req.name} asked for a demo.", type="platform", link=_link(req),
        dedupe_key=f"demo_request_assigned:{req.id}:{req.assigned_at.isoformat() if req.assigned_at else ''}",
    )


def _event(db: Session, req: DemoRequest, event_type: str, actor_id: str | None, *,
           from_value: str | None = None, to_value: str | None = None, note: str | None = None,
           moment: datetime | None = None) -> None:
    db.add(DemoRequestEvent(demo_request_id=req.id, event_type=event_type, from_value=from_value,
                            to_value=to_value, note=note, actor_user_id=actor_id, created_at=moment or _now()))


# ------------------------------------------------------------------ public submit


def _clean_phone(raw: str) -> str:
    """+91XXXXXXXXXX. Spaces, hyphens, dots and brackets are dropped first; what is left
    must be digits (with an optional leading +) and a valid Indian mobile number."""
    cleaned = raw
    for char in (" ", "-", "(", ")", "."):
        cleaned = cleaned.replace(char, "")
    digits = cleaned[1:] if cleaned.startswith("+") else cleaned
    e164 = normalize_indian_mobile(cleaned) if digits.isdigit() else None
    if e164 is None:
        raise _http(status.HTTP_422_UNPROCESSABLE_ENTITY,
                    "phone must be a valid Indian mobile number (10 digits, with or without +91)")
    return e164


def submit(db: Session, payload: DemoRequestCreate, *, ip: str, user_agent: str | None) -> tuple[DemoRequest | None, bool]:
    """(request, created). Honeypot filled: (None, False), nothing saved. The same email or
    phone within 24 hours: (that request, False). Over the rate limit: 429."""
    if payload.website:
        logger.info("demo request: honeypot filled, not saved")
        return None, False
    phone = _clean_phone(payload.phone)
    email = str(payload.email).strip().lower()
    if payload.business_type is not None and payload.business_type not in BUSINESS_TYPES:
        raise _http(status.HTTP_422_UNPROCESSABLE_ENTITY, "Unknown business_type")

    # Serialize concurrent submits for the same IP / email / phone (PostgreSQL), so the
    # duplicate check and the counts below see each other.
    rate_limit_service.hold(db, (SCOPE_IP, ip), (SCOPE_EMAIL, email), (SCOPE_PHONE, phone))
    moment = _now()
    earlier = (
        db.query(DemoRequest)
        .filter(or_(DemoRequest.email == email, DemoRequest.phone == phone),
                DemoRequest.created_at > moment - DUPLICATE_WINDOW)
        .order_by(DemoRequest.created_at.desc())
        .first()
    )
    if earlier is not None:
        return earlier, False
    if (rate_limit_service.exceeded(db, SCOPE_IP, ip, LIMIT_IP)
            or rate_limit_service.exceeded(db, SCOPE_EMAIL, email, LIMIT_EMAIL)):
        raise _http(status.HTTP_429_TOO_MANY_REQUESTS, "Too many demo requests. Please try again later.")

    year = numbering_service.get_business_year()
    number = numbering_service._allocate_next(  # noqa: SLF001 -- the TKT counter, series DEMO
        db, numbering_service.GLOBAL_SEQUENCE_OWNER, None, SERIES, year, f"{SERIES}-{year}-")
    req = DemoRequest(
        request_number=number, name=payload.name, phone=phone, email=email,
        company_name=payload.company_name, business_type=payload.business_type, message=payload.message,
        status="new", source="landing_page", ip_address=(ip or None) and ip[:64],
        user_agent=(user_agent or None) and user_agent[:USER_AGENT_MAX],
        created_at=moment, updated_at=moment,
    )
    db.add(req)
    db.flush()
    _event(db, req, "created", None, to_value="new", moment=moment)
    rate_limit_service.record(db, SCOPE_IP, ip)
    rate_limit_service.record(db, SCOPE_EMAIL, email)
    _safe_notify(db, _notify_created, req)
    db.commit()
    return req, True


def email_super_admins(request_id: str) -> None:
    """After the commit (a background task): one email per active Super Admin through the
    existing email service. Failures are logged, never raised."""
    from app.core.database import SessionLocal
    from app.services import email_service

    with SessionLocal() as db:
        req = db.get(DemoRequest, request_id)
        if req is None:
            return
        recipients = [u.email for u in super_admins(db) if u.email]
        lines = [
            f"Request: {req.request_number}", f"Name: {req.name}", f"Phone: {req.phone}", f"Email: {req.email}",
            f"Company: {req.company_name or '-'}", f"Business type: {req.business_type or '-'}",
            f"What they want to see: {req.message or '-'}",
        ]
        subject, body = f"New demo request {req.request_number}", "\n".join(lines)
    for to in recipients:
        try:
            email_service.send_email(to, subject, body)
        except Exception:  # noqa: BLE001
            logger.warning("demo request email to a Super Admin failed (%s)", subject)


# ------------------------------------------------------------------ platform side


def require_platform(user: User) -> User:
    if not is_platform_user(user):
        raise _http(status.HTTP_403_FORBIDDEN, "You do not have permission to perform this action")
    return user


def require_super_admin(user: User) -> User:
    if not is_super_admin(user):
        raise _http(status.HTTP_403_FORBIDDEN, "Only a Super Admin can do this")
    return user


def _load(db: Session, actor: User, request_id: str, *, lock: bool = False) -> DemoRequest:
    query = db.query(DemoRequest).filter(DemoRequest.id == request_id)
    if not is_super_admin(actor):
        query = query.filter(DemoRequest.assigned_to_user_id == actor.id)
    req = query.populate_existing().with_for_update(of=DemoRequest).first() if lock else query.first()
    if req is None:
        raise _http(status.HTTP_404_NOT_FOUND, _NOT_FOUND)
    return req


def _brief(db: Session, user_id: str | None) -> DemoUserBrief | None:
    user = db.get(User, user_id) if user_id else None
    return DemoUserBrief(id=user.id, name=user.name, email=user.email) if user else None


def _list_item(db: Session, req: DemoRequest) -> DemoRequestListItem:
    return DemoRequestListItem(
        id=req.id, request_number=req.request_number, name=req.name, phone=req.phone, email=req.email,
        company_name=req.company_name, business_type=req.business_type, message=req.message,
        status=req.status, priority=req.priority, source=req.source,
        assigned_to=_brief(db, req.assigned_to_user_id), assigned_at=req.assigned_at,
        resolved_at=req.resolved_at, closed_at=req.closed_at, created_at=req.created_at, updated_at=req.updated_at,
    )


def detail_out(db: Session, req: DemoRequest) -> DemoRequestOut:
    return DemoRequestOut(
        **_list_item(db, req).model_dump(),
        assigned_by=_brief(db, req.assigned_by), resolution_note=req.resolution_note,
        resolved_by=_brief(db, req.resolved_by), ip_address=req.ip_address, user_agent=req.user_agent,
        comments=[DemoRequestCommentOut(id=c.id, body=c.body, author=_brief(db, c.author_user_id),
                                        created_at=c.created_at) for c in req.comments],
        history=[DemoRequestEventOut(id=e.id, event_type=e.event_type, from_value=e.from_value,
                                     to_value=e.to_value, note=e.note, actor=_brief(db, e.actor_user_id),
                                     created_at=e.created_at) for e in req.events],
    )


def get(db: Session, actor: User, request_id: str) -> DemoRequestOut:
    req = _load(db, actor, request_id)
    return detail_out(db, req)


def list_requests(
    db: Session, actor: User, *, status_filter: str | None, business_type: str | None,
    assigned_to_user_id: str | None, unassigned: bool, search: str | None,
    date_from: date | None, date_to: date | None, page: int, page_size: int,
) -> DemoRequestPage:
    if unassigned and assigned_to_user_id:
        raise _http(status.HTTP_422_UNPROCESSABLE_ENTITY, "unassigned cannot be combined with assigned_to")
    if date_from and date_to and date_from > date_to:
        raise _http(status.HTTP_422_UNPROCESSABLE_ENTITY, "date_from is after date_to")
    query = db.query(DemoRequest)
    if not is_super_admin(actor):
        query = query.filter(DemoRequest.assigned_to_user_id == actor.id)
    if business_type:
        query = query.filter(DemoRequest.business_type == business_type)
    if assigned_to_user_id:
        query = query.filter(DemoRequest.assigned_to_user_id == assigned_to_user_id)
    if unassigned:
        query = query.filter(DemoRequest.assigned_to_user_id.is_(None))
    if search and search.strip():
        pattern = f"%{search.strip()}%"
        query = query.filter(or_(
            DemoRequest.name.ilike(pattern), DemoRequest.phone.ilike(pattern), DemoRequest.email.ilike(pattern),
            DemoRequest.company_name.ilike(pattern), DemoRequest.request_number.ilike(pattern),
        ))
    tz = business_time.zone(None)  # platform-wide: Asia/Kolkata business days, both ends inclusive
    if date_from:
        query = query.filter(DemoRequest.created_at >= business_time.day_start(date_from, tz))
    if date_to:
        query = query.filter(DemoRequest.created_at <= business_time.day_end(date_to, tz))

    counts = {s: 0 for s in DEMO_STATUSES}
    for value, count in query.with_entities(DemoRequest.status, func.count(DemoRequest.id)).group_by(DemoRequest.status):
        counts[value] = count
    if status_filter:
        query = query.filter(DemoRequest.status == status_filter)
    query = query.options(selectinload(DemoRequest.assigned_to)).order_by(
        DemoRequest.created_at.desc(), DemoRequest.id.desc())
    items, total, page, page_size, total_pages = paginate(query, page=page, page_size=page_size)
    return DemoRequestPage(items=[_list_item(db, r) for r in items], total=total, page=page,
                           page_size=page_size, total_pages=total_pages, status_counts=counts)


def change_status(db: Session, actor: User, request_id: str, payload: DemoStatusUpdate) -> DemoRequestOut:
    req = _load(db, actor, request_id, lock=True)
    new, old = payload.status, req.status
    if new == old:
        raise _http(status.HTTP_409_CONFLICT, f"The request is already {old}")
    if new not in TRANSITIONS.get(old, ()):
        raise _http(status.HTTP_409_CONFLICT, f"Cannot move a demo request from {old} to {new}")
    if new == "resolved" and not payload.note:
        raise _http(status.HTTP_422_UNPROCESSABLE_ENTITY, "A resolution note is required to resolve a request")
    moment = _now()
    req.status = new
    if new == "resolved":
        req.resolution_note, req.resolved_at, req.resolved_by, req.closed_at = payload.note, moment, actor.id, None
    elif new == "closed":
        req.closed_at = moment
        if payload.note:
            req.resolution_note = payload.note
    else:
        req.resolved_at = req.resolved_by = req.closed_at = None
    req.updated_at = moment
    _event(db, req, "status_changed", actor.id, from_value=old, to_value=new, note=payload.note, moment=moment)
    db.commit()
    return detail_out(db, _load(db, actor, req.id))


def assign(db: Session, actor: User, request_id: str, payload: DemoAssign) -> DemoRequestOut:
    require_super_admin(actor)
    req = _load(db, actor, request_id, lock=True)
    new, old = payload.assigned_to_user_id, req.assigned_to_user_id
    if new is not None and not is_platform_user(db.get(User, new)):
        raise _http(status.HTTP_422_UNPROCESSABLE_ENTITY, "assigned_to_user_id must be an active platform staff user")
    if new == old:
        return detail_out(db, req)
    moment = _now()
    req.assigned_to_user_id = new
    req.assigned_by = actor.id if new else None
    req.assigned_at = moment if new else None
    req.updated_at = moment
    _event(db, req, "assigned", actor.id, from_value=old, to_value=new, note=payload.note, moment=moment)
    _safe_notify(db, _notify_assigned, req, actor.id)
    db.commit()
    return detail_out(db, _load(db, actor, req.id))


def set_priority(db: Session, actor: User, request_id: str, payload: DemoPriorityUpdate) -> DemoRequestOut:
    require_super_admin(actor)
    req = _load(db, actor, request_id, lock=True)
    if payload.priority != req.priority:
        moment = _now()
        _event(db, req, "priority_changed", actor.id, from_value=req.priority, to_value=payload.priority,
               moment=moment)
        req.priority, req.updated_at = payload.priority, moment
        db.commit()
    return detail_out(db, _load(db, actor, req.id))


def comment(db: Session, actor: User, request_id: str, payload: DemoCommentCreate) -> DemoRequestOut:
    req = _load(db, actor, request_id, lock=True)
    moment = _now()
    db.add(DemoRequestComment(demo_request_id=req.id, author_user_id=actor.id, body=payload.body, created_at=moment))
    req.updated_at = moment
    db.commit()
    db.refresh(req)
    return detail_out(db, _load(db, actor, req.id))


def stats(db: Session, actor: User) -> DemoStatsOut:
    require_super_admin(actor)
    by_status = {s: 0 for s in DEMO_STATUSES}
    for value, count in db.query(DemoRequest.status, func.count(DemoRequest.id)).group_by(DemoRequest.status):
        by_status[value] = count
    by_type = {t: 0 for t in BUSINESS_TYPES}
    by_type["Not specified"] = 0
    for value, count in db.query(DemoRequest.business_type, func.count(DemoRequest.id)).group_by(DemoRequest.business_type):
        by_type[value or "Not specified"] = by_type.get(value or "Not specified", 0) + count
    tz = business_time.zone(None)
    new_today = db.query(func.count(DemoRequest.id)).filter(
        DemoRequest.created_at >= business_time.day_start(business_time.today(tz), tz)).scalar() or 0
    unassigned = db.query(func.count(DemoRequest.id)).filter(
        DemoRequest.status.notin_(TERMINAL), DemoRequest.assigned_to_user_id.is_(None)).scalar() or 0
    return DemoStatsOut(total=sum(by_status.values()), by_status=by_status, by_business_type=by_type,
                        new_today=new_today, unassigned=unassigned)
