-- =====================================================================================
-- BEAS Suite -- Sunrise demo firm (org code 10001): remove the 8-Dec-2026 QA test records.  PostgreSQL.
-- =====================================================================================
-- WRITTEN, NOT RUN, against production. Validated on a throwaway Postgres built from the deploy branch
-- (alembic head) and filled through the real API; see the commit message / report for the result.
--
-- WHAT IT DELETES (every filter = organization id + exact id + exact code/name; never a name alone):
--   1. customer  "QA-TEST Sushil Jadhav"  CS-10001-2026-0056
--   2. order     SO-10001-2026-1264 (takeaway, Rs 194.25) + its items + its stock reservations
--   3. invoice   IN-10001-2026-0210 + items + payment links
--   4. payments  RCPT-10001-2026-1106 / -1107 (Rs 10 + Rs 10 cash) + the 2 delivery collections
--                that produced them + payment splits / allocations
--   5. WhatsApp  messages sent for this customer / order / these payments (expected 3)
--   6. product   "QA-TEST Variant Levels" PRD-0184 + its 2 variants (S, Medium) + warehouse stock rows,
--                stock movements, batches, serials, pricing rows of THAT product only
--   7. stored_files rows: 5 old receipt-banner uploads + the QA product's cover image, each ONLY if no
--                setting / product / customer / document still points at it (checked in every text column)
--   8. soft-linked rows (no foreign key): journal entries + lines of that invoice / those payments / the
--                order, activity_logs and notifications that name these ids or codes, voided payment rows
--
-- WHAT IT DELIBERATELY DOES NOT TOUCH
--   * stock_movements of OTHER products whose note names the order (the 1264 sale itself). Deleting
--     those ledger rows would not give the stock back and would make the ledger disagree with
--     warehouse_stock. PART 1 section F lists them: put the quantity back with a normal Stock
--     Adjustment in the app if the real product should show it again.
--   * number_sequences (document numbers stay used; the gap is normal), organization_storage_usage
--     (a snapshot, refreshed when it is recalculated), plans, alembic_version, every other firm, every other
--     customer / order / product / payment of Sunrise, the SKU index, migration c3d4e5f6a7b8.
--   * the files in R2 / Cloudflare storage: SQL cannot remove them. PART 1 section G lists the
--     stored_files rows (id, filename, size) so the storage clean-up can be done separately.
--
-- SAFETY NETS (any of them stops the script: the transaction rolls back, nothing is deleted)
--   * each record must resolve to exactly the expected count (1 customer, 1 order, 1 invoice, 2 payments,
--     2 collections, 1 product, 2 variants), with id + code + org + parent all agreeing;
--   * "blockers": any row of ANOTHER document that points at these records (a real invoice using the
--     product, a real delivery of this customer, ...) -> abort, because deleting would null or cascade it;
--   * every DELETE has a max row count (qa_caps below); more than that -> abort;
--   * before/after check: stock of every other product, other customers' money totals, and the number of
--     other customers / orders / invoices / payments / products must be exactly unchanged.
--
-- HOW TO RUN (psql, or a console that keeps ONE session for the whole file -- temp tables/views are
-- per session; if each statement runs in its own session, use psql with the PlanetScale string):
--   0. Take a FRESH backup.
--   1. Run PART 0 + PART 1 (read-only). Send the output. Compare section A (summary) with "EXPECTED".
--   2. Run PART 2 as it is: it ends with ROLLBACK, so nothing is saved. Read the log it prints.
--   3. Only if the log matches PART 1: in the last lines comment out ROLLBACK and uncomment COMMIT,
--      run PART 2 again, then run PART 3 (verification, everything must be 0).
-- =====================================================================================


-- #####################################################################################
-- PART 0 -- PARAMETERS AND HELPERS (creates TEMP objects only; changes no real table)
-- #####################################################################################
CREATE TEMP TABLE IF NOT EXISTS qa_init (x int);  -- makes the session's temp schema exist (silences the DROP ... IF EXISTS notices)
DROP TABLE qa_init;
DROP VIEW  IF EXISTS pg_temp.qa_v_verify, pg_temp.qa_v_counts, pg_temp.qa_v_preview, pg_temp.qa_v_blockers,
     pg_temp.qa_v_jl, pg_temp.qa_v_je, pg_temp.qa_v_notif, pg_temp.qa_v_act, pg_temp.qa_v_wa, pg_temp.qa_v_voided,
     pg_temp.qa_v_cdocs, pg_temp.qa_v_follow, pg_temp.qa_v_visits, pg_temp.qa_v_pricing, pg_temp.qa_v_smove,
     pg_temp.qa_v_wstock, pg_temp.qa_v_batches, pg_temp.qa_v_serials, pg_temp.qa_v_resv, pg_temp.qa_v_links,
     pg_temp.qa_v_calloc, pg_temp.qa_v_alloc, pg_temp.qa_v_splits, pg_temp.qa_v_oitems, pg_temp.qa_v_iitems,
     pg_temp.qa_v_file, pg_temp.qa_v_variant, pg_temp.qa_v_product, pg_temp.qa_v_collection, pg_temp.qa_v_payment,
     pg_temp.qa_v_invoice, pg_temp.qa_v_order, pg_temp.qa_v_customer, pg_temp.qa_v_org, pg_temp.qa_v_keys,
     pg_temp.qa_v_codes;
DROP TABLE IF EXISTS pg_temp.qa_log, pg_temp.qa_caps, pg_temp.qa_ids;

CREATE TEMP TABLE qa_ids (kind text NOT NULL, id text NOT NULL, code text, extra text);
INSERT INTO qa_ids (kind, id, code, extra) VALUES
  ('org',        '20ddc7f5-225f-46dc-af7d-5cd25228dd74', NULL,                    'Sunrise Distributors Pvt. Ltd.'),
  ('customer',   'a92b34bb-cf23-41f9-a898-f110f9410fb6', 'CS-10001-2026-0056',    'QA-TEST Sushil Jadhav'),
  ('order',      'fb6210b7-57f6-45ee-8fd7-c1a815446ff9', 'SO-10001-2026-1264',    NULL),
  ('invoice',    '485660a7-03f4-4f5b-bf4d-e04a0ca1f1c9', 'IN-10001-2026-0210',    NULL),
  ('payment',    'ffac14e6-f281-46c4-a51c-f5c99ecba5ba', 'RCPT-10001-2026-1106',  NULL),
  ('payment',    'a2a1b15f-1968-4327-b3d2-6447b624c3c3', 'RCPT-10001-2026-1107',  NULL),
  ('collection', '9bae6a73-cbce-49c6-80db-70400263bf9d', NULL,                    NULL),
  ('collection', 'fe48ca86-29b4-49a6-bcd9-c5f906087373', NULL,                    NULL),
  ('product',    '0109ec59-29e8-45e5-abcc-a3d13cdeca40', 'PRD-0184',              'QA-TEST Variant Levels'),
  ('variant',    '3865913a-b29c-4b36-a5d0-d79c1460613d', NULL,                    'S'),
  ('variant',    '664608d5-a93e-44d2-abb8-b1d99a8563b3', NULL,                    'Medium'),
  ('file',       '94318865-6041-4150-8e71-0c939957bc38', NULL,                    'receipt banner upload (T1)'),
  ('file',       '20cebc4c-6580-4cdb-a24f-81f8151b5ea9', NULL,                    'receipt banner upload (refused PDF)'),
  ('file',       'f45e0da4-ebfb-4811-a203-30dfd2851b63', NULL,                    'receipt banner upload (refused txt)'),
  ('file',       '4cb0e8f5-3663-49c4-8cfc-4bc458e61ef9', NULL,                    'receipt banner upload (3000x1000)'),
  ('file',       '45a030e7-0818-4db2-a779-0ba4ff771e65', NULL,                    'receipt banner upload (1200x600)'),
  ('file',       '01b14253-34b4-4b96-99b4-8a26827b0272', NULL,                    'cover image of QA-TEST Variant Levels');

