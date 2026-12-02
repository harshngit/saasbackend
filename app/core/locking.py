"""Row locks for status transitions that move stock or money."""
from sqlalchemy.orm import Session, lazyload


def lock_owned(db: Session, model, record_id: str, org_id: str):  # noqa: ANN001, ANN201
    """The firm's record, row-locked (SELECT ... FOR UPDATE OF its own table) for the
    rest of this transaction and re-read from the database, or None.

    A transition (draft -> confirmed, active -> closed, ...) checks the status it reads
    here: of two concurrent requests the second waits for the first to commit, then
    sees the new status and is refused -- so stock or credit can never move twice.
    lazyload('*') and `of=model` keep eager-joined relationships out of the lock (PostgreSQL refuses
    FOR UPDATE on the nullable side of an outer join). A no-op lock on SQLite.
    """
    return (
        db.query(model)
        .filter(model.id == record_id, model.organization_id == org_id)
        .options(lazyload("*"))  # no eager-joined relationships inside the locking SELECT
        .with_for_update(of=model)
        .populate_existing()
        .first()
    )
