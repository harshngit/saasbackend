-- =====================================================================================
-- BEAS Suite -- production cleanup, v3 (prepared 2026-12-05). PostgreSQL.
-- =====================================================================================
-- Decision (Sushil): production keeps ONLY the firm "Sunrise Distributors Pvt. Ltd."
-- (20ddc7f5-225f-46dc-af7d-5cd25228dd74) and its 5 @demo.com users. EVERY other organization and all of its
-- data is deleted (QA-TEST-LAUNCH, "Org xxxx" / "Login xxxx", named firms, SNN Food and
-- Beverages too). Inside Sunrise only the explicit 5-Dec set below is deleted.
--
-- Deleted:
--   (1) inside Sunrise: 2 expenses, 1 leave, 2 notifications (+ their own child rows).
--       Sushil Jadhav's 5-Dec order / delivery / invoice / collection / payment / WhatsApp
--       rows are KEPT.
--   (2) every organization whose id is not Sunrise's, with all its rows.
-- Never touched: plans, alembic_version, auth_rate_limit_events, oauth_registration_tickets,
--   and rows whose organization_id is NULL (super admin, platform notifications, ...) --
--   EXCEPT rows that belong to a user of a deleted firm (that user's own push devices,
--   tokens, notifications, attendance, activity): the database removes those with the user
--   (FK ON DELETE CASCADE). They are counted separately ("nullorg:*") so they are visible.
--   Roles are always organization-scoped: the default roles of deleted firms go with them;
--   Sunrise's roles stay.
--
-- stored_files: NOT deleted and NOT cascaded. stored_files.organization_id has NO foreign key,
--   so deleting an organization leaves its stored_files rows behind (orphaned; their
--   uploaded_by_user_id becomes NULL when the uploader is deleted). Run A9 BEFORE Part B to
--   keep the list of files/storage keys; remove storage objects and those rows separately.
--
-- Run order (PlanetScale console):
--   0. Take a FRESH backup.
--   1. Part A  -- read-only. Review every result (A5 lists every firm that will go).
--   2. Part B  -- dry_run := true (default): does everything, ROLLS BACK, and shows in the
--                 error text "DRY RUN OK": the counts json + every firm name with its
--                 users / customers / orders.
--   3. Part B  -- paste the counts json into `expected`, set dry_run := false, run again.
--                 Anything different (a new signup since the dry run, a changed count) ->
--                 exception -> full ROLLBACK, nothing deleted.
--   4. Part C  -- read-only verification.   Part E -- read-only list for the next round.
--
-- Atomicity: Part B is ONE statement (a DO block) -> atomic in any client. Do NOT split it.
-- If the console refuses DO blocks, run it with psql and the PlanetScale connection string.
-- Prepared without production access; validated on a throwaway database built from the
-- deploy branch (alembic head w1a2b3c4d5e6) and filled through the real API.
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

-- A4. GUARDS (Part B aborts if any of these is not as expected).
-- A4a. Sunrise exists. EXPECT 1 row.
SELECT id, name, (SELECT name FROM plans WHERE id = plan_id) AS plan FROM organizations
WHERE id = '20ddc7f5-225f-46dc-af7d-5cd25228dd74' AND name = 'Sunrise Distributors Pvt. Ltd.';
-- A4b. @demo.com users by organization. EXPECT exactly 5 rows, all in Sunrise.
SELECT u.email, u.name, u.system_role, u.is_active, coalesce(o.name, '(no organization)') AS organization,
       CASE WHEN u.organization_id = '20ddc7f5-225f-46dc-af7d-5cd25228dd74' THEN 'ok (Sunrise)' WHEN u.organization_id IS NULL THEN 'platform user (not touched)'
            ELSE 'ABORT: demo user in a firm that would be deleted' END AS check
