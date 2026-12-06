-- ARCHIVED, do not run on production
-- =====================================================================================
-- BEAS Suite -- production QA/test data cleanup, v2 (prepared 2026-12-05). PostgreSQL.
-- =====================================================================================
-- v2 vs v1 (after Sushil's production Part A):
--   * The 5-Dec order SO-10001-2026-1263, delivery DO-10001-2026-0193, invoice
--     IN-10001-2026-0209, collection b3042c75, payment RCPT-10001-2026-1105 and both WhatsApp
--     rows belong to customer "Sushil Jadhav" (firm Sunrise Distributors Pvt. Ltd.) -> they are
--     NOT deleted. Removed from the explicit set, the guards and the notification selectors.
--     Customer totals and stock are left exactly as they are.
--   * Explicit set now: 2 expenses, 1 leave, 2 notifications (+ their own child rows).
--   * QA-TEST-LAUNCH organizations (45 in production): unchanged from v1.
--   * New Part E: read-only inventory of the remaining QA data inside Sunrise Distributors.
--
-- Prepared without production access; validated on a throwaway database built from the
-- deploy branch (alembic head w1a2b3c4d5e6) and filled through the real API.
--
-- Run order (PlanetScale console):
--   0. Take a FRESH backup.
--   1. Part A  -- read-only. Review every result.
--   2. Part B  -- dry_run := true (default): does everything, ROLLS BACK, shows the counts in
--                 the error text "DRY RUN OK ... {json}".
--   3. Part B  -- paste that json into `expected`, set dry_run := false, run again. Any count
--                 different from `expected` -> exception -> full ROLLBACK.
--   4. Part C  -- read-only verification.   Part E -- read-only, for the next round.
--
-- Atomicity: Part B is ONE statement (a DO block) -> atomic in any client, autocommit or not.
-- Do NOT split it. If the console refuses DO blocks, run the file with psql using the
-- PlanetScale connection string (still one statement).
--
-- stored_files: NOT deleted, and NOT removed by the organization delete either -- the table's
-- organization_id has no foreign key, so nothing cascades into it. A QA org's stored_files rows
-- stay (orphaned) after Part B; A9 lists them for the separate storage cleanup.
-- =====================================================================================


-- #####################################################################################
-- PART A -- READ-ONLY DRY RUN (SELECT only; safe to run any time)
-- #####################################################################################

-- A1. Explicit ids: does each still exist, where does it live, what is it?
WITH x(kind, id) AS (VALUES
  ('expense','01573ecc-ac62-4b3b-ac59-f0dfeff345ea'), ('expense','89f4365b-c1af-45be-ae1c-37ba1c61ce84'),
  ('leave','3e6ac824-6455-46c7-b0ad-3fc0a987d488'),
  ('notification','99d838c9-4739-489b-934d-2bb5a4ed8750'), ('notification','a707bf19-c56d-4db4-bf94-96d4281c0068'))
SELECT x.kind, x.id, f.org_id, o.name AS organization, f.label, f.detail,
       CASE WHEN f.org_id IS NULL THEN 'MISSING (already deleted or wrong id)' ELSE 'found' END AS state
FROM x
LEFT JOIN LATERAL (
  SELECT e.organization_id AS org_id, e.expense_number AS label, e.category || ' ' || e.amount || coalesce(' payee ' || e.payee_name, '') AS detail
    FROM expenses e WHERE x.kind='expense' AND e.id=x.id
  UNION ALL SELECT l.organization_id, l.leave_type || ' ' || l.start_date, l.status FROM leaves l WHERE x.kind='leave' AND l.id=x.id
  UNION ALL SELECT n.organization_id, n.title, n.data::text FROM notifications n WHERE x.kind='notification' AND n.id=x.id
) f ON TRUE
LEFT JOIN organizations o ON o.id = f.org_id
ORDER BY x.kind, x.id;
-- EXPECT: 5 rows, all 'found' (Sunrise Distributors Pvt. Ltd.). Check the two notifications'
-- `detail` (data): if one points at an order / invoice / payment of Sushil Jadhav, Part B
-- aborts (protected check) -- that notification then needs a manual decision.

-- A2. WILL DELETE -- explicit set with every child row (table, count, ids).
WITH x(kind, id) AS (VALUES
  ('expense','01573ecc-ac62-4b3b-ac59-f0dfeff345ea'), ('expense','89f4365b-c1af-45be-ae1c-37ba1c61ce84'),
  ('leave','3e6ac824-6455-46c7-b0ad-3fc0a987d488'),
  ('notification','99d838c9-4739-489b-934d-2bb5a4ed8750'), ('notification','a707bf19-c56d-4db4-bf94-96d4281c0068')),
orgs AS (
  SELECT organization_id AS id FROM expenses WHERE id IN (SELECT id FROM x WHERE kind='expense')
  UNION SELECT organization_id FROM leaves WHERE id IN (SELECT id FROM x WHERE kind='leave')),
je AS (SELECT j.id FROM journal_entries j WHERE j.organization_id IN (SELECT id FROM orgs)
        AND (j.source_id IN (SELECT id FROM x WHERE kind='expense') OR j.reversed_entry_id IN (
             SELECT id FROM journal_entries WHERE source_id IN (SELECT id FROM x WHERE kind='expense')))),
plan(seq, tbl, id) AS (
  SELECT 1, 'notifications', n.id FROM notifications n
   WHERE n.id IN (SELECT id FROM x WHERE kind='notification')
      OR (n.organization_id IN (SELECT id FROM orgs) AND (
          (n.data::jsonb ->> 'expense_id') IN (SELECT id FROM x WHERE kind='expense')
       OR (n.data::jsonb ->> 'leave_id') IN (SELECT id FROM x WHERE kind='leave')))
  UNION ALL SELECT 2, 'activity_logs', a.id FROM activity_logs a WHERE a.organization_id IN (SELECT id FROM orgs) AND a.entity_id IN (SELECT id FROM x WHERE kind IN ('expense','leave'))
  UNION ALL SELECT 3, 'journal_lines', l.id FROM journal_lines l WHERE l.journal_entry_id IN (SELECT id FROM je)
  UNION ALL SELECT 4, 'journal_entries', id FROM je
  UNION ALL SELECT 5, 'expense_items', i.id FROM expense_items i WHERE i.expense_id IN (SELECT id FROM x WHERE kind='expense')
  UNION ALL SELECT 6, 'expenses', id FROM expenses WHERE id IN (SELECT id FROM x WHERE kind='expense')
  UNION ALL SELECT 7, 'leaves', id FROM leaves WHERE id IN (SELECT id FROM x WHERE kind='leave'))
SELECT seq, tbl AS "table", count(*) AS rows, string_agg(id, ', ' ORDER BY id) AS ids
FROM plan GROUP BY seq, tbl ORDER BY seq;
-- Tables with 0 rows are not listed. Part B's dry run reports the same counts as "x:<table>".

-- A3. Protected check + info for the explicit set. EXPECT: 0 rows in both queries.
--     (a) explicit notification / expense pointing at Sushil Jadhav's records -> Part B aborts.
WITH x(kind, id) AS (VALUES
  ('expense','01573ecc-ac62-4b3b-ac59-f0dfeff345ea'), ('expense','89f4365b-c1af-45be-ae1c-37ba1c61ce84'),
  ('leave','3e6ac824-6455-46c7-b0ad-3fc0a987d488'),
  ('notification','99d838c9-4739-489b-934d-2bb5a4ed8750'), ('notification','a707bf19-c56d-4db4-bf94-96d4281c0068')),
sushil AS (
  SELECT 'customer' AS k, c.id FROM customers c WHERE lower(trim(c.name)) = 'sushil jadhav'
  UNION ALL SELECT 'order', s.id FROM sales_orders s LEFT JOIN customers c ON c.id = s.customer_id
    WHERE lower(trim(c.name)) = 'sushil jadhav' OR s.order_number IN ('SO-10001-2026-1260','SO-10001-2026-1262')
  UNION ALL SELECT 'invoice', i.id FROM invoices i LEFT JOIN customers c ON c.id = i.customer_id
    WHERE lower(trim(c.name)) = 'sushil jadhav' OR i.invoice_number = 'IN-10001-2026-0208'
  UNION ALL SELECT 'payment', p.id FROM customer_payments p LEFT JOIN customers c ON c.id = p.customer_id
    WHERE lower(trim(c.name)) = 'sushil jadhav' OR p.receipt_number = 'RCPT-2026-1012'
  UNION ALL SELECT 'delivery', d.id FROM deliveries d JOIN customers c ON c.id = d.customer_id WHERE lower(trim(c.name)) = 'sushil jadhav'
  UNION ALL SELECT 'collection', k.id FROM delivery_collections k JOIN customers c ON c.id = k.customer_id WHERE lower(trim(c.name)) = 'sushil jadhav'
  UNION ALL SELECT 'whatsapp', w.id FROM whatsapp_messages w JOIN customers c ON c.id = w.customer_id WHERE lower(trim(c.name)) = 'sushil jadhav')
SELECT w AS protected_reference FROM (
    SELECT 'notification ' || n.id || ' -> ' || s.k || ' ' || s.id AS w
      FROM notifications n JOIN sushil s ON s.id IN (n.data::jsonb ->> 'customer_id', n.data::jsonb ->> 'order_id',
           n.data::jsonb ->> 'invoice_id', n.data::jsonb ->> 'payment_id', n.data::jsonb ->> 'delivery_id',
           n.data::jsonb ->> 'collection_id', n.data::jsonb ->> 'whatsapp_id')
     WHERE n.id IN (SELECT id FROM x WHERE kind='notification')
    UNION ALL SELECT 'expense ' || e.expense_number || ' payee Sushil Jadhav' FROM expenses e
     WHERE e.id IN (SELECT id FROM x WHERE kind='expense') AND lower(trim(coalesce(e.payee_name,''))) = 'sushil jadhav') z;
--     (b) INFO, does not block: a saved cash reconciliation on a QA expense's date stores
--     expenses_paid including that expense, so its stored figures would be off afterwards.
SELECT cr.id, cr.reconciliation_date, cr.status, cr.expenses_paid
FROM cash_reconciliations cr
WHERE (cr.organization_id, cr.reconciliation_date) IN (
  SELECT e.organization_id, e.expense_date::date FROM expenses e
  WHERE e.id IN ('01573ecc-ac62-4b3b-ac59-f0dfeff345ea','89f4365b-c1af-45be-ae1c-37ba1c61ce84'));

-- A5. QA-pattern organizations: plan, size, and the PROTECTED-RECORD CHECK.
WITH prot AS (
  SELECT c.organization_id AS org_id, 'customer ' || c.name AS what FROM customers c WHERE lower(trim(c.name)) = 'sushil jadhav'
  UNION ALL SELECT organization_id, 'order ' || order_number FROM sales_orders WHERE order_number IN ('SO-10001-2026-1260','SO-10001-2026-1262')
  UNION ALL SELECT organization_id, 'invoice ' || invoice_number FROM invoices WHERE invoice_number = 'IN-10001-2026-0208'
  UNION ALL SELECT organization_id, 'receipt ' || receipt_number FROM customer_payments WHERE receipt_number = 'RCPT-2026-1012'
  UNION ALL SELECT w.organization_id, 'whatsapp to Sushil Jadhav' FROM whatsapp_messages w JOIN customers c ON c.id = w.customer_id WHERE lower(trim(c.name)) = 'sushil jadhav')
SELECT o.id, o.name, pl.name AS plan, o.created_at,
       (SELECT count(*) FROM users u WHERE u.organization_id = o.id) AS users,
       (SELECT count(*) FROM customers c WHERE c.organization_id = o.id) AS customers,
       (SELECT count(*) FROM sales_orders s WHERE s.organization_id = o.id) AS orders,
       (SELECT count(*) FROM invoices i WHERE i.organization_id = o.id) AS invoices,
       (SELECT count(*) FROM customer_payments p WHERE p.organization_id = o.id) AS payments,
       (SELECT string_agg(DISTINCT what, '; ') FROM prot WHERE prot.org_id = o.id) AS protected_records,
       CASE WHEN EXISTS (SELECT 1 FROM prot WHERE prot.org_id = o.id) OR lower(trim(o.name)) = 'snn food and beverages'
            THEN 'NEEDS MANUAL DECISION (excluded)' ELSE 'WILL DELETE' END AS decision
FROM organizations o LEFT JOIN plans pl ON pl.id = o.plan_id
WHERE o.name LIKE 'QA-TEST-LAUNCH-%'
ORDER BY decision, o.name;
-- Also look for near-misses (other spelling / case) -- these are NOT deleted:
SELECT o.id, o.name, pl.name AS plan FROM organizations o LEFT JOIN plans pl ON pl.id = o.plan_id
WHERE (o.name ILIKE '%QA%TEST%' OR o.name ILIKE '%QA-TEST%') AND o.name NOT LIKE 'QA-TEST-LAUNCH-%' ORDER BY o.name;

-- A6. Users of the QA orgs that WILL be deleted (check none is a real person's login).
WITH prot AS (
  SELECT c.organization_id AS org_id FROM customers c WHERE lower(trim(c.name)) = 'sushil jadhav'
  UNION SELECT organization_id FROM sales_orders WHERE order_number IN ('SO-10001-2026-1260','SO-10001-2026-1262')
  UNION SELECT organization_id FROM invoices WHERE invoice_number = 'IN-10001-2026-0208'
  UNION SELECT organization_id FROM customer_payments WHERE receipt_number = 'RCPT-2026-1012'
  UNION SELECT w.organization_id FROM whatsapp_messages w JOIN customers c ON c.id = w.customer_id WHERE lower(trim(c.name)) = 'sushil jadhav'),
q AS (SELECT id FROM organizations WHERE name LIKE 'QA-TEST-LAUNCH-%' AND lower(trim(name)) <> 'snn food and beverages'
      AND id NOT IN (SELECT org_id FROM prot WHERE org_id IS NOT NULL))
SELECT o.name AS organization, u.id, u.name, u.email, u.system_role, u.is_active, u.last_login
FROM users u JOIN organizations o ON o.id = u.organization_id WHERE u.organization_id IN (SELECT id FROM q)
ORDER BY o.name, u.email;

-- A7. WILL DELETE -- every row of the QA orgs, per table (these go with the organization).
--     Dynamic count over every table that has organization_id (read-only).
WITH prot AS (
  SELECT c.organization_id AS org_id FROM customers c WHERE lower(trim(c.name)) = 'sushil jadhav'
  UNION SELECT organization_id FROM sales_orders WHERE order_number IN ('SO-10001-2026-1260','SO-10001-2026-1262')
  UNION SELECT organization_id FROM invoices WHERE invoice_number = 'IN-10001-2026-0208'
  UNION SELECT organization_id FROM customer_payments WHERE receipt_number = 'RCPT-2026-1012'
  UNION SELECT w.organization_id FROM whatsapp_messages w JOIN customers c ON c.id = w.customer_id WHERE lower(trim(c.name)) = 'sushil jadhav'),
q AS (SELECT array_agg(id) AS ids FROM organizations WHERE name LIKE 'QA-TEST-LAUNCH-%' AND lower(trim(name)) <> 'snn food and beverages'
      AND id NOT IN (SELECT org_id FROM prot WHERE org_id IS NOT NULL)),
t AS (SELECT c.table_name FROM information_schema.columns c JOIN information_schema.tables tb
        ON tb.table_name = c.table_name AND tb.table_schema = c.table_schema AND tb.table_type = 'BASE TABLE'
      WHERE c.table_schema = 'public' AND c.column_name = 'organization_id')
SELECT t.table_name AS "table",
       (xpath('/row/n/text()', query_to_xml(format('SELECT count(*) AS n FROM %I WHERE organization_id = ANY(%L::varchar[])',
              t.table_name, coalesce(q.ids, '{}')), false, true, '')))[1]::text::bigint AS rows
FROM t, q ORDER BY 2 DESC, 1;
-- plus: organizations = number of 'WILL DELETE' rows in A5. Rows in child tables without an
-- organization_id column (order lines, invoice lines, ...) go with their parent rows.
-- stored_files rows are NOT deleted (see A9).

-- A8. Cross-organization guard for the QA orgs: rows of OTHER organizations that point at a
--     row of a QA org (would be cascaded or nulled by the org delete). EXPECT: 0 rows.
WITH prot AS (
  SELECT c.organization_id AS org_id FROM customers c WHERE lower(trim(c.name)) = 'sushil jadhav'
  UNION SELECT organization_id FROM sales_orders WHERE order_number IN ('SO-10001-2026-1260','SO-10001-2026-1262')
  UNION SELECT organization_id FROM invoices WHERE invoice_number = 'IN-10001-2026-0208'
  UNION SELECT organization_id FROM customer_payments WHERE receipt_number = 'RCPT-2026-1012'
  UNION SELECT w.organization_id FROM whatsapp_messages w JOIN customers c ON c.id = w.customer_id WHERE lower(trim(c.name)) = 'sushil jadhav'),
q AS (SELECT array_agg(id) AS ids FROM organizations WHERE name LIKE 'QA-TEST-LAUNCH-%' AND lower(trim(name)) <> 'snn food and beverages'
      AND id NOT IN (SELECT org_id FROM prot WHERE org_id IS NOT NULL)),
fk AS (
  SELECT k.conrelid::regclass::text AS child, a.attname AS col, k.confrelid::regclass::text AS parent
  FROM pg_constraint k JOIN pg_attribute a ON a.attrelid = k.conrelid AND a.attnum = k.conkey[1]
  WHERE k.contype = 'f' AND k.confrelid <> 'organizations'::regclass
    AND EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema='public' AND table_name = k.conrelid::regclass::text AND column_name = 'organization_id')
    AND EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema='public' AND table_name = k.confrelid::regclass::text AND column_name = 'organization_id'))
