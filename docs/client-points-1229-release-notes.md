# Client points 1229 (Sushil): DEV release notes

_Repo copy of the local notes, without phone-check material._

Branch `dev`. Pushed to GitHub `origin/dev` on 2026-12-30 (`89ecf62..80d3e54`, a fast-forward). Not deployed. `main` is untouched.

| Point | Commit | What changed |
|---|---|---|
| Bug 1: bill to unpaid customers | `a160fa3` (+ a one-line gate in `f51a746`) | The bill goes out on WhatsApp by itself when a delivery is confirmed and nothing has been paid. New Send Bill API. |
| Bug 2: partner sees other customers | `f51a746` | A Delivery Partner sees only their own customers, orders, deliveries, payments, collections and vehicles. |
| Bug 3: partner approves closures / manages vehicles | `09de178` | Blocked, even when the role has Deliveries > Approve. |
| Feature 4: one permission row per sidebar item | `ccd291f` | 18 new modules, enforced on their routes. Migration `c1d2e3f4a5b8` copies the old rights. |
| Feature 5: `admin_access` on roles | `ccd291f` (same commit as 4) | Admin Access gives everything an Admin can do except Plans/Billing and Roles. |
| Feature 6: optional vehicle partner | `406f5d6` | A vehicle can be added with no Assigned Delivery Partner. |

Features 4 and 5 are in one commit. They share the one migration (the brief asked for as few migrations as possible) and the same guard code: `deps.has_permission`, `role_service` and the roles router. Splitting them would have left a commit that does not run on its own.

---

## Bug 1: send the bill automatically to unpaid customers

### Behaviour

- When a delivery becomes `delivered` or `partially_delivered` (`POST /deliveries/{id}/confirm`), the server sends the BILL on WhatsApp by itself. The bill is the "PAYMENT NOT COMPLETED" document with the order total and the balance due. It is sent only when all of these are true:
  - nothing was collected on that delivery (no collection that is not voided);
  - nothing has been paid on the order so far;
  - the order still has a balance due.
- The bill is sent after the commit, in a background thread, so the delivery confirm never waits for MSG91 and never fails because of it. A crash or an MSG91 error is recorded as a `failed` WhatsApp message row. The confirm still returns 200.
- No duplicates: there is one auto bill per delivery. The server checks the existing `auto` row and also takes an in-process lock per delivery. Repeating a confirm sends nothing.
- When WhatsApp is off (`WHATSAPP_ENABLED` false), nothing is queued and no extra queries run.
- `POST /deliveries/{id}/payment-not-completed` (the old button) still works and is still idempotent. If the auto bill was already sent, it sends nothing again.

### New API: Send Bill (manual, always sends)

`POST /orders/{order_id}/whatsapp/bill`. The alias `POST /orders/{order_id}/send-bill` does the same thing. The permission is the same as Send Invoice (`sales_orders` edit).

Request (the body is optional):

```json
{ "delivery_id": "<delivery uuid, optional>" }
```

If `delivery_id` is left out, the server uses the order's latest delivered or partially delivered delivery. If there is none, the bill is dated today.

Response 200: a `WhatsAppMessageOut`, the same shape as Send Invoice:

```json
{ "id": "…", "kind": "bill", "trigger": "manual", "status": "sent", "order_id": "…", "payment_id": "<delivery id or null>", "error_code": null, "created_at": "…" }
```

Errors:

- 409 `{"detail": {"code": "NOTHING_DUE", "message": "This order has no balance due."}}`
- 422 `{"detail": {"code": "NO_PHONE", "message": "…"}}`: the customer has no valid Indian mobile number
- 404: the `delivery_id` given is not a delivery of this order
- 403 or 503: WhatsApp is not on the plan or not set up (the same as Send Invoice)

### Decisions

- **Receipt timing is unchanged (confirmed by Sushil).** A receipt is sent when a payment is recorded. For cash or UPI collected by a Delivery Partner, the payment is recorded only when an Admin or Accountant approves (reconciles) the collection, so the receipt goes out at approval, not at the doorstep. **Please confirm with Sushil** whether he wants the receipt at collection time instead. That would be a separate change.
- **Updated by Sushil (commit `f138bfc`, decision A):** an earlier payment or advance does **not** stop the automatic bill. The rule is now: the delivery is confirmed (delivered or partially delivered), **nothing was collected at this delivery**, and **a balance is due** on the order. The bill shows that balance. It is still sent automatically at most once per delivery.
- The legacy `PATCH /orders/{id}/status` path has no delivery record, so it sends no auto bill.
- The app's "Payment not completed" button is no longer needed, because the bill goes out by itself. The API stays for older app builds.

---

## Bug 2: a Delivery Partner sees only their own records

This applies when the user is not an Admin, the role has no Admin Access, the user is a Delivery Partner (by role enum, `workspace = delivery` or role name), and the role's data scope is not `all`. Admins and every other role are unchanged.

A partner now sees only these records:

| Records | What the partner sees |
|---|---|
| Customers | Customers assigned to them (`assigned_sales_officer_id`), plus customers on their deliveries or on orders assigned to them for delivery |
| Orders | Orders they created, are the salesperson on, are the assigned delivery partner on, or that are on their deliveries |
| Payment receipts and collections | Receipts they collected, or receipts on orders they can see. The voided archive is hidden from them. |
| Vehicles | Vehicles where they are the default driver, or that are on their deliveries or loadings |

Code is in `app/core/partner_scope.py`. It is used by the list and detail routes in `customers.py`, `sales_orders.py`, `payment_receipts.py`, `vehicles.py` and by the collectable-customers list in `deliveries.py`.

Out of scope, the detail calls (GET by id) answer 404, the same as for a record of another firm.

Decision: customers have no `created_by` column. Customers that a partner creates are already assigned to them on create, so they stay visible to them.

## Bug 3: no closure approval or vehicle create/delete for a Delivery Partner

These routes now give 403 to a Delivery Partner, even with Deliveries > Approve or full Vehicle rights:

- `POST /vehicle-stock/{id}/closure/approve`
- `POST /vehicle-stock/{id}/closure/reject`
- `GET /vehicle-stock/closures/pending`
- `GET /vehicle-stock/previous-days/open`
- `POST /vehicles`
- `DELETE /vehicles/{id}`
- `POST` or `DELETE /vehicles/bulk-delete`

