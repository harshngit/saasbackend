"""Per-variant stock levels (minimum / maximum / reorder level / reorder quantity).

The four columns exist in production (applied 2026-12-08; the DDL is kept in
alembic/pending/archive/variant_stock_levels.sql). They are not ORM columns, so a fresh database
(create_all, a new environment, most test databases) does not have them until that SQL runs.
The fallback below is kept for those databases: without the columns, variants work exactly as
before and the four values are returned as null. Only a positive answer is cached, so the fields
start working as soon as the columns exist, without a restart. A negative answer is
remembered for NEGATIVE_TTL_SECONDS only: it used to be re-checked (a schema reflection on
a fresh connection) for every single variant serialized, which made product lists slow.

Reads are batched per database session: the first read() in a session loads the levels of
every variant that session has loaded, in one query, so a product list costs one query
for all its variants instead of one per variant."""

import time

import sqlalchemy as sa

LEVEL_FIELDS = ("minimum_stock_level", "maximum_stock_level", "reorder_level", "reorder_quantity")
NEGATIVE_TTL_SECONDS = 60
_AVAILABLE = False
_CHECKED_NEGATIVE_AT: float | None = None
_SESSION_CACHE_KEY = "variant_levels_cache"
_BATCH = 500


def available() -> bool:
    global _AVAILABLE, _CHECKED_NEGATIVE_AT
    if _AVAILABLE:
        return True
    now = time.monotonic()
    if _CHECKED_NEGATIVE_AT is not None and now - _CHECKED_NEGATIVE_AT < NEGATIVE_TTL_SECONDS:
        return False
    from app.core.database import engine
    try:
        cols = {c["name"] for c in sa.inspect(engine).get_columns("product_variants")}
    except Exception:  # noqa: BLE001 -- unknown means "not there": the old behaviour
        _CHECKED_NEGATIVE_AT = now
        return False
    _AVAILABLE = set(LEVEL_FIELDS) <= cols
    _CHECKED_NEGATIVE_AT = None if _AVAILABLE else now
    return _AVAILABLE


def reset_cache() -> None:
    """Tests only."""
    global _AVAILABLE, _CHECKED_NEGATIVE_AT
    _AVAILABLE = False
    _CHECKED_NEGATIVE_AT = None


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
    db.info.get(_SESSION_CACHE_KEY, {}).pop(variant_id, None)   # read it fresh next time


def read(db, variant_id: str) -> dict:  # noqa: ANN001
    """The four levels of one variant (all null until the columns exist). Batched: on a
    miss, loads the levels of every variant loaded in this session, in one query."""
    empty = {k: None for k in LEVEL_FIELDS}
    if db is None or not available():
        return empty
    cache = db.info.setdefault(_SESSION_CACHE_KEY, {})
    if variant_id not in cache:
        _load(db, cache, variant_id)
    return dict(cache.get(variant_id) or empty)


def _load(db, cache: dict, variant_id: str) -> None:  # noqa: ANN001
    from app.models import ProductVariant

    ids = {variant_id}
    for obj in list(db.identity_map.values()):
        if isinstance(obj, ProductVariant) and obj.id and obj.id not in cache:
            ids.add(obj.id)
    ids = sorted(ids)
    table = sa.table("product_variants", sa.column("id"), *[sa.column(k) for k in LEVEL_FIELDS])
    for i in range(0, len(ids), _BATCH):
        chunk = ids[i:i + _BATCH]
        rows = db.execute(
            sa.select(table.c.id, *[table.c[k] for k in LEVEL_FIELDS]).where(table.c.id.in_(chunk))
        ).mappings().all()
        found = {r["id"]: {k: r[k] for k in LEVEL_FIELDS} for r in rows}
        for vid in chunk:
            cache[vid] = found.get(vid)
