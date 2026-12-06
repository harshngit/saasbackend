-- ARCHIVED, do not run on production
-- =====================================================================================
-- BEAS Suite -- production QA/test data cleanup (prepared 2026-12-05). PostgreSQL.
-- =====================================================================================
-- Prepared without production access. Validated on a throwaway database built from
-- the deploy branch (origin/cloudflare-container, alembic head w1a2b3c4d5e6) and filled
-- through the real API. PRODUCTION ROW COUNTS ARE NOT KNOWN: they come from Part A.
--
-- Run order (Sushil, PlanetScale console):
--   0. Take a FRESH backup (the 5-Dec backup predates the 5-Dec retest records).
--   1. Part A  -- read-only. Review every result. Stop if anything is unexpected.
--   2. Part B  -- with dry_run := true (default). It does everything, then ROLLS BACK
--                 and shows the counts in the error text "DRY RUN OK ... {json}".
--   3. Part B  -- paste that json into `expected`, set dry_run := false, run again.
--                 Any count different from `expected` -> exception -> full ROLLBACK.
--   4. Part C  -- read-only verification.
--
-- Atomicity: Part B is ONE statement (a DO block). PostgreSQL runs a single statement
-- atomically in any client, autocommit or not, so it does not depend on whether the
-- console keeps BEGIN/COMMIT across separate executions. Do NOT split Part B up.
--
-- Scope (nothing else is touched):
--   (1) the explicit 5-Dec ids listed in Part B (and the same list in Parts A and C),
--       with their own child rows;
--   (2) organizations named 'QA-TEST-LAUNCH-%' that hold NO protected record.
-- NOT covered: older QA lists from cleanup-2026-12-05.md / BEAS Docs Part 4 -- those
-- documents were not available when this was prepared (see Part D).
-- =====================================================================================


-- #####################################################################################
-- PART A -- READ-ONLY DRY RUN (SELECT only; safe to run any time)
-- #####################################################################################

-- A1. Explicit 5-Dec ids: does each still exist, where does it live, what is it?
WITH x(kind, id) AS (VALUES
  ('expense','01573ecc-ac62-4b3b-ac59-f0dfeff345ea'), ('expense','89f4365b-c1af-45be-ae1c-37ba1c61ce84'),
  ('leave','3e6ac824-6455-46c7-b0ad-3fc0a987d488'),
  ('order','20f5296e-dd63-456b-8320-6ea07f58686f'), ('delivery','f0e974ed-1763-422d-94ff-40ae0948211e'),
  ('invoice','e87e3d52-70ca-4c58-9ba3-d5429f936c83'), ('collection','b3042c75-ac6f-40b1-bfa5-dfc232e69be6'),
  ('payment','3935c631-d95e-4bd3-b93e-a54ee7c6042c'),
  ('whatsapp','4bf0a186-ce1b-4449-abb8-155f3fe3951b'), ('whatsapp','66ede51a-0e7c-4f51-93c3-33fc7340e2e8'),
  ('notification','99d838c9-4739-489b-934d-2bb5a4ed8750'), ('notification','a707bf19-c56d-4db4-bf94-96d4281c0068'))
SELECT x.kind, x.id, f.org_id, o.name AS organization, f.label, f.customer, f.amount,
       CASE WHEN f.org_id IS NULL THEN 'MISSING (already deleted or wrong id)' ELSE 'found' END AS state
FROM x
LEFT JOIN LATERAL (
  SELECT e.organization_id AS org_id, e.expense_number AS label, NULL::text AS customer, e.amount::numeric AS amount FROM expenses e WHERE x.kind='expense' AND e.id=x.id
  UNION ALL SELECT l.organization_id, l.leave_type||' '||l.start_date, NULL, NULL FROM leaves l WHERE x.kind='leave' AND l.id=x.id
  UNION ALL SELECT s.organization_id, s.order_number, c.name, s.total::numeric FROM sales_orders s LEFT JOIN customers c ON c.id=s.customer_id WHERE x.kind='order' AND s.id=x.id
  UNION ALL SELECT d.organization_id, d.delivery_note_number, c.name, NULL FROM deliveries d LEFT JOIN customers c ON c.id=d.customer_id WHERE x.kind='delivery' AND d.id=x.id
  UNION ALL SELECT i.organization_id, i.invoice_number, c.name, i.total::numeric FROM invoices i LEFT JOIN customers c ON c.id=i.customer_id WHERE x.kind='invoice' AND i.id=x.id
  UNION ALL SELECT k.organization_id, k.reconciliation_status, c.name, k.amount::numeric FROM delivery_collections k LEFT JOIN customers c ON c.id=k.customer_id WHERE x.kind='collection' AND k.id=x.id
  UNION ALL SELECT p.organization_id, p.receipt_number, c.name, p.amount::numeric FROM customer_payments p LEFT JOIN customers c ON c.id=p.customer_id WHERE x.kind='payment' AND p.id=x.id
  UNION ALL SELECT w.organization_id, w.kind||' '||w.status, c.name, NULL FROM whatsapp_messages w LEFT JOIN customers c ON c.id=w.customer_id WHERE x.kind='whatsapp' AND w.id=x.id
  UNION ALL SELECT n.organization_id, n.title, NULL, NULL FROM notifications n WHERE x.kind='notification' AND n.id=x.id
) f ON TRUE
LEFT JOIN organizations o ON o.id = f.org_id
ORDER BY x.kind, x.id;
-- EXPECT: 12 rows, all 'found', customer never 'Sushil Jadhav'. If any is MISSING or
-- belongs to Sushil Jadhav: STOP (Part B would abort anyway).

