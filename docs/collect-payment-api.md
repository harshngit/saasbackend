# Collect Payment API

This feature lets a Delivery Partner collect money from any customer of the firm who owes money. The customer does not need to be in the partner's own list.

The partner sees only five fields about such a customer. He can record a collection, but he cannot approve it. The collection counts only after an Admin or Accountant approves it.

Base URL: the usual API. Every call needs `Authorization: Bearer <access token>`.

## Who may call

| Action | Needs |
|---|---|
| Search customers, see own collections | `collect_payment` → View |
| Record a collection | `collect_payment` → Create |
| Approve or void a collection | the existing collections approve right. This is Admin or Accountant only. A Delivery Partner never has it. |

How the `collect_payment` permission is given:
- **New firms:** the default Delivery Partner role has View and Create.
- **Existing firms:** migration `e5f6a7b8c9d1` gives every Delivery Partner role a `collect_payment` row, copied from its own Deliveries row (View from View, Create from Create).
  - Migration `f6a7b8c9d0e2` repeats this more robustly. It matches the role by workspace "delivery" or the name "Delivery Partner" (case, spaces, `_` and `-` ignored), and fills a missing, empty or partial row. It never removes a right. If a partner has no Collect Payment in `/auth/me` after a deploy, look at the role on the Roles screen.
- **Other roles:** they get nothing. An Admin can grant it on the Roles screen (module "Collect Payment").
- **Admins, owners and Admin Access roles** may always call these endpoints.

The partner's own customer list (`GET /customers`) does not change. It still shows only his own customers.

## 1. Search customers

`GET /collect-payment/customers?q=<text>`

- `q` must have at least 3 characters. It matches part of the name, business name or phone number.
- Only active customers of your firm with `pending_amount` above 0 are returned.
- At most 20 results, sorted by name.
- Each search is written to the audit log: who searched, when, and how many results. A phone number is kept only as its last 4 digits, and name text is not kept.

Response `200`:

```json
[
  {
    "id": "6d83897e-0000-0000-0000-000000000001",
    "name": "Ramesh Kirana",
    "phone": "+91XXXXXX1234",
    "area": "Kothrud",
    "pending_amount": 1500.0
  }
]
```

| Field | Meaning |
|---|---|
| `id` | The customer id, used to record a collection |
| `name` | The customer's name |
| `phone` | The phone number as stored |
| `area` | The customer's city |
| `pending_amount` | What can still be collected: the customer's outstanding balance, less collections already waiting for approval |

Nothing else is returned: no orders, addresses, emails, history or GST.

Errors:

| HTTP | Body | When |
|---|---|---|
| 422 | FastAPI validation error, or `{"detail": {"code": "SEARCH_TOO_SHORT"}}` | `q` is missing or shorter than 3 characters |
| 403 | `{"detail": ...}` | No `collect_payment` View permission |

## 2. Record a collection

`POST /collect-payment/customers/{customer_id}/collections`

```json
{
  "amount": 500,
  "payment_mode": "cash",
  "reference": "UPI ref or cheque no.",
  "notes": "Collected at the shop",
  "payment_date": "2026-12-31",
  "payment_proof_url": "<file_id from POST /files/upload>"
}
```

Only `amount` is required:
- `payment_mode` defaults to `cash`. The allowed values are `cash`, `upi`, `cheque`, `bank_transfer` and `card`.
- `payment_date` defaults to today, in the firm's timezone.

Response `201`: the collection, in the same shape as the existing collection endpoints. The key fields are:

```json
{
  "id": "c0ll-0000-0000-0000-000000000001",
  "customer_id": "6d83897e-0000-0000-0000-000000000001",
  "delivery_id": null,
  "sales_order_id": null,
  "amount": 500.0,
  "payment_mode": "cash",
  "reconciliation_status": "recorded",
  "collected_at": "2026-12-31T06:30:00Z",
  "payment_date": "2026-12-31",
  "allocations": [{"invoice_id": "...", "amount": 500.0}]
}
```