-- Maximum rows each DELETE may remove. More than this -> the whole script aborts.
CREATE TEMP TABLE qa_caps (tbl text PRIMARY KEY, max_rows int NOT NULL);
INSERT INTO qa_caps VALUES
  ('whatsapp_messages', 3), ('activity_logs', 60), ('notifications', 60), ('journal_lines', 60), ('journal_entries', 12),
  ('payment_splits', 4), ('customer_payment_allocations', 6), ('delivery_collection_allocations', 6),
  ('delivery_collections', 2), ('customer_payments', 2), ('voided_customer_payments', 5),
  ('invoice_payment_links', 3), ('invoice_items', 5), ('invoices', 1),
  ('stock_reservations', 10), ('sales_order_items', 5), ('sales_orders', 1),
  ('visits', 5), ('follow_ups', 5), ('customer_documents', 5), ('customers', 1),
  ('product_serials', 20), ('stock_batches', 10), ('warehouse_stock', 10), ('stock_movements', 20),
  ('product_pricing', 5), ('product_variants', 2), ('products', 1), ('stored_files', 6);

CREATE TEMP TABLE qa_log (seq serial, tbl text, deleted bigint, max_rows int, note text);

-- Appends to qa_log and aborts when a DELETE removed more rows than its cap.
CREATE OR REPLACE FUNCTION pg_temp.qa_note(p_tbl text, p_n bigint) RETURNS void LANGUAGE plpgsql AS $f$
DECLARE cap int;
BEGIN
  SELECT max_rows INTO cap FROM qa_caps WHERE tbl = p_tbl;
  INSERT INTO qa_log (tbl, deleted, max_rows) VALUES (p_tbl, p_n, cap);
  IF cap IS NULL OR p_n > cap THEN
    RAISE EXCEPTION 'ABORT: % would delete % rows (max allowed %). Nothing was deleted; review PART 1.', p_tbl, p_n, cap;
  END IF;
END $f$;

-- First "table.column" (any text / json / uuid column in public) that still contains the file id; NULL = unused.
CREATE OR REPLACE FUNCTION pg_temp.qa_file_ref(p_file_id text) RETURNS text LANGUAGE plpgsql AS $f$
DECLARE r record; n bigint;
BEGIN
  FOR r IN
    SELECT table_name, column_name FROM information_schema.columns
    WHERE table_schema = 'public' AND data_type IN ('text', 'character varying', 'character', 'json', 'jsonb', 'uuid')
      AND table_name NOT IN ('stored_files', 'alembic_version')
      AND table_name IN (SELECT table_name FROM information_schema.tables WHERE table_schema = 'public' AND table_type = 'BASE TABLE')
    ORDER BY table_name, column_name
  LOOP
    EXECUTE format('SELECT count(*) FROM public.%I WHERE %I::text LIKE %L', r.table_name, r.column_name, '%' || p_file_id || '%') INTO n;
    IF n > 0 THEN RETURN r.table_name || '.' || r.column_name || ' (' || n || ')'; END IF;
  END LOOP;
  RETURN NULL;
END $f$;

-- ---- the records, resolved by org id + exact id + exact code (+ name / parent) ----------------------
CREATE TEMP VIEW qa_v_org AS
  SELECT o.id FROM organizations o JOIN qa_ids i ON i.kind = 'org' AND i.id = o.id WHERE o.name = i.extra;
CREATE TEMP VIEW qa_v_customer AS
  SELECT c.id FROM customers c JOIN qa_ids i ON i.kind = 'customer' AND i.id = c.id AND i.code = c.customer_id AND i.extra = c.name
  WHERE c.organization_id IN (SELECT id FROM qa_v_org);
CREATE TEMP VIEW qa_v_order AS
  SELECT s.id FROM sales_orders s JOIN qa_ids i ON i.kind = 'order' AND i.id = s.id AND i.code = s.order_number
  WHERE s.organization_id IN (SELECT id FROM qa_v_org) AND s.customer_id IN (SELECT id FROM qa_v_customer);
CREATE TEMP VIEW qa_v_invoice AS
  SELECT v.id FROM invoices v JOIN qa_ids i ON i.kind = 'invoice' AND i.id = v.id AND i.code = v.invoice_number
  WHERE v.organization_id IN (SELECT id FROM qa_v_org) AND v.order_id IN (SELECT id FROM qa_v_order) AND v.customer_id IN (SELECT id FROM qa_v_customer);
CREATE TEMP VIEW qa_v_payment AS
  SELECT p.id FROM customer_payments p JOIN qa_ids i ON i.kind = 'payment' AND i.id = p.id AND i.code = p.receipt_number
  WHERE p.organization_id IN (SELECT id FROM qa_v_org) AND p.order_id IN (SELECT id FROM qa_v_order) AND p.customer_id IN (SELECT id FROM qa_v_customer);
CREATE TEMP VIEW qa_v_collection AS
  SELECT c.id FROM delivery_collections c JOIN qa_ids i ON i.kind = 'collection' AND i.id = c.id
  WHERE c.organization_id IN (SELECT id FROM qa_v_org) AND c.sales_order_id IN (SELECT id FROM qa_v_order) AND c.customer_id IN (SELECT id FROM qa_v_customer);
CREATE TEMP VIEW qa_v_product AS
  SELECT p.id FROM products p JOIN qa_ids i ON i.kind = 'product' AND i.id = p.id AND i.code = p.product_id AND i.extra = p.name
  WHERE p.organization_id IN (SELECT id FROM qa_v_org);
CREATE TEMP VIEW qa_v_variant AS
  SELECT v.id FROM product_variants v JOIN qa_ids i ON i.kind = 'variant' AND i.id = v.id
  WHERE v.organization_id IN (SELECT id FROM qa_v_org) AND v.product_id IN (SELECT id FROM qa_v_product);
CREATE TEMP VIEW qa_v_file AS
  SELECT f.id FROM stored_files f JOIN qa_ids i ON i.kind = 'file' AND i.id = f.id WHERE f.organization_id IN (SELECT id FROM qa_v_org);

