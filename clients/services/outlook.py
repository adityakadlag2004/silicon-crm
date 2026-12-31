"""What an employee can still earn, read off the live incentive structure.

The employee dashboard's game layer: the next reward on every ladder they
are on, what reaching it pays, by when and how much a day that needs; a
what-if dial; their selling streak, best month and the trophies unlocked.

Every point is priced by the code that pays a sale — ``incentives.project``
and ``next_rung`` for the regular rules, ``campaigns.campaign_value`` for a
live campaign — so the dashboard can never promise more than payroll will
honour. There are no invented rewards: a trophy is a slab, band or line the
person really reached. Nothing is stored.
"""
from calendar import monthrange
from datetime import date, timedelta
from decimal import Decimal

from django.db.models import Q, Sum
from django.db.models.functions import TruncMonth

from ..models import CampaignProduct, IncentiveRule, Sale
from ..models.sales import _ANNUAL_SLICE
from ..templatetags.custom_filters import inr
from . import incentives as inc
from .campaigns import campaign_value
from .targets import weekdays_left

ZERO = Decimal("0")
DIAL_STOPS = (10000, 25000, 50000, 100000, 200000, 500000)   # ₹, plus each next rung


def _is_health(rule):
    return bool(rule.product_ref and rule.product_ref.is_health)


def _name(rule):
    return rule.product_ref.name if rule.product_ref else rule.product


def rule_volumes(rules, emp, today):
    """Each rule's current-period volume for one person, in one query — the
    figure ``incentives.period_totals`` reads a rule at a time (Health: Fresh
    only, one year of a multiyear premium)."""
    aggs = {}
    for r in rules:
        start, end = inc.period_bounds(r, today)
        q = inc.rule_sales_q(r) & Q(date__gte=start, date__lte=end)
        aggs[f"v{r.pk}"] = (Sum(_ANNUAL_SLICE, filter=q & ~Q(policy_type="port")) if _is_health(r)
                            else Sum("amount", filter=q))
    got = (Sale.objects.filter(employee=emp, status=Sale.STATUS_APPROVED).aggregate(**aggs)
           if aggs else {})
    return {r.pk: got.get(f"v{r.pk}") or ZERO for r in rules}


def _lands(rule, volume):
    """Which band/rung a period total sits on, in words."""
    if not rule.slabs.all():
        return ""
    if rule.slab_mode == IncentiveRule.MODE_RATE:
        return f"{inc._pct(inc.rate_for_volume(rule, volume))}% band"
    level = next((s for s in inc._slabs(rule, reverse=True) if volume >= s.threshold), None)
    return f"₹{inr(level.threshold)} rung" if level else ""


def _rule_move(rule, volume, today):
    """The next rung on a regular rule, priced by project()."""
    nxt = inc.next_rung(rule, volume)
    if not nxt:
        return None
    start, end = inc.period_bounds(rule, today)
    slab = nxt["slab"]
    proj = inc.project(rule, volume, nxt["gap"])
    cur = next((s for s in inc._slabs(rule, reverse=True) if volume >= s.threshold), None)
    lo = cur.threshold if cur else ZERO
    if rule.slab_mode == IncentiveRule.MODE_RATE:
        title = f"{inc._pct(slab.payout)}% band"
        note = (f"Lifts your whole month from {inc._pct(inc.rate_for_volume(rule, volume))}% "
                f"to {inc._pct(slab.payout)}% — on what you've already sold too.")
    else:
        title = f"₹{inr(slab.threshold)} rung"
        if rule.slab_period == IncentiveRule.PERIOD_FY:
            note = (f"The year's prize climbs to ₹{inr(slab.payout)} — paid after "
                    f"{end:%d %b %Y}, when the year closes.")
        else:
            note = f"Releases a ₹{inr(proj['bonus'])} bonus."
    return {
        "kind": "band" if rule.slab_mode == IncentiveRule.MODE_RATE else "ladder",
        "product": _name(rule), "title": title, "note": note,
        "gap": nxt["gap"], "worth": proj["added"], "deadline": end,
        "progress": (volume - lo) / (slab.threshold - lo) * 100 if slab.threshold > lo else ZERO,
    }