-- A2. WILL DELETE -- explicit 5-Dec set with every child row (table, count, ids).
WITH x(kind, id) AS (VALUES
  ('expense','01573ecc-ac62-4b3b-ac59-f0dfeff345ea'), ('expense','89f4365b-c1af-45be-ae1c-37ba1c61ce84'),
  ('leave','3e6ac824-6455-46c7-b0ad-3fc0a987d488'),
  ('order','20f5296e-dd63-456b-8320-6ea07f58686f'), ('delivery','f0e974ed-1763-422d-94ff-40ae0948211e'),
  ('invoice','e87e3d52-70ca-4c58-9ba3-d5429f936c83'), ('collection','b3042c75-ac6f-40b1-bfa5-dfc232e69be6'),
  ('payment','3935c631-d95e-4bd3-b93e-a54ee7c6042c'),
  ('whatsapp','4bf0a186-ce1b-4449-abb8-155f3fe3951b'), ('whatsapp','66ede51a-0e7c-4f51-93c3-33fc7340e2e8'),
  ('notification','99d838c9-4739-489b-934d-2bb5a4ed8750'), ('notification','a707bf19-c56d-4db4-bf94-96d4281c0068')),
orgs AS (
  SELECT organization_id AS id FROM expenses WHERE id IN (SELECT id FROM x WHERE kind='expense')
  UNION SELECT organization_id FROM leaves WHERE id IN (SELECT id FROM x WHERE kind='leave')
  UNION SELECT organization_id FROM sales_orders WHERE id IN (SELECT id FROM x WHERE kind='order')),
je AS (SELECT j.id FROM journal_entries j WHERE j.organization_id IN (SELECT id FROM orgs)
        AND (j.source_id IN (SELECT id FROM x) OR j.reversed_entry_id IN (
             SELECT id FROM journal_entries WHERE source_id IN (SELECT id FROM x)))),