The partner still submits their own end of day (`POST /vehicle-stock/{id}/end-of-day`).

**Decision B (Sushil, commit `0c3c23d`):** a Delivery Partner role with **Admin Access** can:

- create, edit and delete vehicles;
- approve and reject closures;
- see **all** records. The Bug 2 partner scope does not apply to it.

**Nobody, whatever the role (Admin and Admin Access included), can approve or reject the closure of their own run.** The routes `POST /vehicle-stock/{id}/closure/approve` and `POST /vehicle-stock/{id}/closure/reject` give:

```json
403 {"detail": {"code": "OWN_CLOSURE", "message": "You cannot approve or reject the closure of your own vehicle run. Another Admin or Accountant must review it."}}
```

The run stays `pending_approval` until someone else reviews it. Note that `GET /vehicle-stock/closures/pending` still lists the user's own runs. Without Admin Access the point-3 blocks are unchanged.

---

## Feature 4: one permission row per sidebar item

### Final module keys

Every module has the same 7 actions: `view, create, edit, delete, approve, export, download`.

Modules that already existed (unchanged): `dashboard, products, inventory, vehicle_stock, customers, leads, quotations, suppliers, sales_orders, sales_returns, purchases, grn, deliveries, invoices, payments, payment_receipts, expenses, attendance, reports, gst, users, settings, visits, follow_ups, leaves, supplier_invoices, supplier_payments, accounts_payable, purchase_returns`.

New modules:

| Key | Label |
|---|---|
| `brands` | Brands |
| `categories` | Categories |
| `warehouses` | Warehouses |
| `vehicles` | Vehicles |
| `vehicle_loading` | Vehicle Loading |
| `vehicle_closures` | Vehicle Closures |
| `end_of_day` | End of Day |
| `day_end` | Day End |
| `day_end_approvals` | Day End Approvals |
| `sales_overview` | Sales Overview |
| `audit_log` | Audit Log |
| `profit_loss` | Profit & Loss |
| `balance_sheet` | Balance Sheet |
| `cash_flow` | Cash Flow |
| `receivables` | Receivables |
| `roles` | Roles |
| `object_fields` | Object Fields |
| `appearance` | Appearance |

`GET /roles/catalog` lists them all with their labels.

Alias change: `roles` used to be an alias for `users`. It is now its own module. A body that sends `"roles"` now grants Roles, not Users.

### Route-to-module mapping

| Screen | Routes | Module and action | Was |
|---|---|---|---|
| Brands | `/brands` list, get, create, edit, delete, bulk-delete | `brands` view, create, edit, delete. `/brands/options` is read with any filter reader (products, reports, gst, invoices, brands or categories view). | products |
| Categories | `/categories` (same pattern) | `categories` | products |
| Warehouses | `POST/PATCH/DELETE /warehouses…`, `GET /warehouses/{id}` | `warehouses` | inventory |
| (picker) | `GET /warehouses` list | `warehouses` view **or** `inventory` view | inventory |
| Inventory (unchanged) | `GET /warehouses/stock`, `POST /warehouses/{id}/stock/adjust`, `GET /warehouses/{id}/movements` | `inventory` view or edit | inventory |
| Vehicles | `POST /vehicles`, `PATCH /vehicles/{id}`, delete, bulk-delete, `/vehicles/{id}/assignments`, `/vehicles/{id}/activity` | `vehicles` | vehicle_stock |
| (picker) | `GET /vehicles`, `GET /vehicles/{id}` | `vehicles` view **or** `vehicle_loading` view | vehicle_stock |
| Vehicle Loading | `POST /vehicle-stock/loading`, `/{id}/extra-load`, `PATCH /{id}/items`, `/{id}/confirm`, `/{id}/reconcile` | `vehicle_loading` create or edit | vehicle_stock |
| Vehicle Stock and Vehicle Loading (read) | `GET /vehicle-stock`, `/today`, `/history`, `/current`, `/current/{partner}`, `/{id}`, `/{id}/reconciliations`, `/previous-days/open` | `vehicle_stock` view **or** `vehicle_loading` view | vehicle_stock |
| End of Day | `POST /vehicle-stock/{id}/end-of-day` | `end_of_day` edit | vehicle_stock edit |
| Vehicle Closures | `GET /vehicle-stock/{id}/closures` | `vehicle_loading`, `vehicle_closures` or `vehicle_stock` view | vehicle_stock |
| Vehicle Closures (review) | `POST /{id}/closure/approve`, `POST /{id}/closure/reject`, `GET /closures/pending` | `vehicle_closures` approve, or the Accountant role. Never a Delivery Partner without Admin Access. | deliveries approve |
| Day End | `GET /delivery-day-ends/current`, `POST /delivery-day-ends/submit` | `day_end` view | deliveries view |
| Day End and Day End Approvals | `GET /delivery-day-ends`, `GET /delivery-day-ends/{id}` | `day_end` view **or** `day_end_approvals` view | deliveries view |
| Day End Approvals | `POST /delivery-day-ends/{id}/approve`, `POST /delivery-day-ends/{id}/reject` | `day_end_approvals` approve | deliveries approve |
| Sales Overview | `GET /reports/sales-overview` (+ `/export`) | `sales_overview` view or export | reports |
| Profit & Loss | `/reports/profit-loss`, `statement-of-pl`, `notes-to-pl` | `profit_loss` | reports |
| Balance Sheet | `/reports/balance-sheet`, `notes-to-balance-sheet` | `balance_sheet` | reports |
| Cash Flow | `/reports/cash-flow-sheet` | `cash_flow` | reports |
| Receivables | `/reports/customer-outstanding` | `receivables` | reports |
| Other reports | every other `/reports/{type}` | `reports` | reports |
| Purchase Returns | `/purchase-returns…` | `purchase_returns` view, create, edit, approve, delete | purchases (**this row existed but was never enforced**) |
| Accounts Payable | `/accounts-payable` | `accounts_payable` view | already enforced. Rows are copied from Invoices by the migration (fix below). |
| Supplier Payments | `/supplier-payments…` | `supplier_payments` | already enforced. Rows are copied from Invoices by the migration (fix below). |
| Supplier Invoices | `/supplier-invoices…` | `supplier_invoices` | already enforced. Rows are copied from Invoices by the migration (fix below). |
| Roles | `/roles` list, get and catalog (view), create, edit, delete and bulk-delete | `roles`. Admin Access does **not** grant it. | Admin only |
| Object Fields | `PUT /organizations/settings/fields` | `object_fields` edit. The GET stays open to every user, because forms need it. | Admin only |
| Appearance | `PATCH /organization/theme`, `POST` or `DELETE /organization/theme/background`, `POST /organization/theme/reset` | `appearance` edit. The GET theme stays open. | Admin only |
| Audit Log | no API exists yet | `audit_log` (catalogue row only) | none |

