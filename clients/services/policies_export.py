"""The Insurance Tracker as an Excel workbook — the policy twin of
`sales_export`, sharing its cell helpers.

Every policy the open tab, status, search and "Renewing ≤30d" select, one row
each with every field, then by type, insurer and employee, and the live book's
renewals month by month. The employee is the one the renewal reminder rings:
the client's mapped employee, else the policy's relationship manager
(`renewal_reminders` reads the same rule).
"""
from collections import defaultdict
from decimal import Decimal
from io import BytesIO

from django.db.models import Count, Max
from django.utils import timezone
from openpyxl import Workbook
from openpyxl.utils import get_column_letter

from ..models import InsurancePolicy
from .sales_export import DATE, HEAD_FILL, MONEY, STAMP, TOTAL_FILL, _cell, _stamp, _widths

STATUSES = InsurancePolicy.STATUS_CHOICES
ACTIVE = InsurancePolicy.STATUS_ACTIVE
NOBODY = "(nobody)"


def _name(emp):
    return emp.full_name if emp else ""


def looked_after_by(p):
    return p.client.mapped_to or p.relationship_manager


def _columns(today):
    return [
        ("Policy ID", 9, lambda p: p.pk, None),
        ("Type", 8, lambda p: p.get_insurance_type_display(), None),
        ("Status", 10, lambda p: p.get_status_display(), None),
        ("Policy number", 20, lambda p: p.policy_number, None),
        ("Client ID", 9, lambda p: p.client_id, None),
        ("Client", 28, lambda p: p.client.name, None),
        ("Insurer", 22, lambda p: p.insurer, None),
        ("Plan", 22, lambda p: p.plan_name, None),
        ("Cover ₹", 15, lambda p: p.sum_insured, MONEY),
        ("Premium ₹", 14, lambda p: p.premium_amount, MONEY),
        ("Start date", 12, lambda p: p.start_date, DATE),
        ("Renewal due (end date)", 13, lambda p: p.end_date, DATE),
        ("Days to renewal", 9,
         lambda p: (p.end_date - today).days if p.end_date and p.status == ACTIVE else None, None),
        ("Term (months)", 8, lambda p: p.term_months, None),
        ("Looked after by", 22, lambda p: _name(looked_after_by(p)), None),
        ("Client mapped to", 22, lambda p: _name(p.client.mapped_to), None),
        ("Relationship manager", 22, lambda p: _name(p.relationship_manager), None),
        ("Sold by", 22, lambda p: _name(p.source_sale.employee) if p.source_sale_id else "", None),
        ("Sale ID", 9, lambda p: p.source_sale_id, None),
        ("Sale date", 12, lambda p: p.source_sale.date if p.source_sale_id else None, DATE),
        ("Renewals logged", 9, lambda p: p.n_renewals, None),
        ("Last premium collected", 13, lambda p: p.last_collected, DATE),
        ("Nominee", 20, lambda p: p.nominee_name, None),
        ("Nominee relationship", 14, lambda p: p.nominee_relationship, None),
        ("Notes", 30, lambda p: p.notes, None),
        ("Added at", 17, lambda p: _stamp(p.created_at), STAMP),
    ]


def _bucket():
    return {"n": 0, **{k: 0 for k, _ in STATUSES}, "cover": Decimal("0"), "premium": Decimal("0")}


def _add(b, p):
    b["n"] += 1
    b[p.status] += 1
    if p.status == ACTIVE:
        b["cover"] += p.sum_insured or 0
        b["premium"] += p.premium_amount or 0


def _rollup_sheet(wb, title, label, groups, first_cols):
    ws = wb.create_sheet(title)
    heads = first_cols + ["Policies", *(l for _, l in STATUSES), "Active cover ₹", "Active premium ₹"]
    _widths(ws, [24] + [14] * (len(first_cols) - 1) + [9] * (1 + len(STATUSES)) + [16, 16])
    ws.freeze_panes = "A2"
    ws.append([_cell(ws, h, bold=True, fill=HEAD_FILL) for h in heads])
    total = _bucket()
    for key in sorted(groups, key=lambda k: (-groups[k]["premium"], -groups[k]["n"])):
        b = groups[key]
        for f in b:
            total[f] += b[f]
        ws.append([*(key if isinstance(key, tuple) else (key,)), b["n"],
                   *(b[k] for k, _ in STATUSES),
                   _cell(ws, b["cover"], MONEY), _cell(ws, b["premium"], MONEY)])
    ws.append([_cell(ws, f"All {label}", bold=True, fill=TOTAL_FILL),
               *[""] * (len(first_cols) - 1),
               *(_cell(ws, total[f], bold=True, fill=TOTAL_FILL) for f in ["n", *(k for k, _ in STATUSES)]),
               _cell(ws, total["cover"], MONEY, True, TOTAL_FILL),
               _cell(ws, total["premium"], MONEY, True, TOTAL_FILL)])