SELECT fk.child || '.' || fk.col || ' -> ' || fk.parent AS reference, n
FROM fk, q, LATERAL (SELECT (xpath('/row/n/text()', query_to_xml(format(
   'SELECT count(*) AS n FROM %I c WHERE NOT (c.organization_id = ANY(%L::varchar[])) AND c.%I IN (SELECT id FROM %I WHERE organization_id = ANY(%L::varchar[]))',
   fk.child, coalesce(q.ids,'{}'), fk.col, fk.parent, coalesce(q.ids,'{}')), false, true, '')))[1]::text::bigint AS n) z
WHERE n > 0;

-- A9. STORAGE -- files of the QA orgs and of the explicit QA expenses. NOT deleted by SQL
--     (stored_files has no FK to organizations: the org delete leaves these rows behind).
WITH prot AS (
  SELECT c.organization_id AS org_id FROM customers c WHERE lower(trim(c.name)) = 'sushil jadhav'
  UNION SELECT organization_id FROM sales_orders WHERE order_number IN ('SO-10001-2026-1260','SO-10001-2026-1262')
  UNION SELECT organization_id FROM invoices WHERE invoice_number = 'IN-10001-2026-0208'
  UNION SELECT organization_id FROM customer_payments WHERE receipt_number = 'RCPT-2026-1012'
  UNION SELECT w.organization_id FROM whatsapp_messages w JOIN customers c ON c.id = w.customer_id WHERE lower(trim(c.name)) = 'sushil jadhav'),
