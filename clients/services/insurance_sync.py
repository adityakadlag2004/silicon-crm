"""Keep the Insurance Tracker in step with sales and renewals.

Two entry points into the tracker feed it automatically:

  * a Health/Life insurance **sale** creates one policy (idempotent per sale,
    keyed on ``InsurancePolicy.source_sale``);
  * a **renewal** logged for a client who has *no* policy of that type on the
    tracker back-fills one, so the old book sold before the tracker existed
    gets captured the first time it renews.

Every date here is measured from the policy's own commencement date — the
sale's ``policy_date`` or the renewal's ``renewal_date`` — never the sale
(approval) date.
"""
from __future__ import annotations

import logging
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from ..models import InsurancePolicy, Renewal, Sale

log = logging.getLogger(__name__)

# Product identity → tracker insurance_type.
_SALE_TYPE = {
    "HEALTH_INS": InsurancePolicy.TYPE_HEALTH,
    "LIFE_INS": InsurancePolicy.TYPE_LIFE,
    "health insurance": InsurancePolicy.TYPE_HEALTH,
    "life insurance": InsurancePolicy.TYPE_LIFE,
}
_RENEWAL_TYPE = {
    Renewal.PRODUCT_TYPE_HEALTH: InsurancePolicy.TYPE_HEALTH,
    Renewal.PRODUCT_TYPE_LIFE: InsurancePolicy.TYPE_LIFE,
}


def _sale_insurance_type(sale: Sale):
    """TYPE_HEALTH / TYPE_LIFE for an insurance sale, else None.

    A sale names the exact plan sold, so a life policy is usually booked under
    a sub-product ("PR Life Pro", parent LIFE_INS). Matching the code alone
    meant those sales created no tracker policy at all — 5 of them on
    production, and they are the largest-cover life policies in the book.
    """
    ref = sale.product_ref
    if ref is not None:
        if ref.code in _SALE_TYPE:
            return _SALE_TYPE[ref.code]
        if ref.parent_id and ref.parent.code in _SALE_TYPE:
            return _SALE_TYPE[ref.parent.code]
    return _SALE_TYPE.get((sale.product or "").strip().lower())


def _plus_one_year(d):
    """Same date next year; 29 Feb → 28 Feb (policy stays continuous)."""
    if not d:
        return None
    try:
        return d.replace(year=d.year + 1)
    except ValueError:
        return d.replace(year=d.year + 1, day=28)


def _paid_through(renewal):
    """When the premium this renewal collected runs out. A half-yearly life
    instalment pays for six months, not a year — a flat +1 year skipped the
    reminder for every instalment in between."""
    if renewal.renewal_end_date or not renewal.renewal_date:
        return renewal.renewal_end_date
    from .tasks import _add_months
    months = Sale.PREMIUM_MODE_MONTHS.get(renewal.frequency, 12)
    return _add_months(renewal.renewal_date, months)


def sync_policy_from_sale(sale: Sale) -> InsurancePolicy | None:
    """Create or update the tracker policy for a Health/Life insurance sale.

    Idempotent: one policy per sale, linked via ``source_sale``. Only approved
    insurance sales are tracked — a pending or rejected sale is not a policy
    yet. Returns the policy, or None when the sale isn't trackable.
    """
    kind = _sale_insurance_type(sale)
    if kind is None or sale.status != Sale.STATUS_APPROVED:
        return None

    start = sale.renewal_basis          # policy_date, or sale date for legacy rows
    number = (sale.policy_number or "").strip() or f"SALE-{sale.pk}"
    policy, _created = InsurancePolicy.objects.get_or_create(
        source_sale=sale,
        defaults={
            "client": sale.client,
            "policy_number": number,
            "insurer": (sale.insurer or "").strip(),
            "insurance_type": kind,
            "status": InsurancePolicy.STATUS_ACTIVE,
        },
    )
    # Refresh the derived fields on every sync so an edited sale stays in step.
    # The policy number comes from the sale now that it's mandatory, so keep it
    # current; a blank sale number never overwrites an existing real one.
    policy.client = sale.client
    policy.insurance_type = kind
    # A sub-product sale names the plan; keep it so the policy row reads as
    # "PR Life Pro" rather than a bare "Life Insurance".
    if sale.product_ref_id and sale.product_ref.parent_id and not policy.plan_name:
        policy.plan_name = sale.product_ref.name
    if (sale.policy_number or "").strip():
        policy.policy_number = number
    if (sale.insurer or "").strip():
        policy.insurer = sale.insurer.strip()
    policy.premium_amount = sale.amount or 0
    policy.sum_insured = sale.cover_amount or 0
    policy.start_date = start
    # A multiyear policy is paid through its whole term — expire the tracker
    # entry when Sale.coverage_end() says, or a 3-year policy reads as due in
    # 12 months and the renewal reminder fires two years early.
    policy.end_date = sale.coverage_end() or _plus_one_year(start)
    policy.relationship_manager = sale.employee
    policy.save()
    return policy