FROM users u LEFT JOIN organizations o ON o.id = u.organization_id
WHERE lower(u.email) LIKE '%@demo.com' ORDER BY 6, u.email;
-- A4c. Protected records OUTSIDE Sunrise. EXPECT 0 rows.
SELECT p.what, o.name AS organization FROM (
  SELECT 'customer Sushil Jadhav' AS what, c.organization_id AS org_id FROM customers c WHERE lower(trim(c.name)) = 'sushil jadhav' AND c.organization_id <> '20ddc7f5-225f-46dc-af7d-5cd25228dd74'
  UNION ALL SELECT 'order ' || order_number, organization_id FROM sales_orders WHERE order_number IN ('SO-10001-2026-1260','SO-10001-2026-1262') AND organization_id <> '20ddc7f5-225f-46dc-af7d-5cd25228dd74'
  UNION ALL SELECT 'invoice ' || invoice_number, organization_id FROM invoices WHERE invoice_number = 'IN-10001-2026-0208' AND organization_id <> '20ddc7f5-225f-46dc-af7d-5cd25228dd74'
  UNION ALL SELECT 'receipt ' || receipt_number, organization_id FROM customer_payments WHERE receipt_number = 'RCPT-2026-1012' AND organization_id <> '20ddc7f5-225f-46dc-af7d-5cd25228dd74') p JOIN organizations o ON o.id = p.org_id;
-- A4d. Protected records INSIDE Sunrise (they stay). EXPECT all present.
SELECT 'customer' AS kind, name AS label FROM customers WHERE organization_id = '20ddc7f5-225f-46dc-af7d-5cd25228dd74' AND lower(trim(name)) = 'sushil jadhav'
UNION ALL SELECT 'order', order_number FROM sales_orders WHERE organization_id = '20ddc7f5-225f-46dc-af7d-5cd25228dd74' AND order_number IN ('SO-10001-2026-1260','SO-10001-2026-1262')
UNION ALL SELECT 'invoice', invoice_number FROM invoices WHERE organization_id = '20ddc7f5-225f-46dc-af7d-5cd25228dd74' AND invoice_number = 'IN-10001-2026-0208'
UNION ALL SELECT 'receipt', receipt_number FROM customer_payments WHERE organization_id = '20ddc7f5-225f-46dc-af7d-5cd25228dd74' AND receipt_number = 'RCPT-2026-1012'
ORDER BY 1, 2;

-- A5. EVERY firm that will be deleted, with its size. (Sushil: read the names.)
SELECT o.id, o.name, pl.name AS plan, o.created_at,
       (SELECT count(*) FROM users u WHERE u.organization_id = o.id) AS users,
       (SELECT count(*) FROM customers c WHERE c.organization_id = o.id) AS customers,
       (SELECT count(*) FROM sales_orders s WHERE s.organization_id = o.id) AS orders,
       (SELECT count(*) FROM invoices i WHERE i.organization_id = o.id) AS invoices,
       (SELECT count(*) FROM customer_payments p WHERE p.organization_id = o.id) AS payments,
       (SELECT max(u.last_login) FROM users u WHERE u.organization_id = o.id) AS last_login,
       CASE WHEN o.name LIKE 'QA-TEST-LAUNCH-%' THEN 'QA-TEST-LAUNCH'
            WHEN o.name ~ '^(Org|Login) ' THEN 'Org/Login test signup' ELSE 'named firm' END AS kind
FROM organizations o LEFT JOIN plans pl ON pl.id = o.plan_id
WHERE o.id <> '20ddc7f5-225f-46dc-af7d-5cd25228dd74'
ORDER BY kind DESC, o.name;
-- A5b. Totals by kind.
SELECT CASE WHEN o.name LIKE 'QA-TEST-LAUNCH-%' THEN 'QA-TEST-LAUNCH' WHEN o.name ~ '^(Org|Login) ' THEN 'Org/Login test signup'
            ELSE 'named firm' END AS kind, count(*) AS firms
FROM organizations o WHERE o.id <> '20ddc7f5-225f-46dc-af7d-5cd25228dd74' GROUP BY 1 ORDER BY 1;

-- A6. Users that will be deleted (members of those firms), most recent login first.
SELECT o.name AS organization, u.email, u.name, u.system_role, u.is_active, u.last_login, u.created_at
FROM users u JOIN organizations o ON o.id = u.organization_id
WHERE u.organization_id <> '20ddc7f5-225f-46dc-af7d-5cd25228dd74'
ORDER BY u.last_login DESC NULLS LAST;