q AS (SELECT id FROM organizations WHERE name LIKE 'QA-TEST-LAUNCH-%' AND lower(trim(name)) <> 'snn food and beverages'
      AND id NOT IN (SELECT org_id FROM prot WHERE org_id IS NOT NULL))
SELECT 'QA org file' AS linked_to, o.name AS owner, f.id AS stored_file_id, f.filename, f.storage_key, f.size,
       (f.data IS NOT NULL) AS bytes_in_db,
       EXISTS (SELECT 1 FROM support_ticket_attachments s WHERE s.stored_file_id = f.id) AS used_by_support_ticket
FROM stored_files f JOIN organizations o ON o.id = f.organization_id WHERE f.organization_id IN (SELECT id FROM q)
UNION ALL
SELECT 'QA expense receipt', e.expense_number, NULL, NULL, e.receipt_url, NULL, NULL, NULL FROM expenses e
 WHERE e.id IN ('01573ecc-ac62-4b3b-ac59-f0dfeff345ea','89f4365b-c1af-45be-ae1c-37ba1c61ce84') AND coalesce(e.receipt_url,'') <> '';

-- A10. WILL NOT DELETE -- protected records (must all still exist after cleanup).
SELECT 'customer' AS kind, c.name AS label, o.name AS organization, c.outstanding_balance::text AS info
FROM customers c JOIN organizations o ON o.id = c.organization_id WHERE lower(trim(c.name)) = 'sushil jadhav'
UNION ALL SELECT 'order', s.order_number, o.name, s.total::text FROM sales_orders s JOIN organizations o ON o.id = s.organization_id WHERE s.order_number IN ('SO-10001-2026-1260','SO-10001-2026-1262')
UNION ALL SELECT 'invoice', i.invoice_number, o.name, i.total::text || ' paid ' || i.amount_paid::text FROM invoices i JOIN organizations o ON o.id = i.organization_id WHERE i.invoice_number = 'IN-10001-2026-0208'
UNION ALL SELECT 'receipt', p.receipt_number, o.name, p.amount::text FROM customer_payments p JOIN organizations o ON o.id = p.organization_id WHERE p.receipt_number = 'RCPT-2026-1012'
UNION ALL SELECT 'organization', o.name, o.name, o.id FROM organizations o WHERE lower(trim(o.name)) = 'snn food and beverages'
ORDER BY 1, 2;

