"""Sales, redemptions, net business/SIP entries."""

from datetime import date
from decimal import Decimal

from django.conf import settings
from django.db import models
from django.db.models import DecimalField, ExpressionWrapper, F, Sum
from django.utils import timezone

# A multiyear health premium is credited one year at a time; policy_years is 1
# for ordinary sales, so the slice equals the amount for them.
_ANNUAL_SLICE = ExpressionWrapper(
    F("amount") / F("policy_years"),
    output_field=DecimalField(max_digits=16, decimal_places=4),
)


def _add_years(d, n):
    """d shifted by n years; 29 Feb falls back to 28 Feb in common years."""
    try:
        return d.replace(year=d.year + n)
    except ValueError:
        return d.replace(year=d.year + n, day=28)


class Sale(models.Model):
    STATUS_PENDING = "pending"
    STATUS_APPROVED = "approved"
    STATUS_REJECTED = "rejected"
    STATUS_CHOICES = [
        (STATUS_PENDING, "Pending"),
        (STATUS_APPROVED, "Approved"),
        (STATUS_REJECTED, "Rejected"),
    ]

    POLICY_TYPE_FRESH = "fresh"
    POLICY_TYPE_PORT = "port"
    POLICY_TYPE_CHOICES = [
        (POLICY_TYPE_FRESH, "Fresh"),
        (POLICY_TYPE_PORT, "Port"),
    ]

    client = models.ForeignKey("Client", on_delete=models.CASCADE, related_name="sales")
    # PROTECT: sales are the firm's business records — deleting an employee
    # must never silently erase their sales history (deactivate instead).
    employee = models.ForeignKey("Employee", on_delete=models.PROTECT, related_name="sales")
    # save() copies product_ref.name in here, so it must hold whatever
    # Product.name holds (100) — life plan names run well past 50.
    product = models.CharField(max_length=100)
    product_ref = models.ForeignKey("Product", on_delete=models.SET_NULL, null=True, blank=True, related_name="sales")
    product_name_snapshot = models.CharField(max_length=100, blank=True, default="")

    # Business value (used for incentive calculation / points)
    amount = models.DecimalField(max_digits=14, decimal_places=2)

    # New: Cover amount (only relevant for Life & Health Insurance)
    cover_amount = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    policy_type = models.CharField(
        max_length=10,
        choices=POLICY_TYPE_CHOICES,
        blank=True,
        default="",
    )

    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_PENDING, db_index=True)
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="approved_sales",
    )
    approved_at = models.DateTimeField(null=True, blank=True)
    rejection_reason = models.TextField(blank=True)

    date = models.DateField(default=timezone.now, db_index=True)   # not auto_now_add

    # The sale is booked when the company APPROVES the policy, which is not the
    # day the policy actually starts. For Health/Life insurance the renewal
    # anniversary must track the policy's own commencement date (read off the
    # policy document), never the sale date — so it is captured separately and
    # made mandatory for those products in the sale forms.
    policy_date = models.DateField(
        null=True, blank=True, db_index=True,
        help_text="Policy commencement date from the policy document "
                  "(drives the annual renewal reminder). Insurance only.",
    )
    # The insurer's policy number, read off the document. Mandatory for
    # Health/Life in the sale forms — it's what links this sale to its policy
    # on the Insurance Tracker and to future renewals of the same policy.
    policy_number = models.CharField(max_length=60, blank=True, db_index=True)
    # The insurance company that issued it (Health/Life only, mandatory in the
    # sale forms). Copied onto the tracker policy's `insurer` on sync.
    insurer = models.CharField("Policy company", max_length=120, blank=True)
    # Ticked when the policy document is filed in the client's Drive folder.
    # Blank means not filed — same tick as Renewal.policy_doc_submitted, and it
    # must never default True or the "not uploaded" chase is silently over.
    policy_doc_submitted = models.BooleanField(
        default=False,
        verbose_name="Policy uploaded to Google Drive",
    )

    # PPT-priced life plans: the Premium Paying Term chosen, and the FYC (sale
    # margin %) resolved from it at sale time — using Advisor or MDRT rates per
    # the toggle then in effect. margin_percent_snapshot is FROZEN: flipping the
    # MDRT toggle later never rewrites past sales (reports read this snapshot).
    ppt = models.CharField(
        max_length=4, blank=True, default="",
        help_text="Premium Paying Term for PPT-priced life plans (e.g. '10', '12+', 'SP').",
    )
    margin_percent_snapshot = models.DecimalField(
        max_digits=6, decimal_places=2, null=True, blank=True,
        help_text="FYC % locked in at sale time for PPT-priced plans.",
    )

    # Multiyear health policies: the client pays a single premium covering
    # `policy_years` years (amount is the full multi-year premium). Only the
    # first-year slice (amount / policy_years) is Fresh business now; the
    # remaining years become renewals on each anniversary. policy_years == 1 is
    # an ordinary single-year sale.
    POLICY_YEARS_CHOICES = [(1, "Single year"), (2, "2 years"), (3, "3 years"),
                            (4, "4 years"), (5, "5 years")]
    policy_years = models.PositiveSmallIntegerField(
        default=1,
        help_text="Years the (multiyear) policy covers. 1 = ordinary single-year sale.",
    )
    # Multiyear policies are often paid in monthly EMIs, due the 5th, starting
    # the month AFTER the sale, for this many months (0 = not on EMI).
    # Drives the monthly EMI-collection reminder + auto-assigned call task.
    EMI_MONTH_CHOICES = [(0, "Not on EMI"), (5, "5 months"), (8, "8 months"),
                         (11, "11 months"), (17, "17 months"), (23, "23 months")]
    # The insurer caps the EMI tenure by term: 2y up to 11, 3y up to 17,
    # 4–5y up to 23 months. A single-year policy is never on EMI.
    EMI_MAX_MONTHS = {2: 11, 3: 17, 4: 23, 5: 23}
    emi_months = models.PositiveSmallIntegerField(default=0, choices=EMI_MONTH_CHOICES)

    # Life only: how the client pays the year's premium. The seller types the
    # policy's YEARLY premium (yearly_premium); `amount` is the first instalment
    # actually collected — yearly ÷ 2 / 4 / 12 — and that is what points, the FY
    # ladder and every report read. Later instalments are Renewals (no points).
    # Same strings as Renewal.frequency, so an instalment renews in kind.
    PREMIUM_MODE_CHOICES = [("yearly", "Yearly"), ("half_yearly", "Half-yearly"),
                            ("quarterly", "Quarterly"), ("monthly", "Monthly")]
    PREMIUM_MODE_MONTHS = {"yearly": 12, "half_yearly": 6, "quarterly": 3, "monthly": 1}
    premium_mode = models.CharField(max_length=12, choices=PREMIUM_MODE_CHOICES, default="yearly")
    yearly_premium = models.DecimalField(
        max_digits=14, decimal_places=2, null=True, blank=True,
        help_text="Life: the policy's annual premium as entered. Blank on older rows.",
    )

    points = models.DecimalField(max_digits=14, decimal_places=3, default=Decimal("0.000"))
    # The slab-ladder portion of `points`, tracked separately because the
    # earned-to-date delta must be measured against bonus already released —
    # summing `points` would count the flat base rate as bonus and starve the
    # ladder. points = base rate + bonus_points.
    bonus_points = models.DecimalField(max_digits=14, decimal_places=3, default=Decimal("0.000"))
    incentive_amount = models.DecimalField(max_digits=14, decimal_places=2, default=Decimal("0.00"))
    # Records which campaign (if any) awarded the points on this sale; null = regular mechanism.
    campaign = models.ForeignKey("Campaign", null=True, blank=True, on_delete=models.SET_NULL, related_name="sales")

    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [
            models.Index(fields=["employee", "date"], name="sale_emp_date_idx"),
            models.Index(fields=["employee", "product", "date"], name="sale_emp_prod_date_idx"),
        ]

    def _is_health_product(self):
        # Sub-products inherit their category's kind, so ask the linked Product.
        if self.product_ref_id:
            return self.product_ref.is_health
        return (self.product or "").strip().lower() == "health insurance"

    def _is_life_product(self):
        if self.product_ref_id:
            return self.product_ref.is_life
        return (self.product or "").strip().lower() == "life insurance"

    @classmethod
    def first_instalment(cls, yearly, mode):
        """The premium collected at sale for a life policy paid in `mode`."""
        months = cls.PREMIUM_MODE_MONTHS.get(mode, 12)
        return (Decimal(yearly) * months / 12).quantize(Decimal("0.01"))

    def apply_premium_mode(self):
        """Life: amount = first instalment of yearly_premium. Anything else
        is paid yearly. Run by save(), so every write path agrees."""
        if not self._is_life_product():
            self.premium_mode, self.yearly_premium = "yearly", None
        elif self.yearly_premium:
            self.amount = self.first_instalment(self.yearly_premium, self.premium_mode)

    @property
    def is_multiyear(self):
        return (self.policy_years or 1) > 1

    @property
    def is_emi(self):
        return (self.emi_months or 0) > 0

    @classmethod
    def emi_allowed(cls, years):
        """EMI month counts the insurer allows on a `years`-year policy (0 always)."""
        cap = cls.EMI_MAX_MONTHS.get(years, 0)
        return [m for m, _ in cls.EMI_MONTH_CHOICES if m <= cap]

    @property
    def annual_premium(self):
        """The per-year premium slice. For a multiyear policy the entered amount
        is the full multi-year premium; only this slice is Fresh business now and
        each later year renews at this slice."""
        years = self.policy_years or 1
        return (self.amount / years) if (self.amount and years) else (self.amount or Decimal("0"))

    @property
    def is_insurance(self):
        """Health or Life insurance — the products that carry a policy date
        and an annual renewal anniversary distinct from the sale date."""
        if self.product_ref_id:
            return self.product_ref.is_insurance
        return (self.product or "").strip().lower() in {"health insurance", "life insurance"}

    @property
    def renewal_basis(self):
        """The date the annual renewal anniversary is measured from.

        Policy date when known; the sale date is only a fallback for legacy
        rows entered before policy_date existed.
        """
        return self.policy_date or self.date

    def policy_anniversary(self, on_or_after=None):
        """Next yearly renewal date on/after `on_or_after` (default today).

        Returns None for non-insurance sales or when there is no basis date.
        A 29 Feb policy renews on 28 Feb in common years (insurers treat the
        policy as continuous, unlike a birthday we'd rather skip)."""
        if not self.is_insurance:
            return None
        basis = self.renewal_basis
        if not basis:
            return None
        from datetime import date as _date
        ref = on_or_after or timezone.localdate()
        year = ref.year
        for candidate_year in (year, year + 1):
            try:
                anniversary = basis.replace(year=candidate_year)
            except ValueError:                      # 29 Feb → 28 Feb
                anniversary = basis.replace(year=candidate_year, day=28)
            if anniversary >= ref:
                return anniversary
        return None

    def coverage_end(self):
        """Date the policy is paid through — the first renewal falls due here.
        For a multiyear policy that's policy_date + policy_years years (the
        client has already paid the intervening years); single-year policies
        renew a year after commencement. A life policy paid half-yearly /
        quarterly / monthly is paid through its first instalment only — the
        next one is due then. None for non-insurance."""
        basis = self.renewal_basis
        if not (self.is_insurance and basis):
            return None
        months = self.PREMIUM_MODE_MONTHS.get(self.premium_mode, 12)
        if months < 12:
            from ..services.tasks import _add_months
            return _add_months(basis, months)
        return _add_years(basis, self.policy_years or 1)

    def next_renewal_date(self, on_or_after=None):
        """Next renewal due date on/after `on_or_after` (default today),
        skipping the years a multiyear policy has already paid for."""
        end = self.coverage_end()
        if not end:
            return None
        ref = on_or_after or timezone.localdate()
        while end < ref:
            end = _add_years(end, 1)
        return end

    def _effective_product_label(self):
        if self.product_ref_id:
            return self.product_ref.name
        return self.product

    def _active_campaign_product(self):
        """Return the single CampaignProduct covering this sale's product on its
        date, or None. Overlap prevention guarantees at most one match."""
        from .incentives import CampaignProduct

        sale_date = self.date or timezone.localdate()
        # A "regular incentive" line shows the product in the campaign but
        # leaves its sales to the regular rule, so it never claims one.
        qs = CampaignProduct.objects.select_related("campaign").filter(
            campaign__is_active=True,
            campaign__start_date__lte=sale_date,
            campaign__end_date__gte=sale_date,
        ).exclude(benefit_type=CampaignProduct.BENEFIT_REGULAR)
        if self.product_ref_id:
            # Campaigns are run on main products, so one on "Life Insurance"
            # must cover a Term Plan sale. A campaign named on the exact
            # sub-product (legacy) still wins over its category's.
            category_id = self.product_ref.category_id
            rows = {
                cp.product_ref_id: cp
                for cp in qs.filter(product_ref_id__in={self.product_ref_id, category_id})
            }
            return rows.get(self.product_ref_id) or rows.get(category_id)
        qs = qs.filter(product_ref__name=self._effective_product_label())
        return qs.first()

    def _compute_campaign_points(self, cp):
        """Compute points from a CampaignProduct benefit (replaces regular)."""
        from .incentives import CampaignSlab

        if cp.benefit_type == cp.BENEFIT_UNIT:
            unit = cp.unit_amount or Decimal("0")
            if unit > 0:
                self.points = (self.amount / unit) * (cp.points_per_unit or Decimal("0"))
                self.incentive_amount = self.points
            else:
                self.points = Decimal("0.000")
                self.incentive_amount = Decimal("0.00")
            return

        # Target payout / slab rate: slab-delta over the campaign window.
        slab_qs = CampaignSlab.objects.filter(campaign_product=cp).order_by("-threshold")
        if not slab_qs.exists():
            self.points = Decimal("0.000")
            self.incentive_amount = Decimal("0.00")
            return

        campaign = cp.campaign
        premium = self.amount or Decimal("0")
        # Only approved sales count toward slab thresholds — a rejected sale
        # must not push a colleague row over a payout boundary.
        qs = Sale.objects.filter(
            employee=self.employee,
            status=Sale.STATUS_APPROVED,
            date__range=[campaign.start_date, campaign.end_date],
        )
        if self.product_ref_id:
            qs = qs.filter(cp.sales_q())
        else:
            qs = qs.filter(product=self._effective_product_label())
        if self.pk:
            qs = qs.exclude(pk=self.pk)
        cumulative_amount = (qs.aggregate(total=Sum("amount"))["total"] or Decimal("0")) + premium

        if cp.benefit_type == cp.BENEFIT_RATE:
            # The window's total picks the points per unit, paid on all of it.
            unit = cp.unit_amount or Decimal("0")
            rate = next((s.payout for s in slab_qs if cumulative_amount >= s.threshold), Decimal("0"))
            payout = cumulative_amount / unit * rate if unit > 0 else Decimal("0")
            payout *= 1 - cp.held_share  # the held part is listed, not credited
        else:
            payout = next((s.payout for s in slab_qs if cumulative_amount >= s.threshold), Decimal("0.00"))

        already_awarded = qs.aggregate(total=Sum("points"))["total"] or Decimal("0.00")
        delta = payout - already_awarded
        if delta < 0:
            delta = Decimal("0.00")
        self.points = delta
        self.incentive_amount = delta

    def _zero_points(self):
        self.points = Decimal("0.000")
        self.bonus_points = Decimal("0.000")
        self.incentive_amount = Decimal("0.00")

    def creditable_amount(self):
        """The amount incentive is paid on.

        A multiyear health premium buys several years at once, so only the
        year being sold counts now — the rest is recognised as renewals on each
        anniversary, exactly as the margin report already values it.
        """
        if self._is_health_product():
            return self.annual_premium
        return self.amount or Decimal("0")

    def _period_priors(self, rule):
        """(volume, bonus already released) across this employee's other
        APPROVED sales of this product inside the rule's accumulation window."""
        from ..services import incentives as inc

        volume, bonus, _ = inc.period_totals(
            rule, self.employee, self.date or timezone.localdate(),
            exclude_pk=self.pk, is_health=self._is_health_product(),
        )
        return volume, bonus

    def _rule(self):
        from .incentives import IncentiveRule

        # first() instead of get(): a stray duplicate rule must degrade to
        # deterministic behaviour, not crash every save of this product.
        qs = IncentiveRule.objects.filter(active=True)
        if not self.product_ref_id:
            return qs.filter(product=self._effective_product_label()).order_by("id").first()
        rule = qs.filter(product_ref=self.product_ref).order_by("id").first()
        if rule is None and self.product_ref.parent_id:
            # A plan-level sale (a specific life plan) is priced by its
            # family's rule — rules sit on the parent product.
            rule = qs.filter(product_ref_id=self.product_ref.parent_id).order_by("id").first()
        return rule

    def compute_points(self):
        """Points for this sale, from its IncentiveRule + slabs.

        The maths lives in ``services.incentives.quote`` so the Incentive
        Structure page's calculator answers with the same numbers this pays.
        """
        from ..services import incentives as inc

        # Rejected sales earn nothing.
        if self.status == self.STATUS_REJECTED:
            self.campaign = None
            self._zero_points()
            return

        rule = self._rule()
        is_health = self._is_health_product()

        # Port sits outside both the Fresh ladder and any campaign — it is its
        # own flat rate on the premium.
        if is_health and self.policy_type == self.POLICY_TYPE_PORT:
            self.campaign = None
            q = inc.quote(rule, self.creditable_amount(),
                          policy_type=self.policy_type, is_health=True)
            self.points = q["total"]
            self.bonus_points = Decimal("0.000")
            self.incentive_amount = q["total"]
            return

        # Time-bound campaign takes precedence and fully replaces regular points.
        cp = self._active_campaign_product()
        if cp is not None:
            self.campaign = cp.campaign
            self.bonus_points = Decimal("0.000")
            self._compute_campaign_points(cp)
            return
        self.campaign = None

        if rule is None:
            self._zero_points()
            return

        prior_volume, prior_bonus = self._period_priors(rule)
        q = inc.quote(rule, self.creditable_amount(),
                      prior_volume=prior_volume, prior_bonus=prior_bonus,
                      policy_type=self.policy_type, is_health=is_health)
        self.points = q["total"]
        self.bonus_points = q["bonus"]
        self.incentive_amount = q["total"]

    def save(self, *args, **kwargs):
        if self.product_ref_id:
            self.product = self.product_ref.name
            self.product_name_snapshot = self.product_ref.name
        elif self.product:
            self.product_name_snapshot = self.product

        if not self._is_health_product():
            self.policy_type = ""
        self.apply_premium_mode()
        # The policy number is a matching key (sale ↔ tracker policy ↔ renewals),
        # so normalise it here rather than in each of the four forms/APIs that
        # can set it — "ins123" and "INS123 " must not become two policies.
        self.policy_number = (self.policy_number or "").strip().upper()
        self.compute_points()  # always compute before saving
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.client} - {self.product} - ₹{self.amount}"


