"""The campaign board: what a campaign is chasing (its CampaignTarget rows) and
where the team and each person stand on it — the traction cards, the
leaderboard, the forts, the new accounts and the later COB part.

Read only, and one grouped query per metric however long the campaign runs:
the rows are per (person, day) and everything else is summed in Python.

The rules of counting live here and nowhere else:
- SIP / COB / Health / Life are APPROVED sales of that product (sub-products
  roll up) dated inside the campaign window. Health counts Fresh only, one year
  of a multiyear premium at a time — the same volume the health ladder reads.
  Life counts ``amount``, the first instalment collected, as every report does.
- A **new account** is a client created inside the window that has an approved
  **SIP** (owner's call 2027-01-02): a client opened for a health or life policy
  alone is not one, and a client from before the window is old whatever they
  buy. It counts in the month of its first SIP and is credited to whoever sold
  it. A client whose PAN is already on an older client is a duplicate. Created
  with no SIP yet = pending. It pays ``Campaign.account_points``, all at once.
- AUM and the Live SIP book have no feed: their figure is typed in on the row.

**Points: everything earned in the window shows, not only the campaign's
lines** (owner's call 2026-12-31). A product with a campaign line shows what
the line pays; a product without one — Health and Life in JFM — keeps its
regular incentive unchanged, and the board shows the points those sales
actually carry. The Life FY prize is paid after the year closes and is not a
sale's points, so it is not in the figure.

**Now and later are the same points, split by time** (owner's call 2027-01-02):
SIP pays half with the sale and half after 6 months, COB its later part after
12. Each horizon has its own column (``later_horizons``) beside the points paid
now (``points_total``), and they add up to ``campaign_total`` — the figure ranks,
leaders and nudges read. ``due`` says which month each later part is paid in.

**Slabs: each product shows the slab it has reached** (owner's call
2026-12-31, display only). SIP reads the campaign's own ranks; a product the
campaign leaves on its regular incentive reads that rule's own slabs, exactly
as they are — Health's monthly bands on this month's Fresh volume, Life's
April–March rungs (with the prize that rung stands at, paid after March). COB
has no slabs anywhere, so it shows none.
"""
from collections import defaultdict
from datetime import date
from decimal import Decimal

from django.db.models import Exists, OuterRef, Q, Subquery, Sum

from ..models import CampaignTarget, Client, Employee, IncentiveRule, Sale
from ..models.sales import _ANNUAL_SLICE
from ..templatetags.custom_filters import inr
from . import campaigns as campaign_svc
from . import incentives
from .tasks import _add_months

ZERO = Decimal("0")
SALES_METRICS = ("sip", "cob", "health", "life")
POINT_LABELS = {"sip": "SIP", "cob": "COB", "health": "Health", "life": "Life",
                "accounts": "New accounts"}
# What a metric with no CampaignProduct line says about money.
DISPLAY_ONLY = {"aum": "Display only", "live_sip": "Display only — SIP pays through its own line"}


def participants():
    """Everyone takes part (owner's call 2026-12-28) — every active employee
    except the admins, who run the campaign rather than sell in it."""
    return list(Employee.objects.filter(active=True).exclude(role=Employee.Role.ADMIN)
                .select_related("user").order_by("user__first_name", "user__username"))


def months_in(camp):
    """The calendar months the window touches (Jan–Mar = 3)."""
    s, e = camp.start_date, camp.end_date
    return (e.year - s.year) * 12 + e.month - s.month + 1


def _month_of(camp, today):
    """The month being played: today's, held inside the window."""
    d = min(max(today, camp.start_date), camp.end_date)
    return date(d.year, d.month, 1)


def _product_q(code):
    return Q(product_ref__code=code) | Q(product_ref__parent__code=code)


