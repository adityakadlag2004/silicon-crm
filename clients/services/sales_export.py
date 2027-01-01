"""The All Sales page as an Excel workbook.

Every sale the page's filters select — all of them, not the 50 on screen — with
every field a sale carries, then the same rows rolled up by employee, by main
product and employee × product, so a month can be cross-checked against the
dashboards, the Targets page and the Business Report. One query; the roll-ups
are counted from the rows in the file, so a sheet can never disagree with the
sheet before it.

Write-only mode streams rows to disk: the droplet has 1 GB, and an all-time
export is several thousand rows.
"""
from collections import defaultdict
from decimal import Decimal
from io import BytesIO

from django.utils import timezone
from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from ..models import Sale

MONEY = "#,##0.00"
POINTS = "#,##0.00"
DATE = "dd-mmm-yyyy"
STAMP = "dd-mmm-yyyy hh:mm"
HEAD_FILL = PatternFill("solid", fgColor="E0E7FF")
TOTAL_FILL = PatternFill("solid", fgColor="F1F5F9")
STATUSES = [(Sale.STATUS_APPROVED, "Approved"), (Sale.STATUS_PENDING, "Pending"),
            (Sale.STATUS_REJECTED, "Rejected")]


def main_product(sale):
    """(main product, plan) — a sub-product sale rolls up to its parent, the
    same rule the reports use; the plan keeps the exact name sold."""
    ref = sale.product_ref
    if ref is None:
        return sale.product, ""
    if ref.parent_id:
        return ref.parent.name, ref.name
    return ref.name, ""


def _stamp(dt):
    # Excel has no time zones: write the India wall-clock time.
    return timezone.localtime(dt).replace(tzinfo=None) if dt else None


def _columns(with_margin):
    cols = [
        ("Sale ID", 9, lambda s: s.pk, None),
        ("Sale date", 12, lambda s: s.date, DATE),
        ("Month", 9, lambda s: s.date.strftime("%Y-%m"), None),
        ("Status", 10, lambda s: s.get_status_display(), None),
        ("Employee", 22, lambda s: s.employee.full_name, None),
        ("Username", 14, lambda s: s.employee.user.username, None),
        ("Branch", 14, lambda s: s.employee.branch.name if s.employee.branch_id else "", None),
        ("Client ID", 9, lambda s: s.client_id, None),
        ("Client", 28, lambda s: s.client.name, None),
        ("Product", 20, lambda s: main_product(s)[0], None),
        ("Plan / sub-product", 22, lambda s: main_product(s)[1], None),
        ("Policy type", 10, lambda s: s.get_policy_type_display() if s.policy_type else "", None),
        ("Amount ₹", 14, lambda s: s.amount, MONEY),
        ("Yearly premium ₹", 15, lambda s: s.yearly_premium, MONEY),
        ("Premium mode", 12, lambda s: s.get_premium_mode_display(), None),
        ("Policy years", 8, lambda s: s.policy_years, None),
        ("This year's premium ₹", 16, lambda s: s.annual_premium, MONEY),
        ("EMI months", 8, lambda s: s.emi_months or None, None),
        ("Cover ₹", 15, lambda s: s.cover_amount, MONEY),
        ("Policy number", 18, lambda s: s.policy_number, None),
        ("Policy date", 12, lambda s: s.policy_date, DATE),
        ("Insurer", 20, lambda s: s.insurer, None),
        ("PPT", 6, lambda s: s.ppt, None),
        ("Policy on Drive", 10,
         lambda s: ("Yes" if s.policy_doc_submitted else "No") if s.is_insurance else "", None),
        ("Points", 12, lambda s: s.points, POINTS),
        ("of which bonus", 12, lambda s: s.bonus_points, POINTS),
        ("Campaign", 20, lambda s: s.campaign.name if s.campaign_id else "", None),
        ("Approved by", 16,
         lambda s: (s.approved_by.get_full_name() or s.approved_by.username) if s.approved_by_id else "", None),
        ("Approved at", 17, lambda s: _stamp(s.approved_at), STAMP),
        ("Rejection reason", 26, lambda s: s.rejection_reason, None),
        ("Entered at", 17, lambda s: _stamp(s.created_at), STAMP),
    ]
    if with_margin:  # the firm's commission rate — admins only, never an employee
        cols.append(("Margin % (locked)", 10, lambda s: s.margin_percent_snapshot, "0.00"))
    return cols