-- A11. NON-QA Pro organizations -- DO NOT DELETE (for Sushil to confirm they are untouched).
SELECT o.id, o.name, o.created_at, (SELECT count(*) FROM users u WHERE u.organization_id = o.id) AS users
FROM organizations o JOIN plans pl ON pl.id = o.plan_id
WHERE lower(pl.name) = 'pro' AND o.name NOT LIKE 'QA-TEST-LAUNCH-%'
ORDER BY o.created_at;

-- A12. Baseline sanity counts (compare with Part C).
SELECT (SELECT count(*) FROM organizations) AS organizations, (SELECT count(*) FROM users) AS users,
       (SELECT count(*) FROM customers) AS customers, (SELECT count(*) FROM plans) AS plans,
       (SELECT md5(string_agg(t::text, '|' ORDER BY id)) FROM plans t) AS plans_fingerprint,
       (SELECT string_agg(version_num, ',') FROM alembic_version) AS alembic_version;


-- #####################################################################################
-- PART B -- DELETE (ONE atomic statement). Default: DRY RUN (rolls back, shows counts).
-- #####################################################################################
DO $cleanup$
DECLARE
  dry_run  boolean := true;   -- set to false ONLY for the real run
  expected jsonb   := NULL;   -- real run: paste the json from the dry-run message here, e.g.
                              -- expected jsonb := '{"x:expenses": 2, ...}';
  got      jsonb   := '{}'::jsonb;
  n        bigint;
  msg      text;
  rec      record;
  qa       varchar[];
