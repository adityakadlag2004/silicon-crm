"""Target & Special Campaign views: management page + AJAX CRUD.

Mirrors the incentive-rules builder in ``sales.py``. Campaigns are time-bound,
product-wise promotions; during a campaign's window, sales of its products earn
the campaign benefit instead of the regular IncentiveRule (handled in
``Sale.compute_points``).
"""
import copy
import json
import logging
from datetime import datetime
from decimal import Decimal, InvalidOperation

logger = logging.getLogger(__name__)

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from django.utils import timezone

from .. import permissions
from ..services import campaign_board as board_svc
from ..services import campaigns as campaign_svc
from ..templatetags.custom_filters import inr
from ..models import (
    AuditLog,
    Campaign,
    CampaignProduct,
    CampaignSlab,
    CampaignTarget,
    Product,
    campaign_product_overlaps,
)

CAMPAIGN_FIELDS = ("name", "description", "start_date", "end_date", "is_active", "account_points")
LINE_FIELDS = ("benefit_type", "unit_amount", "points_per_unit", "later_points_per_unit", "later_months", "later_percent")
SLAB_FIELDS = ("label", "threshold", "payout")
TARGET_FIELDS = ("metric", "label", "value", "per", "period", "by_date", "base_value", "actual_value", "actual_on")


class CampaignTargetForm(forms.ModelForm):
    class Meta:
        model = CampaignTarget
        fields = TARGET_FIELDS


def _can_manage(request):
    """Campaigns follow the incentives right: admins, plus managers who were
    granted allow_manage_incentives (the nav has always shown them the link)."""
    return permissions.can(request.user, "manage_incentives")


def _snap(obj, fields):
    return {f: str(getattr(obj, f)) for f in fields}


def _live_guard(request, campaign):
    """A live campaign prices real sales, so it changes only on a confirmed
    request: the builder asks, then re-posts with ``confirm_live``. A draft
    edits freely. None = go ahead."""
    if not campaign.is_active:
        return None
    try:
        confirmed = json.loads(request.body or b"{}").get("confirm_live")
    except (ValueError, AttributeError):
        confirmed = False
    if confirmed:
        return None
    return JsonResponse({"error": f"'{campaign.name}' is live — this changes what the team earns "
                                  f"from now on.", "confirm_live": True}, status=409)


def _audit(request, campaign, what, before=None, after=None):
    """Every change to a campaign, its lines and its slabs is on the audit log."""
    AuditLog.objects.create(
        action="campaign.changed", actor=request.user, target_model="Campaign", target_id=campaign.pk,
        summary=f"{campaign.name}: {what}"[:255],
        details={"live": campaign.is_active, "before": before or {}, "after": after or {}},
    )


def _parse_date(value):
    if not value:
        return None
    try:
        return datetime.strptime(value.strip(), "%Y-%m-%d").date()
    except (ValueError, AttributeError):
        return None


def _dec(value):
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None


def _kpis(boards, live):
    """The strip reads the open tab's campaigns only, like the tracker's type tabs."""
    total = lambda k: sum(b[k] for b in boards)
    kpis = [
        {"label": "Live campaigns" if live else "Campaigns", "value": len(boards), "color": "#4338CA"},
        {"label": "Business", "value": f"₹{inr(total('sold'))}", "color": "#0369A1",
         "sub": f"{total('sales')} approved sale{'s' if total('sales') != 1 else ''}"},
        {"label": "Points earned", "value": inr(total("earned")), "color": "#15803D",
         "sub": "on approved sales"},
    ]
    if live:
        kpis.append({"label": "Pending approval", "value": inr(total("pending")), "color": "#B45309",
                     "sub": f"{total('pending_sales')} sale{'s' if total('pending_sales') != 1 else ''} awaiting approval"})
    return kpis