-- A7. Rows that will be deleted, per table (every table with organization_id).
WITH d AS (SELECT array_agg(id) AS ids FROM organizations WHERE id <> '20ddc7f5-225f-46dc-af7d-5cd25228dd74'),
t AS (SELECT c.table_name FROM information_schema.columns c JOIN information_schema.tables tb
        ON tb.table_name = c.table_name AND tb.table_schema = c.table_schema AND tb.table_type = 'BASE TABLE'
      WHERE c.table_schema = 'public' AND c.column_name = 'organization_id' AND c.table_name <> 'stored_files')
SELECT t.table_name AS "table",
       (xpath('/row/n/text()', query_to_xml(format('SELECT count(*) AS n FROM %I WHERE organization_id = ANY(%L::varchar[])',
              t.table_name, coalesce(d.ids, '{}')), false, true, '')))[1]::text::bigint AS rows
FROM t, d ORDER BY 2 DESC, 1;
-- A7b. Rows with organization_id NULL that go anyway because they belong to a deleted firm's
--      user (FK ON DELETE CASCADE to users). Listed per table; everything else NULL-org stays.
WITH du AS (SELECT array_agg(id) AS ids FROM users WHERE organization_id <> '20ddc7f5-225f-46dc-af7d-5cd25228dd74'),
fk AS (SELECT k.conrelid::regclass::text AS child, a.attname AS col
       FROM pg_constraint k JOIN pg_attribute a ON a.attrelid = k.conrelid AND a.attnum = k.conkey[1]
       WHERE k.contype = 'f' AND k.confrelid = 'users'::regclass AND k.confdeltype = 'c'
         AND EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema='public' AND table_name = k.conrelid::regclass::text AND column_name = 'organization_id'))
SELECT fk.child || '.' || fk.col AS reference,
       (xpath('/row/n/text()', query_to_xml(format('SELECT count(*) AS n FROM %I WHERE organization_id IS NULL AND %I = ANY(%L::varchar[])',
              fk.child, fk.col, coalesce(du.ids, '{}')), false, true, '')))[1]::text::bigint AS rows
FROM fk, du ORDER BY 1;

-- A8. CROSS-ORG GUARD: rows that STAY (Sunrise, or organization_id NULL) pointing at a row of a
--     deleted firm. They would be cascaded or nulled. EXPECT: 0 rows (Part B aborts otherwise).
WITH d AS (SELECT array_agg(id) AS ids FROM organizations WHERE id <> '20ddc7f5-225f-46dc-af7d-5cd25228dd74'),
fk AS (
  SELECT k.conrelid::regclass::text AS child, a.attname AS col, k.confrelid::regclass::text AS parent
  FROM pg_constraint k JOIN pg_attribute a ON a.attrelid = k.conrelid AND a.attnum = k.conkey[1]
  WHERE k.contype = 'f' AND k.confrelid <> 'organizations'::regclass
    AND EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema='public' AND table_name = k.conrelid::regclass::text AND column_name = 'organization_id')
    AND EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema='public' AND table_name = k.confrelid::regclass::text AND column_name = 'organization_id'))
SELECT fk.child || '.' || fk.col || ' -> ' || fk.parent AS reference, n
FROM fk, d, LATERAL (SELECT (xpath('/row/n/text()', query_to_xml(format(
   'SELECT count(*) AS n FROM %I c WHERE c.organization_id = %L AND c.%I IN (SELECT id FROM %I WHERE organization_id = ANY(%L::varchar[]))',
   fk.child, '20ddc7f5-225f-46dc-af7d-5cd25228dd74', fk.col, fk.parent, coalesce(d.ids,'{}')), false, true, '')))[1]::text::bigint AS n) z
WHERE n > 0;

-- A9. STORAGE -- run BEFORE Part B and keep the result. stored_files rows are NOT deleted and NOT
--     cascaded (no FK on organization_id): these rows and their storage objects stay until a
--     separate storage cleanup removes them.
SELECT 'file of a deleted firm' AS linked_to, o.name AS owner, f.id AS stored_file_id, f.filename, f.storage_key, f.size,
       (f.data IS NOT NULL) AS bytes_in_db,
       EXISTS (SELECT 1 FROM support_ticket_attachments s WHERE s.stored_file_id = f.id) AS used_by_support_ticket
