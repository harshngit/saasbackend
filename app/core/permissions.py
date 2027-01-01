"""Permission catalog + default role matrices.

Permissions are stored on each role as a JSON object:
    { "<module>": { "view": bool, "create": bool, ... }, ... }

Only granted modules are stored (deny-by-default): a module absent from the
object means no access to it. Adding a new module later needs no data migration —
existing roles simply don't have it (= no access) until an Admin grants it.
"""

# Business modules a permission can apply to. Every module a router gates on must
# be in here — a module missing from this list is silently dropped by
# normalize_permissions, which would look like "the permission I granted vanished".
MODULES: list[str] = [
    "dashboard",
    "products",
    "inventory",
    "vehicle_stock",
    "customers",
    "leads",
    "quotations",
    "suppliers",
    "sales_orders",
    "sales_returns",
    "purchases",
    "grn",
    "deliveries",
    "invoices",
    "payments",
    "payment_receipts",
    "expenses",
    "attendance",
    "reports",
    "gst",
    "users",
    "settings",
    "visits",
    "follow_ups",
    "leaves",
    # Registered here so roles can actually be granted these — routers already
    # gated on these three module strings (require_permission("supplier_invoices", ...),
    # etc.) before they were added to this catalog, which meant normalize_permissions
    # silently dropped any attempt to grant them and they never appeared in catalog().
    "supplier_invoices",
    "supplier_payments",
    "accounts_payable",
    "purchase_returns",
    # One row per sidebar screen (client points 1229, feature 4). Each was gated on a
    # broader module before; LEGACY_SOURCES says which, for roles not yet given the row.
    "brands",
    "categories",
    "warehouses",
    "vehicles",
    "vehicle_loading",
    "vehicle_closures",
    "end_of_day",
    "day_end",
    "day_end_approvals",
    "sales_overview",
    "audit_log",
    "profit_loss",
    "balance_sheet",
    "cash_flow",
    "receivables",
    "roles",
    "object_fields",
    "appearance",
    # Collect Payment (client points 1229, item 6): search the firm's customers who owe
    # money and record a collection (waits for approval). No legacy source: a role without
    # the row has no access. Default Delivery Partner (new firms); existing Delivery
    # Partner roles get it from migration e5f6a7b8c9d1, copied from their Deliveries row.
    "collect_payment",
]

# Per-screen modules split out of a broader one, and the module a role's right was read
# from before the split. A role whose stored matrix has no row for the new module (one not
# yet saved through the Roles screen since the split, and not run through migration
# c1d2e3f4a5b8) is judged by the old module, so nobody silently loses a screen. Once a row
# is stored -- even all-false -- it alone decides. roles / object_fields / appearance /
# audit_log were Admin-only before, so they have no source: absent means no access.
LEGACY_SOURCES: dict[str, str] = {
    "brands": "products",
    "categories": "products",
    "warehouses": "inventory",
    "vehicles": "vehicle_stock",
    "vehicle_loading": "vehicle_stock",
    "vehicle_closures": "vehicle_stock",
    "end_of_day": "vehicle_stock",
    "day_end": "deliveries",
    "day_end_approvals": "deliveries",
    "sales_overview": "reports",
    "profit_loss": "reports",
    "balance_sheet": "reports",
    "cash_flow": "reports",
    "receivables": "reports",
    "purchase_returns": "purchases",
}
# Single actions read from a different module than the row's source.
LEGACY_ACTION_SOURCES: dict[tuple[str, str], tuple[str, str]] = {
    # Closure approval was Deliveries > Approve (vehicle_closure_service.is_reviewer).
    ("vehicle_closures", "approve"): ("deliveries", "approve"),
}
# Admin Access grants every module but these (Plans / Billing are not modules: their
# routes use require_system_role(..., admin_access=False)).
ADMIN_ACCESS_EXCLUDED_MODULES: frozenset[str] = frozenset({"roles"})