@login_required
def manage_campaigns(request):
    """Campaigns page (admin only): Live standings, History, and the Builder."""
    if not _can_manage(request):
        messages.error(request, "You do not have permission to access campaigns.")
        return redirect("clients:admin_dashboard")

    today = timezone.localdate()
    campaigns = list(
        Campaign.objects.prefetch_related("products__slabs", "products__product_ref").all()
    )
    boards = campaign_svc.scoreboard(campaigns, today)
    for b in boards:
        b["campaign"].state = b["status"]  # the builder card's chip
    live = [b for b in boards if b["status"] == "live"]
    history = sorted((b for b in boards if b["status"] in ("ended", "off")),
                     key=lambda b: b["campaign"].end_date, reverse=True)

    tabs = [("live", "Live", len(live)), ("history", "History", len(history)),
            ("builder", "Builder", len(campaigns))]
    view = request.GET.get("view")
    if view not in {t[0] for t in tabs}:
        # Nothing running → the reason to be here is to set something up.
        view = "live" if live else "builder"

    # Main products only: a campaign on a category covers its sub-products.
    product_options = Product.objects.selectable().main().filter(
        domain__in=[Product.DOMAIN_SALE, Product.DOMAIN_BOTH],
    ).in_display_order()

    return render(
        request,
        "campaigns/manage_campaigns.html",
        {
            "view": view,
            "tabs": [{"key": k, "label": label, "count": n, "active": k == view} for k, label, n in tabs],
            "live": live,
            "history": history,
            "campaigns": campaigns,
            "product_options": product_options,
            "kpis": {"live": _kpis(live, True), "history": _kpis(history, False)}.get(view),
        },
    )


# ----------------------------- Campaign CRUD -----------------------------
@login_required
@require_POST
def add_campaign(request):
    if not _can_manage(request):
        return JsonResponse({"error": "Permission denied"}, status=403)
    try:
        data = json.loads(request.body)
        name = (data.get("name") or "").strip()
        description = (data.get("description") or "").strip()
        start_date = _parse_date(data.get("start_date"))
        end_date = _parse_date(data.get("end_date"))
        account_points = _dec(data.get("account_points"))

        if account_points is not None and account_points < 0:
            return JsonResponse({"error": "Points per new account can't be negative."}, status=400)
        if not name:
            return JsonResponse({"error": "Campaign name is required."}, status=400)
        if not start_date or not end_date:
            return JsonResponse({"error": "Valid start and end dates are required."}, status=400)
        if end_date < start_date:
            return JsonResponse({"error": "End date cannot be before start date."}, status=400)

        # A new campaign is a draft: reaching its start date must not make it
        # live — an admin switches it on from its Preview.
        campaign = Campaign.objects.create(
            name=name,
            description=description,
            start_date=start_date,
            end_date=end_date,
            is_active=False,
            account_points=account_points,
            created_by=request.user,
        )
        _audit(request, campaign, "created", after=_snap(campaign, CAMPAIGN_FIELDS))
        return JsonResponse({
            "success": True,
            "campaign": {
                "id": campaign.id,
                "name": campaign.name,
                "description": campaign.description,
                "start_date": campaign.start_date.isoformat(),
                "end_date": campaign.end_date.isoformat(),
                "is_active": campaign.is_active,
            },
        })
    except Exception:
        logger.exception("Campaign update failed")
        return JsonResponse({"error": "Could not save — check the values and try again."}, status=400)