FROM stored_files f JOIN organizations o ON o.id = f.organization_id WHERE f.organization_id <> '20ddc7f5-225f-46dc-af7d-5cd25228dd74'
UNION ALL
SELECT 'QA expense receipt (Sunrise)', e.expense_number, NULL, NULL, e.receipt_url, NULL, NULL, NULL FROM expenses e
 WHERE e.id IN ('01573ecc-ac62-4b3b-ac59-f0dfeff345ea','89f4365b-c1af-45be-ae1c-37ba1c61ce84') AND coalesce(e.receipt_url,'') <> ''
ORDER BY 1, 2;
-- A9b. Files per deleted firm (summary).
SELECT o.name, count(*) AS files, coalesce(sum(f.size), 0) AS bytes
FROM stored_files f JOIN organizations o ON o.id = f.organization_id WHERE f.organization_id <> '20ddc7f5-225f-46dc-af7d-5cd25228dd74'
GROUP BY o.name ORDER BY 3 DESC;

-- A10. Baseline (compare with Part C).
SELECT (SELECT count(*) FROM organizations) AS organizations, (SELECT count(*) FROM users) AS users,
       (SELECT count(*) FROM users WHERE organization_id IS NULL) AS platform_users,
       (SELECT count(*) FROM customers) AS customers, (SELECT count(*) FROM plans) AS plans,
       (SELECT md5(string_agg(t::text, '|' ORDER BY id)) FROM plans t) AS plans_fingerprint,
       (SELECT string_agg(version_num, ',') FROM alembic_version) AS alembic_version,
       (SELECT count(*) FROM customers WHERE organization_id = '20ddc7f5-225f-46dc-af7d-5cd25228dd74') AS sunrise_customers,
       (SELECT count(*) FROM sales_orders WHERE organization_id = '20ddc7f5-225f-46dc-af7d-5cd25228dd74') AS sunrise_orders,
       (SELECT count(*) FROM users WHERE organization_id = '20ddc7f5-225f-46dc-af7d-5cd25228dd74') AS sunrise_users;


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
  dead     varchar[];
  sunrise  constant varchar := '20ddc7f5-225f-46dc-af7d-5cd25228dd74';
  orglist  text;