def _sales_daily(camp, metric):
    """({employee_id: [(date, volume), ...]}, {employee_id: points carried})
    for a sales metric over the window."""
    qs = Sale.objects.filter(_product_q(CampaignTarget.PRODUCT_CODES[metric]), status=Sale.STATUS_APPROVED,
                             date__range=[camp.start_date, camp.end_date])
    volume = Sum("amount")
    if metric == "health":
        qs, volume = qs.exclude(policy_type=Sale.POLICY_TYPE_PORT), Sum(_ANNUAL_SLICE)
    out, points = defaultdict(list), defaultdict(lambda: ZERO)
    for r in qs.order_by().values("employee_id", "date").annotate(v=volume, p=Sum("points")):
        out[r["employee_id"]].append((r["date"], r["v"] or ZERO))
        points[r["employee_id"]] += r["p"] or ZERO
    return out, points


def _campaign_clients(camp):
    """Clients created in the window (duplicates of an older client out), each
    with its first approved SIP."""
    first = (Sale.objects.filter(_product_q("SIP"), client=OuterRef("pk"), status=Sale.STATUS_APPROVED)
             .order_by("date", "id"))
    older_pan = (Client.objects.filter(pan__iexact=OuterRef("pan"), created_at__lt=OuterRef("created_at"))
                 .exclude(pan="").exclude(pan__isnull=True))
    older_phone = (Client.objects.filter(phone=OuterRef("phone"), created_at__lt=OuterRef("created_at"))
                   .exclude(phone="").exclude(phone__isnull=True))
    return (Client.objects.filter(created_at__date__range=[camp.start_date, camp.end_date])
            .annotate(dup=Exists(older_pan), same_phone=Exists(older_phone),
                      first_on=Subquery(first.values("date")[:1]), first_by=Subquery(first.values("employee_id")[:1]),
                      first_sale=Subquery(first.values("pk")[:1]))
            .filter(dup=False).select_related("mapped_to__user").order_by("created_at"))


def _accounts(camp, clients):
    sales = Sale.objects.select_related("client", "employee__user").in_bulk([c.first_sale for c in clients])
    return [{"client": c, "sale": sales[c.first_sale], "employee_id": c.first_by, "on": c.first_on,
             "points": camp.account_points or ZERO} for c in clients]


def new_accounts(camp):
    """(active, pending): clients created in the window, with and without an
    approved SIP. Active rows are {"client", "sale", "employee_id", "on", "points"}."""
    clients = list(_campaign_clients(camp))
    active = [c for c in clients if c.first_on and camp.start_date <= c.first_on <= camp.end_date]
    return _accounts(camp, active), [c for c in clients if c.first_on is None]


def account_credits(employee, start, end):
    """New accounts that pay, with the first SIP dated in [start, end], for one
    person or (None) everyone. Read live and never stored: an account can't be
    paid twice, and it goes if its SIP is rejected or deleted. ``incentives``
    adds these to every "what I earned" total."""
    from ..models import Campaign
    out = []
    for camp in Campaign.objects.filter(is_active=True, account_points__gt=0,
                                        start_date__lte=end, end_date__gte=start):
        clients = _campaign_clients(camp).filter(
            first_on__range=[max(start, camp.start_date), min(end, camp.end_date)])
        if employee is not None:
            clients = clients.filter(first_by=employee.pk)
        out += _accounts(camp, list(clients))
    return out


def _has_later(cp):
    """Does this line pay a further part some months after the sale?"""
    return bool(cp and cp.unit_amount and cp.split_note)


def _upto(rows, until):
    return sum((v for d, v in rows if d <= until), ZERO)


def _in_month(rows, month):
    return sum((v for d, v in rows if (d.year, d.month) == (month.year, month.month)), ZERO)


def _fort(t, rows, today):
    """One checkpoint for one person: won / missed / open, with progress."""
    total = _upto(rows, t.by_date)
    value = t.value or ZERO
    state = "won" if value and total >= value else ("missed" if today > t.by_date else "open")
    return {"pk": t.pk, "label": t.label, "metric": t.metric, "by_date": t.by_date, "total": total, "value": value,
            "state": state, "progress": min(total / value * 100, Decimal("100")) if value else Decimal("0")}