BEGIN
  SET LOCAL lock_timeout = '5s';
  SET LOCAL statement_timeout = '120s';
  IF NOT dry_run AND expected IS NULL THEN
    RAISE EXCEPTION 'Real run needs `expected`: paste the json from the dry run. Nothing changed.';
  END IF;

  -- ---------------- (1) explicit ids: 2 expenses, 1 leave, 2 notifications ----------------
  CREATE TEMP TABLE x (kind text NOT NULL, id varchar(36) NOT NULL) ON COMMIT DROP;
  INSERT INTO x VALUES
    ('expense','01573ecc-ac62-4b3b-ac59-f0dfeff345ea'), ('expense','89f4365b-c1af-45be-ae1c-37ba1c61ce84'),
    ('leave','3e6ac824-6455-46c7-b0ad-3fc0a987d488'),
    ('notification','99d838c9-4739-489b-934d-2bb5a4ed8750'), ('notification','a707bf19-c56d-4db4-bf94-96d4281c0068');

  -- every id must exist
  SELECT string_agg(x.kind || ' ' || x.id, ', ') INTO msg FROM x WHERE NOT EXISTS (
    SELECT 1 FROM expenses WHERE x.kind='expense' AND id=x.id UNION ALL SELECT 1 FROM leaves WHERE x.kind='leave' AND id=x.id
    UNION ALL SELECT 1 FROM notifications WHERE x.kind='notification' AND id=x.id);
  IF msg IS NOT NULL THEN RAISE EXCEPTION 'Explicit id not found (already deleted / wrong id): %. Nothing changed.', msg; END IF;

  -- protected check (same as A3a): nothing in the explicit set may point at Sushil Jadhav's records
  WITH sushil AS (
  SELECT 'customer' AS k, c.id FROM customers c WHERE lower(trim(c.name)) = 'sushil jadhav'
  UNION ALL SELECT 'order', s.id FROM sales_orders s LEFT JOIN customers c ON c.id = s.customer_id
    WHERE lower(trim(c.name)) = 'sushil jadhav' OR s.order_number IN ('SO-10001-2026-1260','SO-10001-2026-1262')
  UNION ALL SELECT 'invoice', i.id FROM invoices i LEFT JOIN customers c ON c.id = i.customer_id
    WHERE lower(trim(c.name)) = 'sushil jadhav' OR i.invoice_number = 'IN-10001-2026-0208'
  UNION ALL SELECT 'payment', p.id FROM customer_payments p LEFT JOIN customers c ON c.id = p.customer_id
    WHERE lower(trim(c.name)) = 'sushil jadhav' OR p.receipt_number = 'RCPT-2026-1012'
  UNION ALL SELECT 'delivery', d.id FROM deliveries d JOIN customers c ON c.id = d.customer_id WHERE lower(trim(c.name)) = 'sushil jadhav'
  UNION ALL SELECT 'collection', k.id FROM delivery_collections k JOIN customers c ON c.id = k.customer_id WHERE lower(trim(c.name)) = 'sushil jadhav'
  UNION ALL SELECT 'whatsapp', w.id FROM whatsapp_messages w JOIN customers c ON c.id = w.customer_id WHERE lower(trim(c.name)) = 'sushil jadhav')
  SELECT string_agg(w, '; ') INTO msg FROM (
    SELECT 'notification ' || n.id || ' -> ' || s.k || ' ' || s.id AS w
      FROM notifications n JOIN sushil s ON s.id IN (n.data::jsonb ->> 'customer_id', n.data::jsonb ->> 'order_id',
           n.data::jsonb ->> 'invoice_id', n.data::jsonb ->> 'payment_id', n.data::jsonb ->> 'delivery_id',
           n.data::jsonb ->> 'collection_id', n.data::jsonb ->> 'whatsapp_id')
     WHERE n.id IN (SELECT id FROM x WHERE kind='notification')
    UNION ALL SELECT 'expense ' || e.expense_number || ' payee Sushil Jadhav' FROM expenses e
     WHERE e.id IN (SELECT id FROM x WHERE kind='expense') AND lower(trim(coalesce(e.payee_name,''))) = 'sushil jadhav') z;
  IF msg IS NOT NULL THEN RAISE EXCEPTION 'PROTECTED record in the explicit set: %. Nothing changed.', msg; END IF;

  -- plan (same selectors as A2)
  CREATE TEMP TABLE xo ON COMMIT DROP AS
    SELECT organization_id AS id FROM expenses WHERE id IN (SELECT id FROM x WHERE kind='expense')
    UNION SELECT organization_id FROM leaves WHERE id IN (SELECT id FROM x WHERE kind='leave');
  CREATE TEMP TABLE xje ON COMMIT DROP AS
    SELECT j.id FROM journal_entries j WHERE j.organization_id IN (SELECT id FROM xo)
      AND (j.source_id IN (SELECT id FROM x WHERE kind='expense')
           OR j.reversed_entry_id IN (SELECT id FROM journal_entries WHERE source_id IN (SELECT id FROM x WHERE kind='expense')));
  CREATE TEMP TABLE xp (seq int, tbl text, id varchar(36)) ON COMMIT DROP;
  INSERT INTO xp SELECT 1, 'notifications', n.id FROM notifications n
   WHERE n.id IN (SELECT id FROM x WHERE kind='notification')
      OR (n.organization_id IN (SELECT id FROM xo) AND (
          (n.data::jsonb ->> 'expense_id') IN (SELECT id FROM x WHERE kind='expense')
       OR (n.data::jsonb ->> 'leave_id') IN (SELECT id FROM x WHERE kind='leave')));
  INSERT INTO xp SELECT 2, 'activity_logs', a.id FROM activity_logs a WHERE a.organization_id IN (SELECT id FROM xo) AND a.entity_id IN (SELECT id FROM x WHERE kind IN ('expense','leave'));
  INSERT INTO xp SELECT 3, 'journal_lines', l.id FROM journal_lines l WHERE l.journal_entry_id IN (SELECT id FROM xje);
  INSERT INTO xp SELECT 4, 'journal_entries', id FROM xje;
  INSERT INTO xp SELECT 5, 'expense_items', i.id FROM expense_items i WHERE i.expense_id IN (SELECT id FROM x WHERE kind='expense');
  INSERT INTO xp SELECT 6, 'expenses', id FROM expenses WHERE id IN (SELECT id FROM x WHERE kind='expense');
  INSERT INTO xp SELECT 7, 'leaves', id FROM leaves WHERE id IN (SELECT id FROM x WHERE kind='leave');

  -- delete, children first; each delete must remove exactly the planned rows
  FOR rec IN SELECT tbl, min(seq) AS seq, count(*) AS planned FROM xp GROUP BY tbl ORDER BY 2 LOOP
    EXECUTE format('DELETE FROM %I WHERE id IN (SELECT id FROM xp WHERE tbl = %L)', rec.tbl, rec.tbl);
    GET DIAGNOSTICS n = ROW_COUNT;
    IF n <> rec.planned THEN
      RAISE EXCEPTION 'x:% deleted % rows, planned %. ROLLED BACK.', rec.tbl, n, rec.planned;
    END IF;
    got := got || jsonb_build_object('x:' || rec.tbl, n);
  END LOOP;

  -- ---------------- (2) QA-TEST-LAUNCH organizations ----------------
  -- the org delete relies on ON DELETE CASCADE: verify it on THIS database first
  SELECT string_agg(conrelid::regclass::text, ', ') INTO msg FROM pg_constraint
   WHERE contype = 'f' AND confrelid = 'organizations'::regclass AND confdeltype <> 'c';
  IF msg IS NOT NULL THEN RAISE EXCEPTION 'FK to organizations without ON DELETE CASCADE: %. Nothing changed.', msg; END IF;

  SELECT array_agg(o.id ORDER BY o.id) INTO qa FROM organizations o
   WHERE o.name LIKE 'QA-TEST-LAUNCH-%' AND lower(trim(o.name)) <> 'snn food and beverages'
     AND NOT EXISTS (SELECT 1 FROM customers c WHERE c.organization_id = o.id AND lower(trim(c.name)) = 'sushil jadhav')
     AND NOT EXISTS (SELECT 1 FROM sales_orders s WHERE s.organization_id = o.id AND s.order_number IN ('SO-10001-2026-1260','SO-10001-2026-1262'))
     AND NOT EXISTS (SELECT 1 FROM invoices i WHERE i.organization_id = o.id AND i.invoice_number = 'IN-10001-2026-0208')
     AND NOT EXISTS (SELECT 1 FROM customer_payments p WHERE p.organization_id = o.id AND p.receipt_number = 'RCPT-2026-1012')
     AND NOT EXISTS (SELECT 1 FROM whatsapp_messages w JOIN customers c ON c.id = w.customer_id
                     WHERE w.organization_id = o.id AND lower(trim(c.name)) = 'sushil jadhav');
  qa := coalesce(qa, '{}');

  IF cardinality(qa) > 0 THEN
    -- cross-organization guard (same as A8)
    FOR rec IN SELECT k.conrelid::regclass::text AS child, a.attname AS col, k.confrelid::regclass::text AS parent
             FROM pg_constraint k JOIN pg_attribute a ON a.attrelid = k.conrelid AND a.attnum = k.conkey[1]
             WHERE k.contype = 'f' AND k.confrelid <> 'organizations'::regclass
               AND EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema='public' AND table_name = k.conrelid::regclass::text AND column_name = 'organization_id')
               AND EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema='public' AND table_name = k.confrelid::regclass::text AND column_name = 'organization_id')
    LOOP
      EXECUTE format('SELECT count(*) FROM %I c WHERE NOT (c.organization_id = ANY($1)) AND c.%I IN (SELECT id FROM %I WHERE organization_id = ANY($1))',
                     rec.child, rec.col, rec.parent) INTO n USING qa;
      IF n > 0 THEN
        RAISE EXCEPTION 'GUARD (QA orgs): % rows of other organizations in %.% point at QA rows of %. Nothing changed.', n, rec.child, rec.col, rec.parent;
      END IF;
    END LOOP;

    -- planned rows per table (every table with organization_id), recorded for `expected`
    FOR rec IN SELECT c.table_name FROM information_schema.columns c JOIN information_schema.tables tb
               ON tb.table_name = c.table_name AND tb.table_schema = c.table_schema AND tb.table_type = 'BASE TABLE'
             WHERE c.table_schema = 'public' AND c.column_name = 'organization_id' AND c.table_name <> 'stored_files'
             ORDER BY 1 LOOP
      EXECUTE format('SELECT count(*) FROM %I WHERE organization_id = ANY($1)', rec.table_name) INTO n USING qa;
      IF n > 0 THEN got := got || jsonb_build_object('org:' || rec.table_name, n); END IF;
    END LOOP;

    -- tables the cascade does not reach, and RESTRICT children, first
    DELETE FROM notifications WHERE organization_id = ANY(qa)
       OR user_id IN (SELECT id FROM users WHERE organization_id = ANY(qa));
    GET DIAGNOSTICS n = ROW_COUNT;
    got := got || jsonb_build_object('org:notifications(deleted incl. by user)', n);
    DELETE FROM number_sequences WHERE organization_id = ANY(qa);
    DELETE FROM journal_lines WHERE organization_id = ANY(qa);                   -- RESTRICT on accounts
    DELETE FROM supplier_payment_allocations WHERE supplier_invoice_id IN (SELECT id FROM supplier_invoices WHERE organization_id = ANY(qa));
    DELETE FROM supplier_invoices WHERE organization_id = ANY(qa);               -- RESTRICT on purchases/suppliers
    DELETE FROM warehouse_transfers WHERE organization_id = ANY(qa);             -- RESTRICT on warehouses
    DELETE FROM organizations WHERE id = ANY(qa);                                -- everything else cascades
    GET DIAGNOSTICS n = ROW_COUNT;
    IF n <> cardinality(qa) THEN RAISE EXCEPTION 'organizations deleted % rows, planned %. ROLLED BACK.', n, cardinality(qa); END IF;

    -- nothing of those orgs may remain (stored_files excepted: storage list, Part D)
    FOR rec IN SELECT c.table_name FROM information_schema.columns c JOIN information_schema.tables tb
               ON tb.table_name = c.table_name AND tb.table_schema = c.table_schema AND tb.table_type = 'BASE TABLE'
             WHERE c.table_schema = 'public' AND c.column_name = 'organization_id' AND c.table_name <> 'stored_files' LOOP
      EXECUTE format('SELECT count(*) FROM %I WHERE organization_id = ANY($1)', rec.table_name) INTO n USING qa;
      IF n > 0 THEN RAISE EXCEPTION '% rows of the QA orgs still in %. ROLLED BACK.', n, rec.table_name; END IF;
    END LOOP;
  END IF;
  got := got || jsonb_build_object('organizations', cardinality(qa));

  -- ---------------- finish ----------------
  IF dry_run THEN
    RAISE EXCEPTION 'DRY RUN OK -- rolled back, nothing changed. Counts: %', got::text;
  END IF;
  IF got <> expected THEN
    RAISE EXCEPTION 'Counts differ from expected. ROLLED BACK. got=% expected=%', got::text, expected::text;
  END IF;
  RAISE NOTICE 'CLEANUP COMMITTED: %', got::text;