BEGIN
  SET LOCAL lock_timeout = '5s';
  SET LOCAL statement_timeout = '600s';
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

  -- the explicit set must belong to Sunrise
  IF EXISTS (SELECT 1 FROM expenses WHERE id IN (SELECT id FROM x WHERE kind='expense') AND organization_id <> sunrise)
     OR EXISTS (SELECT 1 FROM leaves WHERE id IN (SELECT id FROM x WHERE kind='leave') AND organization_id <> sunrise)
     OR EXISTS (SELECT 1 FROM notifications WHERE id IN (SELECT id FROM x WHERE kind='notification') AND organization_id IS DISTINCT FROM sunrise) THEN
    RAISE EXCEPTION 'An explicit id is not in Sunrise. Nothing changed.';
  END IF;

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

  -- ---------------- (2) every organization except Sunrise ----------------
  -- guard: Sunrise exists
  IF NOT EXISTS (SELECT 1 FROM organizations WHERE id = sunrise AND name = 'Sunrise Distributors Pvt. Ltd.') THEN
    RAISE EXCEPTION 'Sunrise organization not found (id + name). Nothing changed.';
  END IF;
  -- guard: exactly 5 @demo.com users, all in Sunrise; none in a firm that would be deleted
  SELECT count(*) INTO n FROM users WHERE organization_id = sunrise AND lower(email) LIKE '%@demo.com';
  IF n <> 5 THEN RAISE EXCEPTION 'Expected 5 @demo.com users in Sunrise, found %. Nothing changed.', n; END IF;
  SELECT string_agg(email, ', ') INTO msg FROM users
   WHERE organization_id IS NOT NULL AND organization_id <> sunrise AND lower(email) LIKE '%@demo.com';
  IF msg IS NOT NULL THEN RAISE EXCEPTION '@demo.com user(s) in a firm that would be deleted: %. Nothing changed.', msg; END IF;
  -- guard: protected records only inside Sunrise
  SELECT string_agg(p.what || ' in ' || o.name, '; ') INTO msg FROM (
  SELECT 'customer Sushil Jadhav' AS what, c.organization_id AS org_id FROM customers c WHERE lower(trim(c.name)) = 'sushil jadhav' AND c.organization_id <> '20ddc7f5-225f-46dc-af7d-5cd25228dd74'
  UNION ALL SELECT 'order ' || order_number, organization_id FROM sales_orders WHERE order_number IN ('SO-10001-2026-1260','SO-10001-2026-1262') AND organization_id <> '20ddc7f5-225f-46dc-af7d-5cd25228dd74'
  UNION ALL SELECT 'invoice ' || invoice_number, organization_id FROM invoices WHERE invoice_number = 'IN-10001-2026-0208' AND organization_id <> '20ddc7f5-225f-46dc-af7d-5cd25228dd74'
  UNION ALL SELECT 'receipt ' || receipt_number, organization_id FROM customer_payments WHERE receipt_number = 'RCPT-2026-1012' AND organization_id <> '20ddc7f5-225f-46dc-af7d-5cd25228dd74') p JOIN organizations o ON o.id = p.org_id;
  IF msg IS NOT NULL THEN RAISE EXCEPTION 'PROTECTED record outside Sunrise: %. Nothing changed.', msg; END IF;
  -- guard: the org delete relies on ON DELETE CASCADE -- verify it on THIS database
  SELECT string_agg(conrelid::regclass::text, ', ') INTO msg FROM pg_constraint
   WHERE contype = 'f' AND confrelid = 'organizations'::regclass AND confdeltype <> 'c';
  IF msg IS NOT NULL THEN RAISE EXCEPTION 'FK to organizations without ON DELETE CASCADE: %. Nothing changed.', msg; END IF;

  SELECT array_agg(id ORDER BY id) INTO dead FROM organizations WHERE id <> sunrise;
  dead := coalesce(dead, '{}');

  IF cardinality(dead) > 0 THEN
    -- cross-org guard (same as A8): Sunrise rows pointing at rows of a deleted firm
    FOR rec IN SELECT k.conrelid::regclass::text AS child, a.attname AS col, k.confrelid::regclass::text AS parent
             FROM pg_constraint k JOIN pg_attribute a ON a.attrelid = k.conrelid AND a.attnum = k.conkey[1]
             WHERE k.contype = 'f' AND k.confrelid <> 'organizations'::regclass
               AND EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema='public' AND table_name = k.conrelid::regclass::text AND column_name = 'organization_id')
               AND EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema='public' AND table_name = k.confrelid::regclass::text AND column_name = 'organization_id')
    LOOP
      EXECUTE format('SELECT count(*) FROM %I c WHERE c.organization_id = $2 AND c.%I IN (SELECT id FROM %I WHERE organization_id = ANY($1))',
                     rec.child, rec.col, rec.parent) INTO n USING dead, sunrise;
      IF n > 0 THEN
        RAISE EXCEPTION 'GUARD: % Sunrise rows in %.% point at rows of a deleted firm in %. Nothing changed.', n, rec.child, rec.col, rec.parent;
      END IF;
    END LOOP;

    -- planned rows per table, the NULL-organization rows that go with deleted users, and a
    -- fingerprint of the exact firm list (a new signup after the dry run changes it)
    FOR rec IN SELECT c.table_name FROM information_schema.columns c JOIN information_schema.tables tb
               ON tb.table_name = c.table_name AND tb.table_schema = c.table_schema AND tb.table_type = 'BASE TABLE'
             WHERE c.table_schema = 'public' AND c.column_name = 'organization_id' AND c.table_name <> 'stored_files'
             ORDER BY 1 LOOP
      EXECUTE format('SELECT count(*) FROM %I WHERE organization_id = ANY($1)', rec.table_name) INTO n USING dead;
      IF n > 0 THEN got := got || jsonb_build_object('org:' || rec.table_name, n); END IF;
    END LOOP;
    FOR rec IN SELECT k.conrelid::regclass::text AS child, a.attname AS col
             FROM pg_constraint k JOIN pg_attribute a ON a.attrelid = k.conrelid AND a.attnum = k.conkey[1]
             WHERE k.contype = 'f' AND k.confrelid = 'users'::regclass AND k.confdeltype = 'c'
               AND EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema='public' AND table_name = k.conrelid::regclass::text AND column_name = 'organization_id')
    LOOP
      EXECUTE format('SELECT count(*) FROM %I WHERE organization_id IS NULL AND %I IN (SELECT id FROM users WHERE organization_id = ANY($1))',
                     rec.child, rec.col) INTO n USING dead;
      IF n > 0 THEN got := got || jsonb_build_object('nullorg:' || rec.child || '.' || rec.col, n); END IF;
    END LOOP;
    got := got || jsonb_build_object('orgs_fingerprint', md5(array_to_string(dead, ',')));
    SELECT string_agg(format('%s | users %s | customers %s | orders %s', o.name,
             (SELECT count(*) FROM users u WHERE u.organization_id = o.id),
             (SELECT count(*) FROM customers c WHERE c.organization_id = o.id),
             (SELECT count(*) FROM sales_orders s WHERE s.organization_id = o.id)), E'\n' ORDER BY o.name)
      INTO orglist FROM organizations o WHERE o.id = ANY(dead);

    -- tables the cascade does not reach, and RESTRICT children, first
    DELETE FROM notifications WHERE organization_id = ANY(dead);
    DELETE FROM number_sequences WHERE organization_id = ANY(dead);
    DELETE FROM journal_lines WHERE organization_id = ANY(dead);                 -- RESTRICT on accounts
    DELETE FROM supplier_payment_allocations WHERE supplier_invoice_id IN (SELECT id FROM supplier_invoices WHERE organization_id = ANY(dead));
    DELETE FROM supplier_invoices WHERE organization_id = ANY(dead);             -- RESTRICT on purchases/suppliers
    DELETE FROM warehouse_transfers WHERE organization_id = ANY(dead);           -- RESTRICT on warehouses
    DELETE FROM organizations WHERE id = ANY(dead);                              -- everything else cascades
    GET DIAGNOSTICS n = ROW_COUNT;
    IF n <> cardinality(dead) THEN RAISE EXCEPTION 'organizations deleted % rows, planned %. ROLLED BACK.', n, cardinality(dead); END IF;

    -- nothing of those firms may remain (stored_files excepted: no FK, see header)
    FOR rec IN SELECT c.table_name FROM information_schema.columns c JOIN information_schema.tables tb
               ON tb.table_name = c.table_name AND tb.table_schema = c.table_schema AND tb.table_type = 'BASE TABLE'
             WHERE c.table_schema = 'public' AND c.column_name = 'organization_id' AND c.table_name <> 'stored_files' LOOP
      EXECUTE format('SELECT count(*) FROM %I WHERE organization_id = ANY($1)', rec.table_name) INTO n USING dead;
      IF n > 0 THEN RAISE EXCEPTION '% rows of deleted firms still in %. ROLLED BACK.', n, rec.table_name; END IF;
    END LOOP;
  END IF;
  got := got || jsonb_build_object('organizations', cardinality(dead));
  -- Sunrise and its demo users are still there
  IF NOT EXISTS (SELECT 1 FROM organizations WHERE id = sunrise)
     OR (SELECT count(*) FROM users WHERE organization_id = sunrise AND lower(email) LIKE '%@demo.com') <> 5 THEN
    RAISE EXCEPTION 'Sunrise or its demo users changed. ROLLED BACK.';
  END IF;

  -- ---------------- finish ----------------
  IF dry_run THEN
    RAISE EXCEPTION E'DRY RUN OK -- rolled back, nothing changed.\nCounts (paste into expected): %\nFirms to delete (%):\n%',
      got::text, cardinality(dead), coalesce(orglist, '(none)');
  END IF;
  IF got <> expected THEN
    RAISE EXCEPTION 'Counts differ from expected (new signup or changed data?). ROLLED BACK. got=% expected=%', got::text, expected::text;
  END IF;
  RAISE NOTICE 'CLEANUP COMMITTED: %', got::text;