# Modules whose all-false row is kept when a role is saved: storing the row is what
# switches the role from the legacy fallback to the explicit choice.
# collect_payment too: an Admin who unticks Collect Payment stores an all-false row, so the
# default-role sync (grant_collect_payment) can tell "never set" from "switched off".
EXPLICIT_MODULES: frozenset[str] = frozenset(LEGACY_SOURCES) | {
    "roles", "object_fields", "appearance", "audit_log", "collect_payment"}

# Friendlier names callers may send for a module, mapped to its canonical key. The
# Roles screen can post "orders" and still be granting sales_orders.
MODULE_ALIASES: dict[str, str] = {
    "orders": "sales_orders",
    "sales": "sales_orders",
    "sales_order": "sales_orders",
    "customer": "customers",
    "product": "products",
    "lead": "leads",
    "quotation": "quotations",
    "supplier": "suppliers",
    "invoice": "invoices",
    "payment": "payments",
    "receipts": "payment_receipts",
    "expense": "expenses",
    "delivery": "deliveries",
    "purchase": "purchases",
    "purchase_return": "purchase_returns",
    "goods_receipt": "grn",
    "goods_receipt_note": "grn",
    "returns": "sales_returns",
    "stock": "inventory",
    "staff": "users",
    "visit": "visits",
    "followup": "follow_ups",
    "follow_up": "follow_ups",
    "tasks": "follow_ups",
    "task": "follow_ups",
    "leave": "leaves",
}

# Actions available per module.
ACTIONS: list[str] = ["view", "create", "edit", "delete", "approve", "export", "download"]

# Human-friendly labels for the frontend's permission-matrix UI.
MODULE_LABELS: dict[str, str] = {
    "dashboard": "Dashboard",
    "products": "Products",
    "inventory": "Inventory",
    "vehicle_stock": "Vehicle Stock",
    "customers": "Customers",
    "leads": "Leads",
    "quotations": "Quotations",
    "suppliers": "Suppliers",
    "sales_orders": "Sales Orders",
    "sales_returns": "Sales Returns",
    "purchases": "Purchases",
    "purchase_returns": "Purchase Returns",
    "grn": "Goods Receipts (GRN)",
    "deliveries": "Deliveries",
    "invoices": "Invoices",
    "payments": "Payments",
    "payment_receipts": "Payment Receipts",
    "expenses": "Expenses",
    "attendance": "Attendance",
    "reports": "Reports",
    "gst": "GST",
    "users": "Users & Roles",
    "settings": "Settings",
    "visits": "Visits",
    "follow_ups": "Follow-ups",
    "leaves": "Leaves",
    "supplier_invoices": "Supplier Invoices",
    "supplier_payments": "Supplier Payments",
    "accounts_payable": "Accounts Payable",
    "brands": "Brands",
    "categories": "Categories",
    "warehouses": "Warehouses",
    "vehicles": "Vehicles",
    "vehicle_loading": "Vehicle Loading",
    "vehicle_closures": "Vehicle Closures",
    "end_of_day": "End of Day",
    "day_end": "Day End",
    "day_end_approvals": "Day End Approvals",
    "sales_overview": "Sales Overview",
    "audit_log": "Audit Log",
    "profit_loss": "Profit & Loss",
    "balance_sheet": "Balance Sheet",
    "cash_flow": "Cash Flow",
    "receivables": "Receivables",
    "roles": "Roles",
    "object_fields": "Object Fields",
    "appearance": "Appearance",
    "collect_payment": "Collect Payment",
}
ACTION_LABELS: dict[str, str] = {
    "view": "View",
    "create": "Create",
    "edit": "Edit",
    "delete": "Delete",
    "approve": "Approve",
    "export": "Export",
    "download": "Download",
}


def _perm(
    view: bool = False,
    create: bool = False,
    edit: bool = False,
    delete: bool = False,
    approve: bool = False,
    export: bool = False,
    download: bool = False,
) -> dict[str, bool]:
    return {
        "view": view,
        "create": create,
        "edit": edit,
        "delete": delete,
        "approve": approve,
        "export": export,
        "download": download,
    }


def _full() -> dict[str, bool]:
    return _perm(True, True, True, True, True, True, True)


def _view_only() -> dict[str, bool]:
    return _perm(view=True)


