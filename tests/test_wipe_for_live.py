"""scripts/wipe_for_live.py on a throwaway SQLite database.

Builds a database with plans, two firms with data, platform users and a
teams<->users foreign-key cycle, then checks: the safety refusals, the dry run
(changes nothing), the refusal on an unknown table, the real run (only plans and
alembic_version left, plus ONE Super Admin) and, on the emptied database, a brand
new organization signup end to end.

Run:  python -m pytest tests/test_wipe_for_live.py -q

Isolation: tests/conftest.py imports app code first, so the app's global engine is
already bound to the .env database. This file never uses that engine: it builds its
own engine on a temp file, rebinds SessionLocal and overrides get_db to it, passes
it to wipe.run(), and asserts the HTTP layer really writes to the temp file before
anything is deleted.
"""

import os
import sys
import tempfile
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="wipe_for_live_"))
_DB_FILE = _TMP / "newlive.db"
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine, event, func, select, text  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

import app.models  # noqa: E402,F401
from app.core.database import Base, get_db  # noqa: E402
from app.models import Organization, Plan, User  # noqa: E402
from app.seed import seed_plans, seed_super_admin  # noqa: E402
from scripts import wipe_for_live as wipe  # noqa: E402

ALEMBIC_HEAD = "w1a2b3c4d5e6"
PASSWORD = "Secret123"
SUPERADMIN = {"SUPERADMIN_EMAIL": "Owner@Example.com", "SUPERADMIN_PASSWORD": "NewLive2026x"}
GOOD_ENV = {"EXPECTED_DB_NAME": "newlive", "CONFIRM_WIPE": "YES", **SUPERADMIN}

# This module's own database. Never the app's global engine (see the docstring).
# WIPE_TEST_DATABASE_URL may name an EMPTY scratch PostgreSQL database called "newlive".
_URL = os.environ.get("WIPE_TEST_DATABASE_URL") or f"sqlite:///{_DB_FILE.as_posix()}"
engine = create_engine(_URL, **({"connect_args": {"check_same_thread": False}} if _URL.startswith("sqlite") else {}))

if engine.dialect.name == "sqlite":
    @event.listens_for(engine, "connect")
    def _sqlite_fk_on(dbapi_conn, _record):  # noqa: ANN001
        dbapi_conn.execute("PRAGMA foreign_keys = ON")  # enforce FKs, as PostgreSQL does


SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False)


def _client() -> TestClient:
    import app.core.database as database
    from app.main import app

    database.SessionLocal.configure(bind=engine)  # code that opens its own sessions

    def _get_db():
        db = SessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _get_db
    return TestClient(app)  # no `with`: the app's startup hooks do not run


def _register(client: TestClient, email: str, org: str) -> dict:
    r = client.post("/auth/register", json={
        "email": email, "organization_name": org, "admin_name": "Owner " + org, "password": PASSWORD,
    })
    assert r.status_code == 201, r.text
    return r.json()


def _auth(body: dict) -> dict:
    return {"Authorization": f"Bearer {body['tokens']['access_token']}"}


def _count(table: str) -> int:
    with engine.connect() as conn:
        return conn.execute(text(f"SELECT COUNT(*) FROM {table}")).scalar_one()


def _plans_snapshot() -> list[tuple]:
    with SessionLocal() as db:
        return sorted((p.name, p.is_default, p.is_active, dict(p.entitlements)) for p in db.query(Plan).all())


@pytest.fixture(scope="module")
def populated():
    Base.metadata.create_all(bind=engine)
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL PRIMARY KEY)"))
        conn.execute(text("INSERT INTO alembic_version VALUES (:v)"), {"v": ALEMBIC_HEAD})
    with SessionLocal() as db:
        seed_plans(db)
        from app.core.config import settings

        settings.super_admin_email = "old-admin@example.com"
        settings.super_admin_password = "OldAdmin2026x"
        seed_super_admin(db)

    client = _client()
    a = _register(client, "a@firma.example.com", "Firm A")
    _register(client, "b@firmb.example.com", "Firm B")
    assert _count("organizations") == 2  # the HTTP layer writes to THIS temp database
    h = _auth(a)
    assert client.post("/customers", headers=h, json={"name": "Cust A1", "phone": "9876543210"}).status_code == 201
    assert client.get("/organization/theme", headers=h).status_code == 200
    from app.services import accounting_service, numbering_service, stock_service

    with SessionLocal() as db:
        org_a = db.query(Organization).filter(Organization.email == "a@firma.example.com").one()
        accounting_service.ensure_default_accounts(db, org_a.id)
        stock_service.default_warehouse(db, org_a.id)
        numbering_service.next_global_number(db, "TKT")   # a platform-wide counter row
        # A teams <-> users foreign-key cycle (teams.manager_id / users.team_id).
        from app.models import Team

        admin = db.query(User).filter(User.email == "a@firma.example.com").one()
        team = Team(organization_id=org_a.id, name="North", manager_id=admin.id)
        db.add(team)
        db.flush()
        admin.team_id = team.id
        db.commit()
    return client