-- Ids and exact codes of the records: used to find soft links (no foreign key) in logs / notifications / journal.
CREATE TEMP VIEW qa_v_keys AS
  SELECT id AS k FROM qa_ids WHERE kind IN ('customer', 'order', 'invoice', 'payment', 'collection', 'product', 'variant')
  UNION SELECT code FROM qa_ids WHERE kind IN ('customer', 'order', 'invoice', 'payment', 'product') AND code IS NOT NULL
  UNION SELECT extra FROM qa_ids WHERE kind IN ('customer', 'product');
-- Whole-word regexes for those keys (a code is never matched inside a longer number).
CREATE TEMP VIEW qa_v_codes AS SELECT '\m' || k || '\M' AS rx FROM qa_v_keys;

-- ---- child rows that go with the records -------------------------------------------------------------
CREATE TEMP VIEW qa_v_oitems  AS SELECT id FROM sales_order_items WHERE order_id IN (SELECT id FROM qa_v_order);
CREATE TEMP VIEW qa_v_iitems  AS SELECT id FROM invoice_items WHERE invoice_id IN (SELECT id FROM qa_v_invoice);
CREATE TEMP VIEW qa_v_links   AS SELECT id FROM invoice_payment_links WHERE invoice_id IN (SELECT id FROM qa_v_invoice);
CREATE TEMP VIEW qa_v_splits  AS SELECT id FROM payment_splits WHERE payment_id IN (SELECT id FROM qa_v_payment);
CREATE TEMP VIEW qa_v_alloc   AS SELECT id FROM customer_payment_allocations
  WHERE customer_payment_id IN (SELECT id FROM qa_v_payment) OR invoice_id IN (SELECT id FROM qa_v_invoice);
CREATE TEMP VIEW qa_v_calloc  AS SELECT id FROM delivery_collection_allocations
  WHERE delivery_collection_id IN (SELECT id FROM qa_v_collection) OR invoice_id IN (SELECT id FROM qa_v_invoice);
CREATE TEMP VIEW qa_v_resv    AS SELECT id FROM stock_reservations
  WHERE order_id IN (SELECT id FROM qa_v_order) OR product_id IN (SELECT id FROM qa_v_product);
CREATE TEMP VIEW qa_v_wa      AS SELECT id FROM whatsapp_messages
  WHERE organization_id IN (SELECT id FROM qa_v_org)
    AND (customer_id IN (SELECT id FROM qa_v_customer) OR order_id IN (SELECT id FROM qa_v_order) OR payment_id IN (SELECT id FROM qa_v_payment));
CREATE TEMP VIEW qa_v_voided  AS SELECT id FROM voided_customer_payments
  WHERE organization_id IN (SELECT id FROM qa_v_org)
    AND (customer_id IN (SELECT id FROM qa_v_customer) OR order_id IN (SELECT id FROM qa_v_order) OR invoice_id IN (SELECT id FROM qa_v_invoice));
CREATE TEMP VIEW qa_v_visits  AS SELECT id FROM visits WHERE customer_id IN (SELECT id FROM qa_v_customer);
CREATE TEMP VIEW qa_v_follow  AS SELECT id FROM follow_ups WHERE customer_id IN (SELECT id FROM qa_v_customer);
CREATE TEMP VIEW qa_v_cdocs   AS SELECT id FROM customer_documents WHERE customer_id IN (SELECT id FROM qa_v_customer);
CREATE TEMP VIEW qa_v_wstock  AS SELECT id FROM warehouse_stock WHERE product_id IN (SELECT id FROM qa_v_product);
CREATE TEMP VIEW qa_v_smove   AS SELECT id FROM stock_movements WHERE product_id IN (SELECT id FROM qa_v_product);
CREATE TEMP VIEW qa_v_batches AS SELECT id FROM stock_batches WHERE product_id IN (SELECT id FROM qa_v_product);
CREATE TEMP VIEW qa_v_serials AS SELECT id FROM product_serials WHERE product_id IN (SELECT id FROM qa_v_product);
CREATE TEMP VIEW qa_v_pricing AS SELECT id FROM product_pricing WHERE product_id IN (SELECT id FROM qa_v_product);

-- Soft links (no foreign key): they name these ids / codes in free text.
CREATE TEMP VIEW qa_v_act AS SELECT a.id FROM activity_logs a
  WHERE a.organization_id IN (SELECT id FROM qa_v_org)
    AND (a.entity_id IN (SELECT k FROM qa_v_keys)
         OR a.title ~ ANY (ARRAY(SELECT rx FROM qa_v_codes)) OR a.description ~ ANY (ARRAY(SELECT rx FROM qa_v_codes)));
CREATE TEMP VIEW qa_v_notif AS SELECT n.id FROM notifications n
  WHERE n.organization_id IN (SELECT id FROM qa_v_org)
    AND (n.data::text ~ ANY (ARRAY(SELECT rx FROM qa_v_codes)) OR n.link ~ ANY (ARRAY(SELECT rx FROM qa_v_codes))
         OR n.title ~ ANY (ARRAY(SELECT rx FROM qa_v_codes)) OR n.body ~ ANY (ARRAY(SELECT rx FROM qa_v_codes)));
CREATE TEMP VIEW qa_v_je AS
  WITH direct AS (
    SELECT j.id FROM journal_entries j
    WHERE j.organization_id IN (SELECT id FROM qa_v_org)
      AND (j.source_id IN (SELECT id FROM qa_v_order UNION SELECT id FROM qa_v_invoice UNION SELECT id FROM qa_v_payment UNION SELECT id FROM qa_v_collection)
           OR j.reference ~ ANY (ARRAY(SELECT rx FROM qa_v_codes))))
  SELECT id FROM direct
  UNION SELECT j.id FROM journal_entries j WHERE j.reversed_entry_id IN (SELECT id FROM direct);
CREATE TEMP VIEW qa_v_jl AS SELECT id FROM journal_lines WHERE journal_entry_id IN (SELECT id FROM qa_v_je);