Rules:
- `amount` must be more than 0 and not more than the customer's `pending_amount`. The amount is checked again while the customer's record is locked, so two collections recorded at the same moment cannot add up to more than is pending.
- The collection is saved as `recorded`, which means waiting for approval. The customer's balance does not change yet.
- The amount is split over **this customer's** open invoices, oldest first (invoice date, then created). Each invoice takes at most what it **really** owes, the figure the order screen shows: its own due, less the customer's unused credit (advance, unallocated payment, credit note), which is taken off the oldest invoices first, and less what the customer's other collections still waiting for approval have already put on it. An invoice the order screen shows as paid gets nothing. Money beyond all invoice dues (for example an opening balance) stays unallocated. No other customer's data is touched.
- The split is stored on the collection (`allocations`), and approval pays exactly those rows.
- When an Admin or Accountant approves it (`POST /deliveries/collections/{id}/reconcile`), it becomes `reconciled`. The payment is recorded and the receipt goes out, as today.
- A voided collection becomes `voided`.
- A day whose Day-End is already submitted takes no new collections, as today.

Errors:

| HTTP | Code | When |
|---|---|---|
| 422 | `AMOUNT_OVER_PENDING` (with `amount` and `pending_amount`) | The amount is more than what can still be collected |
| 422 | validation error | `amount` is 0 or less, or missing |
| 404 | — | The customer is not in your firm, or is inactive |
| 403 | — | No `collect_payment` Create permission |
| 409 | `DAY_END_CLOSED` | Your Day-End for that day is already submitted |
| 422 | `SPLIT_MISMATCH` | The split over the invoices would add up to more than the amount (a guard; it should never happen) |

## 3. My collections

`GET /collect-payment/collections?status=recorded&limit=50`

This lists the caller's own collections made through Collect Payment, newest first. Each one has its `reconciliation_status`:

| Status | Meaning |
|---|---|
| `recorded` | Waiting for approval |
| `reconciled` | Approved |
| `voided` | Voided |

`status` is optional, and `limit` can be 1 to 200 (default 50). The shape is the same as above.

## What the partner still cannot do

**Customers found through Collect Payment can only be collected from. They can never be ordered for.**

A Delivery Partner creates orders only for the customers in his own list. His own list is the same list `GET /customers` shows him. It holds customers who:
- are assigned to him (sales rep), which includes customers he created himself;
- are on a delivery assigned to him;
- are on an order he delivered or was assigned.

For any other customer:

| Route | HTTP | Code |
|---|---|---|
| `POST /orders` | 403 | `CUSTOMER_NOT_IN_YOUR_LIST` |
| `POST /orders/create-and-deliver` (van sales) | 403 | `CUSTOMER_NOT_IN_YOUR_LIST` |
| Quotation conversion and Excel import, if he has those rights | 403 | `CUSTOMER_NOT_IN_YOUR_LIST` |
| `POST /deliveries`, for an order outside his list | 403 | `ORDER_NOT_IN_YOUR_LIST` |

Error body:

```json
{"detail": {"code": "CUSTOMER_NOT_IN_YOUR_LIST", "message": "You can create orders only for customers in your own list."}}
```

Nothing is saved when an order is refused.

Who is not limited: Admins, owners, Accountants, other roles, and Delivery Partners with Admin Access.

App: the order and van-sales customer picker should use the partner's own `GET /customers` list, never the Collect Payment search.

## Suggested screens and flow (app)

1. **Collect Payment** menu item. Show it only when `/auth/me` permissions include `collect_payment.view`.
2. **Search box.** Start searching after 3 characters, with a 300 ms debounce. Show name, area, a masked phone and the pending amount. Tell the user to "Type at least 3 characters" below 3.
3. **Collect screen.** Show the customer's name and pending amount. Fill the amount field with the pending amount, and do not allow more. Then the mode, an optional reference, and an optional proof photo (`POST /files/upload` first).
   - On `AMOUNT_OVER_PENDING`, show the new `pending_amount` from the error and let the user retry.
4. **After saving.** Show "Collected, waiting for approval" with the amount.
5. **My Collections tab.** Show `recorded` as "Waiting for approval", `reconciled` as "Approved" and `voided` as "Voided".

Web (Admin or Accountant): these collections appear in the existing collections approval list, like other field collections, and are approved the same way.

## Collect Payment money on the bill and on Send Bill

- **Approved** Collect Payment money is allocated to the customer's invoices, oldest first. It shows on the order's bill as "Paid so far", and the Balance Due is the total minus it. The Balance Due is never more than the order screen shows as owed, after the customer's unused credit.
- **Waiting** Collect Payment money counts in the `COLLECTION_PENDING_APPROVAL` check for the part allocated to this order's invoices. This applies to both the manual Send Bill (409) and the automatic bill at delivery confirm (skipped, with a `skipped` bill row).
- Money that goes to an older invoice of the customer never blocks a newer order's bill. Another customer's money never blocks either.