def _create_only() -> dict[str, bool]:
    # Field staff: can see and add, but not edit/delete existing records.
    return _perm(view=True, create=True)


# Starting permission matrices for the 3 auto-seeded default roles.
# (Approximate per BRD — the PM can fine-tune later via the Roles UI.)
# Workspace + data scope for the auto-seeded roles: which dashboard the frontend
# opens, and whether the role sees the whole firm's records or only its own.
DEFAULT_ROLE_SETTINGS: dict[str, dict[str, str]] = {
    "Sales Officer": {"workspace": "sales", "data_scope": "own"},
    "Delivery Partner": {"workspace": "delivery", "data_scope": "own"},
    "Accountant": {"workspace": "accounts", "data_scope": "all"},
}

DATA_SCOPES = ("all", "own", "team")
# What a role with no scope recorded is treated as — the widest, so adding the
# column never silently hid anyone's data.
DEFAULT_DATA_SCOPE = "all"


# Payables screens a role gets from its Invoices row (Sushil, 1229): module -> the actions
# its API checks. Used for the default Accountant and by migration c1d2e3f4a5b8.
INVOICE_SCREEN_ACTIONS: dict[str, tuple[str, ...]] = {
    "accounts_payable": ("view",),
    "supplier_payments": ("view", "create", "approve"),
    "supplier_invoices": ("view", "create", "edit", "approve", "delete"),
}


def _from_invoices(invoices: dict[str, bool]) -> dict[str, dict[str, bool]]:
    """The payables rows for an Invoices row: never an action the row does not have."""
    return {m: _perm(**{a: bool(invoices.get(a)) for a in actions}) for m, actions in INVOICE_SCREEN_ACTIONS.items()}


def default_role_matrices() -> dict[str, dict[str, dict[str, bool]]]:
    matrices = _base_role_matrices()
    accountant = matrices["Accountant"]
    accountant.update(_from_invoices(accountant["invoices"]))
    return matrices


def _base_role_matrices() -> dict[str, dict[str, dict[str, bool]]]:
    return {
        "Sales Officer": {
            "dashboard": _view_only(),
            "customers": _perm(view=True, create=True, edit=True),
            "leads": _full(),
            "quotations": _full(),
            "sales_orders": _perm(view=True, create=True, edit=True),
            "attendance": _full(),
            "products": _view_only(),
            "inventory": _view_only(),
            "visits": _full(),
            "follow_ups": _full(),
            "leaves": _perm(view=True, create=True, edit=True, delete=True),
            "expenses": _perm(view=True, create=True, edit=True),
        },
        "Delivery Partner": {
            "dashboard": _view_only(),
            # No approve (collections reconcile/void, Day-End review) and no delete: those are
            # back-office rights. New firms only -- existing roles are never rewritten.
            "deliveries": _perm(view=True, create=True, edit=True, export=True, download=True),
            "vehicle_stock": _full(),
            "attendance": _full(),
            "customers": _view_only(),
            "sales_orders": _perm(create=True),
            # Collect Payment: search + own list (view) and record (create); never approve.
            "collect_payment": _perm(view=True, create=True),
            "products": _view_only(),
            "inventory": _view_only(),
            "leaves": _perm(view=True, create=True, edit=True, delete=True),
            "expenses": _perm(view=True, create=True, edit=True),
        },
        "Accountant": {
            "dashboard": _view_only(),
            "invoices": _full(),
            "payments": _full(),
            "expenses": _full(),
            "gst": _full(),
            "reports": _full(),
            "payment_receipts": _full(),
            "purchases": _full(),
            "grn": _full(),
            "customers": _view_only(),
            "suppliers": _view_only(),
            "inventory": _view_only(),
            "leaves": _perm(view=True, create=True, edit=True, delete=True),
            # Approves delivery-partner collections. New firms only (see NEW_ORG_ONLY_MODULES).
            "deliveries": _perm(view=True, approve=True),
        },
    }