END
$cleanup$;


-- #####################################################################################
-- PART C -- POST-DELETE VERIFY (SELECT only)
-- #####################################################################################

-- C1. Explicit ids: EXPECT every count = 0 (last row: only the QA-TEST-LAUNCH orgs that A5
--     marked "NEEDS MANUAL DECISION"; production: 0).
SELECT 'expenses' AS t, count(*) FROM expenses WHERE id IN ('01573ecc-ac62-4b3b-ac59-f0dfeff345ea','89f4365b-c1af-45be-ae1c-37ba1c61ce84')
UNION ALL SELECT 'expense_items', count(*) FROM expense_items WHERE expense_id IN ('01573ecc-ac62-4b3b-ac59-f0dfeff345ea','89f4365b-c1af-45be-ae1c-37ba1c61ce84')
UNION ALL SELECT 'journal_entries of the QA expenses', count(*) FROM journal_entries WHERE source_id IN ('01573ecc-ac62-4b3b-ac59-f0dfeff345ea','89f4365b-c1af-45be-ae1c-37ba1c61ce84')
UNION ALL SELECT 'leaves', count(*) FROM leaves WHERE id = '3e6ac824-6455-46c7-b0ad-3fc0a987d488'
UNION ALL SELECT 'notifications', count(*) FROM notifications WHERE id IN ('99d838c9-4739-489b-934d-2bb5a4ed8750','a707bf19-c56d-4db4-bf94-96d4281c0068')
   OR (data::jsonb ->> 'expense_id') IN ('01573ecc-ac62-4b3b-ac59-f0dfeff345ea','89f4365b-c1af-45be-ae1c-37ba1c61ce84')
   OR (data::jsonb ->> 'leave_id') = '3e6ac824-6455-46c7-b0ad-3fc0a987d488'
UNION ALL SELECT 'activity_logs', count(*) FROM activity_logs WHERE entity_id IN ('01573ecc-ac62-4b3b-ac59-f0dfeff345ea','89f4365b-c1af-45be-ae1c-37ba1c61ce84','3e6ac824-6455-46c7-b0ad-3fc0a987d488')
UNION ALL SELECT 'QA-TEST-LAUNCH orgs remaining', count(*) FROM organizations WHERE name LIKE 'QA-TEST-LAUNCH-%';

-- C1b. Sushil Jadhav's 5-Dec records are KEPT: EXPECT 7 rows.
SELECT 'order' AS kind, order_number AS label FROM sales_orders WHERE id = '20f5296e-dd63-456b-8320-6ea07f58686f'
UNION ALL SELECT 'delivery', delivery_note_number FROM deliveries WHERE id = 'f0e974ed-1763-422d-94ff-40ae0948211e'
UNION ALL SELECT 'invoice', invoice_number FROM invoices WHERE id = 'e87e3d52-70ca-4c58-9ba3-d5429f936c83'
UNION ALL SELECT 'collection', id FROM delivery_collections WHERE id = 'b3042c75-ac6f-40b1-bfa5-dfc232e69be6'
UNION ALL SELECT 'payment', receipt_number FROM customer_payments WHERE id = '3935c631-d95e-4bd3-b93e-a54ee7c6042c'
UNION ALL SELECT 'whatsapp', kind FROM whatsapp_messages WHERE id IN ('4bf0a186-ce1b-4449-abb8-155f3fe3951b','66ede51a-0e7c-4f51-93c3-33fc7340e2e8');

