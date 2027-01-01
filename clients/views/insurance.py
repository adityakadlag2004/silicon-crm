"""Insurance Tracker and Claim Tracker — list + detail screens.

Read screens only: records are created and edited through the Django admin,
which already gives full CRUD for free. Bespoke forms can come later if the
admin proves too clunky for daily use.
"""
from datetime import timedelta

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.http import HttpResponse, JsonResponse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_GET, require_POST
from django.db.models import Case, Count, IntegerField, Q, Sum, When
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone

from ..forms import ExternalPolicyForm
from ..models import AuditLog, Client, ExternalPolicy, InsuranceClaim, InsurancePolicy, Sale
from ..permissions import admin_required, is_admin
from ..services import followups, insurance_sync, policies_export, sales as sales_service
from .helpers import name_words_q
from ..templatetags.custom_filters import inr

# A screenful of the renewal work queue.
POLICIES_PER_PAGE = 50


# ─────────────────────────── insurance policies ───────────────────────────

@login_required
def policy_list(request):
    """The tracker, read one product line at a time.

    Health and Life are different books with different renewal rhythms, so the
    type tabs are the primary control and everything below them — the KPI
    strip included — is scoped to the selected type. A single undivided list
    of every policy was the complaint: it answered no question anybody asks.
    """
    policies = (
        InsurancePolicy.objects
        .select_related("client", "relationship_manager__user")
        .annotate(renewal_count=Count("renewals"))
    )

    kind = request.GET.get("type", "")
    if kind not in dict(InsurancePolicy.TYPE_CHOICES):
        kind = ""
    # Everything below the tabs reads this book only.
    book = policies.filter(insurance_type=kind) if kind else policies

    q = (request.GET.get("q") or "").strip()
    rows = book
    if q:
        rows = rows.filter(
            Q(policy_number__icontains=q) | name_words_q("client__name", q)
            | Q(insurer__icontains=q) | Q(plan_name__icontains=q)
        )
    status = request.GET.get("status", "")
    if status in dict(InsurancePolicy.STATUS_CHOICES):
        rows = rows.filter(status=status)

    today = timezone.localdate()
    soon = today + timedelta(days=30)
    expiring = request.GET.get("expiring") == "1"
    if expiring:
        # A date window, not a status — applied last so it composes with the rest.
        rows = rows.filter(status=InsurancePolicy.STATUS_ACTIVE,
                           end_date__gte=today, end_date__lte=soon)

    # Soonest renewal first: the tracker is a work queue, not an archive. The
    # model's default ordering is newest-expiry-first, which buries the row
    # that needs a call today. Live policies lead — sorting on end_date alone
    # floats every lapsed policy to the top, since their dates are all past.
    rows = rows.annotate(
        _live=Case(When(status=InsurancePolicy.STATUS_ACTIVE, then=0),
                   default=1, output_field=IntegerField()),
    ).order_by("_live", "end_date", "policy_number")

    if request.GET.get("export") == "xlsx":
        return _export_policies(request, rows, kind, [
            ("Status", dict(InsurancePolicy.STATUS_CHOICES).get(status, "")), ("Search", q),
            ("Window", f"Renewing in the 30 days from {today:%d %b %Y}" if expiring else ""),
        ])

    agg = book.aggregate(
        total=Count("id"),
        active=Count("id", filter=Q(status=InsurancePolicy.STATUS_ACTIVE)),
        lapsed=Count("id", filter=Q(status=InsurancePolicy.STATUS_LAPSED)),
        expiring=Count("id", filter=Q(status=InsurancePolicy.STATUS_ACTIVE,
                                      end_date__gte=today, end_date__lte=soon)),
        cover=Sum("sum_insured", filter=Q(status=InsurancePolicy.STATUS_ACTIVE)),
        premium=Sum("premium_amount", filter=Q(status=InsurancePolicy.STATUS_ACTIVE)),
    )

    base = reverse("clients:policy_list")
    # One count query for every tab, so the tabs themselves say where the book
    # is. Counted off a CLEAN queryset: `policies` carries a Count("renewals")
    # join, and grouping over that counts joined rows — a policy with three
    # renewals lands in its tab three times.
    per_type = {r["insurance_type"]: r["n"] for r in
                InsurancePolicy.objects.values("insurance_type").annotate(n=Count("id"))}
    tabs = [{"key": "", "label": "All", "count": sum(per_type.values()),
             "url": base, "active": not kind}]
    for key, label in InsurancePolicy.TYPE_CHOICES:
        tabs.append({"key": key, "label": label, "count": per_type.get(key, 0),
                     "url": f"{base}?type={key}", "active": kind == key})

    def tab_url(**params):
        """Keep the selected type when a KPI tile or status filter is clicked."""
        parts = [f"type={kind}"] if kind else []
        parts += [f"{k}={v}" for k, v in params.items()]
        return f"{base}?{'&'.join(parts)}" if parts else base

    # A work queue is read a screenful at a time. This was a flat [:300] slice,
    # which rendered a 300-row, 300 KB page and still hid whatever came after.
    policy_page = Paginator(rows, POLICIES_PER_PAGE).get_page(request.GET.get("page"))
    page_params = request.GET.copy()
    page_params.pop("page", None)

    return render(request, "insurance/policy_list.html", {
        "crumbs": [{"label": "Insurance Tracker"}],
        "kpis": [
            {"label": "Policies", "value": agg["total"], "color": "#4338CA",
             "url": tab_url(), "active": not status and not expiring},
            {"label": "Active", "value": agg["active"], "color": "#15803D",
             "url": tab_url(status=InsurancePolicy.STATUS_ACTIVE),
             "active": status == InsurancePolicy.STATUS_ACTIVE},
            {"label": "Renewing ≤30d", "value": agg["expiring"], "color": "#B45309",
             "url": tab_url(expiring=1), "active": expiring},
            {"label": "Lapsed", "value": agg["lapsed"], "color": "#BE123C",
             "url": tab_url(status=InsurancePolicy.STATUS_LAPSED),
             "active": status == InsurancePolicy.STATUS_LAPSED},
            {"label": "Active Cover", "value": f"₹{inr(agg['cover'] or 0)}", "color": "#0F766E",
             "sub": f"₹{inr(agg['premium'] or 0)} premium"},
        ],
        "policies": policy_page,
        "policy_page": policy_page,
        # Every other control (tab, status, search) rides along in the page links.
        "page_qs": page_params.urlencode(),
        "q": q, "status": status, "kind": kind,
        "tabs": tabs, "today": today,
        "statuses": InsurancePolicy.STATUS_CHOICES,
        "types": InsurancePolicy.TYPE_CHOICES,
    })


