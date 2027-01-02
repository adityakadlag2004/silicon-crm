"""What each live campaign means for one employee: its slabs and where they
stand on them. The web dashboard and the app home both read this, so the
two can never show different slabs or a different total.

``scoreboard`` is the admin's side of the same thing: what every campaign
booked and paid, per product and per person, for the Campaigns page."""
from decimal import Decimal

from django.db.models import Count, Q, Sum

from ..models import Campaign, CampaignProduct, Employee, Sale


def campaign_value(cp, total):
    """Points a person's window total pays NOW on this line (a part held for
    later is ``later_value``, not here) — what the
    slab-delta engine (Sale._compute_campaign_points) has paid once every
    sale is in. The what-if dial and "₹X more → +Y pts" both read it."""
    total = Decimal(total or 0)
    unit = cp.unit_amount or Decimal("0")
    if cp.benefit_type == CampaignProduct.BENEFIT_UNIT:
        return total / unit * (cp.points_per_unit or Decimal("0")) if unit > 0 else Decimal("0")
    slab = next((s for s in sorted(cp.slabs.all(), key=lambda s: s.threshold, reverse=True)
                 if total >= s.threshold), None)
    pay = slab.payout if slab else Decimal("0")
    if cp.benefit_type == CampaignProduct.BENEFIT_RATE:
        return total / unit * pay * (1 - cp.held_share) if unit > 0 else Decimal("0")
    return pay


def later_value(cp, total):
    """Points the same total pays ``cp.later_months`` after the sale: a share
    of a slab rate's points, or a per-unit line's own later rate. 0 if none."""
    if cp.held_share:
        return campaign_value(cp, total) / (1 - cp.held_share) * cp.held_share
    if (cp.benefit_type == CampaignProduct.BENEFIT_UNIT and cp.later_points_per_unit
            and cp.later_months and cp.unit_amount):
        return Decimal(total or 0) / cp.unit_amount * cp.later_points_per_unit
    return Decimal("0")


def _rank(board, mine):
    """Place on the campaign by amount sold — the figure the slabs read.
    Unnamed on purpose: an employee sees where they stand, not who is where."""
    sold = [r["sold"] for r in board if r["sold"]]
    above = [s for s in sold if s > mine]
    return {"rank": len(above) + 1 if mine else None, "field": len(sold),
            "gap_up": min(above) - mine if above else Decimal("0")}


def live_challenges(emp, today):
    """One row per (live campaign, product), soonest-ending first."""
    from .targets import weekdays_left

    out = []
    camps = (
        Campaign.objects.filter(is_active=True, start_date__lte=today, end_date__gte=today)
        .prefetch_related("products__slabs", "products__product_ref")
        .order_by("end_date")
    )
    for camp in camps:
        for cp in camp.products.all():
            # Everyone's figures in one grouped query: this person's row, and
            # the rank, without a query per colleague.
            board = list(
                Sale.objects.filter(cp.sales_q(), date__range=[camp.start_date, camp.end_date])
                .order_by().values("employee_id")
                .annotate(
                    sold=Sum("amount", filter=Q(status=Sale.STATUS_APPROVED)),
                    earned=Sum("points", filter=Q(status=Sale.STATUS_APPROVED)),
                    pending=Sum("points", filter=Q(status=Sale.STATUS_PENDING)),
                )
            )
            agg = next((r for r in board if r["employee_id"] == emp.pk), {})
            cumulative = agg.get("sold") or Decimal("0")
            row = {
                "cp": cp,
                "cp_id": cp.pk,
                "campaign_id": camp.id,
                "campaign": camp.name,
                "description": camp.description,
                "end_date": camp.end_date,
                "days_left": (camp.end_date - today).days,
                "product": cp.product_ref.name,
                "benefit_type": cp.benefit_type,
                "unit_amount": cp.unit_amount or Decimal("0"),
                "points_per_unit": cp.points_per_unit or Decimal("0"),
                "cumulative": cumulative,
                "earned_points": agg.get("earned") or Decimal("0"),
                "pending_points": agg.get("pending") or Decimal("0"),
                "ends_at": f"{camp.end_date.isoformat()}T23:59:59",
                "slabs": [],
                **_rank(board, cumulative),
            }
            if cp.benefit_type in (CampaignProduct.BENEFIT_RATE, CampaignProduct.BENEFIT_TARGET):
                row.update(_slab_progress(cp, cumulative))
                if row["next_threshold"] is not None:
                    row["worth_next"] = (campaign_value(cp, row["next_threshold"])
                                         - campaign_value(cp, cumulative))
                    row["per_day"] = row["amount_to_next"] / weekdays_left(today, camp.end_date)
            out.append(row)
    return out