plan(seq, tbl, id) AS (
  SELECT 1, 'notifications', n.id FROM notifications n
   WHERE n.id IN (SELECT id FROM x WHERE kind='notification')
      OR (n.organization_id IN (SELECT id FROM orgs) AND (
          (n.data::jsonb ->> 'expense_id') IN (SELECT id FROM x WHERE kind='expense')
       OR (n.data::jsonb ->> 'leave_id') IN (SELECT id FROM x WHERE kind='leave')
       OR (n.data::jsonb ->> 'order_id') IN (SELECT id FROM x WHERE kind='order')
       OR (n.data::jsonb ->> 'invoice_id') IN (SELECT id FROM x WHERE kind='invoice')
       OR (n.data::jsonb ->> 'delivery_id') IN (SELECT id FROM x WHERE kind='delivery')
       OR (n.data::jsonb ->> 'payment_id') IN (SELECT id FROM x WHERE kind='payment')
       OR (n.data::jsonb ->> 'collection_id') IN (SELECT id FROM x WHERE kind='collection')))
  UNION ALL SELECT 2, 'activity_logs', a.id FROM activity_logs a WHERE a.organization_id IN (SELECT id FROM orgs) AND a.entity_id IN (SELECT id FROM x)
  UNION ALL SELECT 3, 'journal_lines', l.id FROM journal_lines l WHERE l.journal_entry_id IN (SELECT id FROM je)
  UNION ALL SELECT 4, 'journal_entries', id FROM je
  UNION ALL SELECT 5, 'whatsapp_messages', w.id FROM whatsapp_messages w WHERE w.id IN (SELECT id FROM x WHERE kind='whatsapp') OR w.order_id IN (SELECT id FROM x WHERE kind='order')
  UNION ALL SELECT 6, 'customer_payment_allocations', a.id FROM customer_payment_allocations a WHERE a.customer_payment_id IN (SELECT id FROM x WHERE kind='payment') OR a.invoice_id IN (SELECT id FROM x WHERE kind='invoice')
  UNION ALL SELECT 7, 'payment_splits', s.id FROM payment_splits s WHERE s.payment_id IN (SELECT id FROM x WHERE kind='payment')
  UNION ALL SELECT 8, 'delivery_collection_allocations', a.id FROM delivery_collection_allocations a WHERE a.delivery_collection_id IN (SELECT id FROM x WHERE kind='collection') OR a.invoice_id IN (SELECT id FROM x WHERE kind='invoice')
  UNION ALL SELECT 9, 'delivery_collections', id FROM delivery_collections WHERE id IN (SELECT id FROM x WHERE kind='collection')
  UNION ALL SELECT 10, 'customer_payments', id FROM customer_payments WHERE id IN (SELECT id FROM x WHERE kind='payment')
  UNION ALL SELECT 11, 'invoice_payment_links', l.id FROM invoice_payment_links l WHERE l.invoice_id IN (SELECT id FROM x WHERE kind='invoice')
  UNION ALL SELECT 12, 'invoice_items', i.id FROM invoice_items i WHERE i.invoice_id IN (SELECT id FROM x WHERE kind='invoice')
  UNION ALL SELECT 13, 'invoices', id FROM invoices WHERE id IN (SELECT id FROM x WHERE kind='invoice')
  UNION ALL SELECT 14, 'delivery_history', h.id FROM delivery_history h WHERE h.delivery_id IN (SELECT id FROM x WHERE kind='delivery')
  UNION ALL SELECT 15, 'delivery_items', i.id FROM delivery_items i WHERE i.delivery_id IN (SELECT id FROM x WHERE kind='delivery')
  UNION ALL SELECT 16, 'deliveries', id FROM deliveries WHERE id IN (SELECT id FROM x WHERE kind='delivery')
  UNION ALL SELECT 17, 'stock_reservations', r.id FROM stock_reservations r WHERE r.order_id IN (SELECT id FROM x WHERE kind='order')
  UNION ALL SELECT 18, 'sales_order_items', i.id FROM sales_order_items i WHERE i.order_id IN (SELECT id FROM x WHERE kind='order')
  UNION ALL SELECT 19, 'sales_orders', id FROM sales_orders WHERE id IN (SELECT id FROM x WHERE kind='order')
  UNION ALL SELECT 20, 'expense_items', i.id FROM expense_items i WHERE i.expense_id IN (SELECT id FROM x WHERE kind='expense')
  UNION ALL SELECT 21, 'expenses', id FROM expenses WHERE id IN (SELECT id FROM x WHERE kind='expense')
  UNION ALL SELECT 22, 'leaves', id FROM leaves WHERE id IN (SELECT id FROM x WHERE kind='leave'))
SELECT seq, tbl AS "table", count(*) AS rows, string_agg(id, ', ' ORDER BY id) AS ids
FROM plan GROUP BY seq, tbl ORDER BY seq;
-- Tables with 0 rows are not listed. These counts are what Part B's dry run reports
-- under the keys "x:<table>".

-- A3. NEEDS MANUAL DECISION -- guard: rows OUTSIDE the explicit set that point INTO it.
--     Deleting would cascade into them or null their link. EXPECT: 0 rows.
--     (Part B aborts if any row appears here.)
WITH x(kind, id) AS (VALUES
  ('order','20f5296e-dd63-456b-8320-6ea07f58686f'), ('delivery','f0e974ed-1763-422d-94ff-40ae0948211e'),
  ('invoice','e87e3d52-70ca-4c58-9ba3-d5429f936c83'), ('collection','b3042c75-ac6f-40b1-bfa5-dfc232e69be6'),
  ('payment','3935c631-d95e-4bd3-b93e-a54ee7c6042c')),
