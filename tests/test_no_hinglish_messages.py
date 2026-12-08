"""Every user-visible backend string must be professional English.

1. Static: every string literal in app/ (the API message catalogue: HTTPException details,
   validator messages, notifications, WhatsApp/SMS/email text, PDF/Excel labels, seed
   defaults) has no Devanagari and no Hinglish word. Docstrings are code documentation and
   are skipped.
2. Live: the common error flows (bad login, wrong OTP, no token, permission denied, not
   found, validation, duplicate SKU, stock shortage) answer in English."""
import ast
import os
import pathlib
import re
import sys
import uuid

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from fastapi.testclient import TestClient  # noqa: E402

from app.core.database import Base, SessionLocal, auto_add_missing_columns, engine  # noqa: E402
from app.core.security import create_access_token, hash_password  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Organization, OrganizationStatus, Plan, User, UserRole  # noqa: E402
from app.seed import seed_plans  # noqa: E402
from app.services import org_service, role_service  # noqa: E402

DEVANAGARI = re.compile("[ऀ-ॿ]")
BANNED = frozenset("""
nahi nahin hai hain hoga kripya karein kare karna kya kyun kaise aap aapka abhi yahan wala wale
bhi bahut thoda sahi galat jaldi dobara phir lekin isliye matlab bhejo milega gaya gayi liya diya
kiya raha rahi hua wapas naya pehle baad saath liye chahiye zaroori paisa bhugtan kharid bikri
grahak maal hisab shukriya dhanyavaad swagat galti safal jankari sampark khata jodo hatao badlo
dikhao shuru khatam poora baaki jodne dikhega sakta sakte mein kaam naam nhi krna krein karo
kijiye dekho
""".split())
APP_DIR = pathlib.Path(__file__).resolve().parent.parent / "app"


def problems(text: str) -> list[str]:
    found = sorted({w for w in re.findall(r"[a-z]+", text.lower()) if w in BANNED})
    if DEVANAGARI.search(text):
        found.append("<devanagari>")
    return found


def _docstring_ids(tree: ast.AST) -> set[int]:
    ids = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                ids.add(id(first.value))
    return ids


def test_message_catalogue_is_english():
    bad = []
    for path in sorted(APP_DIR.rglob("*")):
        if path.suffix not in (".py", ".json", ".html", ".txt", ".csv"):
            continue
        source = path.read_text(encoding="utf-8")
        if path.suffix != ".py":
            if problems(source):
                bad.append(f"{path.relative_to(APP_DIR)}: {problems(source)}")
            continue
        tree = ast.parse(source)
        skip = _docstring_ids(tree)
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in skip:
                if problems(node.value):
                    bad.append(f"{path.relative_to(APP_DIR)}:{node.lineno}: {problems(node.value)} {node.value[:80]!r}")
    assert not bad, "Non-English text in user-visible strings:\n" + "\n".join(bad)


def test_checker_catches_hinglish():
    assert problems("Stock nahi hai") == ["hai", "nahi"]
    assert problems("Kripya dobara try karein") == ["dobara", "karein", "kripya"]
    assert problems("स्टॉक") == ["<devanagari>"]
    assert problems("Invalid OTP. Please try again.") == []
    assert problems("GST, HSN, Challan, UPI, 50 paise") == []


# --------------------------------------------------------------------------- live flows

def _firm() -> dict:
    with SessionLocal() as db:
        org = Organization(name=f"Firm {uuid.uuid4().hex[:6]}", email=f"o_{uuid.uuid4().hex[:8]}@example.com")
        org_service.start_trial(db, org)
        org.plan_id = db.query(Plan).filter(Plan.name == "Enterprise").first().id
        org.status = OrganizationStatus.ACTIVE
        db.add(org)
        db.flush()
        role_service.seed_default_roles(db, org.id)
        out = {"org_id": org.id}
        for role in (UserRole.ADMIN, UserRole.ACCOUNTANT):
            u = User(organization_id=org.id, name=role.value, email=f"{role.value}_{uuid.uuid4().hex[:10]}@example.com",
                     password_hash=hash_password("Password@123"), role=role, system_role=role.value,
                     is_active=True, status="active")
            db.add(u)
            db.flush()
            out[role.value] = {"email": u.email,
                               "h": {"Authorization": f"Bearer {create_access_token(u.id, role.value, org.id)}"}}
        db.commit()
        return out


def test_live_error_responses_are_english():
    Base.metadata.create_all(bind=engine)
    auto_add_missing_columns()
    with SessionLocal() as db:
        seed_plans(db)
    client = TestClient(app, raise_server_exceptions=False)
    f = _firm()
    admin, acct = f["admin"]["h"], f["accountant"]["h"]
    sku = f"SKU-{uuid.uuid4().hex[:6]}"
    product = client.post("/products", json={"name": f"Item {sku}", "sku": sku, "pricing": {"selling_price": 10},
                                             "opening_stock": 1}, headers=admin).json()
    customer = client.post("/customers", json={"name": "Buyer", "phone": "9876543210"}, headers=admin).json()

    calls = {
        "wrong password": client.post("/auth/login", json={"email": f["admin"]["email"], "password": "Wrong@123"}),
        "unknown user": client.post("/auth/login", json={"email": "nobody@example.com", "password": "Wrong@123"}),
        "wrong otp": client.post("/auth/phone/verify-otp", json={"phone": "9876543210", "code": "12"}),
        "bad otp phone": client.post("/auth/phone/send-otp", json={"phone": "12"}),
        "no token": client.get("/customers"),
        "bad token": client.get("/customers", headers={"Authorization": "Bearer nope"}),
        "permission denied": client.put("/organizations/settings", json={"name": "X"}, headers=acct),
        "not found": client.get(f"/customers/{uuid.uuid4()}", headers=admin),
        "validation": client.post("/customers", json={}, headers=admin),
        "duplicate sku": client.post("/products", json={"name": f"Other {sku}", "sku": sku,
                                                        "pricing": {"selling_price": 10}}, headers=admin),
        "stock shortage": client.post("/orders", json={
            "customer_id": customer.get("id"), "fulfilment_method": "pickup", "delivery_method": "takeaway",
            "items": [{"product_id": product.get("id"), "quantity": 9999, "unit_price": 10}]}, headers=admin),
        "bad payment": client.post(f"/orders/{uuid.uuid4()}/payments", json={"amount": -5}, headers=admin),
        "report export": client.get("/reports/sales", params={"format": "xlsx"}, headers=admin),
    }
    bad = {name: (r.status_code, problems(r.text)) for name, r in calls.items()
           if r.headers.get("content-type", "").startswith("application/json") and problems(r.text)}
    errors = [name for name, r in calls.items() if r.status_code >= 400]
    assert len(errors) >= 9, {n: r.status_code for n, r in calls.items()}   # the flows really failed
    assert not bad, bad