# (role, module) pairs of the default matrices that are given only to roles created for a
# new firm. seed_default_roles' backfill (which adds modules missing from an existing firm's
# default roles) skips them, so existing firms' roles are left exactly as their Admin set them.
NEW_ORG_ONLY_MODULES: frozenset[tuple[str, str]] = frozenset({
    ("Accountant", "deliveries"),
    # Payables rows (Sushil, 1229): new firms only. Existing roles get them from migration
    # c1d2e3f4a5b8, copied from their own Invoices row, so the backfill never adds them.
    ("Accountant", "accounts_payable"),
    ("Accountant", "supplier_payments"),
    ("Accountant", "supplier_invoices"),
    # Collect Payment: existing firms get it from migration e5f6a7b8c9d1 (copied from the
    # role's Deliveries row), never from the backfill.
    ("Delivery Partner", "collect_payment"),
})


def grant_collect_payment(perms: dict | None) -> dict | None:
    """The collect_payment row a Delivery Partner role gets from its own Deliveries row (view <-
    view, create <- create, nothing else), or None when the role already has a collect_payment
    row (an Admin's choice, even all-false) or Deliveries grants neither. Same rule as
    migrations e5f6a7b8c9d1 / f6a7b8c9d0e2; used by the default-role sync."""
    perms = perms or {}
    if isinstance(perms.get("collect_payment"), dict):
        return None
    src = {"view": False, "create": False}
    for key in ("deliveries", "delivery"):
        row = perms.get(key)
        if isinstance(row, dict):
            for a in src:
                src[a] = src[a] or bool(row.get(a, False))
    if not any(src.values()):
        return None
    return _perm(view=src["view"], create=src["create"])


def normalize_permissions(permissions: dict | None) -> dict[str, dict[str, bool]]:
    """Clean incoming permissions: resolve aliases to canonical module keys, coerce
    all 7 actions to booleans, and drop modules with no granted action
    (deny-by-default). Unknown modules are ignored."""
    result: dict[str, dict[str, bool]] = {}
    for module, actions in (permissions or {}).items():
        key = MODULE_ALIASES.get(module, module)
        if key not in MODULES or not isinstance(actions, dict):
            continue
        row = {action: bool(actions.get(action, False)) for action in ACTIONS}
        if any(row.values()) or key in EXPLICIT_MODULES:  # skip all-false modules
            # An alias and its canonical key in the same body merge rather than
            # one overwriting the other.
            merged = result.get(key, {a: False for a in ACTIONS})
            result[key] = {a: merged[a] or row[a] for a in ACTIONS}
    return result


def grants(perms: dict | None, module: str, action: str) -> bool:
    """module.action in a stored matrix, with the legacy fallback for split-out modules."""
    perms = perms or {}
    row = perms.get(module)
    if isinstance(row, dict):
        return bool(row.get(action, False))
    source = LEGACY_ACTION_SOURCES.get((module, action))
    if source is None and module in LEGACY_SOURCES:
        source = (LEGACY_SOURCES[module], action)
    if source is None:
        return False
    return bool((perms.get(source[0]) or {}).get(source[1], False))


def effective_matrix(perms: dict | None) -> dict[str, dict[str, bool]]:
    """The stored matrix plus the rows the legacy fallback grants, as /auth/me reports it
    (so the sidebar shows exactly the screens the API lets through)."""
    result = {k: dict(v) for k, v in (perms or {}).items() if isinstance(v, dict)}
    for module in EXPLICIT_MODULES:
        if module in result:
            continue
        row = {a: grants(perms, module, a) for a in ACTIONS}
        if any(row.values()):
            result[module] = row
    return result


def full_access_matrix() -> dict[str, dict[str, bool]]:
    """Every module, every action — what an Admin effectively has. Returned by
    /auth/me so the frontend can read `permissions` the same way for any user."""
    return {module: _full() for module in MODULES}


def catalog() -> dict:
    """Full module/action catalog for the frontend to render the matrix UI."""
    return {
        "modules": [{"key": m, "label": MODULE_LABELS[m]} for m in MODULES],
        "actions": [{"key": a, "label": ACTION_LABELS[a]} for a in ACTIONS],
    }