END
$cleanup$;


-- #####################################################################################
-- PART C -- POST-DELETE VERIFY (SELECT only)
-- #####################################################################################

-- C1. Explicit ids and other firms: EXPECT every count = 0.
SELECT 'expenses' AS t, count(*) FROM expenses WHERE id IN ('01573ecc-ac62-4b3b-ac59-f0dfeff345ea','89f4365b-c1af-45be-ae1c-37ba1c61ce84')
UNION ALL SELECT 'expense_items', count(*) FROM expense_items WHERE expense_id IN ('01573ecc-ac62-4b3b-ac59-f0dfeff345ea','89f4365b-c1af-45be-ae1c-37ba1c61ce84')
UNION ALL SELECT 'journal_entries of the QA expenses', count(*) FROM journal_entries WHERE source_id IN ('01573ecc-ac62-4b3b-ac59-f0dfeff345ea','89f4365b-c1af-45be-ae1c-37ba1c61ce84')
UNION ALL SELECT 'leaves', count(*) FROM leaves WHERE id = '3e6ac824-6455-46c7-b0ad-3fc0a987d488'
UNION ALL SELECT 'notifications', count(*) FROM notifications WHERE id IN ('99d838c9-4739-489b-934d-2bb5a4ed8750','a707bf19-c56d-4db4-bf94-96d4281c0068')
   OR (data::jsonb ->> 'expense_id') IN ('01573ecc-ac62-4b3b-ac59-f0dfeff345ea','89f4365b-c1af-45be-ae1c-37ba1c61ce84')
   OR (data::jsonb ->> 'leave_id') = '3e6ac824-6455-46c7-b0ad-3fc0a987d488'
