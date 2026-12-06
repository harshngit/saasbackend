"""FE asks (additive only):
- GET /purchases?date_from=&date_to= on the purchase date (firm-local days, inclusive).
- GET /purchases/summary: count, total value, outstanding, pending receipts over ALL pages,
  with the same filters as the list.
- GET /reports/balance-sheet with status "unconfigured": no zero rows, summary.is_unconfigured."""
import os
import sys
import uuid
from datetime import datetime, timezone

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from fastapi.testclient import TestClient  # noqa: E402

from app.core.database import Base, SessionLocal, auto_add_missing_columns, engine  # noqa: E402
from app.core.security import create_access_token, hash_password  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Organization, OrganizationStatus, Plan, PurchaseInvoice, User, UserRole  # noqa: E402
from app.seed import seed_plans  # noqa: E402
from app.services import org_service, role_service  # noqa: E402

Base.metadata.create_all(bind=engine)
auto_add_missing_columns()
with SessionLocal() as _db:
    seed_plans(_db)

client = TestClient(app)


def _firm() -> dict:
    with SessionLocal() as db:
        org = Organization(name=f"Firm {uuid.uuid4().hex[:6]}", email=f"o_{uuid.uuid4().hex[:8]}@example.com",
                           timezone="Asia/Kolkata")
        org_service.start_trial(db, org)
        org.plan_id = db.query(Plan).filter(Plan.name == "Enterprise").first().id
        org.status = OrganizationStatus.ACTIVE
        db.add(org)
        db.flush()
        role_service.seed_default_roles(db, org.id)
        u = User(organization_id=org.id, name="admin", email=f"a_{uuid.uuid4().hex[:10]}@example.com",
                 password_hash=hash_password("Password@123"), role=UserRole.ADMIN, system_role="admin",
                 is_active=True, status="active")
        db.add(u)
        db.commit()
        return {"org_id": org.id, "h": {"Authorization": f"Bearer {create_access_token(u.id, 'admin', org.id)}"}}


def _purchase(f: dict, when_utc: datetime, total: float, paid: float = 0.0, status: str = "confirmed",
              receiving: str | None = "not_received", payment_status: str = "unpaid") -> str:
    with SessionLocal() as db:
        p = PurchaseInvoice(organization_id=f["org_id"], invoice_number=f"SUP-{uuid.uuid4().hex[:6]}",
                            purchase_date=when_utc, invoice_date=when_utc, status=status, total=total, subtotal=total,
                            amount_paid=paid, receiving_status=receiving, payment_status=payment_status)
        db.add(p)
        db.commit()
        return p.id


def _ids(r) -> set:  # noqa: ANN001
    assert r.status_code == 200, r.text
    return {x["id"] for x in r.json()["items"]}


def _utc(y, m, d, hh=6, mm=0) -> datetime:  # noqa: ANN001
    return datetime(y, m, d, hh, mm, tzinfo=timezone.utc)


def test_purchases_date_range_is_inclusive_in_firm_days():
    f = _firm()
    before = _purchase(f, _utc(2026, 11, 30, 18, 0), 10)     # 30 Nov 23:30 IST
    first = _purchase(f, _utc(2026, 11, 30, 18, 45), 10)     # 1 Dec 00:15 IST
    middle = _purchase(f, _utc(2026, 12, 3), 10)
    last = _purchase(f, _utc(2026, 12, 5, 18, 0), 10)        # 5 Dec 23:30 IST
    after = _purchase(f, _utc(2026, 12, 5, 18, 45), 10)      # 6 Dec 00:15 IST
    got = _ids(client.get("/purchases", params={"date_from": "2026-12-01", "date_to": "2026-12-05", "page_size": 100},
                          headers=f["h"]))
    assert got == {first, middle, last}
    assert _ids(client.get("/purchases", params={"date_from": "2026-12-06"}, headers=f["h"])) == {after}
    assert _ids(client.get("/purchases", params={"date_to": "2026-11-30"}, headers=f["h"])) == {before}
    r = client.get("/purchases", params={"date_from": "2026-12-05", "date_to": "2026-12-01"}, headers=f["h"])
    assert r.status_code == 422
    # without dates: unchanged (everything, same response shape)
    r = client.get("/purchases", params={"page_size": 100}, headers=f["h"])
    assert len(_ids(r)) == 5 and set(r.json()) >= {"items", "total", "page", "page_size", "total_pages"}


def test_purchases_summary_totals_all_pages_with_filters():
    f = _firm()
    _purchase(f, _utc(2026, 12, 1), 1000, paid=400, payment_status="partially_paid")          # pending, owes 600
    _purchase(f, _utc(2026, 12, 2), 500, paid=500, receiving="fully_received", payment_status="paid")
    _purchase(f, _utc(2026, 12, 3), 300, receiving="partially_received")                       # pending, owes 300
    _purchase(f, _utc(2026, 12, 4), 700, status="cancelled")                                    # excluded from money
    _purchase(f, _utc(2026, 12, 5), 200, status="draft")                                        # not awaiting goods
    _purchase(f, _utc(2026, 11, 20), 9999)                                                      # outside the range
    params = {"date_from": "2026-12-01", "date_to": "2026-12-05"}
    r = client.get("/purchases/summary", params=params, headers=f["h"])
    assert r.status_code == 200, r.text
    assert r.json() == {"count": 5, "total_value": 2000.0, "outstanding": 1100.0,
                        "pending_receipts": 2, "pending_receipts_value": 1300.0}
    # all pages: a list page of 2 does not change the totals, and count == list total
    lst = client.get("/purchases", params={**params, "page_size": 2}, headers=f["h"]).json()
    assert lst["total"] == r.json()["count"] and len(lst["items"]) == 2
    # the same filters as the list
    r = client.get("/purchases/summary", params={**params, "payment_status": "unpaid"}, headers=f["h"])
    assert r.json()["count"] == 3 and r.json()["total_value"] == 500.0    # 300 + 200 draft; the 700 cancelled is excluded
    r = client.get("/purchases/summary", headers=f["h"])                   # no filter: everything
    assert r.json()["count"] == 6 and r.json()["total_value"] == 11999.0


def test_purchases_summary_is_tenant_scoped():
    a, b = _firm(), _firm()
    _purchase(a, _utc(2026, 12, 1), 100)
    r = client.get("/purchases/summary", headers=b["h"])
    assert r.json() == {"count": 0, "total_value": 0.0, "outstanding": 0.0,
                        "pending_receipts": 0, "pending_receipts_value": 0.0}


def test_balance_sheet_unconfigured_has_no_rows_and_a_flag():
    f = _firm()
    r = client.get("/reports/balance-sheet", headers=f["h"])
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["summary"]["status"] == "unconfigured"                 # unchanged: FE message keys on it
    assert data["summary"]["is_unconfigured"] is True
    assert data["rows"] == [] and data["summary"]["account_count"] == 0
    assert data["summary"]["total_assets"] == 0.0
    assert set(data) >= {"summary", "rows", "pagination", "meta", "chart"}
    assert any("Opening balances or journal entries must be established" in w for w in data["meta"]["warnings"])
