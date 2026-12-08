"""Per-variant stock levels (minimum / maximum / reorder level / reorder quantity).

The four columns are added to product_variants on request by a Super Admin
(POST /superadmin/schema/variant-stock-levels, app/services/variant_levels_schema.py; the same
DDL as alembic/pending/variant_stock_levels.sql) -- not by Alembic and not by the startup auto-add. Until they exist, variants
keep working exactly as before: the values are not written and are returned as null.
Only a positive answer is cached, so the fields start working as soon as the columns exist,
without a restart (the endpoint also refreshes this instance's cache)."""

import sqlalchemy as sa

LEVEL_FIELDS = ("minimum_stock_level", "maximum_stock_level", "reorder_level", "reorder_quantity")
_AVAILABLE = False


def available() -> bool:
    global _AVAILABLE
    if _AVAILABLE:
        return True
    from app.core.database import engine
    try:
        cols = {c["name"] for c in sa.inspect(engine).get_columns("product_variants")}
    except Exception:  # noqa: BLE001 -- unknown means "not there": the old behaviour
        return False
    _AVAILABLE = set(LEVEL_FIELDS) <= cols
    return _AVAILABLE


def reset_cache() -> None:
    """Tests only."""
    global _AVAILABLE
    _AVAILABLE = False


def split(values: dict) -> tuple[dict, dict]:
    """(other fields, the stock levels that were sent) -- the levels are never ORM columns."""
    rest = {k: v for k, v in values.items() if k not in LEVEL_FIELDS}
    levels = {k: values[k] for k in LEVEL_FIELDS if k in values}
    return rest, levels


def write(db, variant_id: str, levels: dict) -> None:  # noqa: ANN001
    """Store the sent levels on one (flushed) variant. A no-op until the columns exist."""
    if not levels or not available():
        return
    from sqlalchemy import text
    sets = ", ".join(f"{k} = :{k}" for k in levels)
    db.execute(text(f"UPDATE product_variants SET {sets} WHERE id = :id"), {**levels, "id": variant_id})


def read(db, variant_id: str) -> dict:  # noqa: ANN001
    """The four levels of one variant (all null until the columns exist)."""
    empty = {k: None for k in LEVEL_FIELDS}
    if db is None or not available():
        return empty
    from sqlalchemy import text
    row = db.execute(text(f"SELECT {', '.join(LEVEL_FIELDS)} FROM product_variants WHERE id = :id"),
                     {"id": variant_id}).mappings().first()
    return dict(row) if row else empty
