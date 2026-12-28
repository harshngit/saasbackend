"""Vehicle loading sessions: load status (draft / pending / confirmed) and carried-over runs.

load_status is separate from `status` (active / closed):
  draft      a new run: loaded, not confirmed yet by the partner
  pending    stock was added or edited after a confirm
  confirmed  the partner confirmed what is on the vehicle
It is information for the apps: no existing action (end of day, loading, delivery)
is refused because of it.
"""
from __future__ import annotations

from datetime import date

from sqlalchemy.orm import Session

from app.core import business_time
from app.models import VehicleLoading

DRAFT = "draft"
PENDING = "pending"
CONFIRMED = "confirmed"
LOAD_STATUSES = (DRAFT, PENDING, CONFIRMED)


def mark_stock_changed(loading: VehicleLoading) -> None:
    """Stock was added to or edited on the run: a confirmed run needs confirming again.
    A draft stays draft (it was never confirmed)."""
    if loading.load_status == CONFIRMED:
        loading.load_status = PENDING


def loaded_units(loading: VehicleLoading) -> int:
    return sum((i.loaded_qty or 0) + (i.extra_qty or 0) for i in (loading.items or []))


def session_date(loading: VehicleLoading, tz) -> date:  # noqa: ANN001
    return business_time.local_date(loading.date, tz)


def annotate(db: Session, org_id: str, loadings) -> None:  # noqa: ANN001
    """Set `session_date` (business day, organization timezone) and `carried_over` (an active
    run from an earlier day) on each session, for the response schemas."""
    tz = business_time.org_timezone(db, org_id)
    today = business_time.today(tz)
    rows = [loading for loading in loadings if loading is not None]
    from app.services import vehicle_closure_service
    closures = vehicle_closure_service.latest(db, [loading.id for loading in rows])
    for loading in rows:
        day = session_date(loading, tz)
        loading.session_date = day
        loading.carried_over = loading.status == "active" and day < today
        # The newest closure submission, for VehicleLoadingOut.closure (None if never submitted).
        loading.closure = closures.get(loading.id)

