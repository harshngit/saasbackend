"""Batch 1 (no migration): Excel picklist values, payment-method grouping, the
Retired employee status and the new field-settings entries.

Run:  python -m pytest tests/test_batch1_picklists.py -q
"""

import pytest
from pydantic import ValidationError

from app.core import reference_data as R
from app.models.expense import EXPENSE_CATEGORIES
from app.schemas.user import EmployeeStatus
from app.services import field_settings_service as fs
from app.services.cash_reconciliation_service import normalize_payment_method


def test_customer_types_cover_the_excel_and_keep_old_values():
    for v in ("individual", "business", "government", "dealer", "distributor", "vendor",
              "corporate", "retail customer", "wholesale customer", "export customer",
              "online customer", "walk-in customer", "other"):
        assert v in R.CUSTOMER_TYPES, v


def test_customer_type_validator_accepts_new_values_and_rejects_unknown():
    from pydantic import TypeAdapter

    from app.schemas.choices import CustomerType

    ta = TypeAdapter(CustomerType)
    assert ta.validate_python("Walk-in Customer")
    assert ta.validate_python("Retail_Customer")
    with pytest.raises(ValidationError):
        ta.validate_python("martian")


def test_new_suggestion_lists():
    assert len(R.CUSTOMER_CATEGORIES) == 12 and "Educational Institution" in R.CUSTOMER_CATEGORIES
    assert len(R.PRODUCT_TYPES) == 12 and "Bundle/Kit" in R.PRODUCT_TYPES
    for v in ("Proforma Invoice", "Tax Invoice", "Credit Sale", "Cash Sale", "Delivery Challan", "Sales Return",
              "Quotation", "Invoice"):
        assert v in R.SALES_TYPES, v
    for v in ("Purchase Requisition", "Request for Quotation (RFQ)", "Import Purchase", "Local Purchase",
              "Purchase Order"):
        assert v in R.PURCHASE_TYPES, v


def test_sales_and_purchase_type_validators_accept_new_values():
    from pydantic import TypeAdapter

    from app.schemas.choices import PurchaseType, SalesType

    assert TypeAdapter(SalesType).validate_python("delivery challan")
    assert TypeAdapter(PurchaseType).validate_python("Request for Quotation (RFQ)")


def test_expense_categories_hold_all_27_excel_values_plus_the_old_ones():
    excel = ["Office Supplies", "Rent", "Utilities", "Internet", "Telephone", "Electricity", "Water", "Fuel",
             "Travel", "Accommodation", "Meals & Entertainment", "Employee Salary", "Employee Reimbursement",
             "Marketing & Advertising", "Printing & Stationery", "Software Subscription", "Cloud Services",
             "Equipment Purchase", "Vehicle Maintenance", "Repairs & Maintenance", "Insurance", "Legal Fees",
             "Professional Services", "Training & Certification", "Courier & Shipping",
             "Taxes & Government Fees", "Miscellaneous"]
    old = ["Petrol/Diesel", "Food and Travel", "Office Expenses", "Rent", "Utilities", "Vehicle Maintenance",
           "Staff Expenses", "Delivery Expenses", "Parking", "Toll", "Other"]
    for v in excel + old:
        assert v in EXPENSE_CATEGORIES, v
    assert len(EXPENSE_CATEGORIES) == len(set(EXPENSE_CATEGORIES)) == 35
    assert EXPENSE_CATEGORIES[-1] == "Other"


@pytest.mark.parametrize("raw, group", [
    ("Cash", "cash"), ("UPI", "upi"), ("Google Pay", "upi"), ("gpay", "upi"), ("PhonePe", "upi"),
    ("Paytm", "upi"), ("Card", "card"), ("Credit Card", "card"), ("Debit Card", "card"),
    ("Bank Transfer", "bank_transfer"), ("Bank Transfer (NEFT/RTGS/IMPS)", "bank_transfer"),
    ("neft", "bank_transfer"), ("Cheque", "cheque"), ("Credit Account", "credit"), ("Credit", "credit"),
    ("Wallet", "wallet"), (None, "cash"),
])
def test_normalize_payment_method(raw, group):
    assert normalize_payment_method(raw) == group


def test_every_payment_method_has_a_group_matching_normalize():
    assert set(R.PAYMENT_METHOD_GROUPS) == set(R.PAYMENT_METHODS)
    for method, group in R.PAYMENT_METHOD_GROUPS.items():
        assert normalize_payment_method(method) == group, method


def test_employee_status_retired():
    assert EmployeeStatus("retired") is EmployeeStatus.RETIRED
    from app.schemas.employee_profile import EmploymentInformation

    assert EmploymentInformation(employee_status="Retired").employee_status == "retired"


def test_field_settings_status_optional_and_employee_module():
    a = fs.available_fields()
    assert "basic_information.status" in a["customer"]["optional"]
    assert "status" in a["product"]["optional"]
    emp = a["employee"]
    assert emp["mandatory"] == ["name", "contact_information.official_email", "login_security.password"]
    assert emp["conditional"] == [] and emp["non_configurable"] == []
    assert "employment_information.employee_status" in emp["optional"]
    # mandatory employee fields cannot be hidden
    _, errors = fs.parse_update({"employee": {"login_security.password": False}})
    assert errors
    updates, errors = fs.parse_update({"employee": {"payroll_information.upi_id": False}})
    assert not errors and updates["employee"]["payroll_information.upi_id"] is False
    updates, errors = fs.parse_update({"customer": {"basic_information.status": False}, "product": {"status": False}})
    assert not errors