o AS (SELECT id FROM x WHERE kind='order'), d AS (SELECT id FROM x WHERE kind='delivery'),
i AS (SELECT id FROM x WHERE kind='invoice'), k AS (SELECT id FROM x WHERE kind='collection'),
p AS (SELECT id FROM x WHERE kind='payment')
SELECT * FROM (
  SELECT 'other invoice of the QA order' AS reference, id FROM invoices WHERE order_id IN (SELECT id FROM o) AND id NOT IN (SELECT id FROM i)
  UNION ALL SELECT 'invoice linked to the QA delivery', id FROM invoices WHERE delivery_id IN (SELECT id FROM d) AND id NOT IN (SELECT id FROM i)
  UNION ALL SELECT 'credit note of the QA invoice', id FROM invoices WHERE credit_note_for_invoice_id IN (SELECT id FROM i)
  UNION ALL SELECT 'other delivery of the QA order', id FROM deliveries WHERE sales_order_id IN (SELECT id FROM o) AND id NOT IN (SELECT id FROM d)
  UNION ALL SELECT 'other payment on the QA order/invoice', id FROM customer_payments WHERE (order_id IN (SELECT id FROM o) OR invoice_id IN (SELECT id FROM i)) AND id NOT IN (SELECT id FROM p)
  UNION ALL SELECT 'other collection on the QA order/delivery/payment', id FROM delivery_collections WHERE (sales_order_id IN (SELECT id FROM o) OR delivery_id IN (SELECT id FROM d) OR customer_payment_id IN (SELECT id FROM p)) AND id NOT IN (SELECT id FROM k)
  UNION ALL SELECT 'QA payment allocated to ANOTHER invoice / other payment on QA invoice', id FROM customer_payment_allocations WHERE (customer_payment_id IN (SELECT id FROM p) AND invoice_id NOT IN (SELECT id FROM i)) OR (invoice_id IN (SELECT id FROM i) AND customer_payment_id NOT IN (SELECT id FROM p))
  UNION ALL SELECT 'QA collection allocated to ANOTHER invoice / other collection on QA invoice', id FROM delivery_collection_allocations WHERE (delivery_collection_id IN (SELECT id FROM k) AND invoice_id NOT IN (SELECT id FROM i)) OR (invoice_id IN (SELECT id FROM i) AND delivery_collection_id NOT IN (SELECT id FROM k))
  UNION ALL SELECT 'sales return on the QA invoice', id FROM sales_returns WHERE invoice_reference_id IN (SELECT id FROM i) OR credit_note_id IN (SELECT id FROM i)
  UNION ALL SELECT 'quotation converted to the QA order', id FROM quotations WHERE converted_order_id IN (SELECT id FROM o)
  UNION ALL SELECT 'other invoice line on a QA delivery line', id FROM invoice_items WHERE delivery_item_id IN (SELECT id FROM delivery_items WHERE delivery_id IN (SELECT id FROM d)) AND invoice_id NOT IN (SELECT id FROM i)
  UNION ALL SELECT 'return line on a QA invoice line', id FROM return_items WHERE invoice_item_id IN (SELECT id FROM invoice_items WHERE invoice_id IN (SELECT id FROM i))
  UNION ALL SELECT 'Day-End that counts the QA collection', id FROM delivery_day_ends WHERE collection_ids::jsonb ? (SELECT id FROM k LIMIT 1)
) g ORDER BY 1;

-- A4. NEEDS MANUAL DECISION -- stock / customer effects of the explicit QA order (READ ONLY,
--     never deleted by Part B). stock_movements have no id link to orders/deliveries (only
--     the free-text note), and real products/warehouses are involved, so these stay.
SELECT 'stock_movement' AS what, m.id, m.created_at, m.movement_type, m.quantity, m.balance_after,
       p.name AS product, m.note
FROM stock_movements m JOIN products p ON p.id = m.product_id
WHERE m.organization_id = (SELECT organization_id FROM sales_orders WHERE id='20f5296e-dd63-456b-8320-6ea07f58686f')
  AND (m.note ILIKE '%' || (SELECT order_number FROM sales_orders WHERE id='20f5296e-dd63-456b-8320-6ea07f58686f') || '%'
    OR m.note ILIKE '%' || (SELECT delivery_note_number FROM deliveries WHERE id='f0e974ed-1763-422d-94ff-40ae0948211e') || '%')
ORDER BY m.created_at;
SELECT 'delivery line' AS what, di.id, p.name AS product, di.planned_quantity, di.loaded_quantity, di.delivered_quantity
FROM delivery_items di LEFT JOIN products p ON p.id = di.product_id
WHERE di.delivery_id = 'f0e974ed-1763-422d-94ff-40ae0948211e';
SELECT 'customer of the QA order' AS what, c.id, c.name, c.total_billed, c.total_received, c.outstanding_balance,
       (SELECT total FROM invoices WHERE id='e87e3d52-70ca-4c58-9ba3-d5429f936c83') AS qa_invoice_total,
       (SELECT amount FROM customer_payments WHERE id='3935c631-d95e-4bd3-b93e-a54ee7c6042c') AS qa_payment_amount
FROM customers c WHERE c.id = (SELECT customer_id FROM sales_orders WHERE id='20f5296e-dd63-456b-8320-6ea07f58686f');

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

-- A9. STORAGE -- files of the QA orgs and of the explicit QA records. NOT deleted by SQL.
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
 WHERE e.id IN ('01573ecc-ac62-4b3b-ac59-f0dfeff345ea','89f4365b-c1af-45be-ae1c-37ba1c61ce84') AND coalesce(e.receipt_url,'') <> ''
UNION ALL
SELECT 'QA WhatsApp document', w.kind, NULL, w.document_name, w.document_url, NULL, NULL, NULL FROM whatsapp_messages w
 WHERE (w.id IN ('4bf0a186-ce1b-4449-abb8-155f3fe3951b','66ede51a-0e7c-4f51-93c3-33fc7340e2e8')
        OR w.order_id = '20f5296e-dd63-456b-8320-6ea07f58686f') AND coalesce(w.document_url,'') <> ''
