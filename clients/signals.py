from django.db.models.signals import pre_save, post_save, post_delete
from django.dispatch import receiver
from django.db.models import Sum, Q
from .models import Sale, Client, Notification, Employee, Product, AuditLog, Lead, ExternalPolicy, InsuranceClaim, InsurancePolicy, Renewal, Task
from django.contrib.auth import get_user_model
from django.urls import reverse

# What update_client_status derives — and the only columns it may write.
# lumsum_investment is deliberately absent: it is curated, never derived.
HOLDINGS_FIELDS = ("sip_amount", "life_cover", "health_cover", "motor_insured_value", "pms_amount",
                   "sip_status", "life_status", "health_status", "motor_status", "pms_status")


@receiver([post_save, post_delete], sender=Sale)
def update_client_status(sender, instance, **kwargs):
    """Recompute what a client holds from their approved sales.

    The Portfolio cards on the client profile read these columns, so anything
    this function forgets is invisible on the profile no matter how many sales
    were booked.
    """
    client = instance.client
    # Only approved sales define what products a client actually holds.
    sales = Sale.objects.filter(client=client, status=Sale.STATUS_APPROVED)

    code_to_name = {p.code: p.name for p in Product.objects.all().only("code", "name")}

    def _line_q(product_code, fallback_name):
        """Every sale belonging to a product line, sub-products included.

        A sale names the exact plan sold ("PR Life Pro", parent LIFE_INS), so
        matching on the code alone counted none of them and a client with a
        crore of cover read as holding no life insurance. Same roll-up rule the
        incentive rules and campaigns already use (`product_ref__parent_id`).
        """
        product_name = code_to_name.get(product_code, fallback_name)
        return (Q(product_ref__code=product_code)
                | Q(product_ref__parent__code=product_code)
                | Q(product=product_name))

    def _sum_amount(product_code, fallback_name, field_name):
        amount = sales.filter(_line_q(product_code, fallback_name)).aggregate(
            total=Sum(field_name))["total"]
        return amount or 0

    def _holds(product_code, fallback_name):
        return sales.filter(_line_q(product_code, fallback_name)).exists()

    client.sip_amount = _sum_amount("SIP", "SIP", "amount")
    # `lumsum_investment` is deliberately NOT derived here. Unlike the others it
    # has never been signal-owned: it is typed on the client add/edit form and
    # carries figures from the original data import, so 47 clients hold a real
    # lumpsum with no lumpsum sale behind it. Deriving it would have erased
    # Rs 34.3 lakh across 22 clients on the next save of any of their sales.
    # The profile shows lumpsum from the sales book already — services/holdings
    # computes it live and never reads this column.
    client.life_cover = _sum_amount("LIFE_INS", "Life Insurance", "cover_amount")
    client.health_cover = _sum_amount("HEALTH_INS", "Health Insurance", "cover_amount")
    client.motor_insured_value = _sum_amount("MOTOR_INS", "Motor Insurance", "amount")
    client.pms_amount = _sum_amount("PMS", "PMS", "amount")

    # The Portfolio cards read the sales book and nothing else. (The RTA SIP
    # register used to override sip_amount here; the whole RTA-feed module was
    # removed 2026-09-02.)

    # For an investment the amount IS the holding, so a zero is a real zero.
    client.sip_status = client.sip_amount > 0
    client.pms_status = client.pms_amount > 0
    # Insurance is different: "do they hold a policy" and "how much cover" are
    # two questions, and cover_amount is blank on a small tail of sales. Keying
    # the flag off cover alone told those clients they had no policy at all.
    client.life_status = client.life_cover > 0 or _holds("LIFE_INS", "Life Insurance")
    client.health_status = client.health_cover > 0 or _holds("HEALTH_INS", "Health Insurance")
    client.motor_status = (client.motor_insured_value > 0
                           or _holds("MOTOR_INS", "Motor Insurance"))

    # Write only what was derived. `client` is the sale's own copy, loaded
    # whenever the sale was; client.save() wrote every column of that copy
    # back, silently undoing any edit made to the client since (a phone fixed,
    # a remapping, a curated lumpsum) and stamping edited_at, so every client
    # with a sale read as "edited". An update also can't resurrect a client
    # deleted underneath the sale, which a full save() would re-insert.
    Client.objects.filter(pk=client.pk).update(**{f: getattr(client, f) for f in HOLDINGS_FIELDS})