@login_required
@require_POST
def update_campaign(request, campaign_id):
    if not _can_manage(request):
        return JsonResponse({"error": "Permission denied"}, status=403)
    campaign = get_object_or_404(Campaign, id=campaign_id)
    before = _snap(campaign, CAMPAIGN_FIELDS)
    try:
        data = json.loads(request.body)
        if "is_active" in data and bool(data["is_active"]) != campaign.is_active:
            return JsonResponse({"error": "Switch a campaign on or off from its Preview page on the web — "
                                          "it shows what changes first."}, status=400)
        blocked = _live_guard(request, campaign)
        if blocked:
            return blocked
        new_start = campaign.start_date
        new_end = campaign.end_date
        if "name" in data:
            name = (data["name"] or "").strip()
            if not name:
                return JsonResponse({"error": "Campaign name is required."}, status=400)
            campaign.name = name
        if "description" in data:
            campaign.description = (data["description"] or "").strip()
        if "account_points" in data:
            campaign.account_points = _dec(data["account_points"])
            if campaign.account_points is not None and campaign.account_points < 0:
                return JsonResponse({"error": "Points per new account can't be negative."}, status=400)
        if "start_date" in data:
            new_start = _parse_date(data["start_date"])
            if not new_start:
                return JsonResponse({"error": "Invalid start date."}, status=400)
        if "end_date" in data:
            new_end = _parse_date(data["end_date"])
            if not new_end:
                return JsonResponse({"error": "Invalid end date."}, status=400)
        if new_end < new_start:
            return JsonResponse({"error": "End date cannot be before start date."}, status=400)

        # If dates change, ensure no product on this campaign now overlaps another campaign.
        if (new_start, new_end) != (campaign.start_date, campaign.end_date):
            for cp in campaign.products.all():
                if campaign_product_overlaps(cp.product_ref, new_start, new_end, exclude_campaign_id=campaign.id):
                    return JsonResponse(
                        {"error": f"New dates overlap an existing campaign for '{cp.product_ref.name}'."},
                        status=400,
                    )
        old_window = (campaign.start_date, campaign.end_date)
        campaign.start_date = new_start
        campaign.end_date = new_end
        campaign.save()
        if campaign.is_active and old_window != (new_start, new_end):
            # Sales that moved into or out of the window change rate now.
            campaign_svc.reprice(campaign, min(old_window[0], new_start), max(old_window[1], new_end))
        _audit(request, campaign, "updated", before, _snap(campaign, CAMPAIGN_FIELDS))
        return JsonResponse({"success": True, "message": f"'{campaign.name}' updated."})
    except Exception:
        logger.exception("Campaign update failed")
        return JsonResponse({"error": "Could not save — check the values and try again."}, status=400)


@login_required
@require_POST
def delete_campaign(request, campaign_id):
    if not _can_manage(request):
        return JsonResponse({"error": "Permission denied"}, status=403)
    campaign = get_object_or_404(Campaign, id=campaign_id)
    blocked = _live_guard(request, campaign)
    if blocked:
        return blocked
    name = campaign.name
    _audit(request, campaign, "deleted", before=_snap(campaign, CAMPAIGN_FIELDS))
    campaign.delete()
    return JsonResponse({"success": True, "message": f"Campaign '{name}' deleted."})


# ------------------------- CampaignProduct CRUD -------------------------
@login_required
@require_POST
def add_campaign_product(request, campaign_id):
    if not _can_manage(request):
        return JsonResponse({"error": "Permission denied"}, status=403)
    campaign = get_object_or_404(Campaign, id=campaign_id)
    blocked = _live_guard(request, campaign)
    if blocked:
        return blocked
    try:
        data = json.loads(request.body)
        product = Product.objects.selectable().main().filter(
            pk=data.get("product_id"),
            domain__in=[Product.DOMAIN_SALE, Product.DOMAIN_BOTH],
        ).first()
        if not product:
            return JsonResponse({"error": "Invalid product selection."}, status=400)

        if CampaignProduct.objects.filter(campaign=campaign, product_ref=product).exists():
            return JsonResponse({"error": f"'{product.name}' is already in this campaign."}, status=400)

        if campaign_product_overlaps(product, campaign.start_date, campaign.end_date, exclude_campaign_id=campaign.id):
            return JsonResponse(
                {"error": f"'{product.name}' is already in another campaign overlapping these dates."},
                status=400,
            )

        benefit_type = data.get("benefit_type") or CampaignProduct.BENEFIT_UNIT
        if benefit_type not in dict(CampaignProduct.BENEFIT_CHOICES):
            return JsonResponse({"error": "Invalid benefit type."}, status=400)

        uses_unit = benefit_type in (CampaignProduct.BENEFIT_UNIT, CampaignProduct.BENEFIT_RATE)
        unit_amount = _dec(data.get("unit_amount")) if uses_unit else None
        points_per_unit = _dec(data.get("points_per_unit")) if uses_unit else None
        if uses_unit and (not unit_amount or unit_amount <= 0):
            return JsonResponse({"error": "Unit amount must be positive."}, status=400)

        cp = CampaignProduct.objects.create(
            campaign=campaign,
            product_ref=product,
            benefit_type=benefit_type,
            unit_amount=unit_amount,
            points_per_unit=points_per_unit,
        )
        _audit(request, campaign, f"added {product.name}", after=_snap(cp, LINE_FIELDS))
        return JsonResponse({
            "success": True,
            "product": {
                "id": cp.id,
                "product_id": product.id,
                "product_name": product.name,
                "benefit_type": cp.benefit_type,
                "unit_amount": str(cp.unit_amount) if cp.unit_amount is not None else "",
                "points_per_unit": str(cp.points_per_unit) if cp.points_per_unit is not None else "",
            },
        })
    except Exception:
        logger.exception("Campaign update failed")
        return JsonResponse({"error": "Could not save — check the values and try again."}, status=400)