-- ---- BLOCKERS: other documents that point at these records and are NOT being deleted. Must all be 0. -
CREATE TEMP VIEW qa_v_blockers AS
  SELECT 'deliveries of the customer / order' AS what, count(*) AS cnt FROM deliveries
    WHERE customer_id IN (SELECT id FROM qa_v_customer) OR sales_order_id IN (SELECT id FROM qa_v_order)
  UNION ALL SELECT 'quotations of the customer / converted to the order', count(*) FROM quotations
    WHERE customer_id IN (SELECT id FROM qa_v_customer) OR converted_order_id IN (SELECT id FROM qa_v_order)
  UNION ALL SELECT 'leads of the customer', count(*) FROM leads WHERE customer_id IN (SELECT id FROM qa_v_customer)
  UNION ALL SELECT 'sales returns of the customer / invoice', count(*) FROM sales_returns
    WHERE customer_id IN (SELECT id FROM qa_v_customer) OR invoice_reference_id IN (SELECT id FROM qa_v_invoice) OR credit_note_id IN (SELECT id FROM qa_v_invoice)
  UNION ALL SELECT 'other invoices of the customer / order, or credit notes of the invoice', count(*) FROM invoices
    WHERE (customer_id IN (SELECT id FROM qa_v_customer) OR order_id IN (SELECT id FROM qa_v_order) OR credit_note_for_invoice_id IN (SELECT id FROM qa_v_invoice))
      AND id NOT IN (SELECT id FROM qa_v_invoice)
  UNION ALL SELECT 'other orders of the customer', count(*) FROM sales_orders
    WHERE customer_id IN (SELECT id FROM qa_v_customer) AND id NOT IN (SELECT id FROM qa_v_order)
  UNION ALL SELECT 'other payments of the customer / order / invoice', count(*) FROM customer_payments
    WHERE (customer_id IN (SELECT id FROM qa_v_customer) OR order_id IN (SELECT id FROM qa_v_order) OR invoice_id IN (SELECT id FROM qa_v_invoice))
      AND id NOT IN (SELECT id FROM qa_v_payment)
  UNION ALL SELECT 'other collections of the customer / order', count(*) FROM delivery_collections
    WHERE (customer_id IN (SELECT id FROM qa_v_customer) OR sales_order_id IN (SELECT id FROM qa_v_order) OR customer_payment_id IN (SELECT id FROM qa_v_payment))
      AND id NOT IN (SELECT id FROM qa_v_collection)
  UNION ALL SELECT 'customers referring to the customer (referral)', count(*) FROM customers
    WHERE referral_customer_id IN (SELECT id FROM qa_v_customer) OR referral_customer_id IN (SELECT code FROM qa_ids WHERE kind = 'customer')
  UNION ALL SELECT 'sales_order_items of OTHER orders using the product / variants', count(*) FROM sales_order_items
    WHERE (product_id IN (SELECT id FROM qa_v_product) OR variant_id IN (SELECT id FROM qa_v_variant)) AND id NOT IN (SELECT id FROM qa_v_oitems)
  UNION ALL SELECT 'invoice_items of OTHER invoices using the product / variants', count(*) FROM invoice_items
    WHERE (product_id IN (SELECT id FROM qa_v_product) OR variant_id IN (SELECT id FROM qa_v_variant)) AND id NOT IN (SELECT id FROM qa_v_iitems)
  UNION ALL SELECT 'quotation_items using the product / variants', count(*) FROM quotation_items
    WHERE product_id IN (SELECT id FROM qa_v_product) OR variant_id IN (SELECT id FROM qa_v_variant)
  UNION ALL SELECT 'delivery_items using the product / variants', count(*) FROM delivery_items
    WHERE product_id IN (SELECT id FROM qa_v_product) OR variant_id IN (SELECT id FROM qa_v_variant)
  UNION ALL SELECT 'goods_receipt_note_items using the product / variants', count(*) FROM goods_receipt_note_items
    WHERE product_id IN (SELECT id FROM qa_v_product) OR variant_id IN (SELECT id FROM qa_v_variant)
  UNION ALL SELECT 'purchase_invoice_items using the product / variants', count(*) FROM purchase_invoice_items
    WHERE product_id IN (SELECT id FROM qa_v_product) OR variant_id IN (SELECT id FROM qa_v_variant)
  UNION ALL SELECT 'supplier_invoice_items using the product / variants', count(*) FROM supplier_invoice_items
    WHERE product_id IN (SELECT id FROM qa_v_product) OR variant_id IN (SELECT id FROM qa_v_variant)
  UNION ALL SELECT 'purchase_return_items using the product / variants', count(*) FROM purchase_return_items
    WHERE product_id IN (SELECT id FROM qa_v_product) OR variant_id IN (SELECT id FROM qa_v_variant)
  UNION ALL SELECT 'return_items using the product / variants', count(*) FROM return_items
    WHERE product_id IN (SELECT id FROM qa_v_product) OR variant_id IN (SELECT id FROM qa_v_variant)
  UNION ALL SELECT 'vehicle_loading_items using the product / variants', count(*) FROM vehicle_loading_items
    WHERE product_id IN (SELECT id FROM qa_v_product) OR variant_id IN (SELECT id FROM qa_v_variant)
  UNION ALL SELECT 'vehicle_reconciliation_items using the product / variants', count(*) FROM vehicle_reconciliation_items
    WHERE product_id IN (SELECT id FROM qa_v_product) OR variant_id IN (SELECT id FROM qa_v_variant)
  UNION ALL SELECT 'warehouse_transfer_items using the product / variants', count(*) FROM warehouse_transfer_items
    WHERE product_id IN (SELECT id FROM qa_v_product) OR variant_id IN (SELECT id FROM qa_v_variant)
  UNION ALL SELECT 'lead_interested_products using the product', count(*) FROM lead_interested_products
    WHERE product_id IN (SELECT id FROM qa_v_product)
  UNION ALL SELECT 'supplier_products using the product', count(*) FROM supplier_products
    WHERE product_id IN (SELECT id FROM qa_v_product)
  UNION ALL SELECT 'stock_movements of the variants that are not of the product', count(*) FROM stock_movements
    WHERE variant_id IN (SELECT id FROM qa_v_variant) AND product_id NOT IN (SELECT id FROM qa_v_product)
  UNION ALL SELECT 'product variants of the product that are not in the delete list', count(*) FROM product_variants
    WHERE product_id IN (SELECT id FROM qa_v_product) AND id NOT IN (SELECT id FROM qa_v_variant);

