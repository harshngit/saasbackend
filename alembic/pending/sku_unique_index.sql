-- Products: SKU unique per organization, ignoring case and ALL whitespace (leading, trailing,
-- inside). Blank / NULL SKUs are never duplicates. Variant SKUs are not covered.
--
-- NOT LIVE. alembic/pending/ is not scanned by Alembic and nothing runs this file
-- automatically. Sushil runs it by hand in the production console after review.
-- The application already refuses these duplicates (409 "A product with this SKU already
-- exists"); this index is the backstop for two requests racing past that check, and the app
-- turns its violation into the same 409. Schema-wise it only adds one index.
--
-- Run the three steps SEPARATELY (CREATE INDEX CONCURRENTLY cannot run inside a
-- transaction block, so do not wrap step 2 in BEGIN/COMMIT).

-- 1. Read-only: existing duplicates. EXPECT 0 rows. If any row comes back, STOP: the index
--    cannot be built until those products' SKUs are made distinct (a business decision).
SELECT organization_id,
       lower(regexp_replace(sku, '\s', '', 'g')) AS sku_key,
       count(*) AS products,
       string_agg(id || ' = "' || sku || '"', '; ' ORDER BY created_at) AS which
FROM products
WHERE sku IS NOT NULL AND btrim(sku) <> ''
GROUP BY organization_id, lower(regexp_replace(sku, '\s', '', 'g'))
HAVING count(*) > 1
ORDER BY products DESC;

-- 2. The index (only after step 1 returned 0 rows). Does not lock writes while it builds.
CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS ux_products_org_sku_norm
    ON products (organization_id, (lower(regexp_replace(sku, '\s', '', 'g'))))
    WHERE sku IS NOT NULL AND btrim(sku) <> '';

--    Check it is valid (an interrupted CONCURRENTLY build leaves an INVALID index; then run
--    the rollback below and step 2 again). EXPECT: indisvalid = true.
SELECT c.relname, i.indisvalid FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
WHERE c.relname = 'ux_products_org_sku_norm';

-- 3. Rollback (only if needed):
-- DROP INDEX IF EXISTS ux_products_org_sku_norm;