class Redemption(models.Model):
    """Manual adjustment entries not linked to any customer.

    Used for lumsum redemptions and SIP stoppage records. Managers can add
    these to adjust net business calculations.
    """
    TYPE_CHOICES = [
        ("redemption", "Redemption (Lumsum)"),
        ("sip_stoppage", "SIP Stoppage"),
    ]

    product = models.CharField(max_length=50)
    product_ref = models.ForeignKey("Product", on_delete=models.SET_NULL, null=True, blank=True, related_name="redemptions")
    entry_type = models.CharField(max_length=20, choices=TYPE_CHOICES, default="redemption")
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    date = models.DateField(default=timezone.now)
    note = models.TextField(blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-date", "-created_at"]

    def __str__(self):
        return f"{self.get_entry_type_display()} - {self.product} : ₹{self.amount} on {self.date}"


class NetBusinessEntry(models.Model):
    ENTRY_CHOICES = [
        ("sale", "Sale"),
        ("redemption", "Redemption"),
    ]

    entry_type = models.CharField(max_length=20, choices=ENTRY_CHOICES)
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    date = models.DateField(default=timezone.now)
    note = models.TextField(blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-date", "-created_at"]

    def __str__(self):
        return f"{self.entry_type.title()} ₹{self.amount} on {self.date}"


class NetSipEntry(models.Model):
    ENTRY_CHOICES = [
        ("fresh", "SIP Fresh"),
        ("stopped", "SIP Stopped"),
    ]

    entry_type = models.CharField(max_length=20, choices=ENTRY_CHOICES)
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    date = models.DateField(default=timezone.now)
    note = models.TextField(blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-date", "-created_at"]

    def __str__(self):
        return f"{self.get_entry_type_display()} ₹{self.amount} on {self.date}"