UNION ALL
SELECT 'QA payment proof', p.receipt_number, NULL, NULL, p.payment_proof_url, NULL, NULL, NULL FROM customer_payments p
 WHERE p.id = '3935c631-d95e-4bd3-b93e-a54ee7c6042c' AND coalesce(p.payment_proof_url,'') <> ''
UNION ALL
SELECT 'QA delivery POD', d.delivery_note_number, NULL, NULL, d.pod_photo_file_ids::text || ' ' || coalesce(d.pod_signature_file_id,''), NULL, NULL, NULL
 FROM deliveries d WHERE d.id = 'f0e974ed-1763-422d-94ff-40ae0948211e'
   AND (coalesce(d.pod_photo_file_ids::text,'null') NOT IN ('null','[]') OR d.pod_signature_file_id IS NOT NULL);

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

  -- ---------------- (1) explicit 5-Dec ids ----------------
  CREATE TEMP TABLE x (kind text NOT NULL, id varchar(36) NOT NULL) ON COMMIT DROP;
  INSERT INTO x VALUES
    ('expense','01573ecc-ac62-4b3b-ac59-f0dfeff345ea'), ('expense','89f4365b-c1af-45be-ae1c-37ba1c61ce84'),
    ('leave','3e6ac824-6455-46c7-b0ad-3fc0a987d488'),
    ('order','20f5296e-dd63-456b-8320-6ea07f58686f'), ('delivery','f0e974ed-1763-422d-94ff-40ae0948211e'),
    ('invoice','e87e3d52-70ca-4c58-9ba3-d5429f936c83'), ('collection','b3042c75-ac6f-40b1-bfa5-dfc232e69be6'),
    ('payment','3935c631-d95e-4bd3-b93e-a54ee7c6042c'),
    ('whatsapp','4bf0a186-ce1b-4449-abb8-155f3fe3951b'), ('whatsapp','66ede51a-0e7c-4f51-93c3-33fc7340e2e8'),
    ('notification','99d838c9-4739-489b-934d-2bb5a4ed8750'), ('notification','a707bf19-c56d-4db4-bf94-96d4281c0068');

  -- every id must exist
  SELECT string_agg(x.kind || ' ' || x.id, ', ') INTO msg FROM x WHERE NOT EXISTS (
    SELECT 1 FROM expenses WHERE x.kind='expense' AND id=x.id UNION ALL SELECT 1 FROM leaves WHERE x.kind='leave' AND id=x.id
    UNION ALL SELECT 1 FROM sales_orders WHERE x.kind='order' AND id=x.id UNION ALL SELECT 1 FROM deliveries WHERE x.kind='delivery' AND id=x.id
    UNION ALL SELECT 1 FROM invoices WHERE x.kind='invoice' AND id=x.id UNION ALL SELECT 1 FROM delivery_collections WHERE x.kind='collection' AND id=x.id
    UNION ALL SELECT 1 FROM customer_payments WHERE x.kind='payment' AND id=x.id UNION ALL SELECT 1 FROM whatsapp_messages WHERE x.kind='whatsapp' AND id=x.id
    UNION ALL SELECT 1 FROM notifications WHERE x.kind='notification' AND id=x.id);
  IF msg IS NOT NULL THEN RAISE EXCEPTION 'Explicit id not found (already deleted / wrong id): %. Nothing changed.', msg; END IF;

  -- protected check: nothing in the explicit set may be Sushil Jadhav's or a protected number
  SELECT string_agg(w, '; ') INTO msg FROM (
    SELECT 'order ' || s.order_number AS w FROM sales_orders s LEFT JOIN customers c ON c.id = s.customer_id
     WHERE s.id IN (SELECT id FROM x WHERE kind='order') AND (lower(trim(c.name)) = 'sushil jadhav' OR s.order_number IN ('SO-10001-2026-1260','SO-10001-2026-1262'))
    UNION ALL SELECT 'invoice ' || i.invoice_number FROM invoices i LEFT JOIN customers c ON c.id = i.customer_id
     WHERE i.id IN (SELECT id FROM x WHERE kind='invoice') AND (lower(trim(c.name)) = 'sushil jadhav' OR i.invoice_number = 'IN-10001-2026-0208')
    UNION ALL SELECT 'payment ' || p.receipt_number FROM customer_payments p LEFT JOIN customers c ON c.id = p.customer_id
     WHERE p.id IN (SELECT id FROM x WHERE kind='payment') AND (lower(trim(c.name)) = 'sushil jadhav' OR p.receipt_number = 'RCPT-2026-1012')
    UNION ALL SELECT 'collection ' || k.id FROM delivery_collections k JOIN customers c ON c.id = k.customer_id
     WHERE k.id IN (SELECT id FROM x WHERE kind='collection') AND lower(trim(c.name)) = 'sushil jadhav'
    UNION ALL SELECT 'delivery ' || d.delivery_note_number FROM deliveries d JOIN customers c ON c.id = d.customer_id
     WHERE d.id IN (SELECT id FROM x WHERE kind='delivery') AND lower(trim(c.name)) = 'sushil jadhav'
    UNION ALL SELECT 'whatsapp ' || w.id FROM whatsapp_messages w JOIN customers c ON c.id = w.customer_id
     WHERE (w.id IN (SELECT id FROM x WHERE kind='whatsapp') OR w.order_id IN (SELECT id FROM x WHERE kind='order')) AND lower(trim(c.name)) = 'sushil jadhav') z;
  IF msg IS NOT NULL THEN RAISE EXCEPTION 'PROTECTED record in the explicit set: %. Nothing changed.', msg; END IF;

  -- guard (same as A3): rows outside the set pointing into it
  SELECT string_agg(reference, '; ') INTO msg FROM (
    SELECT 'other invoice of the QA order' AS reference FROM invoices WHERE order_id IN (SELECT id FROM x WHERE kind='order') AND id NOT IN (SELECT id FROM x WHERE kind='invoice')
    UNION ALL SELECT 'invoice linked to the QA delivery' FROM invoices WHERE delivery_id IN (SELECT id FROM x WHERE kind='delivery') AND id NOT IN (SELECT id FROM x WHERE kind='invoice')
    UNION ALL SELECT 'credit note of the QA invoice' FROM invoices WHERE credit_note_for_invoice_id IN (SELECT id FROM x WHERE kind='invoice')
    UNION ALL SELECT 'other delivery of the QA order' FROM deliveries WHERE sales_order_id IN (SELECT id FROM x WHERE kind='order') AND id NOT IN (SELECT id FROM x WHERE kind='delivery')
    UNION ALL SELECT 'other payment on the QA order/invoice' FROM customer_payments WHERE (order_id IN (SELECT id FROM x WHERE kind='order') OR invoice_id IN (SELECT id FROM x WHERE kind='invoice')) AND id NOT IN (SELECT id FROM x WHERE kind='payment')
    UNION ALL SELECT 'other collection on the QA order/delivery/payment' FROM delivery_collections WHERE (sales_order_id IN (SELECT id FROM x WHERE kind='order') OR delivery_id IN (SELECT id FROM x WHERE kind='delivery') OR customer_payment_id IN (SELECT id FROM x WHERE kind='payment')) AND id NOT IN (SELECT id FROM x WHERE kind='collection')
    UNION ALL SELECT 'payment allocation crossing the QA set' FROM customer_payment_allocations WHERE (customer_payment_id IN (SELECT id FROM x WHERE kind='payment') AND invoice_id NOT IN (SELECT id FROM x WHERE kind='invoice')) OR (invoice_id IN (SELECT id FROM x WHERE kind='invoice') AND customer_payment_id NOT IN (SELECT id FROM x WHERE kind='payment'))
    UNION ALL SELECT 'collection allocation crossing the QA set' FROM delivery_collection_allocations WHERE (delivery_collection_id IN (SELECT id FROM x WHERE kind='collection') AND invoice_id NOT IN (SELECT id FROM x WHERE kind='invoice')) OR (invoice_id IN (SELECT id FROM x WHERE kind='invoice') AND delivery_collection_id NOT IN (SELECT id FROM x WHERE kind='collection'))
    UNION ALL SELECT 'sales return on the QA invoice' FROM sales_returns WHERE invoice_reference_id IN (SELECT id FROM x WHERE kind='invoice') OR credit_note_id IN (SELECT id FROM x WHERE kind='invoice')
    UNION ALL SELECT 'quotation converted to the QA order' FROM quotations WHERE converted_order_id IN (SELECT id FROM x WHERE kind='order')
    UNION ALL SELECT 'other invoice line on a QA delivery line' FROM invoice_items WHERE delivery_item_id IN (SELECT id FROM delivery_items WHERE delivery_id IN (SELECT id FROM x WHERE kind='delivery')) AND invoice_id NOT IN (SELECT id FROM x WHERE kind='invoice')
    UNION ALL SELECT 'return line on a QA invoice line' FROM return_items WHERE invoice_item_id IN (SELECT id FROM invoice_items WHERE invoice_id IN (SELECT id FROM x WHERE kind='invoice'))
    UNION ALL SELECT 'Day-End counts the QA collection' FROM delivery_day_ends WHERE collection_ids::jsonb ? (SELECT id FROM x WHERE kind='collection' LIMIT 1)) g;
  IF msg IS NOT NULL THEN RAISE EXCEPTION 'GUARD (explicit set): %. NEEDS MANUAL DECISION. Nothing changed.', msg; END IF;

  -- plan (same selectors as A2)
  CREATE TEMP TABLE xo ON COMMIT DROP AS
    SELECT organization_id AS id FROM expenses WHERE id IN (SELECT id FROM x WHERE kind='expense')
    UNION SELECT organization_id FROM leaves WHERE id IN (SELECT id FROM x WHERE kind='leave')
    UNION SELECT organization_id FROM sales_orders WHERE id IN (SELECT id FROM x WHERE kind='order');
  CREATE TEMP TABLE xje ON COMMIT DROP AS
    SELECT j.id FROM journal_entries j WHERE j.organization_id IN (SELECT id FROM xo)
      AND (j.source_id IN (SELECT id FROM x) OR j.reversed_entry_id IN (SELECT id FROM journal_entries WHERE source_id IN (SELECT id FROM x)));
  CREATE TEMP TABLE xp (seq int, tbl text, id varchar(36)) ON COMMIT DROP;
  INSERT INTO xp SELECT 1, 'notifications', n.id FROM notifications n
   WHERE n.id IN (SELECT id FROM x WHERE kind='notification')
      OR (n.organization_id IN (SELECT id FROM xo) AND (
          (n.data::jsonb ->> 'expense_id') IN (SELECT id FROM x WHERE kind='expense')
       OR (n.data::jsonb ->> 'leave_id') IN (SELECT id FROM x WHERE kind='leave')
       OR (n.data::jsonb ->> 'order_id') IN (SELECT id FROM x WHERE kind='order')
       OR (n.data::jsonb ->> 'invoice_id') IN (SELECT id FROM x WHERE kind='invoice')
       OR (n.data::jsonb ->> 'delivery_id') IN (SELECT id FROM x WHERE kind='delivery')
       OR (n.data::jsonb ->> 'payment_id') IN (SELECT id FROM x WHERE kind='payment')
       OR (n.data::jsonb ->> 'collection_id') IN (SELECT id FROM x WHERE kind='collection')));
  INSERT INTO xp SELECT 2, 'activity_logs', a.id FROM activity_logs a WHERE a.organization_id IN (SELECT id FROM xo) AND a.entity_id IN (SELECT id FROM x);
  INSERT INTO xp SELECT 3, 'journal_lines', l.id FROM journal_lines l WHERE l.journal_entry_id IN (SELECT id FROM xje);
  INSERT INTO xp SELECT 4, 'journal_entries', id FROM xje;
  INSERT INTO xp SELECT 5, 'whatsapp_messages', w.id FROM whatsapp_messages w WHERE w.id IN (SELECT id FROM x WHERE kind='whatsapp') OR w.order_id IN (SELECT id FROM x WHERE kind='order');
  INSERT INTO xp SELECT 6, 'customer_payment_allocations', a.id FROM customer_payment_allocations a WHERE a.customer_payment_id IN (SELECT id FROM x WHERE kind='payment') OR a.invoice_id IN (SELECT id FROM x WHERE kind='invoice');
  INSERT INTO xp SELECT 7, 'payment_splits', s.id FROM payment_splits s WHERE s.payment_id IN (SELECT id FROM x WHERE kind='payment');
  INSERT INTO xp SELECT 8, 'delivery_collection_allocations', a.id FROM delivery_collection_allocations a WHERE a.delivery_collection_id IN (SELECT id FROM x WHERE kind='collection') OR a.invoice_id IN (SELECT id FROM x WHERE kind='invoice');
  INSERT INTO xp SELECT 9, 'delivery_collections', id FROM delivery_collections WHERE id IN (SELECT id FROM x WHERE kind='collection');
  INSERT INTO xp SELECT 10, 'customer_payments', id FROM customer_payments WHERE id IN (SELECT id FROM x WHERE kind='payment');
  INSERT INTO xp SELECT 11, 'invoice_payment_links', l.id FROM invoice_payment_links l WHERE l.invoice_id IN (SELECT id FROM x WHERE kind='invoice');
  INSERT INTO xp SELECT 12, 'invoice_items', i.id FROM invoice_items i WHERE i.invoice_id IN (SELECT id FROM x WHERE kind='invoice');
  INSERT INTO xp SELECT 13, 'invoices', id FROM invoices WHERE id IN (SELECT id FROM x WHERE kind='invoice');
  INSERT INTO xp SELECT 14, 'delivery_history', h.id FROM delivery_history h WHERE h.delivery_id IN (SELECT id FROM x WHERE kind='delivery');
  INSERT INTO xp SELECT 15, 'delivery_items', i.id FROM delivery_items i WHERE i.delivery_id IN (SELECT id FROM x WHERE kind='delivery');
  INSERT INTO xp SELECT 16, 'deliveries', id FROM deliveries WHERE id IN (SELECT id FROM x WHERE kind='delivery');
  INSERT INTO xp SELECT 17, 'stock_reservations', r.id FROM stock_reservations r WHERE r.order_id IN (SELECT id FROM x WHERE kind='order');
  INSERT INTO xp SELECT 18, 'sales_order_items', i.id FROM sales_order_items i WHERE i.order_id IN (SELECT id FROM x WHERE kind='order');
  INSERT INTO xp SELECT 19, 'sales_orders', id FROM sales_orders WHERE id IN (SELECT id FROM x WHERE kind='order');
  INSERT INTO xp SELECT 20, 'expense_items', i.id FROM expense_items i WHERE i.expense_id IN (SELECT id FROM x WHERE kind='expense');
  INSERT INTO xp SELECT 21, 'expenses', id FROM expenses WHERE id IN (SELECT id FROM x WHERE kind='expense');
  INSERT INTO xp SELECT 22, 'leaves', id FROM leaves WHERE id IN (SELECT id FROM x WHERE kind='leave');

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

