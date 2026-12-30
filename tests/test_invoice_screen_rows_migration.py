"""Sushil's dev check (after 80d3e54): roles with Invoices keep Accounts Payable, Supplier
Payments and Supplier Invoices with the SAME actions they have on Invoices (only the actions
those APIs check), never more; explicit rows are kept; roles without Invoices get nothing;
Receivables keeps its pre-1229 source (Reports); Delivery Partner roles still get no closure
approval. Runs the real data step of migration c1d2e3f4a5b8 (and the dev re-apply helper)
twice on a scratch SQLite table."""
import importlib.util
import json
import os
import sys

import sqlalchemy as sa

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)

ACTIONS = ("view", "create", "edit", "delete", "approve", "export", "download")
FULL = {a: True for a in ACTIONS}
NONE = {a: False for a in ACTIONS}


def _load(path: str, name: str):  # noqa: ANN202
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


mig = _load(os.path.join(ROOT, "alembic", "versions", "c1d2e3f4a5b8_role_admin_access_and_screen_permissions.py"),
            "mig_c1d2_test")
helper = _load(os.path.join(ROOT, "scripts", "reapply_invoice_screen_rows.py"), "reapply_helper_test")


def _row(**granted) -> dict:
    return {a: bool(granted.get(a, False)) for a in ACTIONS}


ROLES = {
    "view_only": ("Billing clerk", "accounts", {"invoices": _row(view=True)}),
    "view_create": ("Billing desk", "accounts", {"invoices": _row(view=True, create=True)}),
    "full": ("Accountant", "accounts", {"invoices": FULL, "reports": _row(view=True, export=True),
                                        "deliveries": _row(view=True, approve=True)}),
    "explicit": ("Purchase lead", "accounts", {"invoices": FULL,
                                               "accounts_payable": _row(view=True),
                                               "supplier_payments": _row(view=True),
                                               "supplier_invoices": NONE}),
    "no_invoices": ("Sales Officer", "sales", {"customers": FULL, "reports": _row(view=True)}),
    "partner": ("Delivery Partner", "delivery", {"invoices": _row(view=True),
                                                 "deliveries": FULL, "vehicle_stock": FULL}),
}


def _db():  # noqa: ANN202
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


def _granted(row: dict | None) -> set:
    return {a for a, v in (row or {}).items() if v}


def test_upgrade_copies_invoices_flags_exactly_and_twice_changes_nothing():
    engine = _db()
    with engine.begin() as conn:
        assert mig.apply(conn) == len(ROLES)              # every role gains its screen rows
    after = _perms(engine)

    # view only -> view only, everywhere.
    v = after["view_only"]
    assert _granted(v["accounts_payable"]) == {"view"}
    assert _granted(v["supplier_payments"]) == {"view"}
    assert _granted(v["supplier_invoices"]) == {"view"}
    # view + create -> view + create where the API has create (Accounts Payable is read-only).
    vc = after["view_create"]
    assert _granted(vc["accounts_payable"]) == {"view"}
    assert _granted(vc["supplier_payments"]) == {"view", "create"}
    assert _granted(vc["supplier_invoices"]) == {"view", "create"}
    # full Invoices -> only the actions each API checks, nothing else.
    f = after["full"]
    assert _granted(f["accounts_payable"]) == {"view"}
    assert _granted(f["supplier_payments"]) == {"view", "create", "approve"}
    assert _granted(f["supplier_invoices"]) == {"view", "create", "edit", "approve", "delete"}
    # Never an action the role lacks on Invoices.
    for rid in ("view_only", "view_create", "full", "partner"):
        for m in mig.INVOICE_COPIES:
            assert _granted(after[rid][m]) <= _granted(ROLES[rid][2]["invoices"]), (rid, m)
    # Receivables keeps its pre-1229 source (Reports), not Invoices.
    assert _granted(f["receivables"]) == {"view", "export"}
    assert _granted(v["receivables"]) == set()
    # Explicit rows are kept exactly.
    e = after["explicit"]
    assert e["accounts_payable"] == _row(view=True) and e["supplier_payments"] == _row(view=True)
    assert e["supplier_invoices"] == NONE
    # No Invoices -> none of the three rows.
    assert not any(m in after["no_invoices"] for m in mig.INVOICE_COPIES)
    # Delivery Partner: Invoices view copied like anyone, but still no closure approval (point 3).
    p = after["partner"]
    assert _granted(p["supplier_invoices"]) == {"view"}
    assert p["vehicle_closures"]["approve"] is False
    assert f["vehicle_closures"]["approve"] is True
    # Old rows untouched.
    for rid, (_, _, perms) in ROLES.items():
        for module, row in perms.items():
            assert after[rid][module] == row, (rid, module)

    with engine.begin() as conn:
        assert mig.apply(conn) == 0                       # second run: no change
    assert _perms(engine) == after


