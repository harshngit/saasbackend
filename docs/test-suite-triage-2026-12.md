# Test suite triage — 2026-12-06

Baseline: `main` at 816f1c2. Each file ran in a full repo snapshot with its own fresh
PostgreSQL database (6 in parallel). **149 of 167 files finished** when this was written:
101 pass and 48 fail. 18 files were still running and are not classified here.

No test was deleted and no app code was changed for this triage. Only one file was fixed so
far: `test_expense_complete` (T4, test-only). **Skip markers were not added yet**, because the
work was cut short; the table below is the plan for them.

## Groups

| Cause | Files | What to do |
|---|---|---|
| **Fixture: trial plan seat limit (`PLAN_LIMIT_REACHED`, max_users=1)**. A suite registers a firm and then adds staff. New firms start on a 1-user trial. | test_assignable_staff, test_delivery_filter_and_order_edit, test_delivery_partner_dashboard, test_delivery_leave_cancel_timeline, test_delivery_surplus_redistribution, test_delivery_partner_options, test_delivery_workflow_consistency, test_division2_partial_delivery, test_division3_vehicle_stock, test_division5_leave, test_image_url_normalization, test_lead_followup_and_payment_details, test_lead_followup_visit_persistence, test_order_completion_screenshots, test_organization_theme, test_razorpay_billing | Simple fix, test-only: after `/auth/register`, set the firm's `plan_id` to Enterprise (the pattern used in `test_expense_complete`). |
| **Fixture: trial plan lacks a feature (`PLAN_FEATURE_NOT_AVAILABLE`)**: roles, quotations, leads. | test_authorization_security_gaps, test_follow_up_completion_outcome, test_lead_conversion_and_visits_new, test_order_module_verification, test_quotation_draft_order, test_quotation_delivery_image_consistency, test_quotation_lead_integration | Same fixture fix (Enterprise plan). |
| **Stale test vs current API shape**: a paginated `{items,…}` body read as a list, or a 403 dict read as data (`TypeError: string indices`, `KeyError 'items'/'id'`). | test_designation_exposure, test_division1_foundation, test_division1_delivery_references_and_pending_balance, test_order_item_product_image, test_purchase_complete, test_quotation_conversion_propagation | Read `body["items"]`, plus the plan fixture. Test-only. |
| **File path**: the test opens `alembic/pending/c3d4e5f6a7b8_collection_payment_date.py`, which on `main` lives in `alembic/versions/`. | test_collection_collected_at | Point the test at `alembic/versions/` (test-only), or skip with that reason. |
| **Behaviour changed after the test was written**: assertion on an old message, field or rule. | test_customer_list_updates, test_lead_addendum_products_type_segment, test_lead_conversion_and_pickup_orders, test_lead_phase1_workflow, test_order_flow_enhancements, test_order_invoicing_account_statement, test_product_complete (brand must belong to the supplier), test_invoice_theme_catalog (PDF theme amounts, same failures as before), test_seed_security | Review each against the current rule. Skip with the reason until reviewed. |
| **Response shape / timing comparisons** | test_list_endpoints_performance, test_performance | Compares two full dicts that now differ by additive fields. Compare the relevant keys only. |
| **Unclassified (needs a look)** | test_google_auth, test_fast_startup, test_google_registration, test_order_final_consistency, test_public_status_mapping, test_quotation_phase3_workflow | Investigate. |
| **Fixed in this round** | test_expense_complete | Enterprise plan in the fixture, and `items` for the paginated list. Now 97 passed, 0 failed. |

## Counts

| | Files pass | Files fail | Skipped |
|---|---|---|---|
| Before (149 of 167 files) | 101 | 48 | 0 |
| After this round | 102 (+ test_expense_complete) | 47 | 0 (markers not added yet) |

The new test files added this round all pass: test_product_sku_normalized_unique (9),
test_collection_approve_allocations (5), test_delivery_collection_guard (2),
test_basic_plan_staff_endpoints (6), test_purchases_filters_summary_and_bs_unconfigured (4).