### Safety net for roles without the new rows

`app/core/permissions.py` has two maps, `LEGACY_SOURCES` and `LEGACY_ACTION_SOURCES`. If a role has **no row** for a split-out module, it is judged by the old module, as before. Once a row is stored, even an all-false one, that row alone decides. `normalize_permissions` keeps all-false rows for these modules, so unticking a box on the Roles screen really revokes it.

`/auth/me` `permissions` reports the effective result, including these fallback rows. The sidebar therefore shows exactly the screens that the API allows.

---

## Feature 5: `admin_access` on roles

- New column `roles.admin_access`, boolean, default false.
- When it is ON, the role's users can do everything an Admin can, **except**:
  - Plans and Billing (`/billing/*`, `POST /organizations/upgrade-request`);
  - the Roles screen (`/roles*`), unless the role also has the `roles` permission row.
- How it works in the code:
  - `role_service.is_full_access()` is now true for Admin Access users. This covers data scope (they see all records), closure review, partner scope and vehicle create/delete.
  - `deps.has_permission()` grants every module except `roles`.
  - `require_system_role(ADMIN)` lets them through, unless the guard is built with `admin_access=False` (billing and upgrade-request).
  - The plain admin-name checks in `deliveries.py`, `files.py`, `organizations.py` (company profile), `settings.py` (payment gateway details), `websocket.py` and `support_service` now use the same rule.
- Not changed on purpose: notification recipients. Messages "to the Admins" still go only to real Admins.
- Only a real Admin can turn Admin Access on or off, edit a role that has it, or edit the role they hold themselves. A user with only the `roles` permission gets 403 for these, so they cannot raise their own access.
- A Delivery Partner whose role has Admin Access **can** approve closures and create or delete vehicles (see Bug 3).

### API

`POST /roles` and `PATCH /roles/{id}` accept `"admin_access": true|false`. `GET /roles` and `GET /roles/{id}` return it.

```json
POST /roles
{ "name": "Operations Head", "admin_access": true, "permissions": {} }
→ 201 { "id": "…", "name": "Operations Head", "admin_access": true, "permissions": {…}, … }
```

Changes to `GET /auth/me`:

- new field `admin_access` (bool);
- new field `role.admin_access`;
- `full_access` stays true **only for real Admins**;
- for an Admin Access user, `permissions` holds every module except `roles`.

```json
{ "full_access": false, "admin_access": true, "data_scope": "all", "permissions": { "brands": {"view": true, …}, … } }
```

---

## Feature 6: Add Vehicle with an optional Assigned Delivery Partner

- `default_driver_id` was already optional in the model and schema, so `POST /vehicles` without it gives 201.
- What broke when it was null: `delivery_service.get_driver_active_vehicle` (the vehicle a partner is driving) found nothing. That broke delivery dispatch and closure for a vehicle with no assigned partner.
- Fix: it now falls back to the vehicle of the partner's open Vehicle Loading (`active` or `pending_approval`, vehicle active).
- Nothing else depends on the field. The list, detail, activity and assignment history all handle null.
- Tests: `tests/test_vehicle_without_partner.py`.

---

## Dev WhatsApp settings and the test allowlist (C, D: commit `80d3e54`)

**C. Bill settings on the dev worker.** `worker/src/index.js` on dev forwards `MSG91_WA_BILL_TEMPLATE` and `MSG91_WA_BILL_BODY_VARS` in ENV_KEYS (commit `ae854ad`, now pushed). `MSG91_WA_BILL_BODY_VARS` is not set in `wrangler.dev.jsonc`. The app default is `customer_name,bill_number,store_name,order_total,balance_due`, exactly the approved order, so no var was added.

**D. `WHATSAPP_TEST_ALLOWLIST`**, a new optional setting and a **secret**:

- Format: comma-separated phone numbers (entries are normalised like customer numbers).
- Each entry is normalised exactly like the sender normalises customer numbers (`normalize_indian_mobile`, giving +91XXXXXXXXXX).
- **Set and not empty:** customer WhatsApp (receipts, invoices, bills, automatic and manual) goes **only** to numbers in the list. Any other number is not sent:
  - a WhatsApp message row is recorded with `status: "skipped"` and `error: "Not sent: this number is not on the WhatsApp test allowlist (WHATSAPP_TEST_ALLOWLIST is set on this server)"`;
  - the log shows only the last 4 digits.
- MSG91 is never called for such a number. The check runs in `_send`, and again in the HTTP sender as a last line of defence.
- If the list is set but none of its entries is a valid number, **nothing** is sent (fails safe).
- **Empty or unset:** exactly as before. Production does not set it, so production is unaffected.
- Set it yourself with `scripts\deploy_dev.ps1 -Secret WHATSAPP_TEST_ALLOWLIST`. The name is now in the script's AllowedSecrets and in the worker's ENV_KEYS.
- No number is in the repo or in any wrangler file.

## Fix after Sushil's dev check: payables screens and Receivables (commit 8cddb34)

**Problem.** The web showed Accounts Payable, Supplier Payments, Supplier Invoices and Receivables to every role with Invoices. The first version of migration `c1d2e3f4a5b8` did not create those rows from Invoices, so after the release those roles would lose the screens.

**What controlled them before 1229** (`a043a7b`). The routers are unchanged since then.