@receiver(post_save, sender=Notification)
def push_on_notification(sender, instance, created, **kwargs):
    """Mirror every new in-app notification as an FCM push to the recipient's
    registered devices (Android app). No-op when Firebase isn't configured.

    Senders that deliver their own push (e.g. send_followup_reminders' ringing
    alarm) set `_skip_push` on the instance before save to avoid a duplicate
    tray notification while keeping the in-app Notification row."""
    if not created or getattr(instance, "_skip_push", False):
        return
    try:
        from .services.push import send_push_to_user
        send_push_to_user(
            instance.recipient,
            title=instance.title,
            body=instance.body,
            link=instance.link or "",
        )
    except Exception:
        # Push delivery must never break the transaction that created the
        # notification (sale save, lead assignment, etc.).
        import logging
        logging.getLogger(__name__).exception("Push notification dispatch failed")


@receiver(post_save, sender=Sale)
def notify_admins_on_sale(sender, instance, created, **kwargs):
    if not created:
        return

    User = get_user_model()
    # Deep-link admins to the sales screen (pending ones need approval).
    # The app routes "/clients/sales/…" to the native Sales screen; on the
    # web it opens the approvals page.
    try:
        sales_url = reverse("clients:approve_sales") if instance.status == Sale.STATUS_PENDING \
            else reverse("clients:all_sales")
    except Exception:
        sales_url = ""

    employee_name = getattr(instance.employee, "user", None)
    if employee_name and hasattr(employee_name, "username"):
        employee_name = employee_name.username
    else:
        employee_name = str(instance.employee)

    client_name = getattr(instance.client, "name", str(instance.client))
    amount_display = f"₹{instance.amount}"

    body = (
        f"{employee_name} logged a {instance.product} sale of {amount_display} "
        f"for client {client_name}."
    )

    admin_users = set(User.objects.filter(is_superuser=True))
    admin_users.update(
        User.objects.filter(employee__role="admin")
    )

    for admin_user in admin_users:
        Notification.objects.create(
            recipient=admin_user,
            title="New sale recorded",
            body=body,
            link=sales_url,
            related_sale=instance,
        )

# NOTE: month-close moved to services/targets.py (close_month command wraps it).


# ────────────────────────────────────────────────────────────────────────────
# Audit log: track Sale status transitions (approve/reject/etc).
# Capture the previous status in pre_save, then write the audit row in post_save.
# ────────────────────────────────────────────────────────────────────────────

@receiver(pre_save, sender=Sale)
def _audit_capture_old_sale_status(sender, instance, **kwargs):
    if not instance.pk:
        instance._audit_old_status = None
        return
    try:
        prev = Sale.objects.only("status").get(pk=instance.pk)
        instance._audit_old_status = prev.status
    except Sale.DoesNotExist:
        instance._audit_old_status = None


_AUDIT_ACTION_BY_NEW_STATUS = {
    "approved": AuditLog.ACTION_SALE_APPROVED,
    "rejected": AuditLog.ACTION_SALE_REJECTED,
    "pending":  AuditLog.ACTION_SALE_PENDING,
}


@receiver(post_save, sender=Sale)
def _audit_log_sale_status_change(sender, instance, created, **kwargs):
    old_status = getattr(instance, "_audit_old_status", None)
    new_status = instance.status
    if created or old_status == new_status:
        return  # only log actual transitions

    action = _AUDIT_ACTION_BY_NEW_STATUS.get(new_status)
    if not action:
        return

    actor = getattr(instance, "_audit_actor", None)
    summary = (
        f"Sale #{instance.pk} for {instance.client.name if instance.client_id else '?'}: "
        f"{old_status} → {new_status}"
    )
    details = {
        "from": old_status,
        "to": new_status,
        "amount": str(instance.amount),
        "product": instance.product or "",
        "employee_id": instance.employee_id,
    }
    if new_status == "rejected" and instance.rejection_reason:
        details["rejection_reason"] = instance.rejection_reason

    AuditLog.objects.create(
        action=action,
        actor=actor,
        target_model="Sale",
        target_id=instance.pk,
        summary=summary,
        details=details,
    )