def unsync_policy_for_sale(sale: Sale) -> None:
    """Drop the auto-created policy when a sale is un-approved or deleted.

    Only removes a still-placeholder policy (no real number/insurer entered);
    once someone has curated it, we keep it and just detach the link.
    """
    policy = InsurancePolicy.objects.filter(source_sale=sale).first()
    if not policy:
        return
    # An insurer copied from the sale form isn't curation; one typed on the
    # tracker is.
    untouched = policy.insurer in ("", (sale.insurer or "").strip()) and policy.policy_number in (
        f"SALE-{sale.pk}", (sale.policy_number or "").strip())
    if untouched:
        policy.delete()
    else:
        policy.source_sale = None
        policy.save(update_fields=["source_sale"])


def policy_delete_blockers(policy):
    """What stands in the way of removing `policy`, as plain-language lines.

    Empty means it is safe to delete. A policy with history is not a mistake to
    be tidied away: ``Claim.policy`` CASCADEs, so deleting one would silently
    take live claims and their documents with it, and ``Renewal.policy`` is
    SET_NULL, which would leave premium already collected pointing at nothing.
    """
    blockers = []
    claims = policy.claims.count()
    if claims:
        blockers.append(f"{claims} claim(s) filed against it")
    renewals = policy.renewals.count()
    if renewals:
        blockers.append(f"{renewals} renewal(s) collected against it")
    return blockers


def set_policy_status(policy, status, actor, *, note="") -> None:
    """Mark a policy cancelled (or put it back on the book).

    Cancelling is the honest answer to "this policy is gone" when deleting is
    not: the claims and the premium already collected against it have to stay.
    For a **multiyear** health policy it is also what stops the later years'
    incentive points — ``incentives.accrual_schedule`` reads this status, so
    nothing further is ever scheduled, and no accrual row needs deleting
    because a year is only written on the day it falls due.
    """
    policy.status = status
    if note:
        stamp = f"{timezone.localdate():%d %b %Y}: {policy.get_status_display()} — {note}"
        policy.notes = f"{policy.notes}\n{stamp}".strip()
    policy._audit_actor = actor      # picked up by the AuditLog signal
    policy.save(update_fields=["status", "notes"])


def delete_policy(policy, actor, *, with_sale=False) -> list:
    """Remove a wrongly-created tracker policy, optionally with the sale behind it.

    The case this exists for: an employee books a Health policy under Life by
    mistake, the sale is approved, and ``sync_policy_from_sale`` writes a policy
    into the wrong book. Deleting the policy alone is only half the correction —
    the sale still counts as Life business in the margin reports, the incentive
    it paid and the client's Portfolio, and re-running
    ``backfill_insurance_policies`` would put the policy straight back. So the
    sale can go with it.

    Returns the blockers that stopped the delete (empty list = deleted).
    """
    blockers = policy_delete_blockers(policy)
    if blockers:
        return blockers
    sale = policy.source_sale
    policy._audit_actor = actor      # picked up by the AuditLog signal
    policy.delete()
    if with_sale and sale is not None:
        # Deleted after the policy, so delete_sale's own unsync finds nothing
        # left to do rather than racing this one.
        from .sales import delete_sale
        delete_sale(sale, actor)
    return []


def client_health_life_policies(client):
    """Active-ish Health/Life policies for a client, newest first — the list
    the add-renewal screen shows once a client is picked."""
    return (
        InsurancePolicy.objects
        .filter(client=client, insurance_type__in=[InsurancePolicy.TYPE_HEALTH,
                                                   InsurancePolicy.TYPE_LIFE])
        .order_by("-start_date", "-id")
    )


