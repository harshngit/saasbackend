"""Sushil's dev check: the Delivery Partner role had no collect_payment permission.

Migration f6a7b8c9d0e2 re-grants collect_payment view/create from the role's own Deliveries
row, robustly and idempotently, on top of e5f6a7b8c9d1. Covered here:
- the data step on a scratch roles table, in the states dev can be in (no row, empty row,
  partial row, already has it, no Deliveries rights, other roles, name/alias variants), run
  after e5f6a7b8c9d1 and twice;
- the real alembic chain on an empty SQLite file: upgrade to e5f6a7b8c9d1, roles inserted,
  upgrade head, run again, downgrade to e5f6a7b8c9d1 and upgrade head again;
- /auth/me for a partner whose role has Deliveries rights and no collect_payment row (the dev
  state before the migration ran): nothing, then view + create after the data step;
- the default-role sync (seed_default_roles) adds it to an existing firm's partner role and
  keeps an Admin's "switched off" (all-false row, now stored by normalize_permissions).
"""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import uuid
from datetime import datetime, timezone

import sqlalchemy as sa

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

from app.core import permissions  # noqa: E402
from app.core.database import SessionLocal  # noqa: E402
from app.models import Role, User  # noqa: E402
from tests.test_delivery_payment_not_completed import _firm, _partner, client, wa  # noqa: E402,F401

ACTIONS = ("view", "create", "edit", "delete", "approve", "export", "download")
NONE = {a: False for a in ACTIONS}
FULL = {a: True for a in ACTIONS}


def _load(name: str, alias: str):  # noqa: ANN202
    spec = importlib.util.spec_from_file_location(alias, os.path.join(ROOT, "alembic", "versions", name))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


old = _load("e5f6a7b8c9d1_collect_payment_permission.py", "mig_e5f6_repair_test")
mig = _load("f6a7b8c9d0e2_collect_payment_permission_repair.py", "mig_f6a7_repair_test")


def _row(**granted) -> dict:
    return {a: bool(granted.get(a, False)) for a in ACTIONS}


DELIV = _row(view=True, create=True, edit=True, export=True, download=True)   # default partner Deliveries
ROLES = {
    "no_row": ("Delivery Partner", "delivery", {"deliveries": DELIV}),
    "empty_row": ("Delivery Partner", "delivery", {"deliveries": DELIV, "collect_payment": NONE}),
    "partial": ("Driver", "delivery", {"deliveries": DELIV, "collect_payment": {"view": True}}),
    "has_it": ("Delivery Partner", "delivery", {"deliveries": DELIV,
                                               "collect_payment": _row(view=True, create=True)}),
    "view_only": ("Delivery Partner", "delivery", {"deliveries": _row(view=True)}),
    "no_deliveries": ("Delivery Partner", "delivery", {"vehicle_stock": FULL}),
    "deliveries_off": ("Delivery Partner", "delivery", {"deliveries": NONE}),
    "accountant": ("Accountant", "accounts", {"deliveries": _row(view=True, approve=True)}),
    "sales": ("Sales Officer", "sales", {"deliveries": FULL}),
    "name_variant": (" delivery_partner ", None, {"deliveries": DELIV}),
    "alias_key": ("Delivery  Partner", None, {"delivery": _row(view=True, create=True)}),
}
UNTOUCHED = {"has_it", "no_deliveries", "deliveries_off", "accountant", "sales"}


def _scratch():  # noqa: ANN202
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(sa.text("CREATE TABLE roles (id TEXT PRIMARY KEY, name TEXT, workspace TEXT, permissions TEXT)"))
        for rid, (name, ws, perms) in ROLES.items():
            conn.execute(sa.text("INSERT INTO roles VALUES (:i, :n, :w, :p)"),
                         {"i": rid, "n": name, "w": ws, "p": json.dumps(perms)})
    return engine


def _perms(engine) -> dict:  # noqa: ANN001
    with engine.connect() as conn:
        return {r[0]: json.loads(r[1]) for r in conn.execute(sa.text("SELECT id, permissions FROM roles"))}


