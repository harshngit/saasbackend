from io import BytesIO
import re
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.deps import get_current_user, has_permission
from app.models import User
from app.models.organization import Organization
from app.schemas.report import ReportResponse
from app.services import report_service

router = APIRouter(prefix="/reports", tags=["reports"])

# Each financial-statement / overview screen has its own permission module (client points
# 1229); every other report type stays on `reports`.
REPORT_MODULES: dict[str, str] = {
    "sales-overview": "sales_overview",
    "profit-loss": "profit_loss",
    "statement-of-pl": "profit_loss",
    "notes-to-pl": "profit_loss",
    "balance-sheet": "balance_sheet",
    "notes-to-balance-sheet": "balance_sheet",
    "cash-flow-sheet": "cash_flow",
    "customer-outstanding": "receivables",
}


def report_module(report_type: str) -> str:
    return REPORT_MODULES.get(report_type, "reports")


def _report_guard(action: str):
    def _guard(report_type: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> User:
        if not has_permission(db, user, report_module(report_type), action):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                                detail="You do not have permission to perform this action")
        return user
    return _guard


_view = _report_guard("view")
_export = _report_guard("export")


def _org_id(user: User) -> str:
    if not user.organization_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="No organization on this account")
    return user.organization_id


def _to_xlsx(report: dict, org_name: str | None = None) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill

    wb = Workbook()
    ws = wb.active
    ws.title = report.get("type", "Report")[:31]

    # Organization & Report Header
    header_font = Font(name="Arial", size=14, bold=True, color="1F2937")
    sub_font = Font(name="Arial", size=10, bold=True, color="4B5563")
    sec_font = Font(name="Arial", size=11, bold=True, color="111827")
    tbl_hdr_font = Font(name="Arial", size=10, bold=True, color="FFFFFF")
    tbl_hdr_fill = PatternFill(start_color="3B82F6", end_color="3B82F6", fill_type="solid")

    row_idx = 1
    if org_name:
        ws.cell(row=row_idx, column=1, value=org_name).font = header_font
        row_idx += 1

    title = report.get("meta", {}).get("title") or report.get("type", "Report").replace("-", " ").title()
    ws.cell(row=row_idx, column=1, value=f"{title} Report").font = Font(name="Arial", size=12, bold=True)
    row_idx += 1

    if report.get("as_of_date"):
        period_str = f"As of Date: {report.get('as_of_date')}"
    else:
        period_str = f"Period: {report.get('date_from') or 'All Time'} to {report.get('date_to') or 'Present'}"
    ws.cell(row=row_idx, column=1, value=period_str).font = sub_font
    row_idx += 2

    # Summary Section
    summary = report.get("summary", {})
    if summary:
        ws.cell(row=row_idx, column=1, value="Summary Metrics").font = sec_font
        row_idx += 1
        for k, v in summary.items():
            label = k.replace("_", " ").title()
            ws.cell(row=row_idx, column=1, value=label).font = Font(name="Arial", size=10, bold=True)
            ws.cell(row=row_idx, column=2, value=v).font = Font(name="Arial", size=10)
            row_idx += 1
        row_idx += 1

    # Data Table Section
    rows = report.get("rows", [])
    meta = report.get("meta", {})
    columns = meta.get("columns", [])

    if columns:
        headers = [c["label"] for c in columns]
        keys = [c["key"] for c in columns]
    elif rows:
        keys = list(rows[0].keys())
        headers = [k.replace("_", " ").title() for k in keys]
    else:
        keys = []
        headers = []

    if headers:
        for col_idx, h in enumerate(headers, start=1):
            cell = ws.cell(row=row_idx, column=col_idx, value=h)
            cell.font = tbl_hdr_font
            cell.fill = tbl_hdr_fill
            cell.alignment = Alignment(horizontal="center" if "date" in h.lower() else "left")
        row_idx += 1

        for r in rows:
            for col_idx, k in enumerate(keys, start=1):
                val = r.get(k)
                ws.cell(row=row_idx, column=col_idx, value=val)
            row_idx += 1

    # Auto-adjust column width
    for col in ws.columns:
        max_len = max(len(str(cell.value or "")) for cell in col)
        col_letter = col[0].column_letter
        ws.column_dimensions[col_letter].width = max(max_len + 3, 12)

    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _s(text) -> str:
    """Make text safe for fpdf's latin-1 core fonts."""
    return str("" if text is None else text).encode("latin-1", "replace").decode("latin-1")