def _cell(ws, value, fmt=None, bold=False, fill=None, wrap=False):
    c = WriteOnlyCell(ws, value=value)
    if fmt:
        c.number_format = fmt
    if bold:
        c.font = Font(bold=True)
    if fill:
        c.fill = fill
    if wrap:
        c.alignment = Alignment(wrap_text=True, vertical="top")
    return c


def _widths(ws, widths):
    for i, w in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(i)].width = w


def _bucket():
    return {"n": 0, "amount": Decimal("0"), "points": Decimal("0"),
            **{f"{k}_n": 0 for k, _ in STATUSES}, **{f"{k}_amount": Decimal("0") for k, _ in STATUSES}}


def _add(b, sale):
    b["n"] += 1
    b[f"{sale.status}_n"] += 1
    b[f"{sale.status}_amount"] += sale.amount or 0
    if sale.status == Sale.STATUS_APPROVED:
        b["amount"] += sale.amount or 0
        b["points"] += sale.points or 0


def _rollup_sheet(wb, title, label, groups, first_cols):
    """One row per group: counts and amounts per status, approved points."""
    ws = wb.create_sheet(title)
    heads = first_cols + ["Sales", "Approved", "Approved ₹", "Pending", "Pending ₹",
                          "Rejected", "Rejected ₹", "Points (approved)"]
    _widths(ws, [24] + [14] * (len(first_cols) - 1) + [9, 10, 15, 9, 15, 9, 15, 16])
    ws.freeze_panes = "A2"
    ws.append([_cell(ws, h, bold=True, fill=HEAD_FILL) for h in heads])
    total = _bucket()
    for key in sorted(groups, key=lambda k: -groups[k]["amount"]):
        b = groups[key]
        for f in b:
            total[f] += b[f]
        ws.append([*(key if isinstance(key, tuple) else (key,)),
                   b["n"], b["approved_n"], _cell(ws, b["approved_amount"], MONEY),
                   b["pending_n"], _cell(ws, b["pending_amount"], MONEY),
                   b["rejected_n"], _cell(ws, b["rejected_amount"], MONEY),
                   _cell(ws, b["points"], POINTS)])
    pad = [""] * (len(first_cols) - 1)
    ws.append([_cell(ws, f"All {label}", bold=True, fill=TOTAL_FILL), *pad,
               *(_cell(ws, v, fmt, bold=True, fill=TOTAL_FILL) for v, fmt in [
                   (total["n"], None), (total["approved_n"], None), (total["approved_amount"], MONEY),
                   (total["pending_n"], None), (total["pending_amount"], MONEY),
                   (total["rejected_n"], None), (total["rejected_amount"], MONEY),
                   (total["points"], POINTS)])])
    return total