def _slab_progress(cp, cumulative):
    """Target payout and slab rate both climb one ladder of ₹ thresholds."""
    slabs = sorted(cp.slabs.all(), key=lambda s: s.threshold)
    reached = [s for s in slabs if cumulative >= s.threshold]
    current = reached[-1] if reached else None
    nxt = next((s for s in slabs if cumulative < s.threshold), None)
    return {
        "current_payout": current.payout if current else Decimal("0"),
        "next_threshold": nxt.threshold if nxt else None,
        "next_payout": nxt.payout if nxt else None,
        "amount_to_next": nxt.threshold - cumulative if nxt else Decimal("0"),
        "progress": min(cumulative / nxt.threshold * 100, Decimal("100")) if nxt else Decimal("100"),
        "top_reached": nxt is None,
        "max_payout": slabs[-1].payout if slabs else Decimal("0"),
        "slabs": [
            {
                "label": s.label,
                "from": s.threshold,
                # ponytail: assumes whole-rupee thresholds (₹50,001 → "up to ₹50,000")
                "to": slabs[i + 1].threshold - 1 if i + 1 < len(slabs) else None,
                "payout": s.payout,
                "current": s is current,
            }
            for i, s in enumerate(slabs)
        ],
    }


def status(camp, today):
    """draft / live / upcoming / ended / off.

    Switched off and not yet over is a **draft**: it pays nothing, employees
    see nothing, and reaching its start date changes neither — only an admin
    switching it on does. Off once its window has passed is history."""
    if not camp.is_active:
        return "draft" if camp.end_date >= today else "off"
    if camp.start_date > today:
        return "upcoming"
    if camp.end_date < today:
        return "ended"
    return "live"


def rank_of(cp, total):
    """The slab label a window total sits on ("सुभेदार (Subhedar)"), or ""."""
    slab = next((s for s in sorted(cp.slabs.all(), key=lambda s: s.threshold, reverse=True)
                 if Decimal(total or 0) >= s.threshold), None)
    return slab.label if slab else ""


def priced(camp, start):
    """What the campaign pays on its approved sales dated ``start`` → its end,
    per person — and what those sales carry today. Read only: nothing is saved,
    so the Preview can be run as often as anyone likes.

    {employee_id: {"employee", "now", "campaign", "lines": {cp_id: {...}}}}"""
    out = {}
    for cp in camp.products.all():
        rows = (Sale.objects.filter(cp.sales_q(), status=Sale.STATUS_APPROVED,
                                    date__range=[start, camp.end_date])
                .order_by().values("employee_id")
                .annotate(total=Sum("amount"), now=Sum("points"), n=Count("id")))
        for r in rows:
            p = out.setdefault(r["employee_id"], {"lines": {}, "now": Decimal("0"), "campaign": Decimal("0")})
            # A regular line leaves its sales on the regular rule: what they
            # carry now is what they carry with the campaign live.
            pts = campaign_value(cp, r["total"]) if cp.pays else r["now"]
            p["lines"][cp.pk] = {"total": r["total"], "sales": r["n"], "now": r["now"],
                                 "points": pts, "rank": rank_of(cp, r["total"])}
            p["now"] += r["now"]
            p["campaign"] += pts
    people = Employee.objects.select_related("user").in_bulk(out)
    for emp_id, p in out.items():
        p["employee"] = people.get(emp_id)
    return out


def window_sales(camp, start, end):
    """Approved and pending sales dated start–end of the products the campaign
    prices — what switching it on or off re-prices."""
    q = Q()
    for cp in camp.products.all():
        if cp.pays:  # a regular line's sales stay on the regular rule either way
            q |= cp.sales_q()
    if not q:
        return Sale.objects.none()
    return Sale.objects.filter(q, date__range=[start, end]).exclude(status=Sale.STATUS_REJECTED)


def reprice(camp, start, end):
    """Re-run points on every sale of the campaign's products dated
    ``start``–``end``, after it is switched on or off or its dates move, so no
    sale is left on the other side's rate — or paid by both.

    Newest first, approved before pending. The slab engine pays each sale the
    window's value less what the *other* sales already carry, so this order
    leaves every earlier sale's points exactly as they were (a payout already
    made is never rewritten) and the newest sale takes the difference. Pending
    sales go last so their estimate is read off the settled total. Returns the
    number of sales re-priced."""
    sales = window_sales(camp, start, end).select_related("product_ref", "employee")
    n = 0
    for status_ in (Sale.STATUS_APPROVED, Sale.STATUS_PENDING):
        for sale in sales.filter(status=status_).order_by("-date", "-id"):
            sale.save()
            n += 1
    return n


def _tally():
    return {"sales": 0, "sold": Decimal("0"), "earned": Decimal("0"),
            "pending_sales": 0, "pending": Decimal("0")}


def _add(into, row):
    for k in ("sales", "sold", "earned", "pending_sales", "pending"):
        into[k] += row[k] or 0


