-- Applied via platform-admin endpoint; same DDL (POST /superadmin/schema/variant-stock-levels?dry_run=false&confirm=APPLY).
-- Product variants: per-variant stock levels (the product already has these four).
--
-- NOT LIVE. alembic/pending/ is not scanned by Alembic, and the startup auto-add skips these
-- columns on purpose. Sushil runs this by hand in the production console after review.
-- Until it runs, variants work exactly as before (the four values are ignored on save and
-- returned as null). Additive: four nullable INTEGER columns, no default, no backfill.

-- 1. Apply.
ALTER TABLE product_variants ADD COLUMN IF NOT EXISTS minimum_stock_level INTEGER;
ALTER TABLE product_variants ADD COLUMN IF NOT EXISTS maximum_stock_level INTEGER;
ALTER TABLE product_variants ADD COLUMN IF NOT EXISTS reorder_level INTEGER;
ALTER TABLE product_variants ADD COLUMN IF NOT EXISTS reorder_quantity INTEGER;

-- 2. Check (expect 4 rows).
SELECT column_name, data_type FROM information_schema.columns
WHERE table_name = 'product_variants'
  AND column_name IN ('minimum_stock_level', 'maximum_stock_level', 'reorder_level', 'reorder_quantity');

-- 3. Rollback (only if needed; drops the stored values):
-- ALTER TABLE product_variants DROP COLUMN IF EXISTS minimum_stock_level;
-- ALTER TABLE product_variants DROP COLUMN IF EXISTS maximum_stock_level;
-- ALTER TABLE product_variants DROP COLUMN IF EXISTS reorder_level;
-- ALTER TABLE product_variants DROP COLUMN IF EXISTS reorder_quantity;