def _campaign_move(ch):
    if ch["benefit_type"] == CampaignProduct.BENEFIT_UNIT or ch.get("next_threshold") is None:
        return None
    lo = next((s["from"] for s in ch["slabs"] if s["current"]), ZERO)
    nxt = next(s for s in ch["slabs"] if s["from"] == ch["next_threshold"])
    title = nxt["label"] or f"₹{inr(nxt['from'])} slab"
    return {
        "kind": "campaign", "product": ch["product"], "title": f"{ch['campaign']} · {title}",
        "note": ("Campaign slab rate — the slab you reach pays on your whole total."
                 if ch["benefit_type"] == CampaignProduct.BENEFIT_RATE else "Campaign target payout."),
        "gap": ch["amount_to_next"], "worth": ch["worth_next"], "deadline": ch["end_date"],
        "progress": (ch["cumulative"] - lo) / (ch["next_threshold"] - lo) * 100
        if ch["next_threshold"] > lo else ZERO,
    }


def _stops(volume, thresholds):
    """The dial's stops: round amounts plus the gap to each next rung."""
    gaps = [t - volume for t in thresholds if t > volume][:3]
    return sorted({Decimal(a) for a in DIAL_STOPS} | set(gaps))[:9]


def _dial(rules, volumes, covered, challenges):
    lines = []
    for ch in challenges:
        cp, cum = ch["cp"], ch["cumulative"]
        now = campaign_value(cp, cum)
        slabs = sorted(cp.slabs.all(), key=lambda s: s.threshold)
        steps = []
        for a in _stops(cum, [s.threshold for s in slabs]):
            total = cum + a
            on = next((s for s in reversed(slabs) if total >= s.threshold), None)
            steps.append({"amount": float(a), "add": float(campaign_value(cp, total) - now),
                          "lands": (on.label or f"₹{inr(on.threshold)} slab") if on else ""})
        lines.append({"label": f"{ch['product']} · {ch['campaign']}", "steps": steps})
    for r in rules:
        if r.product_ref_id in covered:
            continue
        vol = volumes[r.pk]
        steps = [{"amount": float(a), "add": float(inc.project(r, vol, a)["added"]),
                  "lands": _lands(r, vol + a)}
                 for a in _stops(vol, [s.threshold for s in inc._slabs(r)])]
        label = _name(r) + (" (fresh premium)" if _is_health(r) else "")
        lines.append({"label": label, "steps": steps, "per_lakh": inc.project(r, vol, 100000)["added"]})
    # Campaigns first, then whatever ₹1 lakh pays most — the dial opens on
    # the product worth selling, not the first in the alphabet.
    n = len(challenges)
    lines[n:] = sorted(lines[n:], key=lambda l: l.pop("per_lakh"), reverse=True)
    return lines


def streak(emp, today):
    """Weeks in a row with a sale logged (approved or awaiting approval). The
    current week counts once it has one; until then the streak is at stake."""
    days = (Sale.objects.filter(employee=emp, date__gte=today - timedelta(weeks=52), date__lte=today)
            .exclude(status=Sale.STATUS_REJECTED).values_list("date", flat=True).distinct())
    weeks = {d - timedelta(days=d.weekday()) for d in days}
    wk = today - timedelta(days=today.weekday())
    alive = wk in weeks
    if not alive:
        wk -= timedelta(weeks=1)
    n = 0
    while wk in weeks:
        n += 1
        wk -= timedelta(weeks=1)
    return {"weeks": n, "this_week": alive}


def personal_best(emp, today):
    """The best of the last twelve full months by points from selling."""
    first = today.replace(day=1)
    rows = (Sale.objects.filter(employee=emp, status=Sale.STATUS_APPROVED,
                                date__gte=(first - timedelta(days=365)).replace(day=1), date__lt=first)
            .annotate(m=TruncMonth("date")).order_by().values("m").annotate(p=Sum("points")))
    best = max(rows, key=lambda r: r["p"] or ZERO, default=None)
    return {"month": best["m"], "points": best["p"]} if best and best["p"] else None