def workbook(policies_qs, *, scope, filters, user):
    """The .xlsx bytes for `policies_qs` (already filtered and ordered by the view)."""
    today = timezone.localdate()
    rows = list(policies_qs.select_related(
        "client__mapped_to__user", "relationship_manager__user", "source_sale__employee__user",
    ).annotate(n_renewals=Count("renewals"), last_collected=Max("renewals__premium_collected_on")))
    cols = _columns(today)
    wb = Workbook(write_only=True)

    # ── Summary ──
    ws = wb.create_sheet("Summary")
    _widths(ws, [26, 12, 12, 12, 12, 12, 16, 16])
    ws.append([_cell(ws, "Kadlag Investment — Insurance Tracker export", bold=True)])
    ws.append(["Book", scope])
    for name, value in filters:
        ws.append([name, value])
    ws.append(["Exported", _cell(ws, _stamp(timezone.now()), STAMP)])
    ws.append(["Exported by", user.get_full_name() or user.username])
    ws.append([])
    ws.append([_cell(ws, h, bold=True, fill=HEAD_FILL) for h in
               ["Type", "Policies", *(l for _, l in STATUSES), "Active cover ₹", "Active premium ₹"]])
    by_type = defaultdict(_bucket)
    for p in rows:
        _add(by_type[p.get_insurance_type_display()], p)
    total = _bucket()
    for key, b in by_type.items():
        for f in b:
            total[f] += b[f]
        ws.append([key, b["n"], *(b[k] for k, _ in STATUSES),
                   _cell(ws, b["cover"], MONEY), _cell(ws, b["premium"], MONEY)])
    ws.append([_cell(ws, "All", bold=True, fill=TOTAL_FILL),
               *(_cell(ws, total[f], bold=True, fill=TOTAL_FILL) for f in ["n", *(k for k, _ in STATUSES)]),
               _cell(ws, total["cover"], MONEY, True, TOTAL_FILL),
               _cell(ws, total["premium"], MONEY, True, TOTAL_FILL)])
    ws.append([])
    for note in (
        "Active cover and premium match the tracker's Active Cover tile: they count active policies only.",
        "Renewal due is the policy's end date — the date the renewal reminders (a month and a week "
        "before) are measured from. Logging a renewal rolls it forward.",
        "Looked after by is who the renewal reminder rings: the client's mapped employee, else the "
        "policy's relationship manager.",
        "Policy numbers print in full here, as on the policy page; the tracker list masks them.",
        "On the Policies sheet, row 2 totals follow Excel's filter: filter Type, Insurer or "
        "Looked after by and they re-add for the rows shown.",
    ):
        ws.append(["• " + note])

    # ── Policies: one row each, in the tracker's order ──
    ws = wb.create_sheet("Policies")
    _widths(ws, [w for _, w, _, _ in cols])
    ws.freeze_panes = "A4"
    first, last = 4, 3 + max(len(rows), 1)
    ws.append([_cell(ws, "Totals of the rows shown ↓ (they follow the filter)", bold=True)])
    totals = []
    for i, (head, _, _, fmt) in enumerate(cols, start=1):
        col = get_column_letter(i)
        if head == "Policy ID":
            totals.append(_cell(ws, f"=SUBTOTAL(103,{col}{first}:{col}{last})", '0" policies"',
                                True, TOTAL_FILL))
        elif fmt == MONEY:
            totals.append(_cell(ws, f"=SUBTOTAL(109,{col}{first}:{col}{last})", MONEY, True, TOTAL_FILL))
        else:
            totals.append(_cell(ws, None, fill=TOTAL_FILL))
    ws.append(totals)
    ws.append([_cell(ws, head, bold=True, fill=HEAD_FILL) for head, _, _, _ in cols])
    by_insurer, by_emp, due = defaultdict(_bucket), defaultdict(_bucket), defaultdict(_bucket)
    for p in rows:
        ws.append([_cell(ws, get(p), fmt) if fmt else get(p) for _, _, get, fmt in cols])
        _add(by_insurer[p.insurer or "(blank)"], p)
        _add(by_emp[_name(looked_after_by(p)) or NOBODY], p)
        if p.status == ACTIVE and p.end_date:
            _add(due[p.end_date.strftime("%Y-%m")], p)
    ws.auto_filter.ref = f"A3:{get_column_letter(len(cols))}{3 + len(rows)}"

    # ── Roll-ups ──
    _rollup_sheet(wb, "By insurer", "insurers", by_insurer, ["Insurer"])
    _rollup_sheet(wb, "By employee", "employees", by_emp, ["Looked after by"])

    ws = wb.create_sheet("Renewals by month")
    _widths(ws, [12, 10, 16, 16])
    ws.freeze_panes = "A3"
    ws.append([_cell(ws, "Active policies by the month their renewal falls due", bold=True)])
    ws.append([_cell(ws, h, bold=True, fill=HEAD_FILL)
               for h in ("Month", "Policies", "Cover ₹", "Premium due ₹")])
    for month in sorted(due):
        b = due[month]
        ws.append([month, b["n"], _cell(ws, b["cover"], MONEY), _cell(ws, b["premium"], MONEY)])

    out = BytesIO()
    wb.save(out)
    return out.getvalue(), len(rows)