@login_required
@require_POST
def update_campaign_product(request, product_id):
    if not _can_manage(request):
        return JsonResponse({"error": "Permission denied"}, status=403)
    cp = get_object_or_404(CampaignProduct.objects.select_related("campaign"), id=product_id)
    blocked = _live_guard(request, cp.campaign)
    if blocked:
        return blocked
    before, held = _snap(cp, LINE_FIELDS), cp.held_share
    try:
        data = json.loads(request.body)
        if "benefit_type" in data:
            benefit_type = data["benefit_type"]
            if benefit_type not in dict(CampaignProduct.BENEFIT_CHOICES):
                return JsonResponse({"error": "Invalid benefit type."}, status=400)
            cp.benefit_type = benefit_type
        if "unit_amount" in data:
            cp.unit_amount = _dec(data["unit_amount"])
        if "points_per_unit" in data:
            cp.points_per_unit = _dec(data["points_per_unit"])
        if "later_points_per_unit" in data:
            cp.later_points_per_unit = _dec(data["later_points_per_unit"])
        if "later_months" in data:
            months = _dec(data["later_months"])
            cp.later_months = int(months) if months and months > 0 else None
        if "later_percent" in data:
            cp.later_percent = _dec(data["later_percent"]) or None
            if cp.later_percent is not None and not 0 < cp.later_percent < 100:
                return JsonResponse({"error": "The part paid later must be between 0 and 100%."}, status=400)
        if cp.benefit_type in (CampaignProduct.BENEFIT_UNIT, CampaignProduct.BENEFIT_RATE) and (
                not cp.unit_amount or cp.unit_amount <= 0):
            return JsonResponse({"error": "Unit amount must be positive."}, status=400)
        with transaction.atomic():
            cp.save()
            if cp.campaign.is_active and cp.held_share != held:
                # Sales already booked were credited under the old split.
                campaign_svc.reprice(cp.campaign, cp.campaign.start_date, cp.campaign.end_date)
        _audit(request, cp.campaign, f"{cp.product_ref.name} updated", before, _snap(cp, LINE_FIELDS))
        return JsonResponse({"success": True, "message": f"{cp.product_ref.name} updated."})
    except Exception:
        logger.exception("Campaign update failed")
        return JsonResponse({"error": "Could not save — check the values and try again."}, status=400)


@login_required
@require_POST
def delete_campaign_product(request, product_id):
    if not _can_manage(request):
        return JsonResponse({"error": "Permission denied"}, status=403)
    cp = get_object_or_404(CampaignProduct.objects.select_related("campaign"), id=product_id)
    blocked = _live_guard(request, cp.campaign)
    if blocked:
        return blocked
    name = cp.product_ref.name
    _audit(request, cp.campaign, f"removed {name}", before=_snap(cp, LINE_FIELDS))
    cp.delete()
    return JsonResponse({"success": True, "message": f"'{name}' removed from campaign."})


# --------------------------- CampaignSlab CRUD ---------------------------
@login_required
@require_POST
def add_campaign_slab(request, product_id):
    if not _can_manage(request):
        return JsonResponse({"error": "Permission denied"}, status=403)
    cp = get_object_or_404(CampaignProduct.objects.select_related("campaign"), id=product_id)
    blocked = _live_guard(request, cp.campaign)
    if blocked:
        return blocked
    try:
        data = json.loads(request.body)
        threshold = _dec(data.get("threshold"))
        payout = _dec(data.get("payout"))
        label = (data.get("label") or "").strip()

        if threshold is None or threshold < 0 or not payout or payout <= 0:
            return JsonResponse({"error": "Threshold can't be negative and payout must be positive."}, status=400)
        if CampaignSlab.objects.filter(campaign_product=cp, threshold=threshold).exists():
            return JsonResponse({"error": f"A slab at {threshold} already exists."}, status=400)

        slab = CampaignSlab.objects.create(
            campaign_product=cp, threshold=threshold, payout=payout, label=label
        )
        _audit(request, cp.campaign, f"{cp.product_ref.name}: slab added", after=_snap(slab, SLAB_FIELDS))
        return JsonResponse({
            "success": True,
            "slab": {
                "id": slab.id,
                "threshold": str(slab.threshold),
                "payout": str(slab.payout),
                "label": slab.label,
            },
        })
    except Exception:
        logger.exception("Campaign update failed")
        return JsonResponse({"error": "Could not save — check the values and try again."}, status=400)


