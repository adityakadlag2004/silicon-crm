"""Thunder search — the navbar's one box for every screen and record.

Two halves, one endpoint (`views.thunder.thunder_search`):

* **Pages.** `MODULES` is the registry of every screen worth jumping to, each
  with the words people actually type for it ("mediclaim", "expiring",
  "commission"). Gated on the same `nav` flags the menu uses
  (`context_processors.nav`), so search never offers a page the menu hides.
  Matching is word-by-word — exact, prefix, substring, then typo-tolerant
  (difflib against the registry's own vocabulary) — so "renwl", "ap sale" and
  "policy expiring" all land.
* **Records.** Clients, leads, policies and (admins) team members, by name
  words in any order, phone digits, PAN or policy number — scoped the way
  their own list screens scope them.

The AI assistant's `find_page` tool reads the same registry, so the bot and
the box can never disagree about where something lives.
"""
import difflib
import re
from functools import lru_cache

from django.db.models import Q
from django.urls import reverse

# (label, url name [+ "?query" / "#anchor"], section, bootstrap icon, extra words, nav gate)
# The gate is a key of context_processors.nav()["nav"]; None = everyone signed in.
_RAW = [
    # Dashboards
    ("Dashboard", "@dashboard", "Home", "speedometer2", "home overview agenda today my day pipeline", None),
    ("Calendar", "employee_calendar_page", "Home", "calendar3", "schedule events meetings birthdays renewals agenda month", None),
    ("My Profile", "my_profile", "Home", "person-badge", "me account details emergency contact skills", None),
    ("Getting Started", "getting_started", "Home", "compass", "help guide tutorial onboarding how to", None),
    # Clients
    ("All Clients", "all_clients", "Clients", "people-fill", "customers book list investors directory", None),
    ("My Clients", "my_clients", "Clients", "person-check-fill", "mapped assigned customers mine", "show_my_clients"),
    ("Households", "family_list", "Clients", "house-heart-fill", "family families group relatives members", None),
    ("Tax Harvesting", "tax_harvest_list", "Clients", "piggy-bank-fill", "ltcg capital gains 112a harvest exemption equity", None),
    ("Add Tax Harvest", "tax_harvest_add", "Clients", "plus-circle", "record ltcg harvest new", None),
    ("Add Client", "add_client", "Clients", "person-plus-fill", "new client create customer onboard register", None),
    ("KYC Issues", "client_kyc_issues", "Clients", "person-vcard", "pan missing dob date of birth phone email duplicates merge data quality cleanup", None),
    ("Find & Merge Duplicates", "client_kyc_issues", "Clients", "union", "merge duplicate clients combine same person", "is_admin"),
    ("Bulk Reassign", "bulk_reassign", "Clients", "arrow-left-right", "transfer mapping move clients employee reassign map", "show_bulk_reassign"),
    ("Client Analysis", "client_analysis", "Clients", "pie-chart-fill", "analytics products held export csv segmentation", "can_analysis"),
    # Leads
    ("Lead Pipeline", "lead_management", "Leads", "funnel-fill", "leads prospects spanco suspect approach negotiation conclusion order", "can_leads"),
    ("Lead Board", "lead_board", "Leads", "kanban", "kanban spanco columns stages leads", "can_leads"),
    ("Pipeline Report", "lead_pipeline_report", "Leads", "bar-chart-steps", "funnel conversion win rate stalled leads analytics", "can_leads"),
    ("Add Lead", "lead_create", "Leads", "person-plus", "new lead prospect create", "can_leads"),
    ("Import Leads", "lead_bulk_import", "Leads", "upload", "bulk import csv excel upload leads", "can_leads"),
    # Sales
    ("All Sales", "all_sales", "Sales", "receipt", "business booked transactions sold list", None),
    ("Add Sale", "@add_sale", "Sales", "plus-circle-fill", "new sale book business sip lumpsum health life insurance", None),
    ("Approve Sales", "approve_sales", "Sales", "check-circle-fill", "pending approval verify reject sales", "can_approve"),
    ("Call Follow-ups", "my_call_followups", "Sales", "telephone-forward-fill", "calls callbacks reminders phone dial missed", None),
    ("Incentive Calculator", "incentive_calculator", "Incentives", "calculator-fill", "points earn what if commission bonus how much", None),
    ("Campaign Board", "campaign_board", "Incentives", "flag-fill", "jfm leaderboard forts rank targets traction new accounts cob sip campaign standings", None),
    ("Future Points", "future_points", "Incentives", "hourglass-split", "multiyear accrual owed pending points statement", None),
    ("Life Bonus Status", "future_points#life-bonus", "Incentives", "graph-up-arrow", "fy ladder prize life bonus rung", "can_incentives"),
    ("Incentive Structure", "incentive_structure", "Incentives", "diagram-3-fill", "rules slabs rates commission structure", "can_incentives"),
    ("Incentive Payout", "incentive_payout", "Incentives", "cash-stack", "salary bill pay month payout bonus release", "can_incentives"),
    ("Incentive Rules", "manage_incentive_rules", "Incentives", "trophy-fill", "rules slabs configure points", "can_incentives"),
    ("Campaigns", "manage_campaigns", "Incentives", "megaphone-fill", "contest promotion campaign offer stats standings leaderboard history", "can_incentives"),
    # Insurance
    ("Insurance Tracker", "policy_list", "Insurance", "shield-check", "policies policy health life mediclaim term register expiring renewal due", None),
    ("Health EMI Plans", "emi_list", "Insurance", "calendar2-check", "emi instalment multiyear monthly payment health", None),
    ("External Policies", "external_policy_list", "Insurance", "box-arrow-in-down-right", "outside lic endowment pension not sold by us held elsewhere", None),
    ("Add External Policy", "external_policy_add", "Insurance", "plus-square", "new outside lic endowment policy", None),
    ("All Renewals", "all_renewals", "Insurance", "arrow-repeat", "renewal premium collected due overdue this month", None),
    ("Add Renewal", "add_renewal", "Insurance", "plus-circle", "new renewal premium collect", None),
    ("Claim Tracker", "claim_list", "Insurance", "file-medical", "claims hospital settlement cashless reimbursement", None),
    ("Raise Claim", "raise_claim", "Insurance", "plus-circle-fill", "new claim intimate hospital", None),
    # Tasks & links
    ("Task Dashboard", "task_dashboard", "Tasks", "speedometer2", "tasks overview todo work", None),
    ("My Tasks", "task_my", "Tasks", "person-check", "todo assigned to me work pending", None),
    ("Delegated Tasks", "task_delegated", "Tasks", "send", "assigned by me given others", None),
    ("Subscribed Tasks", "task_subscribed", "Tasks", "bell", "watching in loop followed", None),
    ("All Tasks", "task_all", "Tasks", "list-ul", "every task team list", None),
    ("Task Activities", "task_activities", "Tasks", "activity", "history log timeline updates comments", None),
    ("Deleted Tasks", "task_deleted", "Tasks", "trash", "bin restore removed trash", None),
    ("Task Categories", "task_categories", "Tasks", "tags", "labels types category", "show_tasks_categories"),
    ("Task Settings", "task_settings", "Tasks", "gear", "reminders notifications preferences alarm ring", None),
    ("Business Links", "links_dashboard", "Tasks", "link-45deg", "links bookmarks urls portals websites", None),
    # Reports
    ("Business Overview", "business_overview", "Reports", "bar-chart-line-fill", "report summary business numbers", "reports_business"),
    ("Net Business", "net_business", "Reports", "cash-stack", "net redemption business report", "reports_business"),
    ("Net SIP", "net_sip", "Reports", "arrow-repeat", "sip net book report", "reports_business"),
    ("Monthly Report", "monthly_business_report", "Reports", "file-earmark-text-fill", "month business report celebration winners", "reports_business"),
    ("Daily Report", "daily_business_report", "Reports", "calendar-day", "today day business report", "reports_business"),
    ("Celebration Certificates", "celebration_certificates", "Reports", "award", "winners awards star of the month print", "is_admin"),
    ("Business Analytics", "business_analytics", "Reports", "percent", "margin revenue commission analytics", "show_admin_reports"),
    ("Past Performance", "admin_past_performance", "Reports", "graph-up-arrow", "history employee performance months", "reports_performance"),
    ("My Past Performance", "employee_past_performance", "Reports", "graph-up", "history my performance months", "is_employee"),
    ("Call Analytics", "call_analytics", "Reports", "telephone-fill", "calls outcomes report talk time", "show_admin_reports"),
    ("Financial Planner", "financial_planner", "Reports", "calculator", "plan goals retirement allocation sip calculator", None),
    # Settings
    ("Firm Settings", "firm_settings", "Settings", "building-gear", "company logo address branding", "show_settings"),
    ("Products", "product_management", "Settings", "box-seam", "catalog sub products plans margins rates mdrt", "show_settings"),
    ("Targets", "target_management", "Settings", "bullseye", "goals monthly targets employees", "show_settings"),
    ("Team Members", "team_list", "Settings", "people-fill", "employees staff team people", "show_settings"),
    ("Add Team Member", "team_list?add=1", "Settings", "person-plus-fill", "new employee hire staff", "show_settings"),
    ("People & Celebrations", "people_hub", "Settings", "balloon-heart", "birthdays anniversaries milestones employees", "show_settings"),
    ("Manager Rights", "employee_management", "Settings", "shield-lock-fill", "permissions access roles manager", "show_settings"),
    ("Audit Log", "audit_log", "Settings", "journal-text", "history changes who did what log crash", "show_settings"),
]