def _to_pdf(report: dict, org_name: str | None = None) -> bytes:
    rows = report.get("rows", [])
    if len(rows) > 2500:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"PDF export limit exceeded ({len(rows)} rows). Please use Excel export or filter by date range.",
        )

    # Shared, content-aware layout (app/core/report_pdf.py): wrapped cells, fitted column
    # widths, repeated headers, formatted values. Same rows and values as the report.
    from app.core import report_pdf

    return report_pdf.render(report, org_name=org_name)


def _report_filters(
    search: str | None = Query(default=None),
    customer_id: str | None = Query(default=None),
    supplier_id: str | None = Query(default=None),
    product_id: str | None = Query(default=None),
    warehouse_id: str | None = Query(default=None),
    salesperson_id: str | None = Query(default=None),
    purchase_id: str | None = Query(default=None, description="purchase-return: originating purchase invoice id"),
    submitted_by: str | None = Query(default=None, description="expense: id of the submitting user"),
    vendor_id: str | None = Query(default=None, description="expense: vendor (supplier) id"),
    category_id: str | None = Query(default=None, description="inventory-summary: product category id"),
    brand_id: str | None = Query(default=None, description="inventory-summary: product brand id"),
    category: str | None = Query(default=None),
    status: str | None = Query(default=None),
    order_status: str | None = Query(default=None),
    fulfilment_status: str | None = Query(default=None),
    delivery_status: str | None = Query(default=None),
    payment_status: str | None = Query(default=None),
    payment_mode: str | None = Query(default=None),
    payment_method: str | None = Query(default=None, description="supplier-payment: payment method"),
    verification_status: str | None = Query(default=None),
    ageing_bucket: str | None = Query(default=None),
    overdue_only: bool = Query(default=False),
    group_by: str | None = Query(default=None),
    as_of_date: str | None = Query(default=None),
    movement_type: str | None = Query(default=None),
    low_stock_only: bool = Query(default=False),
    # GST transaction view (gst-summary?group_by=transaction)
    invoice_number: str | None = Query(default=None, description="gst-summary: document or referenced document number"),
    gst_number: str | None = Query(default=None, description="gst-summary: party GSTIN (exact, case-insensitive)"),
    gst_classification: str | None = Query(default=None, description="gst-summary: output | output_adjustment | input | input_adjustment"),
    invoice_type: str | None = Query(default=None, description="gst-summary: sales_invoice | sales_return | supplier_invoice | purchase_return"),
    min_amount: float | None = Query(default=None, ge=0, description="gst-summary: document total (tax inclusive)"),
    max_amount: float | None = Query(default=None, ge=0),
    min_taxable_value: float | None = Query(default=None, ge=0),
    max_taxable_value: float | None = Query(default=None, ge=0),
    min_tax_amount: float | None = Query(default=None, ge=0),
    max_tax_amount: float | None = Query(default=None, ge=0),
    sort_by: str | None = Query(default=None),
    sort_order: str | None = Query(default=None, description="asc | desc"),
    # Statement of P&L and Notes to P&L filters
    section: str | None = Query(default=None, description="statement-of-pl: revenue | sales_returns | cogs | operating_expenses"),
    line_item: str | None = Query(default=None, description="notes-to-pl / notes-to-balance-sheet: revenue | sales_returns | cogs | operating_expenses | cash_and_bank | accounts_receivable | accounts_payable | tax_liabilities | equity"),
    schedule: str | None = Query(default=None, description="notes-to-balance-sheet: cash_and_bank | accounts_receivable | accounts_payable | tax_liabilities | equity"),
) -> dict[str, Any]:
    """Report filters shared by the screen and export routes, so both build the
    same dataset from the same parameters."""
    return dict(locals())