@receiver(post_delete, sender=Sale)
def _audit_log_sale_delete(sender, instance, **kwargs):
    actor = getattr(instance, "_audit_actor", None)
    AuditLog.objects.create(
        action=AuditLog.ACTION_SALE_DELETED,
        actor=actor,
        target_model="Sale",
        target_id=instance.pk,
        summary=f"Sale #{instance.pk} deleted (was {instance.status})",
        details={
            "was_status": instance.status,
            "amount": str(instance.amount),
            "product": instance.product or "",
            "employee_id": instance.employee_id,
        },
    )


@receiver(post_delete, sender=InsurancePolicy)
def _audit_log_policy_delete(sender, instance, **kwargs):
    """A removed policy leaves only this row behind — and the Django admin
    deletes policies too, so the trail is hung off the model, not the view."""
    AuditLog.objects.create(
        action=AuditLog.ACTION_POLICY_DELETED,
        actor=getattr(instance, "_audit_actor", None),
        target_model="InsurancePolicy",
        target_id=instance.pk,
        summary=(f"Policy {instance.policy_number} "
                 f"({instance.get_insurance_type_display()}) deleted"),
        details={
            "policy_number": instance.policy_number,
            "insurance_type": instance.insurance_type,
            "insurer": instance.insurer or "",
            "client_id": instance.client_id,
            "source_sale_id": instance.source_sale_id,
            "premium_amount": str(instance.premium_amount),
            "sum_insured": str(instance.sum_insured),
        },
    )


@receiver(post_delete, sender=Client)
def _audit_log_client_delete(sender, instance, **kwargs):
    actor = getattr(instance, "_audit_actor", None)
    AuditLog.objects.create(
        action=AuditLog.ACTION_CLIENT_DELETED,
        actor=actor,
        target_model="Client",
        target_id=instance.pk,
        summary=f"Client #{instance.pk} '{instance.name}' deleted",
        details={"name": instance.name, "phone": instance.phone or "", "email": instance.email or ""},
    )

    # Best-effort: rename the linked Drive folder to flag it as archived.
    if instance.drive_folder_id:
        try:
            from .services.google_drive import archive_client_folder
            archive_client_folder(instance.drive_folder_id, instance.name, instance.pk)
        except Exception:
            pass  # Drive lifecycle should never block a CRM deletion


@receiver(post_delete, sender=Lead)
@receiver(post_delete, sender=InsuranceClaim)
@receiver(post_delete, sender=ExternalPolicy)
def _delete_followup_tasks(sender, instance, **kwargs):
    """A follow-up is a Task pointed at a record by source_kind/source_id, not
    a child row, so nothing cascades when that record is deleted. Without this
    a deleted lead leaves its follow-ups behind to ring on someone's phone."""
    from .services import followups

    kind = {Lead: followups.LEAD, InsuranceClaim: followups.CLAIM}.get(
        sender, ExternalPolicy.TASK_SOURCE)
    Task.objects.filter(source_kind=kind, source_id=instance.pk).delete()


@receiver(post_save, sender=Renewal)
def _close_renewal_upload_task(sender, instance, **kwargs):
    """Ticking "policy submitted to Drive" closes the reminder chasing it.

    `renewal_upload_reminders` raises one task four days after a renewal is
    entered. A reminder that keeps standing after the work is done is the
    thing people learn to ignore, and the tick is saved from the edit form,
    the app and the admin — only the model sees all three.
    """
    if not instance.policy_doc_submitted:
        return
    from django.utils import timezone as _tz

    Task.objects.filter(
        assign_group=f"renupl:{instance.pk}", is_deleted=False,
    ).exclude(status=Task.STATUS_COMPLETED).update(
        status=Task.STATUS_COMPLETED, completed_at=_tz.now(),
    )