def board(camp, today):
    """Everything the board page and the dashboard card show, in one pass."""
    targets = list(camp.targets.all())
    # Lines that price their sales. A "regular incentive" line is left out on
    # purpose: its product reads exactly as a product with no line — regular
    # points, the regular rule's own slabs, "Regular incentive — unchanged".
    lines = {cp.product_ref.code: cp for cp in camp.products.select_related("product_ref").prefetch_related("slabs")
             if cp.pays}
    people = participants()
    month = _month_of(camp, today)
    n_months, n_people = months_in(camp), len(people)

    daily, carried = {}, {}
    for m in SALES_METRICS:
        daily[m], carried[m] = _sales_daily(camp, m)
    # Products the regular incentive still pays while the campaign runs.
    rules = {r.product_ref.code: r for r in IncentiveRule.objects.filter(active=True, product_ref__isnull=False)
             .select_related("product_ref").prefetch_related("slabs")}
    ruled = set(rules)
    standing = _regular_standing(rules, lines, month)
    active, pending = new_accounts(camp)
    acc = defaultdict(list)
    for a in active:
        acc[a["employee_id"]].append((a["on"], Decimal("1")))
    daily["accounts"] = acc
    account_rate = camp.account_points or ZERO
    metrics = SALES_METRICS + (("accounts",) if account_rate else ())

    def incentive(metric):
        code = CampaignTarget.PRODUCT_CODES.get(metric)
        if metric in DISPLAY_ONLY:
            return DISPLAY_ONLY[metric]
        if metric == "accounts" and account_rate:
            return f"{inr(account_rate)} pts per new client with a SIP"
        cp = lines.get(code)
        if cp is None:
            return "Regular incentive — unchanged" if code in ruled else "Incentive: to be announced"
        if cp.benefit_type == cp.BENEFIT_RATE:
            text = "Rank rate on the whole campaign total"
            return text + (f" — {cp.split_note}" if _has_later(cp) else "")
        rate = cp.split_note if _has_later(cp) else f"{float(cp.points_per_unit or 0):g}"
        return f"Pts per ₹{inr(cp.unit_amount)}: {rate}"

    # Headline targets → traction cards, team-wide and per person.
    cards = []
    for t in (t for t in targets if not t.by_date):
        rows = daily.get(t.metric, {})
        everyone = [r for rs in rows.values() for r in rs]
        scale = n_people if t.per == "employee" else 1
        card = {"target": t, "metric": t.metric, "label": t.label or t.get_metric_display(),
                "count": t.metric == "accounts", "incentive": incentive(t.metric), "per": t.per,
                "typed": t.metric in CampaignTarget.TYPED, "month": month, "monthly": t.period == "month"}
        if card["typed"]:
            card.update(achieved=t.actual_value, goal=t.value, base=t.base_value, on=t.actual_on)
            if t.actual_value is not None and t.value and t.base_value is not None and t.value != t.base_value:
                card["pct"] = (t.actual_value - t.base_value) / (t.value - t.base_value) * 100
        else:
            card["achieved"] = _upto(everyone, camp.end_date)
            card["goal"] = t.value * scale * (n_months if card["monthly"] else 1) if t.value else None
            if card["monthly"]:
                card["month_achieved"] = _in_month(everyone, month)
                card["month_goal"] = t.value * scale if t.value else None
            if card["goal"]:
                card["pct"] = card["achieved"] / card["goal"] * 100
        cards.append(card)

    # One row per participant: their totals, their forts, their own targets.
    forts = [t for t in targets if t.by_date]
    sip_cp = lines.get("SIP")
    horizons = sorted({cp.later_months for code, cp in lines.items()
                       if code in CampaignTarget.PRODUCT_CODES.values() and _has_later(cp)})
    standings = []
    for emp in people:
        def mine(metric):
            return daily.get(metric, {}).get(emp.pk, [])
        sip_total = _upto(mine("sip"), camp.end_date)
        cob_total = _upto(mine("cob"), camp.end_date)
        # A campaign line shows what it pays; a product without one shows the
        # points its sales carry under the regular incentive.
        totals = {m: _upto(mine(m), camp.end_date) for m in SALES_METRICS}
        points, later = {}, {}
        for m in SALES_METRICS:
            cp = lines.get(CampaignTarget.PRODUCT_CODES[m])
            points[m] = campaign_svc.campaign_value(cp, totals[m]) if cp else carried[m].get(emp.pk, ZERO)
            # One figure per horizon; None = this product has no part due then.
            later[m] = [campaign_svc.later_value(cp, totals[m]) if _has_later(cp) and cp.later_months == h else None
                        for h in horizons]
        points["accounts"] = _upto(mine("accounts"), camp.end_date) * account_rate
        later["accounts"] = [None] * len(horizons)
        row = {
            "employee": emp,
            "points": [{"key": m, "label": POINT_LABELS[m], "value": points[m], "later": later[m],
                        "total": points[m] + _sum(later[m]),
                        "slab": _slab_of(m, emp.pk, lines, standing, totals[m]) if m in totals else None}
                       for m in metrics],
            "points_total": sum(points.values(), ZERO),
            "later": [_sum(later[m][i] for m in metrics) for i in range(len(horizons))],
            "sip": sip_total,
            "sip_points": points["sip"],
            "rank": campaign_svc.rank_of(sip_cp, sip_total) if sip_cp else "",
            "cob": cob_total,
            "cob_points": points["cob"],
            "sip_later": _sum(later["sip"]),
            "cob_later": _sum(later["cob"]),
            "accounts": _upto(mine("accounts"), camp.end_date),
            "account_points": points["accounts"],
            "accounts_month": _in_month(mine("accounts"), month),
            "forts": [_fort(t, mine(t.metric), today) for t in forts],
            "mine": [],
        }
        row["campaign_total"] = row["points_total"] + _sum(row["later"])
        if sip_cp:
            prog = campaign_svc._slab_progress(sip_cp, sip_total)
            nxt = next((s for s in prog["slabs"] if s["from"] == prog["next_threshold"]), None)
            row["to_next"] = prog["amount_to_next"] if nxt else None
            row["next_rank"] = nxt["label"] if nxt else ""
        for c in cards:
            if c["typed"] or c["per"] != "employee":
                continue
            t, rs = c["target"], mine(c["metric"])
            row["mine"].append({
                "label": c["label"], "count": c["count"], "monthly": c["monthly"],
                "achieved": _upto(rs, camp.end_date),
                "goal": t.value * (n_months if c["monthly"] else 1) if t.value else None,
                "month_achieved": _in_month(rs, month), "month_goal": t.value,
            })
        standings.append(row)

    # When the later parts are paid: one figure per due month, per person.
    parts = later_parts(camp, lines.values())
    due, due_products = defaultdict(lambda: ZERO), defaultdict(set)
    for p in parts:
        m = p["due"].replace(day=1)
        due[(p["sale"].employee_id, m)] += p["points"]
        due_products[m].add(p["product"])
    due_months = [{"month": m, "products": ", ".join(sorted(due_products[m]))} for m in sorted(due_products)]
    for r in standings:
        r["due"] = [{**d, "points": due[(r["employee"].pk, d["month"])]} for d in due_months]

    team_points = [_sum(r["points"][i]["total"] for r in standings) for i in range(len(metrics))]
    team_later = [_sum(r["later"][i] for r in standings) for i in range(len(horizons))]
    return {
        "later_horizons": horizons, "due_months": due_months,
        "team": {"points": team_points, "now": _sum(r["points_total"] for r in standings),
                 "later": team_later, "total": _sum(team_points)},
        "campaign": camp, "cards": cards, "standings": standings, "month": month,
        "days_left": max((camp.end_date - today).days, 0), "participants": n_people,
        "pending_accounts": pending, "active_accounts": active, "later": parts,
        "leaders": {k: max(standings, key=lambda r: r[k], default=None)
                    for k in ("campaign_total", "sip", "cob", "accounts")},
        "points_total": sum((r["points_total"] for r in standings), ZERO),
        "point_labels": [POINT_LABELS[m] for m in metrics],
    }