def sync_policy_from_renewal(renewal: Renewal) -> InsurancePolicy | None:
    """Back-fill a tracker policy from a renewal when the client has none.

    A renewal is logged against an existing policy; if the tracker doesn't know
    that policy yet (old book, sold before the tracker), create it so the
    client's insurance shows up. If a policy of that type already exists we
    leave it alone — the renewal is against it, not a new one.
    """
    kind_name = renewal.insurance_kind          # robust to legacy rows
    kind = {"health": InsurancePolicy.TYPE_HEALTH,
            "life": InsurancePolicy.TYPE_LIFE}.get(kind_name)
    if kind is None:
        return None
    existing = InsurancePolicy.objects.filter(
        client=renewal.client, insurance_type=kind).first()
    if existing:
        return existing

    start = renewal.renewal_date
    return InsurancePolicy.objects.create(
        client=renewal.client,
        policy_number=f"RENEWAL-{renewal.pk}",
        insurer="",
        plan_name=(renewal.product_name or "").strip(),
        insurance_type=kind,
        status=InsurancePolicy.STATUS_ACTIVE,
        premium_amount=renewal.premium_amount or 0,
        start_date=start,
        end_date=_paid_through(renewal),
        relationship_manager=renewal.employee,
        notes="Auto-created from a renewal entry — confirm the policy details.",
    )


# One renewal per policy per cycle. A yearly policy collected twice inside ~10
# months is a double entry, not two renewals; the shorter frequencies scale the
# same way. Deliberately loose — a genuine early renewal is rarer than a staff
# member entering the same receipt twice.
_CYCLE_DAYS = {
    Renewal.FREQUENCY_YEARLY: 300,
    Renewal.FREQUENCY_HALF_YEARLY: 150,
    Renewal.FREQUENCY_QUARTERLY: 75,
    Renewal.FREQUENCY_MONTHLY: 25,
}


def find_policy_by_number(number, client=None):
    """The tracker policy carrying `number` (client-scoped when given).

    Normalises the way ``InsurancePolicy.save()`` does, so a typed "ins123 "
    finds the stored "INS123" instead of creating a second policy for it.
    """
    number = (number or "").strip().upper()
    if not number:
        return None
    qs = InsurancePolicy.objects.filter(policy_number=number)
    if client is not None:
        qs = qs.filter(client=client)
    return qs.select_related("client").first()


def duplicate_renewal(*, client, renewal_date, frequency, policy=None,
                      policy_number="", exclude_pk=None):
    """The renewal this one would duplicate, or None.

    Checked BEFORE the row is written, by both the web view and the app API —
    the two never share a save path, so a guard on either one alone leaves the
    other door open.

    A duplicate is the same *policy* collected again inside one renewal cycle.
    When no policy is picked, a typed number that already exists on the tracker
    identifies the policy just as well — that is the case worth catching, since
    it is exactly how the same policy gets entered twice under two numbers.
    """
    policy = policy or find_policy_by_number(policy_number, client)
    if policy is None or not renewal_date:
        return None
    window = timedelta(days=_CYCLE_DAYS.get(frequency, 300))
    qs = Renewal.objects.filter(
        policy=policy,
        renewal_date__gt=renewal_date - window,
        renewal_date__lt=renewal_date + window,
    ).select_related("employee__user")
    if exclude_pk:
        qs = qs.exclude(pk=exclude_pk)
    return qs.order_by("-renewal_date").first()


def duplicate_message(existing):
    """Plain-language warning naming the renewal already on file."""
    who = ""
    if existing.employee_id and existing.employee.user_id:
        who = f" by {existing.employee.user.get_full_name() or existing.employee.user.username}"
    number = existing.policy.policy_number if existing.policy_id else "this policy"
    return (
        f"Already added: policy {number} was renewed on "
        f"{existing.renewal_date:%d %b %Y} (₹{existing.premium_amount:,.0f} collected "
        f"{existing.premium_collected_on:%d %b %Y}{who}). "
        f"Check the renewals list before adding it again."
    )


def _advance_cover(policy, renewal):
    """Move a policy's expiry to the period the collected renewal has paid for.

    Without this the tracker's ``end_date`` stays at whatever the policy was
    first created with, so "Expiring ≤30d" goes stale after the first renewal
    and ``renewal_reminders`` keeps chasing a premium already in the bank.
    Only ever moves the date *forward* — back-entering an old renewal must not
    pull live cover backwards.
    """
    new_end = _paid_through(renewal)
    if not new_end or (policy.end_date and new_end <= policy.end_date):
        return
    policy.end_date = new_end
    fields = ["end_date"]
    # A lapsed policy whose premium was just collected is in force again.
    # Cancelled/matured are deliberate end-states and stay put.
    if policy.status == InsurancePolicy.STATUS_LAPSED:
        policy.status = InsurancePolicy.STATUS_ACTIVE
        fields.append("status")
    policy.save(update_fields=fields)