def test_refuses_without_matching_name_or_confirm(populated):
    users_before = _count("users")
    for env, needle in [
        ({**GOOD_ENV, "EXPECTED_DB_NAME": ""}, "EXPECTED_DB_NAME is not set"),
        ({**GOOD_ENV, "EXPECTED_DB_NAME": "crm_saas"}, "Connected to database 'newlive"),
        ({**GOOD_ENV, "CONFIRM_WIPE": "yes"}, "CONFIRM_WIPE"),
        ({k: v for k, v in GOOD_ENV.items() if k != "CONFIRM_WIPE"}, "CONFIRM_WIPE"),
        ({**GOOD_ENV, "SUPERADMIN_PASSWORD": "short"}, "password policy"),
        ({**GOOD_ENV, "SUPERADMIN_EMAIL": "not-an-email"}, "SUPERADMIN_EMAIL"),
    ]:
        with pytest.raises(wipe.Refused, match=needle):
            wipe.run(engine, execute=True, environ=env, out=lambda *_: None)
    assert _count("users") == users_before


def test_dry_run_counts_and_changes_nothing(populated):
    lines: list[str] = []
    before = {t: _count(t) for t in ("organizations", "users", "customers", "roles", "number_sequences", "teams")}
    result = wipe.run(engine, execute=False, environ=GOOD_ENV, out=lines.append)
    assert result["executed"] is False
    assert {t: _count(t) for t in before} == before
    assert result["deleted"]["organizations"] == 2
    assert result["deleted"]["users"] == 3            # 2 firm admins + the old platform admin
    assert result["deleted"]["customers"] == 1
    assert result["deleted"]["number_sequences"] >= 2  # firm counter(s) + the __platform__ TKT row
    assert set(result["kept"]) == {"plans", "alembic_version"}
    assert ("teams", ["manager_id"]) in result["null_first"] or ("users", ["team_id"]) in result["null_first"]
    order = result["order"]
    assert order.index("customers") < order.index("organizations")
    assert order.index("roles") < order.index("organizations")
    assert "plans" not in order and "alembic_version" not in order
    text_out = "\n".join(lines)
    assert "DRY RUN finished. Nothing was changed." in text_out
    assert "Basic" in text_out and "MISMATCH" not in text_out


def test_unknown_table_blocks_execute(populated):
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE legacy_junk (id INTEGER PRIMARY KEY)"))
    try:
        with pytest.raises(wipe.Refused, match="BLOCKED"):
            wipe.run(engine, execute=True, environ=GOOD_ENV, out=lambda *_: None)
        assert _count("organizations") == 2
    finally:
        with engine.begin() as conn:
            conn.execute(text("DROP TABLE legacy_junk"))


def test_execute_wipes_everything_but_plans_and_alembic(populated):
    plans_before = _plans_snapshot()
    result = wipe.run(engine, execute=True, environ=GOOD_ENV, out=lambda *_: None)
    assert result["executed"] is True
    for table in result["order"]:
        if table != "users":
            assert _count(table) == 0, table
    assert _plans_snapshot() == plans_before
    with engine.connect() as conn:
        assert conn.execute(text("SELECT version_num FROM alembic_version")).scalars().all() == [ALEMBIC_HEAD]
    with SessionLocal() as db:
        users = db.query(User).all()
        assert len(users) == 1
        su = users[0]
        assert su.email == "owner@example.com" and su.organization_id is None
        assert su.system_role == "super_admin" and su.role.value == "super_admin"
    r = populated.post("/auth/login", json={"email": "owner@example.com", "password": "NewLive2026x"})
    assert r.status_code == 200, r.text
    r = populated.post("/auth/login", json={"email": "old-admin@example.com", "password": "OldAdmin2026x"})
    assert r.status_code == 401


def test_new_signup_end_to_end_on_the_emptied_database(populated):
    client = populated
    body = _register(client, "first@newfirm.example.com", "New Firm")
    h = _auth(body)
    with SessionLocal() as db:
        org = db.query(Organization).one()
        default_plan = db.query(Plan).filter(Plan.is_default.is_(True)).one()
        assert org.plan_id == default_plan.id and org.status.value == "trial"
        admin = db.query(User).filter(User.organization_id == org.id).one()
        assert admin.system_role == "admin"

    # /roles is plan-gated (Roles & Permissions is off on the default Free plan), so the
    # three seeded default roles are checked in the database.
    from app.models import Role

    with SessionLocal() as db:
        org = db.query(Organization).one()
        names = sorted(r.name for r in db.query(Role).filter(Role.organization_id == org.id).all())
        assert len(names) == 3, names

    c = client.post("/customers", headers=h, json={"name": "First Customer", "phone": "9876500000"})
    assert c.status_code == 201, c.text
    assert c.json()["customer_id"].endswith("0001"), c.json()["customer_id"]
    with SessionLocal() as db:
        org = db.query(Organization).one()
        assert org.company_code == "CMP-10001"

    t = client.get("/organization/theme", headers=h)
    assert t.status_code == 200, t.text
    w = client.get("/warehouses", headers=h)
    assert w.status_code == 200, w.text

    from app.services import accounting_service, numbering_service

    with SessionLocal() as db:
        org = db.query(Organization).one()
        accounts = accounting_service.ensure_default_accounts(db, org.id)
        db.commit()
        assert len(accounts) > 0
        ticket = numbering_service.next_global_number(db, "TKT")
        assert ticket.endswith("-0001"), ticket
        db.rollback()
        seqs = db.execute(select(func.count()).select_from(app.models.NumberSequence)).scalar_one()
        assert seqs >= 1