def _sum(values):
    return sum((v for v in values if v is not None), ZERO)


def _regular_standing(rules, lines, month):
    """{metric: (rule, {employee_id: volume}, period start, period end)} for the
    products the campaign leaves on a regular rule that has slabs — one grouped
    query each, over that rule's own period (the month for Health's bands, the
    April–March year for Life's rungs). The volume is the rule's own: Health
    counts Fresh only, a year of a multiyear premium at a time."""
    out = {}
    for metric in SALES_METRICS:
        code = CampaignTarget.PRODUCT_CODES[metric]
        rule = rules.get(code)
        if code in lines or rule is None or not rule.slabs.all():
            continue
        start, end = incentives.period_bounds(rule, month)
        qs = Sale.objects.filter(incentives.rule_sales_q(rule), status=Sale.STATUS_APPROVED,
                                 date__range=[start, end])
        volume = Sum("amount")
        if metric == "health":
            qs, volume = qs.exclude(policy_type=Sale.POLICY_TYPE_PORT), Sum(_ANNUAL_SLICE)
        out[metric] = (rule, dict(qs.order_by().values_list("employee_id").annotate(v=volume)), start, end)
    return out


def _slab_of(metric, emp_id, lines, standing, total):
    """The slab one person has reached on one product, or None if it has no
    slabs: the campaign's rank for a campaign line, else the regular rule's."""
    cp = lines.get(CampaignTarget.PRODUCT_CODES[metric])
    if cp is not None:
        if cp.benefit_type == cp.BENEFIT_UNIT or not cp.slabs.all():
            return None
        prog = campaign_svc._slab_progress(cp, total)
        current = next((s for s in prog["slabs"] if s["current"]), None)
        nxt = next((s for s in prog["slabs"] if s["from"] == prog["next_threshold"]), None)
        return {"name": current["label"] if current else "", "next": nxt["label"] if nxt else "",
                "gap": prog["amount_to_next"] if nxt else None, "period": "campaign"}
    if metric not in standing:
        return None
    rule, volumes, start, end = standing[metric]
    vol = volumes.get(emp_id) or ZERO
    slabs = incentives._slabs(rule)
    reached = [s for s in slabs if vol >= s.threshold]
    nxt = next((s for s in slabs if s.threshold > vol), None)
    fy = rule.slab_period == rule.PERIOD_FY
    return {
        "name": (reached[-1].label or f"₹{inr(reached[-1].threshold)}+") if reached else "",
        "next": (nxt.label or f"₹{inr(nxt.threshold)}") if nxt else "",
        "gap": nxt.threshold - vol if nxt else None,
        "volume": vol,
        "period": f"FY {start:%Y}–{end:%y}" if fy else f"{start:%b}",
        # A bonus ladder's rung stands at a prize, paid once the year closes.
        "prize": incentives.bonus_released_for(rule, vol) if rule.slab_mode == rule.MODE_BONUS else None,
    }