@login_required
@require_POST
def update_campaign_slab(request, slab_id):
    if not _can_manage(request):
        return JsonResponse({"error": "Permission denied"}, status=403)
    slab = get_object_or_404(CampaignSlab.objects.select_related("campaign_product__campaign"), id=slab_id)
    campaign = slab.campaign_product.campaign
    blocked = _live_guard(request, campaign)
    if blocked:
        return blocked
    before = _snap(slab, SLAB_FIELDS)
    try:
        data = json.loads(request.body)
        if "threshold" in data:
            threshold = _dec(data["threshold"])
            if threshold is None or threshold < 0:
                return JsonResponse({"error": "Threshold can't be negative."}, status=400)
            slab.threshold = threshold
        if "payout" in data:
            payout = _dec(data["payout"])
            if not payout or payout <= 0:
                return JsonResponse({"error": "Payout must be positive."}, status=400)
            slab.payout = payout
        if "label" in data:
            slab.label = (data["label"] or "").strip()
        slab.save()
        _audit(request, campaign, "slab updated", before, _snap(slab, SLAB_FIELDS))
        return JsonResponse({"success": True, "message": "Slab updated."})
    except Exception:
        logger.exception("Campaign update failed")
        return JsonResponse({"error": "Could not save — check the values and try again."}, status=400)


@login_required
@require_POST
def delete_campaign_slab(request, slab_id):
    if not _can_manage(request):
        return JsonResponse({"error": "Permission denied"}, status=403)
    slab = get_object_or_404(CampaignSlab.objects.select_related("campaign_product__campaign"), id=slab_id)
    campaign = slab.campaign_product.campaign
    blocked = _live_guard(request, campaign)
    if blocked:
        return blocked
    _audit(request, campaign, "slab deleted", before=_snap(slab, SLAB_FIELDS))
    slab.delete()
    return JsonResponse({"success": True, "message": "Slab deleted."})


# ----------------------------- Preview + switch -----------------------------
@login_required
def campaign_preview(request, campaign_id):
    """What a campaign pays — on the real sales in its window and on amounts
    typed in to try — with nothing saved. It is also where an admin switches
    it on or off, so the money that moves is on screen before it moves."""
    if not _can_manage(request):
        messages.error(request, "You do not have permission to access campaigns.")
        return redirect("clients:admin_dashboard")
    camp = get_object_or_404(
        Campaign.objects.prefetch_related("products__slabs", "products__product_ref"), id=campaign_id)
    today = timezone.localdate()
    lines = list(camp.products.all())

    full = campaign_svc.priced(camp, camp.start_date)
    # Switched on late, it may count from today instead: the earlier sales
    # then keep exactly what they carry now.
    late = (campaign_svc.priced(camp, today)
            if not camp.is_active and camp.start_date < today <= camp.end_date else None)
    zero = {"now": Decimal("0"), "campaign": Decimal("0")}
    for priced, start in ((full, camp.start_date), (late, today)):
        if priced is None or not camp.account_points:
            continue
        window = copy.copy(camp)  # never saved: "count from today" makes older clients old too
        window.start_date = start
        for a in board_svc.new_accounts(window)[0]:
            p = priced.setdefault(a["employee_id"], {"lines": {}, **zero, "employee": a["sale"].employee})
            p["campaign"] += a["points"]
            p["accounts"] = p.get("accounts", 0) + 1
    rows = []
    for emp_id, p in full.items():
        row = {"employee": p["employee"], "cells": [p["lines"].get(cp.pk) for cp in lines],
               "now": p["now"], "from_start": p["campaign"],
               "accounts": p.get("accounts", 0)}
        if late is not None:
            q = late.get(emp_id) or zero
            row["from_today"] = q["campaign"] + p["now"] - q["now"]
        rows.append(row)
    rows.sort(key=lambda r: r["from_start"], reverse=True)
    totals = {k: sum((r.get(k) or Decimal("0") for r in rows), Decimal("0"))
              for k in ("now", "from_start", "from_today")}

    tries = []
    for cp in (cp for cp in lines if cp.pays):  # a regular line has no campaign price to try
        amount = _dec(request.GET.get(f"try_{cp.pk}"))
        amount = amount if amount and amount > 0 else None
        tries.append({"cp": cp, "amount": amount,
                      "points": campaign_svc.campaign_value(cp, amount) if amount else None,
                      "rank": campaign_svc.rank_of(cp, amount) if amount else ""})

    return render(request, "campaigns/preview.html", {
        "crumbs": [{"label": "Campaigns", "url": reverse("clients:manage_campaigns") + "?view=builder"},
                   {"label": f"{camp.name} · Preview"}],
        "camp": camp,
        "state": campaign_svc.status(camp, today),
        "lines": lines,
        "rows": rows,
        "totals": totals,
        "late": late is not None,
        "tries": tries,
        "today": today,
        "to_reprice": campaign_svc.window_sales(camp, camp.start_date, camp.end_date).count(),
        "targets": list(camp.targets.all()),
        "target_form": CampaignTargetForm(),
        "can_switch": permissions.is_admin(request.user),
        "can_switch_off": camp.is_active and camp.end_date >= today,
    })


