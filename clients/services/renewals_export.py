"""The Renewals page as an Excel workbook — the renewal twin of
`sales_export`, sharing its cell helpers.

Every renewal the page's filters and tab select, one row each with every field,
then by employee, by product and employee × product, counted from the same rows.
A renewal has no approval step: every row is premium collected.
"""
from collections import defaultdict
from decimal import Decimal
from io import BytesIO

from django.utils import timezone
from openpyxl import Workbook
from openpyxl.utils import get_column_letter

from .sales_export import DATE, HEAD_FILL, MONEY, STAMP, TOTAL_FILL, _cell, _stamp, _widths

KIND = {"health": "Health", "life": "Life", "other": "Other"}
NOBODY = "(no employee)"


def main_product(r):
    """(main product, plan). A plan-level renewal rolls up to its parent; an
    'Other' renewal with no catalog product reads its typed name."""
    ref = r.product_ref
    if ref is None:
        return (r.product_name or r.get_product_type_display()), ""
    if ref.parent_id:
        return ref.parent.name, ref.name
    return ref.name, ""


def _employee(r):
    e = r.employee
    if e is None:
        return (NOBODY, "", "")
    return (e.full_name, e.user.username, e.branch.name if e.branch_id else "")


def _columns():
    return [
        ("Renewal ID", 10, lambda r: r.pk, None),
        ("Premium collected on", 13, lambda r: r.premium_collected_on, DATE),
        ("Month", 9, lambda r: r.premium_collected_on.strftime("%Y-%m") if r.premium_collected_on else "", None),
        ("Type", 8, lambda r: KIND[r.insurance_kind], None),
        ("Employee", 22, lambda r: _employee(r)[0], None),
        ("Username", 14, lambda r: _employee(r)[1], None),
        ("Branch", 14, lambda r: _employee(r)[2], None),
        ("Client ID", 9, lambda r: r.client_id, None),
        ("Client", 28, lambda r: r.client.name, None),
        ("Product", 20, lambda r: main_product(r)[0], None),
        ("Plan / sub-product", 22, lambda r: main_product(r)[1], None),
        ("Premium ₹", 14, lambda r: r.premium_amount, MONEY),
        ("Frequency", 11, lambda r: r.get_frequency_display(), None),
        ("Renewal date", 12, lambda r: r.renewal_date, DATE),
        ("Renewal end date", 12, lambda r: r.renewal_end_date, DATE),
        ("Next due", 12, lambda r: getattr(r, "due_on", None), DATE),
        ("Due is estimated", 9, lambda r: "" if r.renewal_end_date else "Yes", None),
        ("Policy number", 18, lambda r: r.policy.policy_number if r.policy_id else "", None),
        ("Insurer", 20, lambda r: r.policy.insurer if r.policy_id else "", None),
        ("Filed on Drive", 9, lambda r: "Yes" if r.policy_doc_submitted else "No", None),
        ("Notes", 30, lambda r: r.notes or "", None),
        ("Entered by", 16,
         lambda r: (r.created_by.get_full_name() or r.created_by.username) if r.created_by_id else "", None),
        ("Entered at", 17, lambda r: _stamp(r.created_at), STAMP),
    ]


def _bucket():
    return {"n": 0, "premium": Decimal("0"), "filed": 0}


def _add(b, r):
    b["n"] += 1
    b["premium"] += r.premium_amount or 0
    b["filed"] += 1 if r.policy_doc_submitted else 0


def _rollup_sheet(wb, title, label, groups, first_cols):
    ws = wb.create_sheet(title)
    _widths(ws, [24] + [14] * (len(first_cols) - 1) + [10, 16, 10, 10])
    ws.freeze_panes = "A2"
    ws.append([_cell(ws, h, bold=True, fill=HEAD_FILL)
               for h in first_cols + ["Renewals", "Premium ₹", "Filed", "Not filed"]])
    total = _bucket()
    for key in sorted(groups, key=lambda k: -groups[k]["premium"]):
        b = groups[key]
        for f in b:
            total[f] += b[f]
        ws.append([*(key if isinstance(key, tuple) else (key,)),
                   b["n"], _cell(ws, b["premium"], MONEY), b["filed"], b["n"] - b["filed"]])
    ws.append([_cell(ws, f"All {label}", bold=True, fill=TOTAL_FILL),
               *[""] * (len(first_cols) - 1),
               *(_cell(ws, v, fmt, bold=True, fill=TOTAL_FILL) for v, fmt in [
                   (total["n"], None), (total["premium"], MONEY),
                   (total["filed"], None), (total["n"] - total["filed"], None)])])