-- C1. Explicit 5-Dec ids: EXPECT every count = 0.
SELECT 'expenses' AS t, count(*) FROM expenses WHERE id IN ('01573ecc-ac62-4b3b-ac59-f0dfeff345ea','89f4365b-c1af-45be-ae1c-37ba1c61ce84')
UNION ALL SELECT 'expense_items', count(*) FROM expense_items WHERE expense_id IN ('01573ecc-ac62-4b3b-ac59-f0dfeff345ea','89f4365b-c1af-45be-ae1c-37ba1c61ce84')
UNION ALL SELECT 'leaves', count(*) FROM leaves WHERE id = '3e6ac824-6455-46c7-b0ad-3fc0a987d488'
UNION ALL SELECT 'sales_orders', count(*) FROM sales_orders WHERE id = '20f5296e-dd63-456b-8320-6ea07f58686f'
UNION ALL SELECT 'sales_order_items', count(*) FROM sales_order_items WHERE order_id = '20f5296e-dd63-456b-8320-6ea07f58686f'
UNION ALL SELECT 'stock_reservations', count(*) FROM stock_reservations WHERE order_id = '20f5296e-dd63-456b-8320-6ea07f58686f'
UNION ALL SELECT 'deliveries', count(*) FROM deliveries WHERE id = 'f0e974ed-1763-422d-94ff-40ae0948211e'
UNION ALL SELECT 'delivery_items', count(*) FROM delivery_items WHERE delivery_id = 'f0e974ed-1763-422d-94ff-40ae0948211e'
UNION ALL SELECT 'delivery_history', count(*) FROM delivery_history WHERE delivery_id = 'f0e974ed-1763-422d-94ff-40ae0948211e'
UNION ALL SELECT 'invoices', count(*) FROM invoices WHERE id = 'e87e3d52-70ca-4c58-9ba3-d5429f936c83'
UNION ALL SELECT 'invoice_items', count(*) FROM invoice_items WHERE invoice_id = 'e87e3d52-70ca-4c58-9ba3-d5429f936c83'
UNION ALL SELECT 'delivery_collections', count(*) FROM delivery_collections WHERE id = 'b3042c75-ac6f-40b1-bfa5-dfc232e69be6'
UNION ALL SELECT 'customer_payments', count(*) FROM customer_payments WHERE id = '3935c631-d95e-4bd3-b93e-a54ee7c6042c'
UNION ALL SELECT 'whatsapp_messages', count(*) FROM whatsapp_messages WHERE id IN ('4bf0a186-ce1b-4449-abb8-155f3fe3951b','66ede51a-0e7c-4f51-93c3-33fc7340e2e8') OR order_id = '20f5296e-dd63-456b-8320-6ea07f58686f'
UNION ALL SELECT 'notifications', count(*) FROM notifications WHERE id IN ('99d838c9-4739-489b-934d-2bb5a4ed8750','a707bf19-c56d-4db4-bf94-96d4281c0068')
UNION ALL SELECT 'journal_entries', count(*) FROM journal_entries WHERE source_id IN ('01573ecc-ac62-4b3b-ac59-f0dfeff345ea','89f4365b-c1af-45be-ae1c-37ba1c61ce84','e87e3d52-70ca-4c58-9ba3-d5429f936c83','3935c631-d95e-4bd3-b93e-a54ee7c6042c','b3042c75-ac6f-40b1-bfa5-dfc232e69be6','20f5296e-dd63-456b-8320-6ea07f58686f','f0e974ed-1763-422d-94ff-40ae0948211e')
UNION ALL SELECT 'QA-TEST-LAUNCH orgs deleted (remaining = only the excluded ones from A5)', count(*) FROM organizations WHERE name LIKE 'QA-TEST-LAUNCH-%';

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