def outlook(emp, today, challenges, *, earned, sales_points, pending, salary,
            attainment, elapsed_wd, working_days):
    rules = list(IncentiveRule.objects.filter(active=True)
                 .select_related("product_ref").prefetch_related("slabs").order_by("product"))
    volumes = rule_volumes(rules, emp, today)
    # A "regular incentive" line leaves its product on the rule, so only the
    # lines that price their sales are campaign moves.
    challenges = [ch for ch in challenges if ch["cp"].pays]
    # A live campaign replaces the rule for its product, so that rule's next
    # band is not on offer while the campaign runs.
    covered = {ch["cp"].product_ref_id for ch in challenges}

    moves = [m for m in (_campaign_move(ch) for ch in challenges) if m]
    moves += [m for m in (_rule_move(r, volumes[r.pk], today) for r in rules
                          if r.product_ref_id not in covered and r.slabs.all()) if m]
    # Most points per rupee first: the move that pays best for the effort.
    moves.sort(key=lambda m: m["worth"] / m["gap"] if m["gap"] else ZERO, reverse=True)
    # The pace aims at this month even when the rung counts till March: a
    # year-long ladder spread over 160 working days reads as "₹61 a day",
    # which is not a mission anyone acts on.
    month_end = date(today.year, today.month, monthrange(today.year, today.month)[1])
    for m in moves:
        m["aim"] = min(m["deadline"], month_end)
        m["per_day"] = m["gap"] / weekdays_left(today, m["aim"])

    # How a campaign compares with what the same sale earns normally.
    by_product = {r.product_ref_id: r for r in rules if r.product_ref_id}
    for ch in challenges:
        rule, cp = by_product.get(ch["cp"].product_ref_id), ch["cp"]
        unit = cp.unit_amount or ZERO
        if rule is None or not unit:
            continue
        per_rupee = ((cp.points_per_unit or ZERO) if cp.benefit_type == CampaignProduct.BENEFIT_UNIT
                     else ch.get("current_payout") or ZERO) / unit
        normal = inc.rate_for_volume(rule, volumes[rule.pk]) / Decimal("100")
        if normal and per_rupee / normal >= Decimal("1.5"):
            ch["boost"] = per_rupee / normal

    trophies = []
    month = f"{today:%Y%m}"
    for ch in challenges:
        cur = next((s for s in ch["slabs"] if s["current"]), None)
        if cur and cur["from"] > 0:
            trophies.append({"key": f"c{ch['cp_id']}-{cur['from']:.0f}",
                             "label": f"{ch['product']}: {cur['label'] or '₹' + inr(cur['from']) + ' slab'}"})
    for r in rules:
        if r.product_ref_id in covered:
            continue
        on = next((s for s in inc._slabs(r, reverse=True) if volumes[r.pk] >= s.threshold), None)
        if on and on.threshold > 0:
            start, _end = inc.period_bounds(r, today)
            trophies.append({"key": f"r{r.pk}-{start:%Y%m}-{on.threshold:.0f}",
                             "label": f"{_name(r)}: {_lands(r, volumes[r.pk])}"})
    if salary and earned >= salary:
        trophies.append({"key": f"s{month}", "label": "Salary line crossed"})
    best = personal_best(emp, today)
    if best and sales_points > best["points"]:
        trophies.append({"key": f"b{month}", "label": "New personal best"})
    if attainment >= 100:
        trophies.append({"key": f"t{month}", "label": "Monthly target met"})

    ladders = []
    for r in rules:
        if r.slab_mode == IncentiveRule.MODE_BONUS and r.slab_period == IncentiveRule.PERIOD_FY and r.slabs.all():
            _start, end = inc.period_bounds(r, today)
            prize = inc.bonus_released_for(r, volumes[r.pk])
            if prize:   # before the first rung, the next-moves card says how to get one
                ladders.append({"product": _name(r), "volume": volumes[r.pk],
                                "prize": prize, "payable_after": end})

    # ponytail: straight-line pace on points; band re-rating makes the real
    # month a little better than this once a band is crossed.
    pace = earned / elapsed_wd * working_days if elapsed_wd and elapsed_wd < working_days else None
    return {
        "moves": moves,
        "best_move": moves[0] if moves else None,
        "on_table": sum((m["worth"] for m in moves), ZERO),
        "dial": _dial(rules, volumes, covered, challenges),
        "pace": pace,
        "pending": pending,
        "earned": earned,
        "salary": salary,
        "salary_pct": min(earned / salary * 100, Decimal("100")) if salary else None,
        "to_salary": max(salary - earned, ZERO) if salary else ZERO,
        "streak": streak(emp, today),
        "best": best,
        "sales_points": sales_points,
        "trophies": trophies,
        "ladders": ladders,
        "future": inc.future_points(emp)["total"],
        "days_left": max(working_days - elapsed_wd, 0),
    }
