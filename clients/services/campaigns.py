"""What each live campaign means for one employee: its slabs and where they
stand on them. The web dashboard and the app home both read this, so the
two can never show different slabs or a different total."""
from decimal import Decimal

from django.db.models import Q, Sum

from ..models import Campaign, CampaignProduct, Sale


def live_challenges(emp, today):
    """One row per (live campaign, product), soonest-ending first."""
    out = []
    camps = (
        Campaign.objects.filter(is_active=True, start_date__lte=today, end_date__gte=today)
        .prefetch_related("products__slabs", "products__product_ref")
        .order_by("end_date")
    )
    for camp in camps:
        for cp in camp.products.all():
            agg = Sale.objects.filter(
                employee=emp, product_ref=cp.product_ref,
                date__range=[camp.start_date, camp.end_date],
            ).aggregate(
                sold=Sum("amount", filter=Q(status=Sale.STATUS_APPROVED)),
                earned=Sum("points", filter=Q(status=Sale.STATUS_APPROVED)),
                pending=Sum("points", filter=Q(status=Sale.STATUS_PENDING)),
            )
            cumulative = agg["sold"] or Decimal("0")
            row = {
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
                "earned_points": agg["earned"] or Decimal("0"),
                "pending_points": agg["pending"] or Decimal("0"),
                "slabs": [],
            }
            if cp.benefit_type != CampaignProduct.BENEFIT_UNIT:
                row.update(_slab_progress(cp, cumulative))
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