def test_dev_reapply_helper_fills_only_the_three_rows_and_is_idempotent(capsys):
    """Dev ran the first version of c1d2e3f4a5b8: all other rows exist, the three do not."""
    engine = _db()
    with engine.begin() as conn:
        rows = conn.execute(sa.text("SELECT id, name, workspace, permissions FROM roles")).fetchall()
        for rid, name, ws, raw in rows:     # the old migration's result: steps 1-2 only
            old = json.loads(raw)
            new = mig.expand(old, name, ws)
            for m in mig.INVOICE_COPIES:
                if m not in old:
                    new.pop(m, None)
            conn.execute(sa.text("UPDATE roles SET permissions = :p WHERE id = :i"), {"p": json.dumps(new), "i": rid})
    before = _perms(engine)

    with engine.begin() as conn:
        assert helper.run(conn, apply=False) == 4         # dry run: 4 roles with Invoices and no rows
    assert _perms(engine) == before
    out = capsys.readouterr().out
    assert "dry run" in out and "Accountant" not in out   # counts only

    with engine.begin() as conn:
        assert helper.run(conn, apply=True) == 4
    after = _perms(engine)
    for rid in before:
        changed = {m for m in after[rid] if after[rid][m] != before[rid].get(m)}
        assert changed <= set(mig.INVOICE_COPIES), (rid, changed)
    assert _granted(after["view_create"]["supplier_payments"]) == {"view", "create"}
    assert after["explicit"] == before["explicit"]
    assert after["no_invoices"] == before["no_invoices"]

    with engine.begin() as conn:
        assert helper.run(conn, apply=True) == 0
    assert _perms(engine) == after


# ------------------------------------------------------------------ the dev script's URL prompt

SECRET_BITS = ("secretuser", "s3cretpw", "secret-host", "secretdb")


def _sqlite_with_roles(tmp_path) -> str:  # noqa: ANN001
    path = tmp_path / "secret-host-secretdb.db"
    url = f"sqlite:///{path.as_posix()}"
    engine = sa.create_engine(url)
    with engine.begin() as conn:
        conn.execute(sa.text("CREATE TABLE roles (id TEXT PRIMARY KEY, name TEXT, workspace TEXT, permissions TEXT)"))
        conn.execute(sa.text("INSERT INTO roles VALUES ('r', 'Billing', 'accounts', :p)"),
                     {"p": json.dumps({"invoices": _row(view=True)})})
    engine.dispose()
    return url


def test_script_prompts_hidden_when_no_database_url_and_prints_nothing_of_it(tmp_path, capsys):
    url = _sqlite_with_roles(tmp_path)
    prompts = []

    def ask(prompt):  # stands in for getpass.getpass (hidden input)
        prompts.append(prompt)
        return url

    assert helper.main([], environ={}, ask=ask, read=lambda _p: "DEV") == 1          # dry run: 1 role
    assert prompts and "hidden" in prompts[0]
    assert helper.main(["--apply"], environ={}, ask=ask, read=lambda _p: "DEV") == 1
    assert helper.main(["--apply"], environ={}, ask=ask, read=lambda _p: "DEV") == 0  # idempotent
    out = capsys.readouterr()
    text = out.out + out.err
    assert "Check this is the DEV database" in text
    assert url not in text and str(tmp_path) not in text
    assert not any(bit in text for bit in SECRET_BITS)


def test_script_uses_the_environment_url_without_prompting(tmp_path):
    url = _sqlite_with_roles(tmp_path)

    def ask(_p):
        raise AssertionError("must not prompt when DATABASE_URL is set")

    assert helper.main([], environ={"DATABASE_URL": url}, ask=ask, read=lambda _p: "DEV") == 1


def test_script_stops_unless_dev_is_typed(tmp_path, capsys):
    url = _sqlite_with_roles(tmp_path)
    import pytest
    with pytest.raises(SystemExit) as stop:
        helper.main(["--apply"], environ={}, ask=lambda _p: url, read=lambda _p: "yes")
    assert "nothing was changed" in str(stop.value).lower()
    engine = sa.create_engine(url)
    with engine.connect() as conn:
        perms = json.loads(conn.execute(sa.text("SELECT permissions FROM roles")).scalar())
    engine.dispose()
    assert "accounts_payable" not in perms


def test_script_hides_connection_errors(capsys):
    import pytest
    bad = "postgresql://secretuser:s3cretpw@secret-host.invalid:5432/secretdb?connect_timeout=2"
    with pytest.raises(SystemExit) as stop:
        helper.main([], environ={}, ask=lambda _p: bad, read=lambda _p: "DEV")
    out = capsys.readouterr()
    text = str(stop.value) + out.out + out.err
    assert "details hidden" in text
    assert not any(bit in text for bit in SECRET_BITS)