UNION ALL SELECT 'activity_logs', count(*) FROM activity_logs WHERE entity_id IN ('01573ecc-ac62-4b3b-ac59-f0dfeff345ea','89f4365b-c1af-45be-ae1c-37ba1c61ce84','3e6ac824-6455-46c7-b0ad-3fc0a987d488')
UNION ALL SELECT 'organizations other than Sunrise', count(*) FROM organizations WHERE id <> '20ddc7f5-225f-46dc-af7d-5cd25228dd74';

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

-- C3. What must remain. EXPECT: Sunrise 1, demo users 5, Sushil Jadhav >= 1, protected
--     numbers present, plans / plans_fingerprint / alembic_version = A10, platform_users = A10.
SELECT (SELECT count(*) FROM organizations WHERE id = '20ddc7f5-225f-46dc-af7d-5cd25228dd74' AND name = 'Sunrise Distributors Pvt. Ltd.') AS sunrise,
       (SELECT count(*) FROM organizations) AS organizations_total,
       (SELECT count(*) FROM users WHERE organization_id = '20ddc7f5-225f-46dc-af7d-5cd25228dd74' AND lower(email) LIKE '%@demo.com') AS demo_users,
       (SELECT string_agg(email, ', ' ORDER BY email) FROM users WHERE organization_id = '20ddc7f5-225f-46dc-af7d-5cd25228dd74' AND lower(email) LIKE '%@demo.com') AS demo_emails,
       (SELECT count(*) FROM customers WHERE organization_id = '20ddc7f5-225f-46dc-af7d-5cd25228dd74' AND lower(trim(name)) = 'sushil jadhav') AS sushil_jadhav,
       (SELECT count(*) FROM sales_orders WHERE organization_id = '20ddc7f5-225f-46dc-af7d-5cd25228dd74' AND order_number IN ('SO-10001-2026-1260','SO-10001-2026-1262')) AS protected_orders,
       (SELECT count(*) FROM invoices WHERE organization_id = '20ddc7f5-225f-46dc-af7d-5cd25228dd74' AND invoice_number = 'IN-10001-2026-0208') AS protected_invoice,
       (SELECT count(*) FROM customer_payments WHERE organization_id = '20ddc7f5-225f-46dc-af7d-5cd25228dd74' AND receipt_number = 'RCPT-2026-1012') AS protected_receipt,
       (SELECT count(*) FROM plans) AS plans,
       (SELECT md5(string_agg(t::text, '|' ORDER BY id)) FROM plans t) AS plans_fingerprint,
       (SELECT string_agg(version_num, ',') FROM alembic_version) AS alembic_version,
       (SELECT count(*) FROM users WHERE organization_id IS NULL) AS platform_users,
       (SELECT count(*) FROM customers WHERE organization_id = '20ddc7f5-225f-46dc-af7d-5cd25228dd74') AS sunrise_customers,
       (SELECT count(*) FROM sales_orders WHERE organization_id = '20ddc7f5-225f-46dc-af7d-5cd25228dd74') AS sunrise_orders,
       (SELECT count(*) FROM users WHERE organization_id = '20ddc7f5-225f-46dc-af7d-5cd25228dd74') AS sunrise_users;