-- ---- one-row-per-table summary of what the DELETE part will remove ------------------------------------
CREATE TEMP VIEW qa_v_preview AS
  SELECT 1 AS seq, 'customers' AS tbl, (SELECT count(*) FROM qa_v_customer) AS will_delete, 1 AS expected
  UNION ALL SELECT 2,  'sales_orders',                     (SELECT count(*) FROM qa_v_order), 1
  UNION ALL SELECT 3,  'sales_order_items',                (SELECT count(*) FROM qa_v_oitems), NULL
  UNION ALL SELECT 4,  'stock_reservations',               (SELECT count(*) FROM qa_v_resv), NULL
  UNION ALL SELECT 5,  'invoices',                         (SELECT count(*) FROM qa_v_invoice), 1
  UNION ALL SELECT 6,  'invoice_items',                    (SELECT count(*) FROM qa_v_iitems), NULL
  UNION ALL SELECT 7,  'invoice_payment_links',            (SELECT count(*) FROM qa_v_links), NULL
  UNION ALL SELECT 8,  'customer_payments',                (SELECT count(*) FROM qa_v_payment), 2
  UNION ALL SELECT 9,  'payment_splits',                   (SELECT count(*) FROM qa_v_splits), NULL
  UNION ALL SELECT 10, 'customer_payment_allocations',     (SELECT count(*) FROM qa_v_alloc), NULL
  UNION ALL SELECT 11, 'delivery_collections',             (SELECT count(*) FROM qa_v_collection), 2
  UNION ALL SELECT 12, 'delivery_collection_allocations',  (SELECT count(*) FROM qa_v_calloc), NULL
  UNION ALL SELECT 13, 'voided_customer_payments',         (SELECT count(*) FROM qa_v_voided), 0
  UNION ALL SELECT 14, 'whatsapp_messages',                (SELECT count(*) FROM qa_v_wa), 3
  UNION ALL SELECT 15, 'journal_entries',                  (SELECT count(*) FROM qa_v_je), NULL
  UNION ALL SELECT 16, 'journal_lines',                    (SELECT count(*) FROM qa_v_jl), NULL
  UNION ALL SELECT 17, 'activity_logs',                    (SELECT count(*) FROM qa_v_act), NULL
  UNION ALL SELECT 18, 'notifications',                    (SELECT count(*) FROM qa_v_notif), NULL
  UNION ALL SELECT 19, 'visits',                           (SELECT count(*) FROM qa_v_visits), 0
  UNION ALL SELECT 20, 'follow_ups',                       (SELECT count(*) FROM qa_v_follow), 0
  UNION ALL SELECT 21, 'customer_documents',               (SELECT count(*) FROM qa_v_cdocs), 0
  UNION ALL SELECT 22, 'products',                         (SELECT count(*) FROM qa_v_product), 1
  UNION ALL SELECT 23, 'product_variants',                 (SELECT count(*) FROM qa_v_variant), 2
  UNION ALL SELECT 24, 'warehouse_stock',                  (SELECT count(*) FROM qa_v_wstock), NULL
  UNION ALL SELECT 25, 'stock_movements (of PRD-0184)',    (SELECT count(*) FROM qa_v_smove), NULL
  UNION ALL SELECT 26, 'stock_batches',                    (SELECT count(*) FROM qa_v_batches), NULL
  UNION ALL SELECT 27, 'product_serials',                  (SELECT count(*) FROM qa_v_serials), NULL
  UNION ALL SELECT 28, 'product_pricing',                  (SELECT count(*) FROM qa_v_pricing), NULL
  UNION ALL SELECT 29, 'stored_files (if unused, up to 6)', (SELECT count(*) FROM qa_v_file), NULL;

-- ---- before / after figures of the REAL data (must differ only by what was deleted) -------------------
CREATE TEMP VIEW qa_v_counts AS
  SELECT 1 AS seq, 'Sunrise customers' AS k, count(*)::numeric AS v FROM customers WHERE organization_id IN (SELECT id FROM qa_v_org)
  UNION ALL SELECT 2, 'Sunrise sales_orders',        count(*) FROM sales_orders WHERE organization_id IN (SELECT id FROM qa_v_org)
  UNION ALL SELECT 3, 'Sunrise invoices',            count(*) FROM invoices WHERE organization_id IN (SELECT id FROM qa_v_org)
  UNION ALL SELECT 4, 'Sunrise customer_payments',   count(*) FROM customer_payments WHERE organization_id IN (SELECT id FROM qa_v_org)
  UNION ALL SELECT 5, 'Sunrise products',            count(*) FROM products WHERE organization_id IN (SELECT id FROM qa_v_org)
  UNION ALL SELECT 6, 'Sunrise product_variants',    count(*) FROM product_variants WHERE organization_id IN (SELECT id FROM qa_v_org)
  UNION ALL SELECT 7, 'Sunrise stock_movements',     count(*) FROM stock_movements WHERE organization_id IN (SELECT id FROM qa_v_org)
  UNION ALL SELECT 8, 'Sunrise warehouse on-hand (sum)', coalesce(sum(on_hand_quantity), 0) FROM warehouse_stock WHERE organization_id IN (SELECT id FROM qa_v_org)
  UNION ALL SELECT 9, 'Sunrise whatsapp_messages',   count(*) FROM whatsapp_messages WHERE organization_id IN (SELECT id FROM qa_v_org)
  UNION ALL SELECT 10, 'Sunrise stored_files',       count(*) FROM stored_files WHERE organization_id IN (SELECT id FROM qa_v_org)
  UNION ALL SELECT 11, 'Sunrise journal_entries',    count(*) FROM journal_entries WHERE organization_id IN (SELECT id FROM qa_v_org);

-- ---- PART 3 verification: every line must be 0 after the delete ---------------------------------------
CREATE TEMP VIEW qa_v_verify AS
  SELECT seq, tbl, will_delete AS remaining FROM qa_v_preview
  UNION ALL SELECT 100, 'BLOCKERS (rows of other documents pointing at the records)', coalesce(sum(cnt), 0) FROM qa_v_blockers
  UNION ALL SELECT 101, 'soft links by code in activity_logs', (SELECT count(*) FROM qa_v_act)
  UNION ALL SELECT 102, 'customer by code (any firm)', (SELECT count(*) FROM customers WHERE customer_id = (SELECT code FROM qa_ids WHERE kind = 'customer'))
  UNION ALL SELECT 103, 'order by number (any firm)', (SELECT count(*) FROM sales_orders WHERE order_number = (SELECT code FROM qa_ids WHERE kind = 'order'))
  UNION ALL SELECT 104, 'invoice by number (any firm)', (SELECT count(*) FROM invoices WHERE invoice_number = (SELECT code FROM qa_ids WHERE kind = 'invoice'))
  UNION ALL SELECT 105, 'receipts by number (any firm)', (SELECT count(*) FROM customer_payments WHERE receipt_number IN (SELECT code FROM qa_ids WHERE kind = 'payment'))
  UNION ALL SELECT 106, 'product by code (any firm)', (SELECT count(*) FROM products WHERE product_id = (SELECT code FROM qa_ids WHERE kind = 'product'));


-- #####################################################################################
-- PART 1 -- PREVIEW (SELECT only; changes nothing). Send the whole output.
-- #####################################################################################

-- A. Summary: what PART 2 will delete, per table. "expected" is what the task described; NULL = derived rows.
SELECT seq, tbl, will_delete, expected, CASE WHEN expected IS NOT NULL AND will_delete <> expected THEN '<-- CHECK' END AS flag
FROM qa_v_preview ORDER BY seq;

-- B. Blockers: must be EMPTY (any row = another document points at these records; the script will abort).
SELECT what, cnt FROM qa_v_blockers WHERE cnt > 0;