| Screen | API before 1229 | Gated by |
|---|---|---|
| Accounts Payable | `GET /accounts-payable`, `/summary`, `/supplier/{id}` | `accounts_payable` view |
| Supplier Payments | `POST /supplier-payments`, `GET` list and detail, `/{id}/void`, `/invoices/{id}/allocations`; also the supplier-payment step inside `/purchases` | `supplier_payments` view, create, approve |
| Supplier Invoices | `/supplier-invoices` create, list, get, put, record, cancel, delete, bulk-delete, `/{id}/payments` | `supplier_invoices` view, create, edit, approve, delete |
| Receivables | `GET /reports/customer-outstanding` (+ export) | `reports` view and export (**not** Invoices) |

The catalogue (`/roles/catalog`) already listed the first three modules. The default Accountant matrix had none of those three rows, so before 1229 the web showed these screens to Invoices roles while their APIs answered 403.

**What the migration copies now.** The source is the role's own row. Only the actions each API checks are copied, and only when the role has that action on the source.

| Module | Source (old module) | Actions copied |
|---|---|---|
| `accounts_payable` | `invoices` | view |
| `supplier_payments` | `invoices` | view, create, approve |
| `supplier_invoices` | `invoices` | view, create, edit, approve, delete |
| `receivables` | `reports` (unchanged) | all 7, from Reports, exactly as before. Before 1229 its API was gated by Reports, so this keeps exactly the access roles had. **Sushil to confirm:** should Invoices-only roles also get Receivables? That would be new API access. |

Rules:

- A row the role already has is never changed.
- A role without Invoices gets none of the three.
- Delivery Partner roles still get no Vehicle Closures > Approve (point 3). They get the Invoices copy like any other role.
- The migration stays idempotent: a second run changes nothing.
- Default matrices for **new** firms are unchanged. A new firm's Accountant still has no payables rows; existing tests expect that. **Sushil to confirm** whether new firms should get them.

**Re-applying on dev.** Dev already ran the first version, and alembic will not re-run it. Run the new idempotent helper from the dev checkout, with the dev `DATABASE_URL`:

```
python scripts/reapply_invoice_screen_rows.py            # dry run: prints counts only
python scripts/reapply_invoice_screen_rows.py --apply    # writes, in one transaction
```

It does only this Invoices copy, never changes an existing row, and prints no names, permissions or connection string. Running it twice changes nothing.

**Do not** use a downgrade plus upgrade on dev. The downgrade drops `roles.admin_access`, so every Admin Access flag set on dev would be lost. Live has not run `c1d2e3f4a5b8`, so it needs nothing extra: `alembic upgrade head` does all of this.

## Migrations

There is one new migration on top of `a9b0c1d2e3f5`:

| Revision | Schema change | Changes existing data? |
|---|---|---|
| `c1d2e3f4a5b8` (`role_admin_access_and_screen_permissions`) | Adds `roles.admin_access` BOOLEAN NOT NULL DEFAULT false | **Yes**, `roles.permissions` only. For every role, each new module that has no row gets one copied from its old module (as in the mapping above). `roles`, `object_fields`, `appearance` and `audit_log` get an all-false row. A Delivery Partner role (workspace `delivery` or name "Delivery Partner") does **not** get Vehicle Closures > Approve, which is the one intended loss (point 3). **Also** (fix below): roles with Invoices get `accounts_payable`, `supplier_payments` and `supplier_invoices` rows copied from their Invoices flags. Existing rows are never changed. |

The migration is idempotent: a rerun, or a role already saved with the new rows, changes nothing. It uses `lock_timeout` 5 s on Postgres. Downgrade drops the column and leaves the added permission rows; older code ignores them.

Production order:

1. Deploy the code.
2. Run `alembic upgrade head` (from `a9b0c1d2e3f5` to `c1d2e3f4a5b8`).

The code also works before the migration has run, thanks to the safety net. On Postgres the column must exist before the new code reads roles, so run the migration together with the deploy, as usual.

Checked on SQLite: stamped at `a9b0c1d2e3f5`, then upgrade, rerun (no change), downgrade. The full SQLite chain from an empty database still stops at `w1a2b3c4d5e6`. That statement is Postgres-only and the problem was already there.

---

## Risks

1. **Roles screen saves.** If the frontend posts a matrix **without** the new modules, those modules have no row and fall back to the old module. Nobody loses access, but the new boxes have no effect until the frontend sends them. The frontend must send every catalogue module, including all-false rows.
2. **Auto bill dedupe** is per process (the auto row plus an in-process lock). With several app instances, two confirms of the same delivery at the same moment on different instances could send two bills. Repeated confirms are replays and send nothing.
3. **Admin Access is powerful.** It includes Users and Teams, Settings, company profile, payment gateway details and closure approval. Only real Admins can grant it.
4. **Partner scope (Bug 2)** depends on the links listed above. A partner who used to open customers that are not linked to them will now get 404. That is what the client asked for.
5. **Purchase Returns** is now enforced on its own row. Roles that had Purchases but a `purchase_returns` row with other values now follow that row.
6. **Prod finding (WhatsApp, commit `ae854ad`):** the worker never forwarded `MSG91_WA_BILL_TEMPLATE`, so on prod every bill is skipped as "template not set". The fix (in `worker/src/index.js`) is on dev only.

---

## Final commit list (origin/dev `89ecf62..80d3e54`)

| Commit | Change |
|---|---|
| `a043a7b` | Products list speed-up |
| `a160fa3` | Bug 1 |
| `ae854ad` | Dev WhatsApp on, worker forwards the bill settings |
| `f51a746` | Bug 2 |
| `09de178` | Bug 3 |
| `406f5d6` | Feature 6 |
| `ccd291f` | Features 4 + 5 (migration `c1d2e3f4a5b8`) |
| `f138bfc` | A |
| `0c3c23d` | B |
| `80d3e54` | C + D |

No new migration for A to D. The head is still `c1d2e3f4a5b8`.

## DEV test results

SQLite, each test file in its own empty temp folder. WhatsApp was mocked in every test.

**New tests (all pass):**

| Test file | Result |
|---|---|
| `test_auto_bill_and_send_bill.py` + `test_delivery_payment_not_completed.py` | 22 passed |
| `test_partner_scope.py` | passed |
| `test_partner_cannot_approve_or_manage_vehicles.py` | 3 passed |
| `test_vehicle_without_partner.py` | passed |
| `test_screen_permissions_and_admin_access.py` | 12 passed |

