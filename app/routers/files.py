import logging

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, Response, UploadFile, status
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.deps import ensure_org_unlocked, get_current_user, require_unlocked_org
from app.core.files import (
    MAX_UPLOAD_BYTES,
    content_disposition,
    delete_stored_file,
    normalize_file_url,
    safe_filename,
    save_upload,
    storage_unavailable,
)
from app.models import StoredFile, User

logger = logging.getLogger("crm.files")

router = APIRouter(prefix="/files", tags=["files"])


def _stored_file(db: Session, file_id: str) -> StoredFile:
    stored = db.get(StoredFile, file_id)
    if stored is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="File not found")
    return stored


class FileUploadOut(BaseModel):
    """What every upload hands back. `url` is the only field most callers need —
    put it straight into whichever record field the file belongs to. `file_id` is
    what DELETE /files/{file_id} and the per-document delete routes take."""

    url: str
    file_id: str
    name: str
    filename: str = Field(deprecated=True, description="Same as `name`")
    content_type: str
    size: int


@router.post("/upload", response_model=FileUploadOut, status_code=status.HTTP_201_CREATED)
def upload_file(
    request: Request,
    file: UploadFile = File(..., description="Any image, PDF, document or video up to 10 MB"),
    purpose: str | None = Query(
        default=None,
        description="Send `support` when uploading a support-ticket attachment. That is the "
                    "one upload a locked organization may still make (image or PDF only).",
    ),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> FileUploadOut:
    """Upload a file and get a URL back — one endpoint for everything.

    Deliberately takes no record id, so the app can upload before the record it
    belongs to exists: upload here, then send the returned `url` in the create or
    update body of whichever field wants it (`profile_photo`, `cover_image`,
    `logo_url`, `receipt_url`, …).

    The per-field endpoints (POST /users/{id}/files/{field} and friends) still
    exist and additionally set the column for you; this one is the generic path.
    """
    if purpose == "support":
        # A locked firm must still be able to attach a screenshot to a support ticket
        # (support routes take no lock, by design). Only the types a ticket accepts.
        content_type = (file.content_type or "").lower()
        if not (content_type.startswith("image/") or content_type == "application/pdf"):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Support attachments must be an image or a PDF",
            )
    else:
        ensure_org_unlocked(db, user)
    url, size = save_upload(
        db,
        user.organization_id,
        file,
        request,
        allow_any=True,  # generic slot — the per-field routes do the type checking
        max_bytes=MAX_UPLOAD_BYTES,
        uploaded_by_user_id=user.id,  # lets a later attach check who uploaded it
    )
    stored_id = url.rsplit("/", 1)[-1]
    db.commit()
    name = safe_filename(file.filename)  # what was stored and what downloads will be named
    return FileUploadOut(
        url=normalize_file_url(url),
        file_id=stored_id,
        name=name,
        filename=name,
        content_type=file.content_type or "application/octet-stream",
        size=size,
    )


@router.get("/{file_id}")
def get_file(file_id: str, db: Session = Depends(get_db)) -> Response:
    """Serve an uploaded file.

    Deliberately unauthenticated: these URLs go into `<img src>` and PDF viewers,
    which cannot attach a bearer token. Access is by unguessable UUID, the same
    capability-URL model a CDN or an S3 presigned link uses. If a slot ever needs
    stronger protection than that (identity proofs, bank documents), it should
    move to short-lived signed URLs rather than a token on this route.

    R2-backed rows (`storage_key` set) redirect to a ~1-hour presigned URL
    against the private bucket instead of serving bytes directly — the redirect
    itself is short-cached (`private, max-age=300`, not the year-long
    `public, ... immutable` used below for legacy DB-backed rows), since the
    presigned URL it points at expires well before a year.
    """
    stored = _stored_file(db, file_id)

    if stored.storage_key:
        from app.core import r2
        from app.core.config import settings

        if not settings.r2_configured:
            # The bytes are in R2 but this server has no R2 settings: a presigned URL
            # would point at nothing. Say so instead of redirecting to an error page.
            logger.error("File %s is stored in R2 but R2 is not configured on this server", file_id)
            raise storage_unavailable("R2_NOT_CONFIGURED")
        try:
            url = r2.presigned_get_url(
                stored.storage_key,
                content_type=stored.content_type,
                content_disposition=content_disposition(stored.filename),
                expires_in=3600,
            )
        except r2.StorageUnavailable as exc:
            raise storage_unavailable(exc.reason) from exc
        return RedirectResponse(
            url=url,
            status_code=status.HTTP_302_FOUND,
            headers={"Cache-Control": "private, max-age=300"},
        )

    return Response(
        content=stored.data,
        media_type=stored.content_type,
        headers={
            "Content-Disposition": content_disposition(stored.filename),
            # Content is immutable — a new upload gets a new id.
            "Cache-Control": "public, max-age=31536000, immutable",
        },
    )


@router.delete("/{file_id}", dependencies=[Depends(require_unlocked_org)], status_code=status.HTTP_204_NO_CONTENT)
def delete_file(
    file_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> None:
    """Delete an uploaded file — for the one the form uploaded and then discarded,
    before it was ever attached to a record.

    This removes the file itself, not any reference to it: a record still holding
    the URL will be left pointing at nothing. To detach a file from an employee,
    use DELETE /users/{id}/files/{field} or
    DELETE /users/{id}/documents/{collection}/{document_id} instead.

    For an R2-backed row, the R2 object is deleted first on a best-effort basis:
    a failure there is logged and does NOT stop the DB row from being deleted —
    the API's delete contract is about the reference disappearing, and we would
    rather leak one orphaned R2 object (cleanable later) than leave a row the
    caller believes is gone still sitting in the database.
    """
    stored = _stored_file(db, file_id)
    # Only the uploader, or an Admin of the same firm (another firm's file stays 404 in
    # delete_stored_file, as before). A file with no recorded uploader (older uploads,
    # per-field routes) is never guessed: Admin only.
    if user.organization_id is not None and stored.organization_id != user.organization_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="File not found")
    from app.services import role_service
    if not role_service.is_full_access(user) and (
            stored.uploaded_by_user_id is None or stored.uploaded_by_user_id != user.id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail="You can only delete files you uploaded")
    delete_stored_file(db, stored, user.organization_id)
    db.commit()
