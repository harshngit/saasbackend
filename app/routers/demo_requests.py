"""Demo requests ("Book a Free Demo" on the landing page).

/public/demo-requests   no login: the landing page form
/admin/demo-requests    platform users: Super Admin (everything), platform staff (Sales
                        Manager: only the requests assigned to them -- list, view,
                        comment, change status). 401 without a token, 403 for anyone else.
"""

from datetime import date

from fastapi import APIRouter, BackgroundTasks, Depends, Query, Request, Response, status
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.models import User
from app.routers.platform import _platform_guard
from app.schemas.demo_request import (
    BusinessType,
    DemoAssign,
    DemoCommentCreate,
    DemoPriorityUpdate,
    DemoRequestAccepted,
    DemoRequestCreate,
    DemoRequestOut,
    DemoRequestPage,
    DemoStatsOut,
    DemoStatus,
    DemoStatusUpdate,
)
from app.services import demo_request_service as svc
from app.services.rate_limit_service import client_ip

public_router = APIRouter(prefix="/public/demo-requests", tags=["demo-requests"])


@public_router.post(
    "", response_model=DemoRequestAccepted, status_code=status.HTTP_201_CREATED,
    responses={200: {"description": "Already received (same email or phone within 24 hours)"},
               422: {"description": "Missing / invalid field, unknown business_type"},
               429: {"description": "Too many requests from this IP or email"}},
)
def submit_demo_request(
    payload: DemoRequestCreate, request: Request, response: Response, background: BackgroundTasks,
    db: Session = Depends(get_db),
) -> DemoRequestAccepted:
    """201 with the new request number. Internal ids are never returned."""
    req, created = svc.submit(db, payload, ip=client_ip(request), user_agent=request.headers.get("user-agent"))
    if not created:
        response.status_code = status.HTTP_200_OK
        return DemoRequestAccepted(request_number=req.request_number if req else None, message=svc.THANK_YOU)
    background.add_task(svc.email_super_admins, req.id)
    return DemoRequestAccepted(request_number=req.request_number, message=svc.THANK_YOU)


admin_router = APIRouter(
    prefix="/admin/demo-requests", tags=["demo-requests"], dependencies=[Depends(_platform_guard)]
)


def _platform_user(user: User = Depends(_platform_guard)) -> User:
    return svc.require_platform(user)


@admin_router.get("", response_model=DemoRequestPage)
def list_demo_requests(
    status_filter: DemoStatus | None = Query(default=None, alias="status"),
    business_type: BusinessType | None = Query(default=None),
    assigned_to: str | None = Query(default=None, description="Platform user id"),
    unassigned: bool = Query(default=False),
    search: str | None = Query(default=None, description="Name, phone, email, company or request number"),
    date_from: date | None = Query(default=None, description="Created on/after (YYYY-MM-DD, Asia/Kolkata)"),
    date_to: date | None = Query(default=None, description="Created on/before (YYYY-MM-DD, Asia/Kolkata)"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    user: User = Depends(_platform_user),
    db: Session = Depends(get_db),
) -> DemoRequestPage:
    """Newest first, with counts per status for the same filters."""
    return svc.list_requests(db, user, status_filter=status_filter, business_type=business_type,
                             assigned_to_user_id=assigned_to, unassigned=unassigned, search=search,
                             date_from=date_from, date_to=date_to, page=page, page_size=page_size)


@admin_router.get("/stats", response_model=DemoStatsOut)
def demo_request_stats(user: User = Depends(_platform_user), db: Session = Depends(get_db)) -> DemoStatsOut:
    """Super Admin only."""
    return svc.stats(db, user)


@admin_router.get("/{request_id}", response_model=DemoRequestOut)
def get_demo_request(request_id: str, user: User = Depends(_platform_user),
                     db: Session = Depends(get_db)) -> DemoRequestOut:
    return svc.get(db, user, request_id)


@admin_router.patch("/{request_id}/status", response_model=DemoRequestOut)
def update_demo_request_status(request_id: str, payload: DemoStatusUpdate, user: User = Depends(_platform_user),
                               db: Session = Depends(get_db)) -> DemoRequestOut:
    """409 for a move not allowed from the current status; resolved needs `note`."""
    return svc.change_status(db, user, request_id, payload)


@admin_router.post("/{request_id}/assign", response_model=DemoRequestOut)
def assign_demo_request(request_id: str, payload: DemoAssign, user: User = Depends(_platform_user),
                        db: Session = Depends(get_db)) -> DemoRequestOut:
    """Super Admin only. Assign, forward / re-assign, or unassign (null)."""
    return svc.assign(db, user, request_id, payload)


@admin_router.post("/{request_id}/comments", response_model=DemoRequestOut, status_code=status.HTTP_201_CREATED)
def comment_demo_request(request_id: str, payload: DemoCommentCreate, user: User = Depends(_platform_user),
                         db: Session = Depends(get_db)) -> DemoRequestOut:
    """An internal note (Super Admin and the assigned staff member only)."""
    return svc.comment(db, user, request_id, payload)


@admin_router.patch("/{request_id}/priority", response_model=DemoRequestOut)
def update_demo_request_priority(request_id: str, payload: DemoPriorityUpdate, user: User = Depends(_platform_user),
                                 db: Session = Depends(get_db)) -> DemoRequestOut:
    """Super Admin only."""
    return svc.set_priority(db, user, request_id, payload)