def scoreboard(campaigns, today):
    """What each campaign booked and paid: totals, one line per product, and
    every person on it ranked by points earned.

    Keyed on ``Sale.campaign`` — the campaign that priced the sale — so it is
    exactly what the campaign paid. A sale outside the window, after it was
    switched off, or rejected carries no campaign and is not counted. One
    grouped query for every campaign on the page, however long the history.
    """
    boards = {}
    for camp in campaigns:
        total_days = (camp.end_date - camp.start_date).days + 1
        boards[camp.pk] = {
            "campaign": camp,
            "status": status(camp, today),
            "days": total_days,
            "day": min(max((today - camp.start_date).days + 1, 0), total_days),
            "days_left": (camp.end_date - today).days,
            "lines": {cp.pk: {"product": cp.product_ref.name, "cp": cp, **_tally()}
                      for cp in camp.products.all()},
            "staff": {},
            **_tally(),
        }

    approved, pending = Q(status=Sale.STATUS_APPROVED), Q(status=Sale.STATUS_PENDING)
    rows = (
        Sale.objects.filter(campaign_id__in=boards).order_by()
        .values("campaign_id", "employee_id", "product_ref_id", "product_ref__parent_id",
                "product_ref__name", "product_ref__parent__name")
        .annotate(
            sales=Count("id", filter=approved), sold=Sum("amount", filter=approved),
            earned=Sum("points", filter=approved),
            pending_sales=Count("id", filter=pending), pending=Sum("points", filter=pending),
        )
    )
    for r in rows:
        b = boards[r["campaign_id"]]
        cps = {cp.product_ref_id: cp for cp in b["campaign"].products.all()}
        # Exact product first, then its category — the order the sale was priced in.
        cp = cps.get(r["product_ref_id"]) or cps.get(r["product_ref__parent_id"])
        if cp:
            key = cp.pk
        else:  # the product was taken off the campaign after it paid these
            key = r["product_ref__parent__name"] or r["product_ref__name"] or "Other"
            b["lines"].setdefault(key, {"product": key, "cp": None, **_tally()})
        _add(b, r)
        _add(b["lines"][key], r)
        person = b["staff"].setdefault(r["employee_id"], {"by_line": {}, **_tally()})
        _add(person, r)
        person["by_line"][key] = person["by_line"].get(key, Decimal("0")) + (r["sold"] or 0)

    # A regular line prices nothing, so no sale names the campaign: read its
    # product's sales in the window instead — the points they carry are the
    # regular rule's, which is what the campaign shows for it.
    for b in boards.values():
        camp = b["campaign"]
        for cp in (cp for cp in camp.products.all() if not cp.pays):
            rows = (Sale.objects.filter(cp.sales_q(), campaign__isnull=True,
                                        date__range=[camp.start_date, camp.end_date])
                    .order_by().values("employee_id")
                    .annotate(sales=Count("id", filter=approved), sold=Sum("amount", filter=approved),
                              earned=Sum("points", filter=approved),
                              pending_sales=Count("id", filter=pending), pending=Sum("points", filter=pending)))
            for r in rows:
                _add(b, r)
                _add(b["lines"][cp.pk], r)
                person = b["staff"].setdefault(r["employee_id"], {"by_line": {}, **_tally()})
                _add(person, r)
                person["by_line"][cp.pk] = person["by_line"].get(cp.pk, Decimal("0")) + (r["sold"] or 0)

    from .campaign_board import new_accounts  # it imports this module
    for b in boards.values():
        camp = b["campaign"]
        if not (camp.account_points and camp.is_active):
            continue
        # Counted on its own line only: the SIP behind it is already in the sales.
        line = b["lines"]["accounts"] = {"product": "New accounts", "cp": None, **_tally(),
                                         "note": f"{camp.account_points:.0f} pts per new client with a SIP"}
        for a in new_accounts(camp)[0]:
            person = b["staff"].setdefault(a["employee_id"], {"by_line": {}, **_tally()})
            line["sales"] += 1
            for tally in (line, b, person):
                tally["earned"] += a["points"]

    people = Employee.objects.select_related("user").in_bulk(
        {e for b in boards.values() for e in b["staff"]})
    out = []
    for b in boards.values():
        staff = []
        for emp_id, p in b["staff"].items():
            p["employee"] = people.get(emp_id)
            p["standings"] = [
                _standing(line["cp"], p["by_line"].get(key, Decimal("0")))
                for key, line in b["lines"].items()
                if line["cp"] and line["cp"].benefit_type in (CampaignProduct.BENEFIT_RATE,
                                                              CampaignProduct.BENEFIT_TARGET)
            ]
            staff.append(p)
        staff.sort(key=lambda p: (p["earned"], p["sold"]), reverse=True)
        b["staff"] = staff
        b["lines"] = list(b["lines"].values())
        out.append(b)
    return out


def _standing(cp, sold):
    """Where one person stands on a slab line, read the way the dashboard card reads it."""
    prog = _slab_progress(cp, sold)
    return {
        "product": cp.product_ref.name,
        "rate": cp.benefit_type == CampaignProduct.BENEFIT_RATE,
        "unit_amount": cp.unit_amount,
        "sold": sold,
        "current": next((s for s in prog["slabs"] if s["current"]), None),
        "amount_to_next": prog["amount_to_next"],
        "next_payout": prog["next_payout"],
        "top": prog["top_reached"],
    }