def _cp(row: dict | None) -> set:
    return {a for a, v in (row or {}).items() if v}


def _check(after: dict) -> None:
    for rid in ("no_row", "empty_row", "partial", "name_variant", "alias_key"):
        assert _cp(after[rid].get("collect_payment")) == {"view", "create"}, rid
        assert set(after[rid]["collect_payment"]) == set(ACTIONS), rid      # a full 7-action row
    assert _cp(after["view_only"]["collect_payment"]) == {"view"}           # never more than Deliveries
    for rid in UNTOUCHED:
        assert after[rid] == ROLES[rid][2], rid                             # byte-for-byte the same


def test_states_after_e5f6_then_repair_twice():
    engine = _scratch()
    with engine.begin() as conn:
        old.apply(conn)                       # what dev may already have run
    between = _perms(engine)
    # The gaps of e5f6a7b8c9d1 that this revision closes:
    assert _cp(between["empty_row"]["collect_payment"]) == set()            # row existed: skipped
    assert "collect_payment" not in between["name_variant"]                 # name not matched
    assert "collect_payment" not in between["alias_key"]                    # "delivery" key not read
    with engine.begin() as conn:
        assert mig.apply(conn) == 4           # empty_row, partial, name_variant, alias_key
    _check(_perms(engine))
    with engine.begin() as conn:
        assert mig.apply(conn) == 0           # run twice: nothing changes
    _check(_perms(engine))


def test_repair_alone_on_a_database_that_never_ran_e5f6():
    engine = _scratch()
    with engine.begin() as conn:
        assert mig.apply(conn) == 6           # + no_row and view_only (live: both run in one go)
        assert mig.apply(conn) == 0
    _check(_perms(engine))


def test_never_removes_and_unreadable_matrix_is_left_alone():
    extra = {"deliveries": DELIV, "collect_payment": {"approve": True, "export": True}}
    got = mig.expand(extra, "Delivery Partner", "delivery")["collect_payment"]
    assert _cp(got) == {"view", "create", "approve", "export"}             # kept what was there
    assert mig._load("not json") is None and mig._load(json.dumps(json.dumps({"a": {}}))) == {"a": {}}
    assert mig.down_revision == "e5f6a7b8c9d1"


def _alembic(folder: str, url: str, *args: str) -> None:
    """alembic from the empty temp folder (no .env there), against the scratch SQLite file."""
    env = {k: v for k, v in os.environ.items()}
    env["DATABASE_URL"] = url
    env["PYTHONPATH"] = ROOT
    r = subprocess.run([sys.executable, "-m", "alembic", "-c", os.path.join(ROOT, "alembic.ini"), *args],
                       cwd=folder, env=env,
                       capture_output=True, text=True, timeout=600)
    assert r.returncode == 0, (r.stdout[-2000:], r.stderr[-2000:])


def test_real_alembic_chain_upgrade_twice_and_downgrade():
    folder = tempfile.mkdtemp()
    url = "sqlite:///" + os.path.join(folder, "chain.db").replace("\\", "/")
    # The whole chain from empty does not run on SQLite (older revisions use Postgres-only
    # SQL), so the schema comes from the models and is stamped at the revision before
    # e5f6a7b8c9d1; from there the real alembic steps run.
    env = dict(os.environ, DATABASE_URL=url, PYTHONPATH=ROOT)
    made = subprocess.run([sys.executable, "-c", "import app.models; from app.core.database import Base, engine; "
                           "Base.metadata.create_all(engine)"], cwd=folder, env=env,
                          capture_output=True, text=True, timeout=600)
    assert made.returncode == 0, made.stderr[-2000:]
    _alembic(folder, url, "stamp", "d4e5f6a7b8c0")
    _alembic(folder, url, "upgrade", "e5f6a7b8c9d1")
    engine = sa.create_engine(url)
    now = datetime.now(timezone.utc)
    with engine.begin() as conn:
        for rid, (name, ws, perms) in ROLES.items():       # one firm per role: names may repeat
            conn.execute(sa.text(
                "INSERT INTO roles (id, organization_id, name, is_default, workspace, permissions, "
                "admin_access, created_at, updated_at) VALUES (:i, :o, :n, 0, :w, :p, 0, :t, :t)"),
                {"i": rid, "o": str(uuid.uuid4()), "n": name, "w": ws, "p": json.dumps(perms), "t": now})
    engine.dispose()
    _alembic(folder, url, "upgrade", "head")
    engine = sa.create_engine(url)
    _check(_perms(engine))
    with engine.connect() as conn:
        assert conn.execute(sa.text("SELECT version_num FROM alembic_version")).scalar() == "f6a7b8c9d0e2"
    engine.dispose()
    _alembic(folder, url, "upgrade", "head")                       # second run: no-op
    _alembic(folder, url, "downgrade", "e5f6a7b8c9d1")             # downgrade OK, removes nothing
    engine = sa.create_engine(url)
    _check(_perms(engine))
    engine.dispose()
    _alembic(folder, url, "upgrade", "head")                       # and up again: same result
    engine = sa.create_engine(url)
    _check(_perms(engine))
    engine.dispose()