# Names that resolve per role rather than to one URL.
_ROLE_URLS = {
    "@dashboard": lambda nav: "admin_dashboard" if nav.get("dashboard_admin") else "employee_dashboard",
    "@add_sale": lambda nav: "admin_add_sale" if nav.get("is_admin") else "add_sale",
}

_WORD = re.compile(r"[a-z0-9]+")


def _words(text):
    return _WORD.findall(text.lower())


@lru_cache(maxsize=1)
def _modules():
    return [
        {"label": label, "target": target, "section": section, "icon": icon, "gate": gate,
         "label_words": _words(label), "words": _words(f"{section} {extra}")}
        for label, target, section, icon, extra, gate in _RAW
    ]


@lru_cache(maxsize=1)
def _vocab():
    return sorted({w for m in _modules() for w in m["label_words"] + m["words"]})


def _typo_prefixes(term):
    """Registry word-prefixes `term` is probably a misspelling of ("renwl" → "renew")."""
    if len(term) < 4:
        return []
    prefixes = {w[:len(term)] for w in _vocab() if len(w) >= len(term)}
    return [p for p in difflib.get_close_matches(term, prefixes, n=4, cutoff=0.75) if p != term]


def _hit(term, word):
    if word == term:
        return 6
    if word.startswith(term):
        return 4
    if len(term) >= 4 and term in word:  # 3 letters inside a word is noise ("emi" in "premium")
        return 2
    return 0