-- C. The records themselves (1 row each; org + id + code must agree).
SELECT 'customer' AS kind, c.id, c.customer_id AS code, c.name, c.organization_id FROM customers c WHERE c.id IN (SELECT id FROM qa_v_customer)
UNION ALL SELECT 'order', s.id, s.order_number, s.status || ' ' || s.total, s.organization_id FROM sales_orders s WHERE s.id IN (SELECT id FROM qa_v_order)
UNION ALL SELECT 'invoice', v.id, v.invoice_number, v.status || ' ' || v.total, v.organization_id FROM invoices v WHERE v.id IN (SELECT id FROM qa_v_invoice)
UNION ALL SELECT 'payment', p.id, p.receipt_number, p.payment_mode || ' ' || p.amount, p.organization_id FROM customer_payments p WHERE p.id IN (SELECT id FROM qa_v_payment)
UNION ALL SELECT 'collection', c.id, NULL, c.payment_mode || ' ' || c.amount, c.organization_id FROM delivery_collections c WHERE c.id IN (SELECT id FROM qa_v_collection)
UNION ALL SELECT 'product', p.id, p.product_id, p.name || ' / ' || p.status, p.organization_id FROM products p WHERE p.id IN (SELECT id FROM qa_v_product)
UNION ALL SELECT 'variant', v.id, v.sku, v.name || ' / stock ' || v.inventory, v.organization_id FROM product_variants v WHERE v.id IN (SELECT id FROM qa_v_variant);

-- D. Samples of the soft-linked rows (they have no foreign key, so they are found by id / exact code).
SELECT 'activity_logs' AS tbl, a.id, left(a.title || ' | ' || coalesce(a.description, ''), 100) AS sample FROM activity_logs a WHERE a.id IN (SELECT id FROM qa_v_act) ORDER BY a.created_at LIMIT 5;
SELECT 'notifications' AS tbl, n.id, left(n.title || ' | ' || coalesce(n.body, ''), 100) AS sample FROM notifications n WHERE n.id IN (SELECT id FROM qa_v_notif) ORDER BY n.created_at LIMIT 5;
SELECT 'journal_entries' AS tbl, j.id, left(j.entry_number || ' | ' || coalesce(j.source_type, '') || ' | ' || coalesce(j.reference, '') || ' | ' || coalesce(j.description, ''), 120) AS sample FROM journal_entries j WHERE j.id IN (SELECT id FROM qa_v_je) ORDER BY j.created_at;
SELECT 'whatsapp_messages' AS tbl, w.id, w.kind || ' ' || w.status || ' ' || coalesce(w.to_phone, '') AS sample FROM whatsapp_messages w WHERE w.id IN (SELECT id FROM qa_v_wa) ORDER BY w.created_at;
SELECT 'stock_movements (PRD-0184)' AS tbl, m.id, m.movement_type || ' ' || m.quantity || ' -> ' || m.balance_after AS sample FROM stock_movements m WHERE m.id IN (SELECT id FROM qa_v_smove) ORDER BY m.created_at LIMIT 6;

-- E. Stock-safety figure: movements and on-hand of PRD-0184 that will go, versus what stays for everyone else.
SELECT (SELECT coalesce(sum(on_hand_quantity), 0) FROM warehouse_stock WHERE id IN (SELECT id FROM qa_v_wstock)) AS qa_product_on_hand_removed,
       (SELECT coalesce(sum(on_hand_quantity), 0) FROM warehouse_stock WHERE organization_id IN (SELECT id FROM qa_v_org) AND product_id NOT IN (SELECT id FROM qa_v_product)) AS other_products_on_hand_unchanged;

-- F. NOT deleted on purpose: ledger rows of OTHER products that name the order (the 1264 sale itself).
--    Deleting them would not give the stock back. Add the quantity back with a Stock Adjustment if wanted.
SELECT m.id, p.product_id AS product, p.name, m.movement_type, m.quantity, m.balance_after, m.note, m.created_at
FROM stock_movements m JOIN products p ON p.id = m.product_id
WHERE m.organization_id IN (SELECT id FROM qa_v_org) AND m.product_id NOT IN (SELECT id FROM qa_v_product)
  AND m.note ~ ANY (ARRAY(SELECT rx FROM qa_v_codes))
ORDER BY m.created_at;

-- G. stored_files rows (storage objects in R2 must be removed separately). "used_by" non-empty = will be SKIPPED.
SELECT f.id, f.filename, f.content_type, f.size, f.storage_key, f.created_at, i.extra AS what,
       CASE WHEN f.id IN (SELECT id FROM qa_v_file) THEN pg_temp.qa_file_ref(f.id) END AS used_by_now
FROM stored_files f JOIN qa_ids i ON i.kind = 'file' AND i.id = f.id
ORDER BY f.created_at;
-- (the product cover shows as used_by_now = products.cover_image until the product is deleted in PART 2;
--  PART 2 checks again after the product is gone)