**Regression:** 147 test files were run: vehicle, delivery, customer, permission/role, WhatsApp, G2/G3/G5 closure, the dashboard delivery-partner test, and every test that touches a changed route. Result: **1,133 passed.**

These files fail **in the same way on the baseline** `a043a7b` (before the client points), so the failures were already there before these changes:

| Test file | Result (same on the baseline) | Cause |
|---|---|---|
| `test_customer_payment_collector` | 13 errors | no schema when the file runs alone |
| `test_general_customer_collections` | 25 errors | no schema when the file runs alone |
| `test_backend_sorting` | 23 errors | no schema when the file runs alone |
| `test_pagination_suite` | 1 failed | no schema when the file runs alone |
| `test_dashboard_filters` | 1 failed | no schema when the file runs alone |
| `test_delivery_surplus_redistribution` | 20 failed | no schema when the file runs alone |
| `test_delivery_day_end` | 5 errors | "Enterprise plan missing" seed |
| `test_lead_customer_activity_link` | 11 errors | "Enterprise plan missing" seed |
| `test_order_warehouse_integrity` | 9 errors | "Enterprise plan missing" seed |
| `test_expense_lifecycle` | 9 errors | "Enterprise plan missing" seed |
| `test_expense_qa_fixes` | 12 errors | "Enterprise plan missing" seed |
| `test_list_query_counts` | 2 failed | Postgres-only SQL |
| `test_admin_missing_apis` | 1 failed | SQLite drops the timezone |
| `test_delivery_confirm_performance::test_query_count_does_not_grow_with_lines` | 1 failed | 54 queries against a cap of 50 |

Nine files report "no tests ran" because they are scripts with no test functions.

Two existing tests were changed because they encoded Bug 2 itself:

- `test_customer_overview`: the partner case;
- `test_customer_collection_status`: the customer is now assigned to the partner.

Three bill tests were changed because the bill is now sent automatically on confirm:

- `test_delivery_payment_not_completed`;
- `test_whatsapp_receipt_invoice` (the bill route now exists).


**A to D run (2026-12-30), all pass, 146 tests:**

| Test file | Result |
|---|---|
| `test_auto_bill_and_send_bill` | 13 passed (3 new for A) |
| `test_delivery_payment_not_completed` | 12 passed |
| `test_admin_access_partner` | 4 passed (new, B) |
| `test_whatsapp_test_allowlist` | 6 passed (new, D) |
| `test_partner_scope` | 1 passed |
| `test_partner_cannot_approve_or_manage_vehicles` | 3 passed |
| `test_screen_permissions_and_admin_access` | 12 passed |
| `test_vehicle_without_partner` | 1 passed |
| `test_vehicle_closure_approval` | 11 passed |
| `test_g5_flutter_compat` | 14 passed |
| `test_g2_login_staff_attendance` | 17 passed |
| `test_whatsapp_manual_invoice_send` | 8 passed |
| `test_whatsapp_receipt_invoice` | 24 passed |


## Sushil's decisions (2026-12-30) and vehicle fields

1. **Receivables:** keep Reports as the source. No change.
2. **New firms:** the default Accountant role now gets the three payables rows. They are derived from its own Invoices row and limited to the actions each API checks:
   - `accounts_payable`: view;
   - `supplier_payments`: view, create, approve;
   - `supplier_invoices`: view, create, edit, approve, delete.

   It never gets more than it has on Invoices. These rows are marked new-firm-only, so the default-role backfill never adds them to existing firms. Existing roles get them from migration `c1d2e3f4a5b8`. The other default roles are unchanged.
3. **Dev script** `scripts/reapply_invoice_screen_rows.py`:
   - When `DATABASE_URL` is not set, it asks for the DEV database URL at a hidden prompt (getpass).
   - The URL is never printed, logged, echoed or written to a file, not even its host or user name.
   - Connection errors are shown without their details.
   - It always prints "Check this is the DEV database" and continues only when you type `DEV`.
   - Dry run is the default and `--apply` writes, in one transaction. Output is counts only.

### Vehicles: make, model, year, notes (migration `d4e5f6a7b8c0`)

New optional fields on `POST /vehicles`, `PATCH /vehicles/{id}`, `GET /vehicles` (list) and `GET /vehicles/{id}`:

| Field | Type | Rules |
|---|---|---|
| `make` | string or null | up to 100 characters, trimmed; blank means null |
| `model` | string or null | up to 100 characters, trimmed; blank means null |
| `year` | integer or null | 1950 to next year |
| `notes` | string or null | up to 1000 characters, trimmed; blank means null |

On `PATCH`, only the fields sent change. Sending `null` or `""` clears a field. A value out of range gives 422.

Example:

```json
POST /vehicles
{ "vehicle_number": "MH 12 AB 1234", "vehicle_type": "Tempo", "make": "Tata", "model": "Ace Gold", "year": 2022, "notes": "Spare key in the office" }
→ 201 { "id": "…", "vehicle_number": "MH 12 AB 1234", "make": "Tata", "model": "Ace Gold", "year": 2022, "notes": "Spare key in the office", … }
```

Vehicles work without these fields: existing rows read `null`, and every existing field and behaviour is unchanged. Vehicle Loading, closures, deliveries and the dashboard embed only a small vehicle brief (id and number). That brief is unchanged, so the Flutter contract is unaffected.

**Migration `d4e5f6a7b8c0`** (on `c1d2e3f4a5b8`) adds four nullable columns to `vehicles`: `make` VARCHAR(100), `model` VARCHAR(100), `year` INTEGER, `notes` TEXT.

- No existing row is touched.
- Each column is added only when missing, so it is safe to run twice.
- Downgrade drops the four columns.

The production order is now: deploy, then `alembic upgrade head` (`a9b0c1d2e3f5` → `c1d2e3f4a5b8` → `d4e5f6a7b8c0`).

## Client points 1229, round 3 (2026-12-30)

### 1. Send Bill only after delivery, and only while money is due

Bug: `SO-10001-2026-0022` was only confirmed, not delivered, but `POST /orders/{id}/whatsapp/bill` still sent the bill.