def _export_policies(request, rows, kind, filters):
    """The tracker on screen as a workbook — every policy, not one page."""
    scope = dict(InsurancePolicy.TYPE_CHOICES).get(kind, "All types")
    filters = [(k, v) for k, v in filters if v]
    data, count = policies_export.workbook(rows, scope=scope, filters=filters, user=request.user)
    AuditLog.objects.create(
        action="policies.exported", actor=request.user, target_model="InsurancePolicy",
        summary=f"Exported {count} polic{'y' if count == 1 else 'ies'}, {scope}"[:255],
        details={"book": scope, "filters": dict(filters), "rows": count},
    )
    name = f"insurance_{kind or 'all'}_{timezone.localdate().isoformat()}"
    resp = HttpResponse(data, content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    resp["Content-Disposition"] = f'attachment; filename="{name}.xlsx"'
    return resp


@login_required
def emi_list(request):
    """Health policies sold on EMI — who is still paying, and who has finished.

    Read straight off the sales book: a sale carries the date, the term and the
    full premium, so the instalment plan is derived by
    ``services.sales.emi_schedule`` rather than kept in a second table that
    could disagree with it. The state tabs are the primary control, as on the
    tracker — "still collecting" and "done" are two different questions.
    """
    sales = (
        Sale.objects.filter(emi_months__gt=0, status=Sale.STATUS_APPROVED)
        .filter(Q(product_ref__code="HEALTH_INS")
                | Q(product_ref__parent__code="HEALTH_INS")
                | Q(product__iexact="Health Insurance"))
        .select_related("client", "employee__user", "product_ref", "policy")
    )
    q = (request.GET.get("q") or "").strip()
    if q:
        sales = sales.filter(Q(policy_number__icontains=q) | name_words_q("client__name", q))

    today = timezone.localdate()
    rows = [r for r in (sales_service.emi_schedule(s, today) for s in sales) if r]

    counts = {"live": 0, "completed": 0, "stopped": 0}
    for r in rows:
        counts[r["state"]] += 1

    state = request.GET.get("state", "")
    if state not in counts:
        state = ""
    if state:
        rows = [r for r in rows if r["state"] == state]

    # Live plans are a collection queue — soonest instalment first. Finished
    # ones are an archive, so they read newest-first.
    live = sorted((r for r in rows if r["state"] == "live"), key=lambda r: r["next_due"])
    rest = sorted((r for r in rows if r["state"] != "live"), key=lambda r: r["end"], reverse=True)
    rows = live + rest

    outstanding = sum((r["monthly"] or 0) * r["pending"] for r in live)
    base = reverse("clients:emi_list")

    def tab(key, label):
        url = f"{base}?state={key}" if key else base
        if q:
            url += ("&" if "?" in url else "?") + f"q={q}"
        return {"key": key, "label": label,
                "count": sum(counts.values()) if not key else counts[key],
                "url": url, "active": state == key}

    return render(request, "insurance/emi_list.html", {
        "crumbs": [{"label": "Insurance Tracker", "url": reverse("clients:policy_list")},
                   {"label": "Health EMI"}],
        "kpis": [
            {"label": "EMI plans", "value": sum(counts.values()), "color": "#4338CA",
             "url": tab("", "")["url"], "active": not state},
            {"label": "Live", "value": counts["live"], "color": "#15803D",
             "url": tab("live", "")["url"], "active": state == "live"},
            {"label": "Completed", "value": counts["completed"], "color": "#57534E",
             "url": tab("completed", "")["url"], "active": state == "completed"},
            {"label": "Outstanding", "value": f"₹{inr(outstanding)}", "color": "#B45309",
             "sub": "instalments still to collect"},
        ],
        "rows": rows, "q": q, "state": state, "today": today,
        "tabs": [tab("", "All"), tab("live", "Live"), tab("completed", "Completed"),
                 tab("stopped", "Stopped")],
    })


def _sold_by(policy, user):
    """True when `user` is the employee whose sale this policy came from —
    by the source_sale link, or by the policy number when there is none."""
    emp = getattr(user, "employee", None)
    if emp is None:
        return False
    if policy.source_sale_id:
        return policy.source_sale.employee_id == emp.id
    return bool(policy.policy_number and Sale.objects.filter(
        client_id=policy.client_id, policy_number=policy.policy_number,
        status=Sale.STATUS_APPROVED, employee=emp).exists())


@login_required
def policy_detail(request, policy_id):
    policy = get_object_or_404(
        InsurancePolicy.objects.select_related("client", "relationship_manager__user",
                                               "source_sale"),
        pk=policy_id)
    claims = policy.claims.select_related("handled_by__user")
    # Every renewal logged against this policy — its collection history.
    renewals = policy.renewals.select_related("employee__user").order_by("-premium_collected_on")
    renewals_total = sum((r.premium_amount or 0) for r in renewals)
    return render(request, "insurance/policy_detail.html", {
        "crumbs": [
            {"label": "Insurance Tracker", "url": reverse("clients:policy_list")},
            {"label": policy.policy_number},
        ],
        "kpis": [
            {"label": "Sum Insured", "value": f"₹{inr(policy.sum_insured)}", "color": "#15803D"},
            {"label": "Premium", "value": f"₹{inr(policy.premium_amount)}", "color": "#B45309"},
            {"label": "Renewals", "value": renewals.count(), "color": "#0369A1",
             "sub": f"₹{inr(renewals_total)} collected"},
            {"label": "Claims", "value": claims.count(), "color": "#BE123C"},
        ],
        "policy": policy, "claims": claims,
        "renewals": renewals, "renewals_total": renewals_total,
        "can_delete": is_admin(request.user),
        # Cancelling is not deleting: the employee who sold it may do it too.
        "can_cancel": is_admin(request.user) or _sold_by(policy, request.user),
    })


@login_required
@require_POST
def policy_cancel(request, policy_id):
    """Cancel a policy (or reinstate one), from the tracker or Future Points.

    Deleting is blocked once a policy has claims or collected renewals, and
    rightly so; cancelling is what actually happens in the field — the EMIs
    stop, the insurer cancels, the client walks away. For a multiyear policy
    this is also the switch that stops the remaining years' incentive points
    from ever landing.

    Admins may cancel anything; **the employee who sold the policy may cancel
    their own**. They are the one who gets told it lapsed, and the only points
    a cancellation takes away are theirs.
    """
    policy = get_object_or_404(
        InsurancePolicy.objects.select_related("client", "source_sale__employee"),
        pk=policy_id)
    seller = getattr(policy.source_sale, "employee", None)
    if seller is None and policy.policy_number:
        # A policy back-filled from a renewal carries no source_sale, so the
        # number is the only link back to who sold it. Without this the person
        # holding the policy cannot cancel the very rows they are shown.
        seller = getattr(Sale.objects.filter(
            client=policy.client, policy_number=policy.policy_number,
            status=Sale.STATUS_APPROVED).select_related("employee").first(), "employee", None)
    if not (is_admin(request.user) or (seller and seller == getattr(request.user, "employee", None))):
        messages.error(request, "Only an admin, or the employee who sold it, can cancel this policy.")
        return redirect("clients:policy_detail", policy_id=policy.pk)
    status = request.POST.get("status") or InsurancePolicy.STATUS_CANCELLED
    if status not in dict(InsurancePolicy.STATUS_CHOICES):
        status = InsurancePolicy.STATUS_CANCELLED
    insurance_sync.set_policy_status(policy, status, request.user,
                                     note=(request.POST.get("reason") or "").strip())
    messages.success(request, (
        f"Policy {policy.policy_number} marked {policy.get_status_display()}."
        + (" Any remaining years of its incentive will not be credited."
           if status == InsurancePolicy.STATUS_CANCELLED else "")))
    nxt = request.POST.get("next")
    return redirect(nxt if nxt and url_has_allowed_host_and_scheme(
        nxt, allowed_hosts={request.get_host()}) else
        reverse("clients:policy_detail", args=[policy.pk]))


@admin_required
def policy_delete(request, policy_id):
    """Remove a policy that should never have been on the tracker.

    Employees pick the product line by hand when booking a sale, and Health and
    Life often carry the same premium — so a Health policy gets booked as Life,
    approved, and lands in the wrong book. Admin-only: this is a correction to
    the client's insurance record, not a tidy-up.
    """
    policy = get_object_or_404(
        InsurancePolicy.objects.select_related("client", "source_sale"), pk=policy_id)
    blockers = insurance_sync.policy_delete_blockers(policy)
    if request.method == "POST" and not blockers:
        number, client = policy.policy_number, policy.client.name
        with_sale = bool(request.POST.get("with_sale")) and policy.source_sale_id
        insurance_sync.delete_policy(policy, request.user, with_sale=bool(with_sale))
        messages.success(request, (
            f"Policy {number} removed from the tracker"
            + (" — and the sale that created it." if with_sale else ".")))
        return redirect("clients:policy_list")
    return render(request, "insurance/policy_delete.html", {
        "crumbs": [
            {"label": "Insurance Tracker", "url": reverse("clients:policy_list")},
            {"label": policy.policy_number,
             "url": reverse("clients:policy_detail", args=[policy.pk])},
            {"label": "Delete"},
        ],
        "policy": policy, "blockers": blockers, "sale": policy.source_sale,
    })


# ───────────────────────────── claims ─────────────────────────────

@login_required
def claim_list(request):
    claims = InsuranceClaim.objects.select_related(
        "policy__client", "handled_by__user")

    q = (request.GET.get("q") or "").strip()
    if q:
        claims = claims.filter(
            Q(policy__policy_number__icontains=q) | name_words_q("policy__client__name", q)
            | Q(claim_type__icontains=q))
    status = request.GET.get("status", "")
    if status == "open":
        claims = claims.filter(status__in=InsuranceClaim.OPEN_STATUSES)
    elif status in dict(InsuranceClaim.STATUS_CHOICES):
        claims = claims.filter(status=status)

    agg = InsuranceClaim.objects.aggregate(
        total=Count("id"),
        open=Count("id", filter=Q(status__in=InsuranceClaim.OPEN_STATUSES)),
        settled=Count("id", filter=Q(status=InsuranceClaim.STATUS_SETTLED)),
        rejected=Count("id", filter=Q(status=InsuranceClaim.STATUS_REJECTED)),
        paid=Sum("settled_amount", filter=Q(status=InsuranceClaim.STATUS_SETTLED)),
    )
    base = reverse("clients:claim_list")
    return render(request, "insurance/claim_list.html", {
        "crumbs": [{"label": "Claim Tracker"}],
        "kpis": [
            {"label": "All Claims", "value": agg["total"], "color": "#4338CA",
             "url": base, "active": not status},
            {"label": "Open", "value": agg["open"], "color": "#B45309",
             "url": f"{base}?status=open", "active": status == "open"},
            {"label": "Settled", "value": agg["settled"], "color": "#15803D",
             "url": f"{base}?status={InsuranceClaim.STATUS_SETTLED}",
             "active": status == InsuranceClaim.STATUS_SETTLED},
            {"label": "Rejected", "value": agg["rejected"], "color": "#BE123C",
             "url": f"{base}?status={InsuranceClaim.STATUS_REJECTED}",
             "active": status == InsuranceClaim.STATUS_REJECTED},
            {"label": "Settled Value", "value": f"₹{inr(agg['paid'] or 0)}", "color": "#0F766E"},
        ],
        "claims": claims[:300], "q": q, "status": status,
        "statuses": InsuranceClaim.STATUS_CHOICES,
    })


@login_required
def claim_detail(request, claim_id):
    claim = get_object_or_404(
        InsuranceClaim.objects.select_related("policy__client", "handled_by__user"),
        pk=claim_id)
    ctx_extra = {
        "activities": claim.activities.select_related("actor")[:100],
        "documents": claim.documents.select_related("uploaded_by"),
        "reminders": claims_service.reminders(claim),
        "open_task_statuses": Task.OPEN_STATUSES,
        "doc_kinds": ClaimDocument.KIND_CHOICES,
        "statuses": InsuranceClaim.STATUS_CHOICES,
        # ordered stage list for the stepper; rejected shown separately
        "stages": [InsuranceClaim.STATUS_INTIMATED, InsuranceClaim.STATUS_FILE_RECEIVED,
                   InsuranceClaim.STATUS_SUBMITTED, InsuranceClaim.STATUS_SETTLED],
    }
    return render(request, "insurance/claim_detail.html", {
        "crumbs": [
            {"label": "Claim Tracker", "url": reverse("clients:claim_list")},
            {"label": f"Claim #{claim.pk}"},
        ],
        **ctx_extra,
        "kpis": [
            {"label": "Claimed", "value": f"₹{inr(claim.claimed_amount)}", "color": "#4338CA"},
            {"label": "Settled", "value": f"₹{inr(claim.settled_amount)}", "color": "#15803D"},
            {"label": "Shortfall", "value": f"₹{inr(claim.shortfall)}", "color": "#BE123C"},
        ],
        "claim": claim,
    })


@login_required
@require_GET
def client_policies_json(request, client_id):
    """Health/Life policies already on the tracker for a client.

    The add-renewal screen shows these once a client is picked, so the user
    knows whether they're renewing a known policy or logging a new one.
    """
    from ..models import Client
    from ..services import insurance_sync
    client = get_object_or_404(Client, pk=client_id)
    policies = insurance_sync.client_health_life_policies(client)
    return JsonResponse({
        "policies": [
            {
                "id": p.id,
                "type": p.get_insurance_type_display(),
                "insurer": p.insurer or "—",
                "plan": p.plan_name or "",
                "number": p.policy_number,
                "premium": float(p.premium_amount or 0),
                "start": p.start_date.isoformat() if p.start_date else None,
                "end": p.end_date.isoformat() if p.end_date else None,
                "url": reverse("clients:policy_detail", args=[p.id]),
            }
            for p in policies
        ],
    })


# ─────────────────────────── claim workflow ───────────────────────────

from datetime import datetime as _dt
from django.contrib import messages
from django.http import HttpResponse
from django.shortcuts import redirect
from django.views.decorators.http import require_POST

from ..forms import ClaimForm
from ..models import ClaimDocument, Task
from ..services import claims as claims_service


def _emp(request):
    return getattr(request.user, "employee", None)


@login_required
def raise_claim(request, policy_id=None):
    """Raise a new claim. Reached from a policy (policy pre-filled) or from the
    nav, where a policy is picked first."""
    policy = get_object_or_404(InsurancePolicy.objects.select_related("client"),
                               pk=policy_id) if policy_id else None

    if request.method == "POST":
        if policy is None:
            pid = request.POST.get("policy")
            policy = get_object_or_404(InsurancePolicy, pk=pid) if pid else None
            if policy is None:
                messages.error(request, "Choose the policy this claim is against.")
                return redirect("clients:claim_list")
        form = ClaimForm(request.POST)
        if form.is_valid():
            claim = form.save(commit=False)
            claim.policy = policy
            claim.created_by = request.user
            if not claim.handled_by_id:
                claim.handled_by = _emp(request)
            if not claim.intimation_date:
                claim.intimation_date = timezone.localdate()
            claim.save()
            claims_service.log(claim, request.user, "created",
                               f"{claim.claim_type or 'Claim'} on {policy.policy_number}")
            messages.success(request, "Claim raised.")
            return redirect("clients:claim_detail", claim_id=claim.pk)
    else:
        form = ClaimForm(initial={"intimation_date": timezone.localdate(),
                                  "status": InsuranceClaim.STATUS_INTIMATED})

    # Policies to choose from when raising without a pre-set one. No cap — the
    # list is searchable, and a truncated list silently hides real policies.
    policies = None
    if policy is None:
        policies = (InsurancePolicy.objects.select_related("client")
                    .order_by("client__name"))
    return render(request, "insurance/claim_form.html", {
        "crumbs": [{"label": "Claim Tracker", "url": reverse("clients:claim_list")},
                   {"label": "Raise Claim"}],
        "form": form, "policy": policy, "policies": policies,
        "statuses": InsuranceClaim.STATUS_CHOICES,
    })


@login_required
@require_POST
def claim_update_status(request, claim_id):
    claim = get_object_or_404(InsuranceClaim.objects.select_related("policy__client"), pk=claim_id)
    new_status = request.POST.get("status")
    settled_raw = (request.POST.get("settled_amount") or "").strip()
    settled = None
    if new_status == InsuranceClaim.STATUS_SETTLED and settled_raw:
        try:
            settled = float(settled_raw)
        except ValueError:
            settled = None
    claims_service.advance_stage(claim, new_status, request.user,
                                 settled_amount=settled,
                                 note=(request.POST.get("note") or "").strip())
    # Optional follow-up reminder attached to this update.
    _maybe_add_reminder(request, claim)
    messages.success(request, "Claim updated.")
    return redirect("clients:claim_detail", claim_id=claim.pk)


@login_required
@require_POST
def claim_add_note(request, claim_id):
    claim = get_object_or_404(InsuranceClaim, pk=claim_id)
    claims_service.add_note(claim, request.user, request.POST.get("note"))
    _maybe_add_reminder(request, claim)
    return redirect("clients:claim_detail", claim_id=claim.pk)


def _maybe_add_reminder(request, claim):
    """If the form carried a follow-up date, schedule a reminder for it."""
    raw = (request.POST.get("reminder_at") or "").strip()
    if not raw:
        return
    dt = None
    for fmt in ("%Y-%m-%dT%H:%M", "%Y-%m-%d"):
        try:
            dt = _dt.strptime(raw, fmt)
            break
        except ValueError:
            continue
    if dt is None:
        return
    aware = timezone.make_aware(dt, timezone.get_current_timezone())
    claims_service.create_reminder(claim, request.user, aware,
                                   note=request.POST.get("reminder_note", ""))


@login_required
@require_POST
def claim_add_reminder(request, claim_id):
    claim = get_object_or_404(InsuranceClaim, pk=claim_id)
    _maybe_add_reminder(request, claim)
    messages.success(request, "Follow-up scheduled.")
    return redirect("clients:claim_detail", claim_id=claim.pk)


# Closing a claim follow-up is a task action now (clients:task_set_status) —
# a follow-up IS a task, so it closes wherever every other task does.


@login_required
@require_POST
def claim_upload_document(request, claim_id):
    claim = get_object_or_404(InsuranceClaim.objects.select_related("policy__client"), pk=claim_id)
    f = request.FILES.get("document")
    if not f:
        messages.error(request, "Choose a file to upload.")
        return redirect("clients:claim_detail", claim_id=claim.pk)
    _doc, err = claims_service.upload_document(
        claim, f, request.user, kind=request.POST.get("kind", "other"))
    messages.error(request, err) if err else messages.success(request, "Document uploaded.")
    return redirect("clients:claim_detail", claim_id=claim.pk)


@login_required
def claim_document_download(request, doc_id):
    doc = get_object_or_404(ClaimDocument.objects.select_related("claim"), pk=doc_id)
    from ..services.google_drive import stream_file, DriveNotConfigured
    try:
        data, mime = stream_file(doc.drive_file_id)
    except DriveNotConfigured:
        messages.error(request, "Google Drive is not configured.")
        return redirect("clients:claim_detail", claim_id=doc.claim_id)
    except Exception:
        messages.error(request, "Could not fetch the document.")
        return redirect("clients:claim_detail", claim_id=doc.claim_id)
    resp = HttpResponse(data, content_type=mime or doc.mime or "application/octet-stream")
    resp["Content-Disposition"] = f'inline; filename="{doc.filename}"'
    return resp


@login_required
@require_POST
def claim_delete_document(request, doc_id):
    doc = get_object_or_404(ClaimDocument.objects.select_related("claim"), pk=doc_id)
    claim_id = doc.claim_id
    from ..services.google_drive import delete_file
    try:
        delete_file(doc.drive_file_id)
    except Exception:
        pass
    claims_service.log(doc.claim, request.user, "document_removed", doc.filename)
    doc.delete()
    messages.success(request, "Document removed.")
    return redirect("clients:claim_detail", claim_id=claim_id)


# ─────────────────────────── external policies ───────────────────────────

# How far ahead the dashboard's "Coming up" queue reads.
EXTERNAL_UPCOMING_DAYS = 60


def _can_delete_external(user, policy):
    return is_admin(user) or policy.created_by_id == user.id


@login_required
def external_policy_list(request):
    """Policies our clients hold elsewhere, and what falls due on them next.

    Read one type at a time, like the tracker. "Coming up" is the work queue:
    every premium, renewal, money-back, maturity and vesting in the next 60
    days, read off each live policy's schedule — nothing to keep up to date.
    """
    book = ExternalPolicy.objects.select_related("client")
    kind = request.GET.get("type", "")
    if kind not in dict(ExternalPolicy.TYPE_CHOICES):
        kind = ""
    if kind:
        book = book.filter(policy_type=kind)

    today = timezone.localdate()
    year_out = today + timedelta(days=365)
    # ponytail: every live policy is walked in Python for the queue and tiles —
    # fine for a few thousand; store a next-due column if the book outgrows that.
    live = list(book.filter(status__in=ExternalPolicy.LIVE_STATUSES))
    upcoming = sorted(
        (e for p in live for e in p.events(today, today + timedelta(days=EXTERNAL_UPCOMING_DAYS))),
        key=lambda e: e["date"])
    maturing = [p for p in live if p.maturity_date and today <= p.maturity_date <= year_out]

    rows = book
    q = (request.GET.get("q") or "").strip()
    if q:
        rows = rows.filter(
            Q(policy_number__icontains=q) | name_words_q("client__name", q)
            | Q(insurer__icontains=q) | Q(plan_name__icontains=q))
    status = request.GET.get("status", "")
    if status == "live":
        rows = rows.filter(status__in=ExternalPolicy.LIVE_STATUSES)
    elif status in dict(ExternalPolicy.STATUS_CHOICES):
        rows = rows.filter(status=status)
    else:
        status = ""
    only_maturing = request.GET.get("maturing") == "1"
    if only_maturing:
        rows = rows.filter(status__in=ExternalPolicy.LIVE_STATUSES,
                           maturity_date__range=(today, year_out)).order_by("maturity_date")
    else:
        rows = rows.annotate(_live=Case(
            When(status__in=ExternalPolicy.LIVE_STATUSES, then=0),
            default=1, output_field=IntegerField(),
        )).order_by("_live", "client__name", "start_date")

    page = Paginator(rows, POLICIES_PER_PAGE).get_page(request.GET.get("page"))
    page_params = request.GET.copy()
    page_params.pop("page", None)

    base = reverse("clients:external_policy_list")

    def tab_url(**params):
        """Keep the selected type when a tile is clicked."""
        parts = [f"type={kind}"] if kind else []
        parts += [f"{k}={v}" for k, v in params.items()]
        return f"{base}?{'&'.join(parts)}" if parts else base

    per_type = dict(ExternalPolicy.objects.values_list("policy_type").annotate(n=Count("id")))
    tabs = [{"label": "All", "count": sum(per_type.values()), "url": base, "active": not kind}]
    tabs += [{"label": label, "count": per_type.get(key, 0), "url": f"{base}?type={key}",
              "active": kind == key}
             for key, label in ExternalPolicy.TYPE_CHOICES if per_type.get(key) or kind == key]

    return render(request, "insurance/external_list.html", {
        "crumbs": [{"label": "Insurance Tracker", "url": reverse("clients:policy_list")},
                   {"label": "External Policies"}],
        "kpis": [
            {"label": "External Policies", "value": book.count(), "color": "#4338CA",
             "url": tab_url(), "active": not status and not only_maturing},
            {"label": "In Force", "value": len(live), "color": "#15803D",
             "url": tab_url(status="live"), "active": status == "live"},
            {"label": "Sum Assured", "value": f"₹{inr(sum(p.sum_assured for p in live))}",
             "color": "#0F766E", "sub": "policies in force"},
            {"label": "Due ≤30 days", "color": "#B45309", "url": "#upcoming",
             "value": sum(1 for e in upcoming if (e["date"] - today).days <= 30)},
            {"label": "Maturing ≤1 yr", "value": len(maturing), "color": "#7E22CE",
             "url": tab_url(maturing=1), "active": only_maturing,
             "sub": f"₹{inr(sum(p.maturity_value for p in maturing))} expected"},
        ],
        "policies": page, "page_qs": page_params.urlencode(),
        "upcoming": upcoming, "upcoming_days": EXTERNAL_UPCOMING_DAYS,
        "q": q, "status": status, "kind": kind, "tabs": tabs, "today": today,
    })


@login_required
def external_policy_detail(request, policy_id):
    policy = get_object_or_404(
        ExternalPolicy.objects.select_related("client", "created_by"), pk=policy_id)
    today = timezone.localdate()
    schedule = policy.events(today, today + timedelta(days=2 * 365))
    return render(request, "insurance/external_detail.html", {
        "crumbs": [
            {"label": "Insurance Tracker", "url": reverse("clients:policy_list")},
            {"label": "External Policies", "url": reverse("clients:external_policy_list")},
            {"label": policy.policy_number or f"#{policy.pk}"},
        ],
        "kpis": [
            {"label": "Sum Assured", "value": f"₹{inr(policy.sum_assured)}", "color": "#15803D"},
            {"label": "Premium", "value": f"₹{inr(policy.premium_amount)}", "color": "#B45309",
             "sub": ("per renewal" if policy.is_renewable
                     else policy.get_premium_frequency_display())},
            {"label": "Next Due", "color": "#0369A1",
             "value": f"{schedule[0]['date']:%d %b %Y}" if schedule else "—",
             "sub": schedule[0]["label"] if schedule else "nothing in 2 years"},
            {"label": policy.maturity_label, "color": "#7E22CE",
             "value": f"{policy.maturity_date:%d %b %Y}" if policy.maturity_date else "—",
             "sub": (f"₹{inr(policy.maturity_amount)} expected"
                     if policy.maturity_amount else None)},
        ],
        "policy": policy, "schedule": schedule,
        "reminders": followups.for_source(ExternalPolicy.TASK_SOURCE, policy.pk)[:20],
        "can_delete": _can_delete_external(request.user, policy),
    })


@login_required
def external_policy_form(request, policy_id=None):
    """Add an external policy (``?client=<id>`` pre-picks the client) or edit one."""
    policy = get_object_or_404(ExternalPolicy, pk=policy_id) if policy_id else None
    if request.method == "POST":
        form = ExternalPolicyForm(request.POST, instance=policy)
        if form.is_valid():
            obj = form.save(commit=False)
            if policy is None:
                obj.created_by = request.user
            obj.save()
            messages.success(request, f"External policy {'updated' if policy else 'added'} "
                                      f"for {obj.client.name}.")
            return redirect("clients:external_policy_detail", policy_id=obj.pk)
    else:
        form = ExternalPolicyForm(instance=policy,
                                  initial={"client": request.GET.get("client")} if not policy else None)
    cid = str(form["client"].value() or "")
    back = (reverse("clients:external_policy_detail", args=[policy.pk]) if policy
            else reverse("clients:external_policy_list"))
    return render(request, "insurance/external_form.html", {
        "crumbs": [
            {"label": "Insurance Tracker", "url": reverse("clients:policy_list")},
            {"label": "External Policies", "url": reverse("clients:external_policy_list")},
            {"label": "Edit" if policy else "Add"},
        ],
        "form": form, "policy": policy, "back": back,
        "picked": Client.objects.filter(pk=cid).first() if cid.isdigit() else None,
        "renewable": ExternalPolicy.RENEWABLE,
    })


@login_required
@require_POST
def external_policy_delete(request, policy_id):
    """Admin, or whoever added it. Its reminder tasks go with it (signals)."""
    policy = get_object_or_404(ExternalPolicy.objects.select_related("client"), pk=policy_id)
    if not _can_delete_external(request.user, policy):
        messages.error(request, "Only an admin, or whoever added it, can delete this policy.")
        return redirect("clients:external_policy_detail", policy_id=policy.pk)
    client = policy.client
    policy.delete()
    messages.success(request, f"External policy removed from {client.name}'s record.")
    return redirect("clients:client_profile", client_id=client.pk)