def _me_cp(h) -> dict | None:  # noqa: ANN001
    r = client.get("/auth/me", headers=h)
    assert r.status_code == 200, r.text
    return r.json()["permissions"].get("collect_payment")


def _set_perms(user_id: str, change) -> str:  # noqa: ANN001
    with SessionLocal() as db:
        role = db.get(Role, db.get(User, user_id).role_id)
        perms = dict(role.permissions or {})
        change(perms)
        role.permissions = perms
        db.commit()
        return role.id


def test_the_dev_case_auth_me_shows_collect_payment_after_the_migration(wa):
    """The case on dev: the partner's role has Deliveries view/create but no collect_payment
    row (as every existing Delivery Partner role had before e5f6a7b8c9d1 ran)."""
    f = _firm()
    p = _partner(f)
    _set_perms(p["id"], lambda perms: perms.pop("collect_payment"))
    assert _me_cp(p["h"]) is None
    assert client.get("/collect-payment/customers", params={"q": "abc"}, headers=p["h"]).status_code == 403
    with SessionLocal() as db:
        assert mig.apply(db.connection()) >= 1
        db.commit()
    got = _me_cp(p["h"])
    assert got["view"] is True and got["create"] is True and got["approve"] is False
    assert client.get("/collect-payment/customers", params={"q": "abc"}, headers=p["h"]).status_code == 200


def test_empty_row_role_gets_it_and_other_roles_stay_without(wa):
    f = _firm()
    p = _partner(f)
    _set_perms(p["id"], lambda perms: perms.__setitem__("collect_payment", dict(NONE)))
    assert not _cp(_me_cp(p["h"]))
    with SessionLocal() as db:
        accountant = db.query(Role).filter(Role.organization_id == f["org_id"], Role.name == "Accountant").one()
        before = dict(accountant.permissions)
        mig.apply(db.connection())
        db.commit()
        db.refresh(accountant)
        assert accountant.permissions == before
    assert _cp(_me_cp(p["h"])) == {"view", "create"}


def test_default_role_sync_adds_it_and_keeps_an_admins_switch_off(wa):
    from app.services.role_service import seed_default_roles

    f = _firm()
    p = _partner(f)
    _set_perms(p["id"], lambda perms: perms.pop("collect_payment"))
    with SessionLocal() as db:
        seed_default_roles(db, f["org_id"])
    assert _cp(_me_cp(p["h"])) == {"view", "create"}
    # An Admin switching it off stores an all-false row now (explicit module) ...
    stored = permissions.normalize_permissions({"collect_payment": NONE, "deliveries": DELIV})
    assert stored["collect_payment"] == NONE
    _set_perms(p["id"], lambda perms: perms.__setitem__("collect_payment", dict(NONE)))
    with SessionLocal() as db:
        seed_default_roles(db, f["org_id"])
    assert not _cp(_me_cp(p["h"]))                       # ... and the sync never turns it back on
    assert permissions.grant_collect_payment({"deliveries": NONE}) is None
    assert permissions.grant_collect_payment({"deliveries": _row(view=True)}) == _row(view=True)