def workbook(sales_qs, *, period, filters, user, with_margin=False):
    """The .xlsx bytes for `sales_qs` (already filtered and scoped by the view)."""
    sales = list(sales_qs.select_related(
        "client", "employee__user", "employee__branch", "product_ref__parent",
        "campaign", "approved_by",
    ).order_by("date", "pk"))
    cols = _columns(with_margin)
    wb = Workbook(write_only=True)

    # ── Summary: what this file is, and the figures to check it against ──
    ws = wb.create_sheet("Summary")
    _widths(ws, [26, 14, 16, 16])
    ws.append([_cell(ws, "Kadlag Investment — Sales export", bold=True)])
    ws.append(["Period", period])
    for name, value in filters:
        ws.append([name, value])
    ws.append(["Exported", _cell(ws, _stamp(timezone.now()), STAMP)])
    ws.append(["Exported by", user.get_full_name() or user.username])
    ws.append([])
    ws.append([_cell(ws, h, bold=True, fill=HEAD_FILL) for h in ("Status", "Sales", "Amount ₹", "Points")])
    by_status = {k: [0, Decimal("0"), Decimal("0")] for k, _ in STATUSES}
    for s in sales:
        row = by_status[s.status]
        row[0] += 1
        row[1] += s.amount or 0
        row[2] += s.points or 0
    for key, label in STATUSES:
        n, amt, pts = by_status[key]
        ws.append([label, n, _cell(ws, amt, MONEY), _cell(ws, pts, POINTS)])
    ws.append([_cell(ws, "All", bold=True, fill=TOTAL_FILL),
               _cell(ws, len(sales), bold=True, fill=TOTAL_FILL),
               _cell(ws, sum((r[1] for r in by_status.values()), Decimal("0")), MONEY, True, TOTAL_FILL),
               _cell(ws, sum((r[2] for r in by_status.values()), Decimal("0")), POINTS, True, TOTAL_FILL)])
    ws.append([])
    for note in (
        "Approved is what counts: the Sales page's Approved Value tile, the Targets page "
        "and the Business Report all read approved sales only.",
        "Amount is what was collected at sale. A Life policy on half-yearly, quarterly or "
        "monthly mode shows its first instalment (the full year is in Yearly premium).",
        "A multiyear Health policy's Amount is the whole premium; This year's premium is "
        "the slice counted as this year's business.",
        "A sub-product sale rolls up to its main product; the exact plan is in Plan / sub-product.",
        "Points are sale points. Multiyear years credited later and the Life FY prize are "
        "not sales, so they are not in this file.",
        "On the Sales sheet, row 2 totals follow Excel's filter: filter Employee or Product "
        "and they re-add for the rows shown.",
    ):
        ws.append([_cell(ws, "• " + note, wrap=False)])

    # ── Sales: one row per sale, every field ──
    ws = wb.create_sheet("Sales")
    _widths(ws, [w for _, w, _, _ in cols])
    ws.freeze_panes = "A4"
    first, last = 4, 3 + max(len(sales), 1)
    ws.append([_cell(ws, "Totals of the rows shown ↓ (they follow the filter)", bold=True)])
    totals = []
    for i, (head, _, _, fmt) in enumerate(cols, start=1):
        col = get_column_letter(i)
        if head == "Sale ID":
            totals.append(_cell(ws, f"=SUBTOTAL(103,{col}{first}:{col}{last})", '0" sales"',
                                True, TOTAL_FILL))
        elif fmt in (MONEY, POINTS) and head != "Margin % (locked)":
            totals.append(_cell(ws, f"=SUBTOTAL(109,{col}{first}:{col}{last})", fmt, True, TOTAL_FILL))
        else:
            totals.append(_cell(ws, None, fill=TOTAL_FILL))
    ws.append(totals)
    ws.append([_cell(ws, head, bold=True, fill=HEAD_FILL) for head, _, _, _ in cols])
    by_emp, by_prod, matrix = defaultdict(_bucket), defaultdict(_bucket), defaultdict(Decimal)
    for s in sales:
        ws.append([_cell(ws, get(s), fmt) if fmt else get(s) for _, _, get, fmt in cols])
        emp = (s.employee.full_name, s.employee.user.username,
               s.employee.branch.name if s.employee.branch_id else "")
        prod = main_product(s)[0]
        _add(by_emp[emp], s)
        _add(by_prod[prod], s)
        if s.status == Sale.STATUS_APPROVED:
            matrix[(emp, prod)] += s.amount or 0
    ws.auto_filter.ref = f"A3:{get_column_letter(len(cols))}{3 + len(sales)}"

    # ── Roll-ups ──
    _rollup_sheet(wb, "By employee", "employees", by_emp, ["Employee", "Username", "Branch"])
    _rollup_sheet(wb, "By product", "products", by_prod, ["Product"])

    # ── Employee × product: approved ₹, with row and column totals ──
    ws = wb.create_sheet("Employee x Product")
    products = sorted(by_prod, key=lambda p: -by_prod[p]["amount"])
    emps = sorted(by_emp, key=lambda e: -by_emp[e]["amount"])
    _widths(ws, [24] + [16] * (len(products) + 1))
    ws.freeze_panes = "B3"
    ws.append([_cell(ws, "Approved amount ₹ — each employee's business per main product", bold=True)])
    ws.append([_cell(ws, h, bold=True, fill=HEAD_FILL) for h in ["Employee", *products, "Total"]])
    for e in emps:
        row = [matrix.get((e, p), Decimal("0")) for p in products]
        ws.append([e[0], *(_cell(ws, v or None, MONEY) for v in row),
                   _cell(ws, sum(row, Decimal("0")), MONEY, True)])
    col_totals = [sum((matrix.get((e, p), Decimal("0")) for e in emps), Decimal("0")) for p in products]
    ws.append([_cell(ws, "Total", bold=True, fill=TOTAL_FILL),
               *(_cell(ws, v, MONEY, True, TOTAL_FILL) for v in col_totals),
               _cell(ws, sum(col_totals, Decimal("0")), MONEY, True, TOTAL_FILL)])

    out = BytesIO()
    wb.save(out)
    return out.getvalue(), len(sales)