Now `POST /orders/{id}/whatsapp/bill` and its alias `POST /orders/{id}/send-bill` send the bill only when **both** are true:
- the goods reached the customer: the order is delivered or partially delivered;
- a balance is due (more than 0).

"Delivered" is read from what the code really stores. Either one is enough:
- the order's `fulfilment_status` is `delivered` or `partially_delivered`. Delivery confirm sets it, and pickup collect sets `delivered`;
- one of the order's deliveries has `status` `delivered` or `partially_delivered`.

When `delivery_id` is sent, that delivery itself must be delivered or partially delivered.

The checks run in this order. When one fails, nothing is sent and no `whatsapp_messages` row is written.

| Order | Check | Response |
|---|---|---|
| 1 | Order (or the given delivery) not found, or no permission | 404 / 403 |
| 2 | Not delivered or partially delivered yet | 409 `{"code": "NOT_DELIVERED", "message": …}` |
| 3 | No balance due | 409 `{"code": "NOTHING_DUE", "message": …}` |
| 4 | Customer has no valid mobile number | 422 `NO_PHONE` |
| 5 | WhatsApp not set up / not on the plan | 503 / 403 |

These are unchanged:
- the automatic bill on delivery confirm, with Sushil's `f138bfc` rule;
- `POST /deliveries/{id}/payment-not-completed`. It already checks its own delivery (`NOT_DELIVERED`, `PAYMENT_COLLECTED`, `NOTHING_DUE`) and stays idempotent;
- Delivery Partner scoping;
- the resend: a delivered order with a balance can be sent again on purpose.

No migration.

### 2. The firm's name on the bill and the receipt

The bill and receipt PDFs showed only the BEAS Suite logo. Now the firm's name is printed right under the title ("BILL" / "Receipt"), on both.

- **Name missing or blank:** the line is left out, and nothing fails.
- **Clean-up:** control characters and odd spaces are removed and repeated spaces are collapsed. fpdf escapes the text itself, so a name cannot add PDF syntax.
- **Long name:** cut at 80 characters with "...". It wraps to at most 2 lines, and if it is still longer the last line is cut with "...".
- **Unchanged:** the company's receipt banner and the BEAS Suite logo at the bottom.
- **Fonts:** DM Sans has no Devanagari glyphs. A Hindi or Marathi firm name does not fail, but those characters may print blank. Telling the firm to use a Latin-script name is the quick fix; bundling a Devanagari font is a later option.

No migration.

### Tests (SQLite, each file in its own empty temp folder, WhatsApp mocked)

| Test file | Result |
|---|---|
| `test_send_bill_after_delivery` (new, part 1) | 6 passed |
| `test_bill_receipt_firm_name` (new, part 2) | 6 passed |
| `test_auto_bill_and_send_bill` | 13 passed |
| `test_delivery_payment_not_completed` | 12 passed |
| `test_whatsapp_test_allowlist` (updated: a manual bill now needs a delivered order) | 6 passed |
| `test_whatsapp_receipt_invoice`, `test_receipt_banner`, `test_collection_perm_receipt_void` | 24, 4, 4 passed |

Wider run: 73 files (WhatsApp, bill, receipt, delivery, order and client-point tests): **410 passed**. These fail, all on the known list, and none of the failures touch the bill or the PDF:
- `test_delivery_surplus_redistribution`, `test_order_warehouse_integrity`, `test_delivery_day_end`, `test_payment_lock_order`, `test_order_create_atomic_and_locks`;
- `test_delivery_confirm_performance`: 1 failed (54 queries, limit 50). It gives the same 54 on `ee9e3ec`, before this change.

## Client points 1229, round 4 (2026-12-31)

### Merge of main into dev

`origin/main` (with `ebdf86d`, the vehicle session conflict fix) is merged into dev with a normal merge commit.
- `d498048` and `ce3a56b` were already on dev as cherry-picks, so they are not duplicated. Only `ebdf86d`'s four files come in.
- **One conflict**, in `app/services/dashboard_service.py`. Dev's payables block (`8605143`, the Supplier Outstanding rule) was kept, and main's older overdue-payables block was dropped, because dev already works that figure out.
- **Alembic:** one head. `a9b0c1d2e3f5` appears once in the history.

### Discount rule (Sushil, item 1)

`POST /orders`, `POST /orders/create-and-deliver` and `PATCH /orders/{id}` refuse an order-level discount that is as big as the subtotal or bigger, when the subtotal is above 0:

```json
422 {"detail": {"code": "DISCOUNT_TOO_HIGH", "message": "The discount (1170.00) must be less than the order subtotal (1170.00).", "subtotal": 1170.0, "discount": 1170.0}}
```

- A discount of 0, or no discount, is fine. A subtotal of 0 works as before.
- The check runs before any stock is locked, and nothing is saved when it fails.
- Quotation conversion and Excel import use the same code, so the same rule applies to them. A quotation never sends an order-level discount.
- Purchases are a separate module and are not affected.

**Line discounts:**
- A line may be discounted to 0: 100%, or a fixed discount equal to the line amount. An order made only of such lines has total 0, as before.
- Before this change, a fixed line discount bigger than the line amount made a **negative** line. That gave negative tax and could make the order's total negative.
- That case is now refused:

```json
422 {"detail": {"code": "LINE_DISCOUNT_TOO_HIGH", "line_amount": ..., "discount": ...}}
```

No migration.

### Bill PDF (item 2)

- **Icon:** the bill no longer shows the green tick. It shows an amber circle with an exclamation mark, drawn with shapes rather than a font character.
- **Part payment:** when something has already been paid, the Payment Status box lists Total Amount, Paid so far and Balance Due. Without a part payment it lists Total Amount and Balance Due, as before.
- **Receipts:** the tick now shows only when the order is fully paid. Before this change, a part-paid receipt also showed the green tick; it now shows the amber mark.

No migration.

### Manual Send Bill and collections waiting for approval (item 3)

After the `NOT_DELIVERED` and `NOTHING_DUE` checks, `POST /orders/{id}/whatsapp/bill` and `/send-bill` refuse the bill when collections waiting for approval already cover the balance:

```json
409 {"detail": {"code": "COLLECTION_PENDING_APPROVAL", "message": "...", "pending_amount": 2000.0, "balance_due": 2000.0}}
```

Nothing is sent and nothing is saved.

- **What counts as pending:** `delivery_collections` rows with `reconciliation_status = "recorded"`. They are counted the way Order Detail counts them: a collection on the order with no allocations counts its full amount, and one allocated to the order's invoices counts those allocations.
- **Part cover:** the bill is still sent. It shows the approved figures only: the total, what has been paid and approved, and the balance due with nothing taken off for the pending money.
- **Automatic bill:** unchanged. It is already skipped when anything was collected at that same delivery, even part of the balance.

No migration.

### Collect Payment for the Delivery Partner (item 6)

New endpoints under `/collect-payment`:
- search the firm's customers who owe money;
- record a collection, which waits for approval;
- list the partner's own collections made here.

These use a new permission module, `collect_payment`.
- **New firms:** the default Delivery Partner role gets it.
- **Existing firms:** migration **`e5f6a7b8c9d1`** (on top of `d4e5f6a7b8c0`) gives existing Delivery Partner roles the row, copied from their own Deliveries row.

An own-scope Delivery Partner can no longer plan a delivery for an order outside their own list: `POST /deliveries` returns 403 `ORDER_NOT_IN_YOUR_LIST`.

**Sushil's decision (31 Dec):** a Delivery Partner creates orders only for the customers in his own list.
- **His own list:** the same rule his customer list uses (`partner_scope.customer_condition`). That is customers assigned to him (which includes the ones he creates himself), customers on a delivery assigned to him, and customers on an order he delivered or was assigned.
- **Error:** 403 `CUSTOMER_NOT_IN_YOUR_LIST`. Nothing is saved.
- **Routes:** `POST /orders`, `POST /orders/create-and-deliver` (van sales), quotation conversion and Excel import. All four create orders through `order_service.place_order`, which checks the rule.
- **Not limited:** Admins, Accountants, other roles, and partners with Admin Access.
- **Collect Payment customers** can be collected from, never ordered for.
- **Tests:** the three test files that broke (`test_create_and_deliver`, `test_vehicle_session_conflict`, `test_order_pay_previous_balance`) now create their test customer assigned to the partner. The rule was not weakened and no test was removed.

The full API is in `docs/collect-payment-api.md`.

**Production order:** deploy, then `alembic upgrade head` (… → `d4e5f6a7b8c0` → `e5f6a7b8c9d1` → `f6a7b8c9d0e2`).

### Fix after Sushil's dev check: Delivery Partner had no Collect Payment (migration `f6a7b8c9d0e2`)

**Problem.** On dev, the Delivery Partner role used for testing had no `collect_payment` permission.

**Where the grant can fail in the code.** Permissions live in one place, the JSON column `roles.permissions` (one object per module, stored sparsely: a module with no row means no access). There is no per-user override, no plan filtering and no cache: `/auth/me` reads the role row on every call (`role_service.effective_permissions`). Because of that, a missing right can only come from one of these:
- dev never ran `e5f6a7b8c9d1`. The container runs `alembic upgrade head` only when it starts (`Dockerfile` CMD), so the row appears only after a dev deploy of `26394ce` or later;
- `e5f6a7b8c9d1` skipped the role:
  - the role is not named exactly "delivery partner" and its workspace is not "delivery";
  - it has no `deliveries` row (or only the legacy `delivery` key);
  - its Deliveries row grants neither view nor create;
  - it already had a `collect_payment` row, even an empty one;
- the role was saved on the Roles screen afterwards. `PATCH /roles/{id}` replaces the whole matrix, so a client that does not send `collect_payment` drops it;
- the role was created after the migration, through `POST /roles`, without the row.

**What `f6a7b8c9d0e2` does** (on top of `e5f6a7b8c9d1`, data only):
- A Delivery Partner role is workspace "delivery", or the name "Delivery Partner" ignoring case, spaces, `_` and `-`. No other role is touched.
- `collect_payment.view` and `.create` are set True when the role's own Deliveries row (`deliveries` or the alias `delivery`) has view or create. A missing row is created and an empty or partial row is filled.
- Nothing is ever set False, and approve, edit and the other actions are never given.
- A role without Deliveries view or create gets nothing.
- It can run twice: the second run changes nothing. Downgrade does nothing, because it never removes a right.

**Code changes so it stays fixed:**
- `collect_payment` is now an explicit module (`permissions.EXPLICIT_MODULES`). When an Admin switches Collect Payment off, the all-false row is stored, so "switched off" can be told apart from "never set".
- The default-role sync (`role_service.seed_default_roles`, which `app/seed.py` runs for every firm) gives an existing firm's default Delivery Partner role the row, copied from its Deliveries row, but only when the role has no row at all. It never switches an Admin's choice back on.
- New firms: unchanged, the default Delivery Partner role already has view and create.

**Dev:** deploy, so the container runs `alembic upgrade head` (… → `e5f6a7b8c9d1` → `f6a7b8c9d0e2`). Check it with `DEV_PERMISSION_CHECK.sql` and `dev_me_check.py`.

**Live:** `alembic upgrade head` runs both revisions in one go, with the same result. Run `LIVE_PERMISSION_CHECK.sql` (counts only) before the release.

**Tests:** `tests/test_collect_payment_permission_repair.py` covers:
- the role states (no row, empty row, partial row, already has it, no Deliveries rights, other roles, name and alias variants), after `e5f6a7b8c9d1` and run twice;
- the real alembic steps on SQLite: upgrade, a second upgrade, downgrade, and upgrade again;
- `/auth/me` for a partner in the dev state;
- the default-role sync.

Results: the new file had 7 passed. 22 role, permission and /auth/me files were run, including `test_collect_payment` (11), `test_screen_permissions_and_admin_access` (12), `test_invoice_screen_rows_migration` (6) and `test_staff_role_permissions` (13): no new failures. `test_bulk_delete` and `test_plan_entitlements_and_overrides` are on the known list. `test_admin_missing_apis::test_admin_attendance_create_correct_delete` (a timezone comparison on SQLite) fails the same way on `77bf9a1`, before this change.

