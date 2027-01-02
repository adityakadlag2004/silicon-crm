"""What a running campaign says to people, once a day (`campaign_nudges`).

Every message is read off `campaign_board.board`, so a nudge can never quote a
figure the board does not show. Nothing here fires for a campaign that is
switched off: a draft is the admin's alone, notifications included.

  * **Fort nudges** — 7 and again 2 days before each checkpoint, a task for
    everyone at least half-way to that fort and not yet there ("₹40,000 more
    SIP to win तोरणा"). A window, not an exact day, so a missed morning still
    sends it; the stage is in the dedup key so each rings once. Far from the
    fort, a nudge is noise people learn to swipe away.
  * **Pending accounts** — a client added in the campaign with no approved SIP
    7 days on gets one follow-up task for its mapped employee (the admins if it
    is unmapped): its first SIP is what makes it a new account. The task
    closes itself once that sale is approved.
  * **Monday** — each participant's standings as a tray notification, and one
    task for the admins to type the AUM / Live SIP figures if they are a week
    old (there is no feed for either).
  * **19 February** (Shiv Jayanti) — the current leaders, to everyone.

Tasks are MEDIUM (HIGH re-rings every four hours — a storm for a nudge) and
carry a due time, so `tasks_ring_due` rings each one once at that minute.
`Task.assign_group` is 32 chars: keep the prefixes short.
"""
from datetime import time, timedelta

from django.utils import timezone

from ..models import Campaign, CampaignTarget, Employee, Notification, Task, TaskCategory
from ..templatetags.custom_filters import inr
from . import campaign_board
from .followups import system_user
from .tasks import create_notification

FORT_STAGES = (7, 2)          # days before a fort's date
REACH = 50                    # % of the fort's figure that makes a nudge worth sending
PENDING_AFTER_DAYS = 7
FIGURES_STALE_DAYS = 6
FORT_TIME, PENDING_TIME, FIGURES_TIME = time(10, 0), time(11, 0), time(12, 0)
SHIV_JAYANTI = (2, 19)
MONDAY = 0


def live_campaigns(today):
    return list(Campaign.objects.filter(is_active=True, start_date__lte=today, end_date__gte=today)
                .prefetch_related("targets"))


def _category():
    cat, _ = TaskCategory.objects.get_or_create(
        name="Campaign", defaults={"color": "#B45309", "icon": "bi-flag-fill",
                                   "description": "Auto-generated campaign nudges: forts and pending accounts."})
    return cat


def _task(key, emp, title, description, due_date, due_time, client=None):
    """One task row for `emp` in group `key`, unless that row already exists."""
    if Task.objects.filter(assign_group=key, assigned_to=emp, is_deleted=False).exists():
        return None
    return Task.objects.create(
        title=title[:255], description=description, category=_category(), created_by=system_user(),
        assigned_to=emp, client=client, due_date=due_date, due_time=due_time,
        priority=Task.PRIORITY_MEDIUM, assign_group=key,
    )


def _notify(user, title, body, link):
    """A tray notification, once per title per person."""
    if Notification.objects.filter(recipient=user, title=title).exists():
        return False
    create_notification(user, title, body, link=link, event=None, ring=False)
    return True


def _gap(f):
    left = f["value"] - f["total"]
    return f"₹{inr(left)} more SIP" if f["metric"] == "sip" else f"{left:.0f} more new account{'s' if left != 1 else ''}"


def fort_nudges(camp, b, today):
    made = 0
    for row in b["standings"]:
        for f in row["forts"]:
            days = (f["by_date"] - today).days
            stage = next((s for s in sorted(FORT_STAGES) if 0 <= days <= s), None)
            if stage is None or f["state"] != "open" or f["progress"] < REACH:
                continue
            sip = f["metric"] == "sip"
            what = "SIP" if sip else "New accounts"
            so_far = ("Your SIP total so far: ₹" + inr(f["total"]) if sip
                      else "Active new accounts so far: %d" % f["total"])
            title = f"🚩 {f['label']} ({what}): {_gap(f)} by {f['by_date']:%d %b}"
            body = (f"{camp.name}: you are {f['progress']:.0f}% of the way to {f['label']} for {what} — "
                    f"{_gap(f)} by {f['by_date']:%d %b %Y} wins it. {so_far}.\n"
                    f"The board: /clients/campaigns/board/")
            if _task(f"fort:{f['pk']}:{row['employee'].pk}:{stage}", row["employee"], title, body, today, FORT_TIME):
                made += 1
    return made