-- C2. Orphans: EXPECT every count = 0.
SELECT 'payment allocations without payment/invoice' AS t, count(*) FROM customer_payment_allocations a
  WHERE NOT EXISTS (SELECT 1 FROM customer_payments p WHERE p.id = a.customer_payment_id) OR NOT EXISTS (SELECT 1 FROM invoices i WHERE i.id = a.invoice_id)
UNION ALL SELECT 'collection allocations without collection/invoice', count(*) FROM delivery_collection_allocations a
  WHERE NOT EXISTS (SELECT 1 FROM delivery_collections k WHERE k.id = a.delivery_collection_id) OR NOT EXISTS (SELECT 1 FROM invoices i WHERE i.id = a.invoice_id)
UNION ALL SELECT 'invoice lines without invoice', count(*) FROM invoice_items i WHERE NOT EXISTS (SELECT 1 FROM invoices v WHERE v.id = i.invoice_id)
UNION ALL SELECT 'delivery lines without delivery', count(*) FROM delivery_items i WHERE NOT EXISTS (SELECT 1 FROM deliveries d WHERE d.id = i.delivery_id)
UNION ALL SELECT 'order lines without order', count(*) FROM sales_order_items i WHERE NOT EXISTS (SELECT 1 FROM sales_orders s WHERE s.id = i.order_id)
UNION ALL SELECT 'journal lines without entry', count(*) FROM journal_lines l WHERE NOT EXISTS (SELECT 1 FROM journal_entries j WHERE j.id = l.journal_entry_id)
UNION ALL SELECT 'whatsapp rows of a missing order', count(*) FROM whatsapp_messages w WHERE w.order_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM sales_orders s WHERE s.id = w.order_id)
UNION ALL SELECT 'notifications of a missing organization', count(*) FROM notifications n WHERE n.organization_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM organizations o WHERE o.id = n.organization_id)
UNION ALL SELECT 'number_sequences of a missing organization', count(*) FROM number_sequences s WHERE NOT EXISTS (SELECT 1 FROM organizations o WHERE o.id = s.organization_id);

-- C3. Protected records STILL EXIST (same result as A10).
SELECT 'customer' AS kind, c.name AS label, o.name AS organization, c.outstanding_balance::text AS info
FROM customers c JOIN organizations o ON o.id = c.organization_id WHERE lower(trim(c.name)) = 'sushil jadhav'
UNION ALL SELECT 'order', s.order_number, o.name, s.total::text FROM sales_orders s JOIN organizations o ON o.id = s.organization_id WHERE s.order_number IN ('SO-10001-2026-1260','SO-10001-2026-1262')
UNION ALL SELECT 'invoice', i.invoice_number, o.name, i.total::text || ' paid ' || i.amount_paid::text FROM invoices i JOIN organizations o ON o.id = i.organization_id WHERE i.invoice_number = 'IN-10001-2026-0208'
UNION ALL SELECT 'receipt', p.receipt_number, o.name, p.amount::text FROM customer_payments p JOIN organizations o ON o.id = p.organization_id WHERE p.receipt_number = 'RCPT-2026-1012'
UNION ALL SELECT 'organization', o.name, o.name, o.id FROM organizations o WHERE lower(trim(o.name)) = 'snn food and beverages'
ORDER BY 1, 2;

-- C4. Stock ledger still internally consistent for every product/warehouse that remains:
--     last movement's balance_after = on_hand (rows listed = mismatches; compare with the
--     same query run BEFORE Part B -- any NEW row is a problem).
SELECT ws.organization_id, ws.warehouse_id, ws.product_id, ws.variant_id, ws.on_hand_quantity, last.balance_after
FROM warehouse_stock ws
JOIN LATERAL (SELECT m.balance_after FROM stock_movements m
              WHERE m.organization_id = ws.organization_id AND m.warehouse_id = ws.warehouse_id
                AND m.product_id = ws.product_id AND m.variant_id IS NOT DISTINCT FROM ws.variant_id
              ORDER BY m.created_at DESC, m.id DESC LIMIT 1) last ON TRUE
WHERE last.balance_after IS DISTINCT FROM ws.on_hand_quantity;

-- C5. Sanity counts: organizations = A12 minus deleted orgs; users / customers lower by the
--     QA orgs' rows only; plans and plans_fingerprint and alembic_version UNCHANGED.
SELECT (SELECT count(*) FROM organizations) AS organizations, (SELECT count(*) FROM users) AS users,
       (SELECT count(*) FROM customers) AS customers, (SELECT count(*) FROM plans) AS plans,
       (SELECT md5(string_agg(t::text, '|' ORDER BY id)) FROM plans t) AS plans_fingerprint,
       (SELECT string_agg(version_num, ',') FROM alembic_version) AS alembic_version,
       (SELECT count(*) FROM customers WHERE lower(trim(name)) = 'sushil jadhav') AS sushil_jadhav_customers;


-- #####################################################################################
-- PART E -- READ-ONLY inventory of the remaining QA data inside Sunrise Distributors Pvt. Ltd.
--           (20ddc7f5-225f-46dc-af7d-5cd25228dd74). Names LIKE 'QA-TEST%' or 'QA-PR%'.
--           For the NEXT round only: nothing here is deleted.
-- #####################################################################################

-- E1. Customers, with what hangs off each (anything > 0 makes it a transaction-linked delete).
SELECT c.id, c.name, c.customer_id AS code, c.created_at, c.total_billed, c.total_received, c.outstanding_balance,
       (SELECT count(*) FROM sales_orders s WHERE s.customer_id = c.id) AS orders,
       (SELECT count(*) FROM invoices i WHERE i.customer_id = c.id) AS invoices,
       (SELECT count(*) FROM customer_payments p WHERE p.customer_id = c.id) AS payments,
       (SELECT count(*) FROM deliveries d WHERE d.customer_id = c.id) AS deliveries,
       (SELECT count(*) FROM delivery_collections k WHERE k.customer_id = c.id) AS collections,
       (SELECT count(*) FROM quotations q WHERE q.customer_id = c.id) AS quotations,
       (SELECT count(*) FROM whatsapp_messages w WHERE w.customer_id = c.id) AS whatsapp
FROM customers c
WHERE c.organization_id = '20ddc7f5-225f-46dc-af7d-5cd25228dd74' AND (c.name LIKE 'QA-TEST%' OR c.name LIKE 'QA-PR%')
ORDER BY c.created_at;