-- C4. Rows of any organization other than Sunrise left in any table. EXPECT 0 rows.
--     (stored_files is listed separately: its rows stay by design, see header / A9.)
WITH t AS (SELECT c.table_name FROM information_schema.columns c JOIN information_schema.tables tb
             ON tb.table_name = c.table_name AND tb.table_schema = c.table_schema AND tb.table_type = 'BASE TABLE'
           WHERE c.table_schema = 'public' AND c.column_name = 'organization_id')
SELECT table_name, n FROM (
  SELECT t.table_name, (xpath('/row/n/text()', query_to_xml(format(
    'SELECT count(*) AS n FROM %I WHERE organization_id IS NOT NULL AND organization_id <> %L', t.table_name, '20ddc7f5-225f-46dc-af7d-5cd25228dd74'),
    false, true, '')))[1]::text::bigint AS n FROM t) z
WHERE n > 0 ORDER BY 1;
-- EXPECT only: stored_files (orphaned file rows of deleted firms, = A9 count).

-- C5. Stock ledger still consistent in Sunrise (rows listed = mismatches; compare with the same
--     query before Part B -- no NEW row may appear).
SELECT ws.warehouse_id, ws.product_id, ws.variant_id, ws.on_hand_quantity, last.balance_after
FROM warehouse_stock ws
JOIN LATERAL (SELECT m.balance_after FROM stock_movements m
              WHERE m.organization_id = ws.organization_id AND m.warehouse_id = ws.warehouse_id
                AND m.product_id = ws.product_id AND m.variant_id IS NOT DISTINCT FROM ws.variant_id
              ORDER BY m.created_at DESC, m.id DESC LIMIT 1) last ON TRUE
WHERE ws.organization_id = '20ddc7f5-225f-46dc-af7d-5cd25228dd74' AND last.balance_after IS DISTINCT FROM ws.on_hand_quantity;


-- #####################################################################################
-- PART E -- READ-ONLY list inside Sunrise (20ddc7f5-225f-46dc-af7d-5cd25228dd74) for the NEXT round.
--           Nothing here is deleted.
-- #####################################################################################

-- E0a. Custom roles (not the default ones), with their users.
SELECT r.id, r.name, r.workspace, r.data_scope, r.created_at,
       (SELECT count(*) FROM users u WHERE u.role_id = r.id) AS users,
       (SELECT string_agg(u.email, ', ' ORDER BY u.email) FROM users u WHERE u.role_id = r.id) AS user_emails
FROM roles r WHERE r.organization_id = '20ddc7f5-225f-46dc-af7d-5cd25228dd74' AND NOT coalesce(r.is_default, false)
ORDER BY r.created_at;

-- E0b. Users other than the 5 @demo.com accounts (gmail.com shown first).
SELECT CASE WHEN lower(u.email) LIKE '%@gmail.com' THEN 'gmail.com' ELSE 'other' END AS domain_group,
       u.email, u.name, u.system_role, u.role AS legacy_role, rl.name AS role_name, u.is_active, u.last_login, u.created_at
FROM users u LEFT JOIN roles rl ON rl.id = u.role_id
WHERE u.organization_id = '20ddc7f5-225f-46dc-af7d-5cd25228dd74' AND lower(u.email) NOT LIKE '%@demo.com'
ORDER BY 1, u.last_login DESC NULLS LAST;
-- E0c. Same, gmail.com only.
SELECT u.email, u.name, u.system_role, rl.name AS role_name, u.is_active, u.last_login
FROM users u LEFT JOIN roles rl ON rl.id = u.role_id
WHERE u.organization_id = '20ddc7f5-225f-46dc-af7d-5cd25228dd74' AND lower(u.email) LIKE '%@gmail.com'
ORDER BY u.last_login DESC NULLS LAST;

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

-- E4. QA-named users and delivery partners, with their work.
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