def pending_chase(camp, b, today):
    """One task per pending client a week on; close the ones that have since sold."""
    made = 0
    admins = list(Employee.objects.filter(active=True, role=Employee.Role.ADMIN))
    for c in b["pending_accounts"]:
        if timezone.localtime(c.created_at).date() > today - timedelta(days=PENDING_AFTER_DAYS):
            continue
        owners = [c.mapped_to] if c.mapped_to and c.mapped_to.active else admins
        title = f"New account pending · {c.name}: no SIP yet"
        body = (f"{c.name} was added on {timezone.localtime(c.created_at):%d %b} and has no approved SIP. "
                f"It counts as a new account in {camp.name} once its first SIP is approved.\n"
                f"/clients/clients/{c.pk}/")
        for emp in owners:
            if _task(f"pacc:{c.pk}", emp, title, body, today, PENDING_TIME, client=c):
                made += 1
    return made


def close_sold_chases(camp):
    """A pending-account task closes itself once the client's first SIP is
    approved — a chase that outlives the sale is the one people stop reading."""
    from ..models import Sale
    sold = Sale.objects.filter(campaign_board._product_q("SIP"), status=Sale.STATUS_APPROVED).values("client_id")
    return (Task.objects.filter(assign_group__startswith="pacc:", client_id__in=sold, is_deleted=False)
            .exclude(status__in=[Task.STATUS_COMPLETED, Task.STATUS_CANCELLED])
            .update(status=Task.STATUS_COMPLETED, completed_at=timezone.now()))


def weekly_standings(camp, b, today):
    if today.weekday() != MONDAY:
        return 0
    ranked = sorted(b["standings"], key=lambda r: r["campaign_total"], reverse=True)
    sent = 0
    for place, row in enumerate(ranked, 1):
        user = row["employee"].user
        parts = [f"{inr(row['campaign_total'])} pts — #{place} of {len(ranked)} on points"]
        sip = next((p["slab"] for p in row["points"] if p["key"] == "sip" and p["slab"]), None)
        if sip and sip["name"]:
            parts.append(f"SIP {sip['name']}" + (f", ₹{inr(sip['gap'])} → {sip['next']}" if sip["next"] else ""))
        won = [f["label"] for f in row["forts"] if f["state"] == "won"]
        if won:
            parts.append("forts won: " + ", ".join(won))
        nxt = next((f for f in sorted(row["forts"], key=lambda f: f["by_date"])
                    if f["state"] == "open"), None)
        if nxt:
            parts.append(f"next: {nxt['label']} — {_gap(nxt)} by {nxt['by_date']:%d %b}")
        if _notify(user, f"{camp.name} · your week ({today:%d %b})", " · ".join(parts),
                   "/clients/campaigns/board/"):
            sent += 1
    return sent


def leaders_announcement(camp, b, today):
    if (today.month, today.day) != SHIV_JAYANTI:
        return 0
    lead = b["leaders"]
    bits = []
    for key, label, fmt in (("campaign_total", "Points", lambda v: f"{inr(v)} pts"),
                            ("sip", "SIP", lambda v: f"₹{inr(v)}"),
                            ("cob", "COB", lambda v: f"₹{inr(v)}"),
                            ("accounts", "New accounts", lambda v: f"{v:.0f}")):
        row = lead.get(key)
        if row and row[key]:
            bits.append(f"{label}: {row['employee']} ({fmt(row[key])})")
    if not bits:
        return 0
    title, body = f"शिवजयंती · {camp.name} — today's leaders", " · ".join(bits)
    sent = 0
    for emp in Employee.objects.filter(active=True).select_related("user"):
        if emp.user.is_active and _notify(emp.user, title, body, "/clients/campaigns/board/"):
            sent += 1
    return sent


def figures_reminder(camp, today):
    """Monday: AUM and the Live SIP book are typed by hand — ask for them when
    they are a week old."""
    if today.weekday() != MONDAY:
        return 0
    stale = [t for t in camp.targets.all() if t.metric in CampaignTarget.TYPED and not t.by_date
             and (t.actual_on is None or t.actual_on < today - timedelta(days=FIGURES_STALE_DAYS))]
    if not stale:
        return 0
    names = ", ".join(t.label or t.get_metric_display() for t in stale)
    made = 0
    for admin in Employee.objects.filter(active=True, role=Employee.Role.ADMIN):
        if _task(f"cfig:{camp.pk}:{today:%y%m%d}", admin, f"{camp.name}: type this week's {names}",
                 f"There is no feed for {names}. Type the latest figure and its date under Targets on "
                 f"/clients/campaigns/{camp.pk}/preview/#targets so the board's cards are current.",
                 today, FIGURES_TIME):
            made += 1
    return made


def run(today=None):
    """Everything above, for every switched-on campaign running today."""
    today = today or timezone.localdate()
    out = {"forts": 0, "pending": 0, "closed": 0, "weekly": 0, "leaders": 0, "figures": 0}
    for camp in live_campaigns(today):
        b = campaign_board.board(camp, today)
        out["forts"] += fort_nudges(camp, b, today)
        out["pending"] += pending_chase(camp, b, today)
        out["closed"] += close_sold_chases(camp)
        out["weekly"] += weekly_standings(camp, b, today)
        out["leaders"] += leaders_announcement(camp, b, today)
        out["figures"] += figures_reminder(camp, today)
    return out