### Fix after Sushil's dev check: bill and Send Bill with Collect Payment money (order SO-10001-2026-0022)

**Problem.** The order total was 3599. 100 was approved through Collect Payment and 3499 was waiting for approval, also through Collect Payment. The bill showed a balance of 3599 with no "Paid so far" line, and the manual Send Bill answered 200.

**Cause:**
- Collect Payment money is saved as a `delivery_collections` row with no `delivery_id` and no `sales_order_id`. When it is recorded, it is split over the customer's open invoices, oldest first (`deliveries.record_general_customer_collection`, `split_over`).
- Approval (`reconcile_delivery_collection`) passes those stored allocations to `payment_service.record`. That creates a `CustomerPayment` with **no `order_id`**, allocated to the invoices, and it moves `invoice.amount_paid`.
- The bill's paid figure (`whatsapp_service._paid`) only summed `CustomerPayment.order_id == order`, so the approved 100 was missed and the bill showed a balance of 3599.
- The pending check already counted the 3499 allocated to this order's invoices. But 3499 is less than the wrong balance of 3599, so Send Bill was not refused.
- The automatic bill did not look at pending money at all.

**Now:**
- **Paid so far** on the bill = everything allocated to the order's payable invoices (`invoice.amount_paid`, the figure Order Detail shows), plus payments linked to the order that sit on no invoice (an advance on an order not invoiced yet). **Balance Due** = total minus that. Pending money is never taken off.
- **Pending money for this order** = this order's collections waiting for approval, plus the part of any waiting collection (Collect Payment or another general collection) allocated to this order's invoices. Approval pays exactly those stored allocations, so this is the money approval will put on this order. A rupee allocated to an older invoice counts only for that invoice's order, never for two orders.
- **Manual Send Bill:** 409 `COLLECTION_PENDING_APPROVAL` (with `pending_amount` and `balance_due`) when pending money covers the balance. Nothing is sent or saved.
- **Automatic bill** at delivery confirm: skipped in the same case. It records a `skipped` bill row (trigger `auto`, for that delivery) whose error starts with `COLLECTION_PENDING_APPROVAL`, and writes a log line.
- **Part cover:** the bill is still sent, with the approved figures only.
- **Unchanged:** NOT_DELIVERED, NOTHING_DUE, one automatic bill per delivery, no automatic bill when money was collected at that delivery (f138bfc), partner scoping, and receipts.

**Tests:** `tests/test_bill_collect_payment_pending.py`: 9 passed (Sushil's case reproduced exactly; on the old code it gives balance 3599, no Paid so far line, Send Bill 200). Related bill, receipt, Send Bill, delivery, collection and Collect Payment files: 24 files, 215 passed, 0 failed.

### Fix after Sushil's dev check: Collect Payment split with the customer's unused credit

**Problem.** On dev the test customer's invoices still owed 1500, 2000 and 2000 on their own figures, but the order screen showed 0, 1500 and 2000, and Collect Payment allowed 3500. Collecting all 3500 put 1500 on the invoice the order screen shows as paid and 2000 on the next one. Nothing reached the newest order, so its bill was still sent after the customer had paid everything owed.

**Cause:**
- The order screen and the bill use the customer's **unused credit**: `credit_display_service.views` computes credit = (sum of the open invoices' own dues) - `Customer.outstanding_balance`, never below 0, and takes it off the open invoices oldest first. The credit is money on no invoice: an advance or on-account payment, an order payment beyond that order's invoices, or a credit note given on an invoice that was already paid.
- The Collect Payment search and the amount check use `outstanding_balance` minus waiting collections (`collect_payment.search_customers`, `record_collection`), so they already net that credit.
- The split used each invoice's own due, `total - amount_paid` (`payment_service.split_over`, called from `deliveries.record_general_customer_collection`), which ignores the credit.

**Now:**
- A collection with **no delivery and no order** (Collect Payment and the general customer collection) is split oldest first. Each invoice takes at most what the order screen shows it owes, less what the customer's other waiting collections have already put on it (`payment_service.split_customer_collection`). An invoice shown as paid gets nothing. If the split ever comes to more than the amount, the request is refused with 422 `SPLIT_MISMATCH`.
- Money beyond every invoice's due (for example an opening balance with no invoice) stays unallocated, as before.
- The bill's Balance Due (and so the `COLLECTION_PENDING_APPROVAL` check) is the lower of (total minus approved money) and what the order screen shows as owed (`credit_display_service.shown_order_due`).
- **Unchanged:** customers with no credit, no credit notes and no other waiting collection get exactly the old split. Delivery- and order-linked collections, explicit allocations, approval (it still pays the stored allocation rows), receipts, `CustomerPayment`, approved collections and past data are not touched. No migration.

**Tests:** `tests/test_collect_payment_credit_split.py`: 8 passed (the dev shape: 1500 / 2000 / 2000 owed, order screen 0 / 1500 / 2000, credit 2000, collectable 3500).

Related Collect Payment, collection, bill, delivery, payment and customer-balance files: 54 files, 328 passed, 0 failed in the files that ran. Seven files cannot run on SQLite and fail the same way on `68071e0`: `test_general_customer_collections` and `test_customer_payment_collector` (no tables), `test_delivery_day_end` (no Enterprise plan), `test_delivery_surplus_redistribution` (500 during setup), and `test_division2/3/4` (no tests collected).

### Tests, round 4 (SQLite, each file in its own empty temp folder, WhatsApp mocked)

**New test files:**

| File | Result |
|---|---|
| `test_order_discount_limit` | 8 passed |
| `test_bill_pdf_pending_icon` | 5 passed |
| `test_send_bill_pending_collection` | 4 passed |
| `test_collect_payment` | 10 passed |

**Related files:** 46 files ran, covering orders, delivery, WhatsApp, bill, receipt, collections, roles and permissions, vehicles and the vehicle session. 301 tests passed in the full runs. The five files that failed on the order-create block (since removed) passed on the rerun, 56 tests in all.

**Still failing, not caused by this change:**
- `test_bulk_delete`: on the known list.
- `test_collections_views`: 3 failed. It fails the same way on `5aa7cf4`, before this change.

The other files on the known list were not run this round.