-- E2. Products, with their use in documents and stock.
SELECT p.id, p.name, p.sku, p.created_at,
       (SELECT count(*) FROM sales_order_items i WHERE i.product_id = p.id) AS order_lines,
       (SELECT count(*) FROM invoice_items i WHERE i.product_id = p.id) AS invoice_lines,
       (SELECT count(*) FROM delivery_items i WHERE i.product_id = p.id) AS delivery_lines,
       (SELECT count(*) FROM purchase_invoice_items i WHERE i.product_id = p.id) AS purchase_lines,
       (SELECT count(*) FROM goods_receipt_note_items i WHERE i.product_id = p.id) AS grn_lines,
       (SELECT count(*) FROM vehicle_loading_items i WHERE i.product_id = p.id) AS vehicle_load_lines,
       (SELECT count(*) FROM stock_movements m WHERE m.product_id = p.id) AS stock_movements,
       (SELECT coalesce(sum(w.on_hand_quantity), 0) FROM warehouse_stock w WHERE w.product_id = p.id) AS on_hand
FROM products p
WHERE p.organization_id = '20ddc7f5-225f-46dc-af7d-5cd25228dd74' AND (p.name LIKE 'QA-TEST%' OR p.name LIKE 'QA-PR%')
ORDER BY p.created_at;

-- E3. Roles, with the users holding them.
SELECT r.id, r.name, r.created_at,
       (SELECT count(*) FROM users u WHERE u.role_id = r.id) AS users,
       (SELECT count(*) FROM users u WHERE u.role_id = r.id AND u.is_active) AS active_users
FROM roles r
WHERE r.organization_id = '20ddc7f5-225f-46dc-af7d-5cd25228dd74' AND (r.name LIKE 'QA-TEST%' OR r.name LIKE 'QA-PR%')
ORDER BY r.created_at;

-- E4. Users (staff and delivery partners), with their work.
SELECT u.id, u.name, u.email, u.system_role, u.role AS legacy_role, rl.name AS role_name, u.is_active, u.last_login,
       (SELECT count(*) FROM sales_orders s WHERE s.created_by = u.id OR s.salesperson_id = u.id) AS orders,
       (SELECT count(*) FROM deliveries d WHERE d.delivery_partner_id = u.id) AS deliveries_as_partner,
       (SELECT count(*) FROM delivery_collections k WHERE k.delivery_partner_id = u.id) AS collections,
       (SELECT count(*) FROM customer_payments p WHERE p.collected_by_user_id = u.id) AS payments_collected,
       (SELECT count(*) FROM vehicle_loadings v WHERE v.delivery_partner_id = u.id) AS vehicle_loadings,
       (SELECT count(*) FROM delivery_day_ends e WHERE e.delivery_partner_id = u.id) AS day_ends,
       (SELECT count(*) FROM expenses e WHERE e.submitted_by = u.id) AS expenses,
       (SELECT count(*) FROM leaves l WHERE l.user_id = u.id) AS leaves
FROM users u LEFT JOIN roles rl ON rl.id = u.role_id
WHERE u.organization_id = '20ddc7f5-225f-46dc-af7d-5cd25228dd74'
  AND (u.name LIKE 'QA-TEST%' OR u.name LIKE 'QA-PR%' OR rl.name LIKE 'QA-TEST%' OR rl.name LIKE 'QA-PR%')
ORDER BY u.system_role, u.name;

-- E5. Vehicles, with their deliveries and loads.
SELECT v.id, v.vehicle_number, v.vehicle_type, v.is_active, v.created_at,
       (SELECT count(*) FROM deliveries d WHERE d.vehicle_id = v.id) AS deliveries,
       (SELECT count(*) FROM vehicle_loadings l WHERE l.vehicle_id = v.id) AS loadings
FROM vehicles v
WHERE v.organization_id = '20ddc7f5-225f-46dc-af7d-5cd25228dd74' AND (v.vehicle_number LIKE 'QA-TEST%' OR v.vehicle_number LIKE 'QA-PR%')
ORDER BY v.created_at;

-- E6. Suppliers, with their purchase documents and payments.
SELECT s.id, s.name, s.supplier_code, s.created_at,
       (SELECT count(*) FROM purchase_invoices p WHERE p.supplier_id = s.id) AS purchases,
       (SELECT count(*) FROM goods_receipt_notes g WHERE g.supplier_id = s.id) AS grns,
       (SELECT count(*) FROM purchase_returns r WHERE r.supplier_id = s.id) AS purchase_returns,
       (SELECT count(*) FROM supplier_invoices i WHERE i.supplier_id = s.id) AS supplier_invoices,
       (SELECT count(*) FROM supplier_payments p WHERE p.supplier_id = s.id) AS supplier_payments,
       (SELECT count(*) FROM expenses e WHERE e.vendor_id = s.id) AS expenses
FROM suppliers s
WHERE s.organization_id = '20ddc7f5-225f-46dc-af7d-5cd25228dd74' AND (s.name LIKE 'QA-TEST%' OR s.name LIKE 'QA-PR%')
ORDER BY s.created_at;

-- E7. Plans named like QA (platform-wide table; never deleted by this script).
SELECT pl.id, pl.name, pl.is_active, pl.is_default,
       (SELECT count(*) FROM organizations o WHERE o.plan_id = pl.id) AS organizations_on_plan
FROM plans pl WHERE pl.name LIKE 'QA-TEST%' OR pl.name LIKE 'QA-PR%'
ORDER BY pl.name;

-- E8. Totals per kind (one row each).
SELECT 'customers' AS kind, count(*) FROM customers WHERE organization_id = '20ddc7f5-225f-46dc-af7d-5cd25228dd74' AND (name LIKE 'QA-TEST%' OR name LIKE 'QA-PR%')
UNION ALL SELECT 'products', count(*) FROM products WHERE organization_id = '20ddc7f5-225f-46dc-af7d-5cd25228dd74' AND (name LIKE 'QA-TEST%' OR name LIKE 'QA-PR%')
UNION ALL SELECT 'roles', count(*) FROM roles WHERE organization_id = '20ddc7f5-225f-46dc-af7d-5cd25228dd74' AND (name LIKE 'QA-TEST%' OR name LIKE 'QA-PR%')
UNION ALL SELECT 'users', count(*) FROM users WHERE organization_id = '20ddc7f5-225f-46dc-af7d-5cd25228dd74' AND (name LIKE 'QA-TEST%' OR name LIKE 'QA-PR%')
UNION ALL SELECT 'vehicles', count(*) FROM vehicles WHERE organization_id = '20ddc7f5-225f-46dc-af7d-5cd25228dd74' AND (vehicle_number LIKE 'QA-TEST%' OR vehicle_number LIKE 'QA-PR%')
UNION ALL SELECT 'suppliers', count(*) FROM suppliers WHERE organization_id = '20ddc7f5-225f-46dc-af7d-5cd25228dd74' AND (name LIKE 'QA-TEST%' OR name LIKE 'QA-PR%')
UNION ALL SELECT 'plans (platform)', count(*) FROM plans WHERE name LIKE 'QA-TEST%' OR name LIKE 'QA-PR%';