@login_required
@require_POST
def campaign_switch(request, campaign_id):
    """Switch a campaign on or off: admins only, ticked confirmation, logged.
    The sales its window already holds are re-priced in the same transaction,
    so none is left on the regular rate — or paid both."""
    camp = get_object_or_404(Campaign, id=campaign_id)
    back = redirect("clients:campaign_preview", campaign_id=camp.id)
    if not permissions.is_admin(request.user):
        messages.error(request, "Only an admin can switch a campaign on or off.")
        return back
    if request.POST.get("confirm") != "yes":
        messages.error(request, "Tick the confirmation first — nothing was changed.")
        return back
    turn_on = request.POST.get("to") == "on"
    if turn_on == camp.is_active:
        return back
    today = timezone.localdate()
    if not turn_on and camp.end_date < today:
        messages.error(request, "This campaign has ended. Its sales keep the campaign rate — switching "
                                "it off now would re-price them.")
        return back

    before = _snap(camp, CAMPAIGN_FIELDS)
    with transaction.atomic():
        if turn_on and request.POST.get("count_from") == "today" and camp.start_date < today <= camp.end_date:
            camp.start_date = today
        camp.is_active = turn_on
        camp.save(update_fields=["is_active", "start_date"])
        n = campaign_svc.reprice(camp, camp.start_date, camp.end_date)
        _audit(request, camp, "switched on" if turn_on else "switched off",
               before, {**_snap(camp, CAMPAIGN_FIELDS), "repriced_sales": n})
    messages.success(request, f"'{camp.name}' is {'live' if turn_on else 'switched off'}. "
                              f"{n} sale{'s' if n != 1 else ''} re-priced.")
    return back


@login_required
@require_POST
def campaign_target_save(request, campaign_id):
    """Add, edit or (``delete=1``) remove one target or checkpoint, from the
    campaign's Preview page. A live campaign needs the confirm tick; every
    change is on the audit log with before/after."""
    camp = get_object_or_404(Campaign, id=campaign_id)
    back = redirect(reverse("clients:campaign_preview", args=[camp.id]) + "#targets")
    if not _can_manage(request):
        messages.error(request, "You do not have permission to change campaign targets.")
        return redirect("clients:admin_dashboard")
    if camp.is_active and request.POST.get("confirm_live") != "yes":
        messages.error(request, f"'{camp.name}' is live — tick Confirm to change a target. Nothing was saved.")
        return back
    target = (get_object_or_404(CampaignTarget, pk=request.POST["target_id"], campaign=camp)
              if request.POST.get("target_id") else CampaignTarget(campaign=camp))
    before = _snap(target, TARGET_FIELDS) if target.pk else {}
    if request.POST.get("delete") == "1":
        if target.pk:
            _audit(request, camp, f"target removed: {target.label or target.get_metric_display()}", before=before)
            target.delete()
            messages.success(request, "Target removed.")
        return back
    form = CampaignTargetForm(request.POST, instance=target)
    if not form.is_valid():
        messages.error(request, "Not saved — " + "; ".join(
            f"{form.fields[k].label if k in form.fields else k}: {v[0]}" for k, v in form.errors.items()))
        return back
    form.save()
    _audit(request, camp, f"target saved: {target.label or target.get_metric_display()}",
           before, _snap(target, TARGET_FIELDS))
    messages.success(request, "Target saved.")
    return back