def later_parts(camp, lines):
    """Every approved sale with a part still to fall due (JFM: half of SIP after
    6 months, COB's 0.18% after 12), soonest first. Listed for whoever pays it —
    the system credits nothing here.

    Each sale's part is what it added to the person's total, in date order, so
    the list always adds up to the later column: a sale that reaches a new slab
    carries the step-up on everything before it, as its points do."""
    out = []
    for cp in lines:
        if not _has_later(cp):
            continue
        running = defaultdict(lambda: ZERO)
        for s in (Sale.objects.filter(cp.sales_q(), status=Sale.STATUS_APPROVED,
                                      date__range=[camp.start_date, camp.end_date])
                  .select_related("employee__user", "client").order_by("date", "id")):
            before = running[s.employee_id]
            running[s.employee_id] = before + s.amount
            out.append({"sale": s, "product": cp.product_ref.name,
                        "points": (campaign_svc.later_value(cp, before + s.amount)
                                   - campaign_svc.later_value(cp, before)).quantize(Decimal("0.01")),
                        "due": _add_months(s.date, cp.later_months)})
    return sorted(out, key=lambda r: (r["due"], r["sale"].pk))


def current(today):
    """The switched-on campaign the board opens on: one running today, else the
    most recent one that has started. None if nothing is on."""
    from ..models import Campaign
    qs = Campaign.objects.filter(is_active=True, start_date__lte=today)
    return (qs.filter(end_date__gte=today).order_by("end_date").first()
            or qs.order_by("-end_date").first())
