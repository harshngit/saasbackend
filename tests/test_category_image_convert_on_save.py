"""Category images sent as base64 `data:` URLs are saved as stored files (R2 when it is
configured, otherwise the stored_files table) and the category keeps only the /files/{id}
link. A failure to store the image never fails the category save: the value is kept as sent.

No test talks to real R2: `app.core.r2._get_client()` is replaced by a mock.
"""

import base64
import os
import sys
import uuid
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, os.path.abspath("."))

from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.core import files as files_module
from app.core import r2
from app.core.config import settings
from app.core.database import Base, engine
from app.core.security import create_access_token, hash_password
from app.main import app
from app.models import Category, Organization, StoredFile, User
from app.services import storage_service

client = TestClient(app)
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 2048
DATA_URL = "data:image/png;base64," + base64.b64encode(PNG).decode()


@pytest.fixture(autouse=True)
def _no_r2_by_default(monkeypatch):
    monkeypatch.setattr(settings, "r2_account_id", "")
    monkeypatch.setattr(settings, "r2_access_key_id", "")
    monkeypatch.setattr(settings, "r2_secret_access_key", "")
    monkeypatch.setattr(settings, "r2_bucket_name", "")
    # placeholder bytes: whether they are a real PNG is covered elsewhere
    monkeypatch.setattr(files_module, "check_content_matches_type", lambda *a, **k: None)


def _r2_on(monkeypatch) -> MagicMock:
    monkeypatch.setattr(settings, "r2_account_id", "test-account")
    monkeypatch.setattr(settings, "r2_access_key_id", "test-key")
    monkeypatch.setattr(settings, "r2_secret_access_key", "test-secret")
    monkeypatch.setattr(settings, "r2_bucket_name", "test-bucket")
    mock_client = MagicMock()
    monkeypatch.setattr(r2, "_get_client", lambda: mock_client)
    return mock_client


@pytest.fixture
def firm():
    Base.metadata.create_all(bind=engine)
    with Session(bind=engine) as db:
        org = Organization(id=str(uuid.uuid4()), name=f"Cat Img {uuid.uuid4().hex[:6]}")
        db.add(org)
        db.commit()
        admin = User(id=str(uuid.uuid4()), organization_id=org.id, name="Admin",
                     email=f"catimg_{uuid.uuid4().hex[:8]}@example.com",
                     password_hash=hash_password("Password123!"), role="admin", is_active=True)
        db.add(admin)
        db.commit()
        token = create_access_token(admin.id, "admin", org.id)
        return {"org": org.id, "h": {"Authorization": f"Bearer {token}"}}


def _create(firm, image):
    r = client.post("/categories", json={"name": f"C {uuid.uuid4().hex[:6]}", "image": image}, headers=firm["h"])
    assert r.status_code == 201, r.text
    return r.json()


def _stored(category_id):
    with Session(bind=engine) as db:
        cat = db.get(Category, category_id)
        image = cat.image
        file_id = files_module.extract_file_id_from_url(image)
        stored = db.get(StoredFile, file_id) if file_id else None
        return image, (None if stored is None else {
            "org": stored.organization_id, "size": stored.size, "key": stored.storage_key,
            "in_db": stored.data is not None, "type": stored.content_type})


def test_without_r2_image_goes_to_stored_files_table(firm):
    cat = _create(firm, DATA_URL)
    image, stored = _stored(cat["id"])
    assert image.startswith("/files/") and "data:" not in cat["image"]
    assert stored == {"org": firm["org"], "size": len(PNG), "key": None, "in_db": True, "type": "image/png"}
    # the image is still served, byte for byte
    r = client.get(image, headers=firm["h"])
    assert r.status_code == 200 and r.content == PNG
    # and the list is small again
    listed = client.get("/categories", headers=firm["h"])
    assert listed.status_code == 200 and "data:image" not in listed.text


def test_with_r2_image_goes_to_r2(monkeypatch, firm):
    mock_client = _r2_on(monkeypatch)
    cat = _create(firm, DATA_URL)
    image, stored = _stored(cat["id"])
    assert image.startswith("/files/")
    assert stored["key"] and not stored["in_db"]
    mock_client.put_object.assert_called_once()
    assert mock_client.put_object.call_args.kwargs["Body"] == PNG


def test_r2_failure_keeps_the_image_inline_and_the_save_succeeds(monkeypatch, firm):
    mock_client = _r2_on(monkeypatch)
    mock_client.put_object.side_effect = RuntimeError("R2 is down")
    cat = _create(firm, DATA_URL)
    image, stored = _stored(cat["id"])
    assert image == DATA_URL and stored is None
    with Session(bind=engine) as db:
        assert db.query(StoredFile).filter(StoredFile.organization_id == firm["org"]).count() == 0


def test_storage_quota_refusal_keeps_the_image_inline(monkeypatch, firm):
    def full(*a, **k):
        raise HTTPException(status_code=413, detail="Storage quota exceeded")
    monkeypatch.setattr(storage_service, "check_storage_quota", full)
    cat = _create(firm, DATA_URL)
    assert _stored(cat["id"]) == (DATA_URL, None)


def test_unreadable_data_url_is_kept_and_save_succeeds(firm):
    bad = "data:image/png;base64,***not base64***"
    cat = _create(firm, bad)
    assert _stored(cat["id"])[0] == bad


def test_links_text_and_null_are_left_alone(firm):
    for value in ["/files/" + str(uuid.uuid4()), "https://cdn.example.com/a.png", None,
                  "data:application/pdf;base64," + base64.b64encode(b"%PDF-1.4").decode()]:
        cat = _create(firm, value)
        assert _stored(cat["id"])[0] == value


def test_update_converts_and_removes_the_replaced_file(firm):
    cat = _create(firm, DATA_URL)
    first, _ = _stored(cat["id"])
    second_png = PNG + b"\x01"
    r = client.patch(f"/categories/{cat['id']}",
                     json={"image": "data:image/png;base64," + base64.b64encode(second_png).decode()},
                     headers=firm["h"])
    assert r.status_code == 200, r.text
    second, stored = _stored(cat["id"])
    assert second.startswith("/files/") and second != first and stored["size"] == len(second_png)
    with Session(bind=engine) as db:  # the old file is gone: nothing else used it
        assert db.get(StoredFile, files_module.extract_file_id_from_url(first)) is None
    # a PATCH that does not touch the image leaves it as it is
    r = client.patch(f"/categories/{cat['id']}", json={"description": "x"}, headers=firm["h"])
    assert r.status_code == 200 and _stored(cat["id"])[0] == second