@login_required
def campaign_board(request):
    """The campaign board — traction against every target, the leaderboard
    (SIP / COB / New accounts), the forts, pending accounts and the COB part
    still to fall due. Open to everyone once a campaign is switched on, names
    and figures included (owner's call 2026-12-28: the competition is the
    point). A draft opens only for those who manage campaigns, via ``?id=``."""
    today = timezone.localdate()
    manage = _can_manage(request)
    camp = None
    if request.GET.get("id", "").isdigit():
        camp = Campaign.objects.filter(pk=request.GET["id"]).first()
        if camp is not None and not camp.is_active and not manage:
            camp = None  # a draft is the admin's alone — read as "nothing running"
    else:
        camp = board_svc.current(today)
    crumbs = [{"label": "Incentives", "url": reverse("clients:incentive_calculator")}, {"label": "Campaign Board"}]
    if camp is None:
        return render(request, "campaigns/board.html", {"b": None, "crumbs": crumbs, "manage": manage})

    b = board_svc.board(camp, today)
    tab = request.GET.get("tab")
    if tab not in ("points", "sip", "cob", "accounts", "later"):
        tab = "points"
    key = "campaign_total" if tab in ("points", "later") else tab
    b["standings"].sort(key=lambda r: (r[key], r["employee"].pk), reverse=True)
    crumbs[-1]["label"] = camp.name
    return render(request, "campaigns/board.html", {
        "b": b, "camp": camp, "tab": tab, "manage": manage, "today": today,
        "crumbs": crumbs, "kpis": [
            {"label": "Campaign points", "value": inr(b["team"]["total"]), "color": "#4338CA",
             "sub": "everything earned in the campaign, now and later"},
            {"label": "Paid now", "value": inr(b["points_total"]), "color": "#15803D",
             "sub": "SIP + COB at campaign rates · Health + Life at their regular rates"},
        ] + [
            {"label": f"After {h} months", "value": inr(v), "color": "#B45309",
             "sub": "points still to fall due, if the money stays with us"}
            for h, v in zip(b["later_horizons"], b["team"]["later"])
        ] + [_card_kpi(c) for c in b["cards"]] + [
            {"label": "Days left", "value": b["days_left"], "color": "#475569",
             "sub": f"ends {camp.end_date:%d %b %Y}"}],
        "tabs": [{"key": k, "label": label, "active": k == tab}
                 for k, label in (("points", "All points"), ("sip", "SIP"), ("cob", "COB"),
                                  ("accounts", "New accounts"), ("later", "Future points"))],
    })


def _card_kpi(c):
    """One traction card as a KPI tile: achieved, then target, % and money."""
    def fmt(v):
        return f"{v:,.0f}" if c["count"] else f"₹{inr(v)}"
    parts = []
    if c.get("monthly") and c.get("month_achieved") is not None:
        month = f"{c['month']:%b}: {fmt(c['month_achieved'])}"
        parts.append(month + (f" of {fmt(c['month_goal'])}" if c.get("month_goal") else ""))
    if c.get("goal"):
        goal = f"target {fmt(c['goal'])}"
        if c.get("pct") is not None:
            goal += f" · {c['pct']:.0f}%" + (" of the climb" if c["typed"] else "")
        parts.append(goal)
    if c["typed"] and c.get("on"):
        parts.append(f"as of {c['on']:%d %b}")
    parts.append(c["incentive"])
    achieved = c.get("achieved")
    return {"label": c["label"], "value": "Not entered" if achieved is None else fmt(achieved),
            "sub": " · ".join(parts), "color": "#B45309" if "announced" in c["incentive"] else "#4338CA"}