-- H. Baseline of the real data. Keep this output; run it again after COMMIT.
SELECT * FROM qa_v_counts ORDER BY seq;
-- EXPECTED after COMMIT: customers -1, sales_orders -1, invoices -1, customer_payments -2, products -1,
--   product_variants -2, whatsapp_messages -3, stored_files -(files not used), stock_movements -(PRD-0184 rows),
--   warehouse on-hand: unchanged for every other product (the "sum" falls only by PRD-0184's own on-hand).


-- #####################################################################################
-- PART 2 -- DELETE (ONE transaction; ends in ROLLBACK unless you change the last lines)
-- #####################################################################################
BEGIN;

DO $do$
DECLARE
  v_org text; v_cust text[]; v_ord text[]; v_inv text[]; v_pay text[]; v_col text[]; v_prod text[]; v_var text[];
  v_files text[]; v_wa text[]; v_act text[]; v_notif text[]; v_je text[]; v_jl text[]; v_resv text[];
  v_split text[]; v_alloc text[]; v_calloc text[]; v_voided text[]; v_links text[]; v_iitems text[]; v_oitems text[];
  v_visits text[]; v_follow text[]; v_cdocs text[]; v_wstock text[]; v_smove text[]; v_batches text[]; v_serials text[]; v_pricing text[];
  b record; n bigint; f text; ref text;
  b_hand numeric; a_hand numeric; b_mov bigint; a_mov bigint; b_inv numeric; a_inv numeric;
  b_bill numeric; a_bill numeric; b_rec numeric; a_rec numeric; b_out numeric; a_out numeric;
  b_c bigint; a_c bigint; b_o bigint; a_o bigint; b_i bigint; a_i bigint; b_p bigint; a_p bigint; b_pr bigint; a_pr bigint;
BEGIN
  -- 1. resolve: exactly the expected records, or stop
  v_org  := (SELECT id FROM qa_v_org);
  IF v_org IS NULL THEN RAISE EXCEPTION 'ABORT: the Sunrise organization (id + name) was not found.'; END IF;
  v_cust := ARRAY(SELECT id FROM qa_v_customer);   IF cardinality(v_cust) <> 1 THEN RAISE EXCEPTION 'ABORT: expected 1 customer, found %', cardinality(v_cust); END IF;
  v_ord  := ARRAY(SELECT id FROM qa_v_order);      IF cardinality(v_ord)  <> 1 THEN RAISE EXCEPTION 'ABORT: expected 1 order, found %', cardinality(v_ord); END IF;
  v_inv  := ARRAY(SELECT id FROM qa_v_invoice);    IF cardinality(v_inv)  <> 1 THEN RAISE EXCEPTION 'ABORT: expected 1 invoice, found %', cardinality(v_inv); END IF;
  v_pay  := ARRAY(SELECT id FROM qa_v_payment);    IF cardinality(v_pay)  <> 2 THEN RAISE EXCEPTION 'ABORT: expected 2 payments, found %', cardinality(v_pay); END IF;
  v_col  := ARRAY(SELECT id FROM qa_v_collection); IF cardinality(v_col)  <> 2 THEN RAISE EXCEPTION 'ABORT: expected 2 collections, found %', cardinality(v_col); END IF;
  v_prod := ARRAY(SELECT id FROM qa_v_product);    IF cardinality(v_prod) <> 1 THEN RAISE EXCEPTION 'ABORT: expected 1 product, found %', cardinality(v_prod); END IF;
  v_var  := ARRAY(SELECT id FROM qa_v_variant);    IF cardinality(v_var)  <> 2 THEN RAISE EXCEPTION 'ABORT: expected 2 variants, found %', cardinality(v_var); END IF;

  -- 2. blockers
  FOR b IN SELECT what, cnt FROM qa_v_blockers WHERE cnt > 0 LOOP
    RAISE EXCEPTION 'ABORT: % row(s): % -- they are not part of the cleanup and would be nulled or orphaned. Review PART 1 section B.', b.cnt, b.what;
  END LOOP;

  -- 3. snapshot the delete sets BEFORE anything is deleted (the views are live)
  v_wa := ARRAY(SELECT id FROM qa_v_wa);           v_act := ARRAY(SELECT id FROM qa_v_act);       v_notif := ARRAY(SELECT id FROM qa_v_notif);
  v_je := ARRAY(SELECT id FROM qa_v_je);           v_jl := ARRAY(SELECT id FROM qa_v_jl);         v_resv := ARRAY(SELECT id FROM qa_v_resv);
  v_split := ARRAY(SELECT id FROM qa_v_splits);    v_alloc := ARRAY(SELECT id FROM qa_v_alloc);   v_calloc := ARRAY(SELECT id FROM qa_v_calloc);
  v_voided := ARRAY(SELECT id FROM qa_v_voided);   v_links := ARRAY(SELECT id FROM qa_v_links);   v_iitems := ARRAY(SELECT id FROM qa_v_iitems);
  v_oitems := ARRAY(SELECT id FROM qa_v_oitems);   v_visits := ARRAY(SELECT id FROM qa_v_visits); v_follow := ARRAY(SELECT id FROM qa_v_follow);
  v_cdocs := ARRAY(SELECT id FROM qa_v_cdocs);     v_wstock := ARRAY(SELECT id FROM qa_v_wstock); v_smove := ARRAY(SELECT id FROM qa_v_smove);
  v_batches := ARRAY(SELECT id FROM qa_v_batches); v_serials := ARRAY(SELECT id FROM qa_v_serials); v_pricing := ARRAY(SELECT id FROM qa_v_pricing);
  v_files := ARRAY(SELECT id FROM qa_v_file);

  -- 4. figures of everything that must NOT change
  SELECT coalesce(sum(on_hand_quantity), 0) INTO b_hand FROM warehouse_stock WHERE organization_id = v_org AND product_id <> ALL (v_prod);
  SELECT count(*) INTO b_mov FROM stock_movements WHERE organization_id = v_org AND product_id <> ALL (v_prod);
  SELECT coalesce(sum(total_inventory), 0) INTO b_inv FROM products WHERE organization_id = v_org AND id <> ALL (v_prod);
  SELECT coalesce(sum(total_billed), 0), coalesce(sum(total_received), 0), coalesce(sum(outstanding_balance), 0), count(*)
    INTO b_bill, b_rec, b_out, b_c FROM customers WHERE organization_id = v_org AND id <> ALL (v_cust);
  SELECT count(*) INTO b_o  FROM sales_orders WHERE organization_id = v_org AND id <> ALL (v_ord);
  SELECT count(*) INTO b_i  FROM invoices WHERE organization_id = v_org AND id <> ALL (v_inv);
  SELECT count(*) INTO b_p  FROM customer_payments WHERE organization_id = v_org AND id <> ALL (v_pay);
  SELECT count(*) INTO b_pr FROM products WHERE organization_id = v_org AND id <> ALL (v_prod);

  -- 5. DELETE, children first. Every step is counted and capped (qa_caps).
  WITH d AS (DELETE FROM whatsapp_messages WHERE id = ANY (v_wa) RETURNING 1) SELECT count(*) INTO n FROM d;               PERFORM pg_temp.qa_note('whatsapp_messages', n);
  WITH d AS (DELETE FROM activity_logs WHERE id = ANY (v_act) RETURNING 1) SELECT count(*) INTO n FROM d;                  PERFORM pg_temp.qa_note('activity_logs', n);
  WITH d AS (DELETE FROM notifications WHERE id = ANY (v_notif) RETURNING 1) SELECT count(*) INTO n FROM d;               PERFORM pg_temp.qa_note('notifications', n);
  WITH d AS (DELETE FROM journal_lines WHERE id = ANY (v_jl) RETURNING 1) SELECT count(*) INTO n FROM d;                   PERFORM pg_temp.qa_note('journal_lines', n);
  WITH d AS (DELETE FROM journal_entries WHERE id = ANY (v_je) RETURNING 1) SELECT count(*) INTO n FROM d;                 PERFORM pg_temp.qa_note('journal_entries', n);
  WITH d AS (DELETE FROM payment_splits WHERE id = ANY (v_split) RETURNING 1) SELECT count(*) INTO n FROM d;               PERFORM pg_temp.qa_note('payment_splits', n);
  WITH d AS (DELETE FROM customer_payment_allocations WHERE id = ANY (v_alloc) RETURNING 1) SELECT count(*) INTO n FROM d; PERFORM pg_temp.qa_note('customer_payment_allocations', n);
  WITH d AS (DELETE FROM delivery_collection_allocations WHERE id = ANY (v_calloc) RETURNING 1) SELECT count(*) INTO n FROM d; PERFORM pg_temp.qa_note('delivery_collection_allocations', n);
  WITH d AS (DELETE FROM delivery_collections WHERE id = ANY (v_col) RETURNING 1) SELECT count(*) INTO n FROM d;           PERFORM pg_temp.qa_note('delivery_collections', n);
  WITH d AS (DELETE FROM customer_payments WHERE id = ANY (v_pay) RETURNING 1) SELECT count(*) INTO n FROM d;              PERFORM pg_temp.qa_note('customer_payments', n);
  WITH d AS (DELETE FROM voided_customer_payments WHERE id = ANY (v_voided) RETURNING 1) SELECT count(*) INTO n FROM d;    PERFORM pg_temp.qa_note('voided_customer_payments', n);
  WITH d AS (DELETE FROM invoice_payment_links WHERE id = ANY (v_links) RETURNING 1) SELECT count(*) INTO n FROM d;        PERFORM pg_temp.qa_note('invoice_payment_links', n);
  WITH d AS (DELETE FROM invoice_items WHERE id = ANY (v_iitems) RETURNING 1) SELECT count(*) INTO n FROM d;              PERFORM pg_temp.qa_note('invoice_items', n);
  WITH d AS (DELETE FROM invoices WHERE id = ANY (v_inv) RETURNING 1) SELECT count(*) INTO n FROM d;                       PERFORM pg_temp.qa_note('invoices', n);
  WITH d AS (DELETE FROM stock_reservations WHERE id = ANY (v_resv) RETURNING 1) SELECT count(*) INTO n FROM d;           PERFORM pg_temp.qa_note('stock_reservations', n);
  WITH d AS (DELETE FROM sales_order_items WHERE id = ANY (v_oitems) RETURNING 1) SELECT count(*) INTO n FROM d;          PERFORM pg_temp.qa_note('sales_order_items', n);
  WITH d AS (DELETE FROM sales_orders WHERE id = ANY (v_ord) RETURNING 1) SELECT count(*) INTO n FROM d;                   PERFORM pg_temp.qa_note('sales_orders', n);
  WITH d AS (DELETE FROM visits WHERE id = ANY (v_visits) RETURNING 1) SELECT count(*) INTO n FROM d;                      PERFORM pg_temp.qa_note('visits', n);
  WITH d AS (DELETE FROM follow_ups WHERE id = ANY (v_follow) RETURNING 1) SELECT count(*) INTO n FROM d;                  PERFORM pg_temp.qa_note('follow_ups', n);
  WITH d AS (DELETE FROM customer_documents WHERE id = ANY (v_cdocs) RETURNING 1) SELECT count(*) INTO n FROM d;           PERFORM pg_temp.qa_note('customer_documents', n);
  WITH d AS (DELETE FROM customers WHERE id = ANY (v_cust) RETURNING 1) SELECT count(*) INTO n FROM d;                     PERFORM pg_temp.qa_note('customers', n);
  WITH d AS (DELETE FROM product_serials WHERE id = ANY (v_serials) RETURNING 1) SELECT count(*) INTO n FROM d;            PERFORM pg_temp.qa_note('product_serials', n);
  WITH d AS (DELETE FROM stock_batches WHERE id = ANY (v_batches) RETURNING 1) SELECT count(*) INTO n FROM d;              PERFORM pg_temp.qa_note('stock_batches', n);
  WITH d AS (DELETE FROM warehouse_stock WHERE id = ANY (v_wstock) RETURNING 1) SELECT count(*) INTO n FROM d;             PERFORM pg_temp.qa_note('warehouse_stock', n);
  WITH d AS (DELETE FROM stock_movements WHERE id = ANY (v_smove) RETURNING 1) SELECT count(*) INTO n FROM d;              PERFORM pg_temp.qa_note('stock_movements', n);
  WITH d AS (DELETE FROM product_pricing WHERE id = ANY (v_pricing) RETURNING 1) SELECT count(*) INTO n FROM d;            PERFORM pg_temp.qa_note('product_pricing', n);
  WITH d AS (DELETE FROM product_variants WHERE id = ANY (v_var) RETURNING 1) SELECT count(*) INTO n FROM d;               PERFORM pg_temp.qa_note('product_variants', n);
  WITH d AS (DELETE FROM products WHERE id = ANY (v_prod) RETURNING 1) SELECT count(*) INTO n FROM d;                      PERFORM pg_temp.qa_note('products', n);

  -- 6. stored_files: only the listed ids, only when nothing in the database still points at them
  n := 0;
  FOREACH f IN ARRAY v_files LOOP
    ref := pg_temp.qa_file_ref(f);
    IF ref IS NULL THEN
      DELETE FROM stored_files WHERE id = f AND organization_id = v_org; n := n + 1;
    ELSE
      INSERT INTO qa_log (tbl, deleted, max_rows, note) VALUES ('stored_files SKIPPED ' || f, 0, NULL, 'still used by ' || ref);
    END IF;
  END LOOP;
  PERFORM pg_temp.qa_note('stored_files', n);

  -- 7. nothing else may have moved
  SELECT coalesce(sum(on_hand_quantity), 0) INTO a_hand FROM warehouse_stock WHERE organization_id = v_org;
  SELECT count(*) INTO a_mov FROM stock_movements WHERE organization_id = v_org AND product_id <> ALL (v_prod);
  SELECT coalesce(sum(total_inventory), 0) INTO a_inv FROM products WHERE organization_id = v_org;
  SELECT coalesce(sum(total_billed), 0), coalesce(sum(total_received), 0), coalesce(sum(outstanding_balance), 0), count(*)
    INTO a_bill, a_rec, a_out, a_c FROM customers WHERE organization_id = v_org;
  SELECT count(*) INTO a_o  FROM sales_orders WHERE organization_id = v_org;
  SELECT count(*) INTO a_i  FROM invoices WHERE organization_id = v_org;
  SELECT count(*) INTO a_p  FROM customer_payments WHERE organization_id = v_org;
  SELECT count(*) INTO a_pr FROM products WHERE organization_id = v_org;
  IF a_hand <> b_hand THEN RAISE EXCEPTION 'ABORT: stock on hand of other products changed (% -> %)', b_hand, a_hand; END IF;
  IF a_mov  <> b_mov  THEN RAISE EXCEPTION 'ABORT: stock movements of other products changed (% -> %)', b_mov, a_mov; END IF;
  IF a_inv  <> b_inv  THEN RAISE EXCEPTION 'ABORT: catalog stock counters of other products changed (% -> %)', b_inv, a_inv; END IF;
  IF (a_bill, a_rec, a_out) IS DISTINCT FROM (b_bill, b_rec, b_out) THEN RAISE EXCEPTION 'ABORT: money totals of other customers changed'; END IF;
  IF (a_c, a_o, a_i, a_p, a_pr) IS DISTINCT FROM (b_c, b_o, b_i, b_p, b_pr) THEN RAISE EXCEPTION 'ABORT: the number of other customers / orders / invoices / payments / products changed'; END IF;
  INSERT INTO qa_log (tbl, deleted, max_rows, note) VALUES ('CHECKS', 0, NULL, 'other-product stock, other customers'' money and other documents are unchanged');
END
$do$;

-- What was deleted, step by step (compare with PART 1 section A):
SELECT seq, tbl, deleted, max_rows, note FROM qa_log ORDER BY seq;
-- Verification inside the transaction (every "remaining" must be 0):
SELECT seq, tbl, remaining FROM qa_v_verify ORDER BY seq;

ROLLBACK;
-- COMMIT;
-- To keep the deletion: comment out the ROLLBACK line above, uncomment COMMIT, run PART 2 again.
-- Only do that after the log above matched PART 1 section A. After COMMIT the data is gone for good.


-- #####################################################################################
-- PART 3 -- VERIFY (SELECT only). Run after COMMIT: every "remaining" must be 0.
-- #####################################################################################
SELECT seq, tbl, remaining FROM qa_v_verify ORDER BY seq;
-- The real data again; compare with PART 1 section H (differences = exactly what was deleted):
SELECT * FROM qa_v_counts ORDER BY seq;