def workbook(renewals_qs, *, period, filters, user):
    """The .xlsx bytes for `renewals_qs` (already filtered and scoped by the view)."""
    rows = list(renewals_qs.select_related(
        "client", "employee__user", "employee__branch", "product_ref__parent", "policy", "created_by",
    ))
    cols = _columns()
    wb = Workbook(write_only=True)

    # ── Summary ──
    ws = wb.create_sheet("Summary")
    _widths(ws, [26, 14, 16])
    ws.append([_cell(ws, "Kadlag Investment — Renewals export", bold=True)])
    ws.append(["Period", period])
    for name, value in filters:
        ws.append([name, value])
    ws.append(["Exported", _cell(ws, _stamp(timezone.now()), STAMP)])
    ws.append(["Exported by", user.get_full_name() or user.username])
    ws.append([])
    ws.append([_cell(ws, h, bold=True, fill=HEAD_FILL) for h in ("Type", "Renewals", "Premium ₹")])
    by_kind = {k: [0, Decimal("0")] for k in KIND}
    for r in rows:
        by_kind[r.insurance_kind][0] += 1
        by_kind[r.insurance_kind][1] += r.premium_amount or 0
    for key, label in KIND.items():
        ws.append([label, by_kind[key][0], _cell(ws, by_kind[key][1], MONEY)])
    ws.append([_cell(ws, "All", bold=True, fill=TOTAL_FILL),
               _cell(ws, len(rows), bold=True, fill=TOTAL_FILL),
               _cell(ws, sum((v[1] for v in by_kind.values()), Decimal("0")), MONEY, True, TOTAL_FILL)])
    ws.append([])
    for note in (
        "These rows match the Renewals page: the Health / Life / Other figures are its tabs and KPI tiles.",
        "Premium is what was collected on that date. Renewals carry no points.",
        "A plan-level renewal rolls up to its main product; the exact plan is in Plan / sub-product.",
        "Next due is the renewal end date, or one cycle on from the renewal date when no end date "
        "was entered (Due is estimated = Yes), the same date the page's Due column shows.",
        "On the Renewals sheet, row 2 totals follow Excel's filter: filter Employee or Product "
        "and they re-add for the rows shown.",
    ):
        ws.append(["• " + note])

    # ── Renewals: one row each ──
    ws = wb.create_sheet("Renewals")
    _widths(ws, [w for _, w, _, _ in cols])
    ws.freeze_panes = "A4"
    first, last = 4, 3 + max(len(rows), 1)
    ws.append([_cell(ws, "Totals of the rows shown ↓ (they follow the filter)", bold=True)])
    totals = []
    for i, (head, _, _, fmt) in enumerate(cols, start=1):
        col = get_column_letter(i)
        if head == "Renewal ID":
            totals.append(_cell(ws, f"=SUBTOTAL(103,{col}{first}:{col}{last})", '0" renewals"',
                                True, TOTAL_FILL))
        elif fmt == MONEY:
            totals.append(_cell(ws, f"=SUBTOTAL(109,{col}{first}:{col}{last})", MONEY, True, TOTAL_FILL))
        else:
            totals.append(_cell(ws, None, fill=TOTAL_FILL))
    ws.append(totals)
    ws.append([_cell(ws, head, bold=True, fill=HEAD_FILL) for head, _, _, _ in cols])
    by_emp, by_prod, matrix = defaultdict(_bucket), defaultdict(_bucket), defaultdict(Decimal)
    for r in rows:
        ws.append([_cell(ws, get(r), fmt) if fmt else get(r) for _, _, get, fmt in cols])
        emp, prod = _employee(r), main_product(r)[0]
        _add(by_emp[emp], r)
        _add(by_prod[prod], r)
        matrix[(emp, prod)] += r.premium_amount or 0
    ws.auto_filter.ref = f"A3:{get_column_letter(len(cols))}{3 + len(rows)}"

    # ── Roll-ups ──
    _rollup_sheet(wb, "By employee", "employees", by_emp, ["Employee", "Username", "Branch"])
    _rollup_sheet(wb, "By product", "products", by_prod, ["Product"])

    ws = wb.create_sheet("Employee x Product")
    products = sorted(by_prod, key=lambda p: -by_prod[p]["premium"])
    emps = sorted(by_emp, key=lambda e: -by_emp[e]["premium"])
    _widths(ws, [24] + [16] * (len(products) + 1))
    ws.freeze_panes = "B3"
    ws.append([_cell(ws, "Premium collected ₹ — each employee's renewals per main product", bold=True)])
    ws.append([_cell(ws, h, bold=True, fill=HEAD_FILL) for h in ["Employee", *products, "Total"]])
    for e in emps:
        line = [matrix.get((e, p), Decimal("0")) for p in products]
        ws.append([e[0], *(_cell(ws, v or None, MONEY) for v in line),
                   _cell(ws, sum(line, Decimal("0")), MONEY, True)])
    col_totals = [sum((matrix.get((e, p), Decimal("0")) for e in emps), Decimal("0")) for p in products]
    ws.append([_cell(ws, "Total", bold=True, fill=TOTAL_FILL),
               *(_cell(ws, v, MONEY, True, TOTAL_FILL) for v in col_totals),
               _cell(ws, sum(col_totals, Decimal("0")), MONEY, True, TOTAL_FILL)])

    out = BytesIO()
    wb.save(out)
    return out.getvalue(), len(rows)