def _score(module, terms):
    total = 0
    for term, typos in terms:
        best = 0
        for w in module["label_words"]:
            best = max(best, 2 * _hit(term, w), *(2 * min(_hit(t, w), 1) for t in typos))
        for w in module["words"]:
            best = max(best, _hit(term, w), *(min(_hit(t, w), 1) for t in typos))
        if not best:
            return 0  # every word typed must land somewhere
        total += best
    if " ".join(t for t, _ in terms) in module["label"].lower():
        total += 4  # the phrase itself is in the name
    return total


def _url(target, nav):
    name, rest = re.match(r"([^?#]+)(.*)", target).groups()
    name = _ROLE_URLS[name](nav) if name in _ROLE_URLS else name
    return reverse(f"clients:{name}") + rest


def search_modules(query, nav, limit=8):
    """Pages matching `query` that `nav` (the menu's permission flags) allows."""
    terms = [(t, _typo_prefixes(t)) for t in _words(query)]
    if not terms:
        return []
    scored = []
    for m in _modules():
        if m["gate"] and not nav.get(m["gate"]):
            continue
        s = _score(m, terms)
        if s:
            scored.append((s, m))
    scored.sort(key=lambda sm: (-sm[0], sm[1]["label"]))
    return [{"kind": "page", "label": m["label"], "sub": m["section"], "icon": m["icon"],
             "url": _url(m["target"], nav)} for _, m in scored[:limit]]


def search_records(query, user, nav, limit=5):
    """Clients, leads, policies and (admins) team members matching `query`."""
    from ..models import Client, Employee, InsurancePolicy, Lead
    from ..views.helpers import name_words_q

    query = (query or "").strip()
    if len(query) < 2:
        return []
    digits = re.sub(r"\D", "", query)
    by_phone = len(digits) >= 4 and len(digits) >= len(query.replace(" ", "")) - 1
    out = []

    cq = name_words_q("name", query) | Q(email__iexact=query) | Q(pan__iexact=query)
    if by_phone:
        cq |= Q(phone__contains=digits)
    for c in Client.objects.filter(cq).select_related("mapped_to__user").order_by("name")[:limit]:
        out.append({"kind": "client", "id": c.id, "label": c.name, "icon": "person-circle",
                    "sub": " · ".join(x for x in [c.phone, str(c.mapped_to) if c.mapped_to_id else ""] if x),
                    "url": reverse("clients:client_profile", args=[c.id])})

    if nav.get("can_leads"):
        lq = name_words_q("customer_name", query)
        if by_phone:
            lq |= Q(phone__contains=digits)
        leads = Lead.objects.filter(lq)
        emp = getattr(user, "employee", None)
        if nav.get("is_employee") and emp:
            leads = leads.filter(Lead.team_q(emp))  # same scoping as the lead list
        for ld in leads.order_by("-updated_at")[:limit]:
            out.append({"kind": "lead", "id": ld.id, "label": ld.customer_name, "icon": "funnel",
                        "sub": f"Lead · {ld.get_stage_display()}" + (" · lost" if ld.is_discarded else ""),
                        "url": reverse("clients:lead_detail", args=[ld.id])})

    if len(query) >= 3 and any(ch.isdigit() for ch in query):
        for p in (InsurancePolicy.objects.filter(policy_number__icontains=query.upper().replace(" ", ""))
                  .select_related("client")[:limit]):
            out.append({"kind": "policy", "id": p.id, "label": p.policy_number, "icon": "shield-check",
                        "sub": f"{p.get_insurance_type_display()} · {p.client.name}",
                        "url": reverse("clients:policy_detail", args=[p.id])})

    if nav.get("is_admin"):
        eq = Q()
        for w in query.split():  # a full name spans first/last, so each word may hit either
            eq &= (Q(first_name__icontains=w) | Q(last_name__icontains=w) | Q(user__username__icontains=w)
                   | Q(user__first_name__icontains=w) | Q(user__last_name__icontains=w))
        for e in Employee.objects.filter(eq).select_related("user").distinct()[:limit]:
            out.append({"kind": "employee", "id": e.id, "label": str(e), "icon": "person-badge",
                        "sub": f"Team · {e.get_role_display()}" + ("" if e.active else " · inactive"),
                        "url": reverse("clients:team_detail", args=[e.id])})
    return out