@router.get("/{report_type}", response_model=ReportResponse)
def get_report(
    report_type: str,
    user: User = Depends(_view),
    date_from: str | None = Query(default=None, description="YYYY-MM-DD"),
    date_to: str | None = Query(default=None, description="YYYY-MM-DD"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=100),
    filters: dict[str, Any] = Depends(_report_filters),
    db: Session = Depends(get_db),
) -> dict:
    """Standardized financial, inventory, and operational reporting endpoint."""
    return report_service.build_report(
        db=db,
        org_id=_org_id(user),
        report_type=report_type,
        date_from=date_from,
        date_to=date_to,
        filters={**filters, "page": page, "page_size": page_size},
        is_export=False,
    )


@router.get("/{report_type}/export")
def export_report(
    report_type: str,
    user: User = Depends(_export),
    format: str = Query(default="excel", description="excel | pdf | xlsx"),
    date_from: str | None = Query(default=None),
    date_to: str | None = Query(default=None),
    filters: dict[str, Any] = Depends(_report_filters),
    db: Session = Depends(get_db),
) -> Response:
    """Download full unpaginated report as an Excel (.xlsx) or PDF file."""
    fmt = (format or "").strip().lower()
    if fmt == "xlsx":
        fmt = "excel"
    if fmt not in ("excel", "pdf"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="format must be 'excel' or 'pdf'",
        )
    org_id = _org_id(user)
    org = db.get(Organization, org_id)
    org_name = org.name if org else None

    report = report_service.build_report(
        db=db,
        org_id=org_id,
        report_type=report_type,
        date_from=date_from,
        date_to=date_to,
        filters=filters,
        is_export=True,
    )

    if fmt == "pdf":
        content = _to_pdf(report, org_name=org_name)
        media = "application/pdf"
        ext = "pdf"
    else:
        content = _to_xlsx(report, org_name=org_name)
        media = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        ext = "xlsx"

    filename = f"{report_type}-report.{ext}"
    return Response(
        content=content,
        media_type=media,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/{report_type}/export/{row_id}")
def export_report_row(
    report_type: str,
    row_id: str,
    user: User = Depends(_export),
    format: str = Query(default="excel", description="excel | pdf | xlsx"),
    date_from: str | None = Query(default=None),
    date_to: str | None = Query(default=None),
    filters: dict[str, Any] = Depends(_report_filters),
    db: Session = Depends(get_db),
) -> Response:
    """Download an individual report row as an Excel (.xlsx) or PDF file."""
    if not (row_id and row_id.strip()):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="row_id cannot be empty",
        )

    fmt = (format or "").strip().lower()
    if fmt == "xlsx":
        fmt = "excel"
    if fmt not in ("excel", "pdf"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="format must be 'excel' or 'pdf'",
        )

    org_id = _org_id(user)
    org = db.get(Organization, org_id)
    org_name = org.name if org else None

    report = report_service.build_report(
        db=db,
        org_id=org_id,
        report_type=report_type,
        date_from=date_from,
        date_to=date_to,
        filters=filters,
        is_export=True,
    )

    matched_row = report_service.resolve_report_row(
        report_type=report_type,
        report=report,
        row_id=row_id,
        params=filters,
    )

    single_row_report = {
        **report,
        "summary": {},
        "rows": [matched_row],
        "pagination": {
            "page": 1,
            "page_size": 1,
            "total_rows": 1,
            "total_pages": 1,
        },
    }

    if fmt == "pdf":
        content = _to_pdf(single_row_report, org_name=org_name)
        media = "application/pdf"
        ext = "pdf"
    else:
        content = _to_xlsx(single_row_report, org_name=org_name)
        media = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        ext = "xlsx"

    safe_row_id = re.sub(r"[^a-zA-Z0-9_\-\.]", "_", row_id.strip())
    filename = f"{report_type}-{safe_row_id}-report.{ext}"
    return Response(
        content=content,
        media_type=media,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