def link_renewal_to_policy(renewal, *, selected_policy_id=None, new_policy_number=""):
    """Attach a renewal to a policy on the tracker.

    Priority:
      1. an existing policy the user ticked (``selected_policy_id``) — the
         renewal is logged against it;
      2. otherwise, for a Health/Life renewal, create a policy — using the
         ``new_policy_number`` the user typed when the client had none, else a
         placeholder — and link to it;
      3. non-insurance renewals link to nothing.

    Sets and saves ``renewal.policy``. Returns the policy, or None.
    """
    kind_name = renewal.insurance_kind
    kind = {"health": InsurancePolicy.TYPE_HEALTH,
            "life": InsurancePolicy.TYPE_LIFE}.get(kind_name)
    if kind is None:
        return None          # "Other" renewals (FD etc.) carry no policy

    # A typed number already on the client's tracker IS that policy. Creating
    # a second one for it is how one policy ends up listed twice — the
    # duplicate check already reads a typed number this way.
    if not selected_policy_id and new_policy_number:
        found = find_policy_by_number(new_policy_number, renewal.client)
        if found and found.insurance_type == kind:
            selected_policy_id = found.pk

    if selected_policy_id:
        # The ticked policy must match this renewal's product line AND belong
        # to the client — otherwise a Health policy could silently absorb a
        # Life renewal (the pre-selection bug). On any mismatch, ignore the
        # selection and fall through to creating the right-type policy.
        policy = InsurancePolicy.objects.filter(
            pk=selected_policy_id, client=renewal.client,
            insurance_type=kind).first()
        if policy:
            renewal.policy = policy
            renewal.save(update_fields=["policy"])
            _advance_cover(policy, renewal)
            return policy

    number = (new_policy_number or "").strip()
    policy = InsurancePolicy.objects.create(
        client=renewal.client,
        policy_number=number or f"RENEWAL-{renewal.pk}",
        insurer="",
        plan_name=(renewal.product_name or "").strip(),
        insurance_type=kind,
        status=InsurancePolicy.STATUS_ACTIVE,
        premium_amount=renewal.premium_amount or 0,
        start_date=renewal.renewal_date,
        end_date=_paid_through(renewal),
        relationship_manager=renewal.employee,
        notes="Auto-created from a renewal entry — confirm the policy details.",
    )
    renewal.policy = policy
    renewal.save(update_fields=["policy"])
    return policy


def renewal_product_type(product):
    """(Renewal.product_type, product_name) for a Product row."""
    name = (product.name or "").strip().lower()
    if product.code == "HEALTH_INS" or name == "health insurance":
        return Renewal.PRODUCT_TYPE_HEALTH, None
    if product.code == "LIFE_INS" or name == "life insurance":
        return Renewal.PRODUCT_TYPE_LIFE, None
    return Renewal.PRODUCT_TYPE_OTHER, product.name


def book_renewal(actor, *, client, product, premium_amount, renewal_date, frequency, employee,
                 notes="", policy_id=None, policy_number=""):
    """Save a renewal and file it against its tracker policy — the app and Thunder AI.

    The duplicate check (`duplicate_renewal`) is the caller's: each door asks
    its own way before calling this.
    """
    product_type, product_name = renewal_product_type(product)
    renewal = Renewal.objects.create(
        client=client, product_ref=product, product_type=product_type, product_name=product_name,
        renewal_date=renewal_date, frequency=frequency, premium_amount=premium_amount,
        employee=employee, notes=(notes or "").strip() or None, created_by=actor,
    )
    # A tracker hiccup must not lose the renewal just saved. A savepoint, so a
    # caller's surrounding transaction survives the failure.
    try:
        with transaction.atomic():
            link_renewal_to_policy(renewal, selected_policy_id=policy_id, new_policy_number=policy_number)
    except Exception:
        log.exception("renewal %s: linking it to the tracker failed", renewal.pk)
        renewal.refresh_from_db(fields=["policy"])  # whatever was half-set is gone
    return renewal
