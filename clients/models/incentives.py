"""Incentive rules/slabs, campaigns, monthly incentive snapshots."""

from decimal import Decimal

from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Q


# ---------- IncentiveRule (configurable in admin) ----------
class IncentiveRule(models.Model):
    MODE_BONUS = "bonus"
    MODE_RATE = "rate"
    MODE_CHOICES = [
        (MODE_BONUS, "Slab payout is a rupee bonus (earned-to-date ladder)"),
        (MODE_RATE, "Slab payout is a % rate applied to the sale"),
    ]

    PERIOD_MONTH = "month"
    PERIOD_FY = "fy"
    PERIOD_CHOICES = [
        (PERIOD_MONTH, "Calendar month"),
        (PERIOD_FY, "Financial year (Apr–Mar)"),
    ]

    product = models.CharField(max_length=50, unique=True)
    product_ref = models.ForeignKey("Product", on_delete=models.SET_NULL, null=True, blank=True, related_name="incentive_rules")
    unit_amount = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        validators=[MinValueValidator(Decimal("0.01"))],
        help_text="Base unit (e.g., 1000 or 100000)",
    )
    points_per_unit = models.DecimalField(max_digits=12, decimal_places=3,
                                          help_text="Points awarded per unit_amount")
    # A rule's slabs are read one of two ways. "bonus" (the historical shape)
    # treats the payout as rupees earned-to-date and pays only the delta, on top
    # of the flat unit rate. "rate" treats the payout as a percent, resolved
    # from the period's volume and applied to this sale instead of the unit rate.
    slab_mode = models.CharField(
        max_length=10, choices=MODE_CHOICES, default=MODE_BONUS,
        help_text="How this rule's slab payouts are read.",
    )
    slab_period = models.CharField(
        max_length=10, choices=PERIOD_CHOICES, default=PERIOD_MONTH,
        help_text="Window the cumulative volume driving the slabs is measured over.",
    )
    active = models.BooleanField(default=True)

    class Meta:
        verbose_name = "Incentive Rule"
        verbose_name_plural = "Incentive Rules"

    def __str__(self):
        return f"{self.product}: {self.points_per_unit} pts per {self.unit_amount}"


class IncentiveSlab(models.Model):
    """One rung of a rule's ladder, matched against the employee's cumulative
    volume over the rule's ``slab_period``. What ``payout`` means depends on the
    rule's ``slab_mode`` — rupees earned-to-date, or a % rate for the band."""
    rule = models.ForeignKey(IncentiveRule, on_delete=models.CASCADE, related_name="slabs")
    threshold = models.DecimalField(
        max_digits=14, decimal_places=2,
        help_text="Cumulative amount threshold, over the rule's slab period"
    )
    payout = models.DecimalField(
        max_digits=14, decimal_places=2,
        help_text="Rupees earned-to-date at this threshold (bonus mode), or the "
                  "% rate paid on each sale in this band (rate mode)"
    )
    label = models.CharField(max_length=100, blank=True,
                             help_text="Optional label, e.g. 'Gold Slab'")

    class Meta:
        verbose_name = "Incentive Slab"
        verbose_name_plural = "Incentive Slabs"
        ordering = ["-threshold"]  # highest first for slab matching
        unique_together = [("rule", "threshold")]

    def __str__(self):
        return f"{self.rule.product} – ₹{self.threshold} → {self.payout} pts"


class BonusPayout(models.Model):
    """Prize money handed over outside the system, recorded so it counts.

    That money is already in the employee's hands, so the ladder has to net it
    off or the same performance gets paid twice. Recording it here is what lets
    ``period_totals`` see it: the ladder then only ever releases the shortfall,
    and never claws anything back. It is the only thing that reduces a ladder
    payout — nothing is ever deducted automatically.

    One row per employee, per ladder, per month.
    """

    employee = models.ForeignKey("Employee", on_delete=models.PROTECT, related_name="bonus_payouts")
    rule = models.ForeignKey(IncentiveRule, on_delete=models.CASCADE, related_name="payouts")
    for_month = models.DateField(
        db_index=True,
        help_text="The month this payout was for, stored as its 1st.",
    )
    amount = models.DecimalField(
        max_digits=14, decimal_places=2,
        validators=[MinValueValidator(Decimal("0"))],
        help_text="Rupees paid. Counts as ladder bonus already released.",
    )
    note = models.CharField(max_length=200, blank=True, default="")
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                                   on_delete=models.SET_NULL)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Bonus Payout (manual)"
        verbose_name_plural = "Bonus Payouts (manual)"
        ordering = ["-for_month", "-id"]
        unique_together = [("employee", "rule", "for_month")]

    def __str__(self):
        return f"{self.employee} {self.for_month:%b %Y}: ₹{self.amount}"


class IncentiveAccrual(models.Model):
    """Points issued for a later year of a multiyear health policy.

    The client pays a 2- or 3-year premium up front, but only the first year is
    business now — so only that year's points are issued at sale time. Each
    later year's points fall due on the policy's anniversary in that year, with
    no renewal to collect and nothing for anyone to enter: the premium is
    already paid, so all that happens is the points arrive.

    One row per (sale, year), created by the ``multiyear_incentive_accruals``
    cron. The unique constraint is what makes a re-run harmless.
    """

    sale = models.ForeignKey("Sale", on_delete=models.CASCADE, related_name="accruals")
    employee = models.ForeignKey("Employee", on_delete=models.PROTECT, related_name="incentive_accruals")
    year_index = models.PositiveSmallIntegerField(
        help_text="Which policy year these points are for (2 = second year).",
    )
    due_date = models.DateField(db_index=True, help_text="The policy anniversary these points fell due on.")
    amount = models.DecimalField(
        max_digits=14, decimal_places=2,
        help_text="The year's premium slice these points were computed on.",
    )
    points = models.DecimalField(max_digits=14, decimal_places=3, default=Decimal("0.000"))
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Incentive Accrual"
        verbose_name_plural = "Incentive Accruals"
        ordering = ["-due_date", "-id"]
        unique_together = [("sale", "year_index")]
        indexes = [models.Index(fields=["employee", "due_date"], name="accrual_emp_due_idx")]

    def __str__(self):
        return f"{self.sale_id} year {self.year_index}: {self.points} pts on {self.due_date}"


# ---------- Target & Special Campaigns (time-bound, product-wise) ----------
class Campaign(models.Model):
    """A time-bound promotion. Sales of the campaign's products, dated within
    [start_date, end_date], earn the campaign benefit instead of the regular
    IncentiveRule. Outside the window (or when inactive) sales fall back to the
    regular mechanism automatically — the check is against the sale's date."""

    name = models.CharField(max_length=120)
    description = models.TextField(blank=True, default="")
    start_date = models.DateField()
    end_date = models.DateField()
    is_active = models.BooleanField(
        default=True,
        help_text="Manual kill switch. A campaign only applies when active AND the sale date is within the window.",
    )
    account_points = models.DecimalField(
        max_digits=10, decimal_places=2, null=True, blank=True, validators=[MinValueValidator(Decimal("0"))],
        help_text="Points per new account: a client added in the window whose first SIP is approved in it. Blank = none.",
    )
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-start_date", "-end_date", "-created_at"]

    def __str__(self):
        return f"{self.name} ({self.start_date}–{self.end_date})"


class CampaignProduct(models.Model):
    """Per-product benefit configuration inside a campaign."""

    BENEFIT_UNIT = "unit"
    BENEFIT_TARGET = "target"
    BENEFIT_RATE = "rate"
    BENEFIT_REGULAR = "regular"
    BENEFIT_CHOICES = [
        (BENEFIT_UNIT, "Custom points per unit"),
        (BENEFIT_TARGET, "One-time target payout"),
        (BENEFIT_RATE, "Slab rate (points per unit by total)"),
        (BENEFIT_REGULAR, "Regular incentive (unchanged)"),
    ]
    # BENEFIT_REGULAR: the product is IN the campaign — on its builder, cards,
    # scoreboard and board — but its regular IncentiveRule keeps pricing every
    # sale exactly as before (JFM: Health and Life). It never claims a sale
    # (Sale._active_campaign_product skips it), so it has no unit or slabs.
    # BENEFIT_RATE: the employee's TOTAL amount in the window picks the points
    # per unit_amount (each CampaignSlab: threshold = total ₹, payout = points
    # per unit). The rate reached applies to the whole total, not just the
    # part above the threshold. points_per_unit is unused.

    campaign = models.ForeignKey(Campaign, on_delete=models.CASCADE, related_name="products")
    product_ref = models.ForeignKey("Product", on_delete=models.CASCADE, related_name="campaign_products")
    benefit_type = models.CharField(max_length=10, choices=BENEFIT_CHOICES, default=BENEFIT_UNIT)
    unit_amount = models.DecimalField(
        max_digits=14, decimal_places=2, null=True, blank=True,
        validators=[MinValueValidator(Decimal("0.01"))],
        help_text="Base unit (e.g., 1000). Used for the 'Custom points per unit' benefit.",
    )
    points_per_unit = models.DecimalField(
        max_digits=12, decimal_places=3, null=True, blank=True,
        help_text="Points awarded per unit_amount. Used for the 'Custom points per unit' benefit.",
    )
    # A second part paid later (JFM COB: a further 0.18% a year on). LISTED on
    # the campaign board with its due date, never credited by the system —
    # whether it is paid depends on the assets still being with us.
    later_points_per_unit = models.DecimalField(
        max_digits=12, decimal_places=3, null=True, blank=True,
        help_text="Further points per unit_amount, due later_months after the sale. Listed, not credited.",
    )
    later_months = models.PositiveSmallIntegerField(null=True, blank=True)
    # A slab rate's later part is a share of the SAME points, never extra (JFM
    # SIP: the slab decides the total, 50% with the sale, 50% six months on).
    # Sale.points carries the part paid now; the rest is listed like COB's.
    later_percent = models.DecimalField(
        max_digits=5, decimal_places=2, null=True, blank=True,
        validators=[MinValueValidator(Decimal("0.01")), MaxValueValidator(Decimal("99.99"))],
        help_text="Slab rate only: % of the points held back until later_months after the sale.",
    )

    class Meta:
        unique_together = [("campaign", "product_ref")]

    def __str__(self):
        return f"{self.campaign.name} – {self.product_ref.name} ({self.get_benefit_type_display()})"

    @property
    def pays(self):
        """Does this line price its sales? A regular line only shows them."""
        return self.benefit_type != self.BENEFIT_REGULAR

    @property
    def held_share(self):
        """The fraction of a slab rate's points paid later (0 = all now)."""
        if self.benefit_type == self.BENEFIT_RATE and self.later_percent and self.later_months:
            return self.later_percent / 100
        return Decimal("0")

    @property
    def split_note(self):
        """When the points are paid, in words; "" if all with the sale."""
        if self.held_share:
            held = float(self.later_percent)
            return f"{100 - held:g}% now, {held:g}% after {self.later_months} months"
        if self.benefit_type == self.BENEFIT_UNIT and self.later_points_per_unit and self.later_months:
            return (f"{float(self.points_per_unit or 0):g} now, {float(self.later_points_per_unit):g} "
                    f"after {self.later_months} months")
        return ""

    def sales_q(self):
        """The sales this line covers: its product and every sub-product under
        it — a Health campaign's slabs count Mediclaim and PA together."""
        return Q(product_ref_id=self.product_ref_id) | Q(product_ref__parent_id=self.product_ref_id)


class CampaignSlab(models.Model):
    """Campaign-scoped slab. 'One-time target payout': when the employee's
    cumulative amount for this product WITHIN the campaign window reaches
    `threshold`, the `payout` is awarded (delta-protected). 'Slab rate':
    `threshold` is the total amount and `payout` is points per unit_amount."""

    campaign_product = models.ForeignKey(CampaignProduct, on_delete=models.CASCADE, related_name="slabs")
    threshold = models.DecimalField(
        max_digits=14, decimal_places=2,
        help_text="Cumulative amount threshold within the campaign window.",
    )
    payout = models.DecimalField(
        max_digits=14, decimal_places=2,
        help_text="Points/payout awarded when the threshold is reached.",
    )
    label = models.CharField(max_length=100, blank=True, help_text="Optional label, e.g. 'Gold Slab'")

    class Meta:
        ordering = ["-threshold"]  # highest first for slab matching
        unique_together = [("campaign_product", "threshold")]

    def __str__(self):
        return f"{self.campaign_product.product_ref.name} – ₹{self.threshold} → {self.payout} pts"


class CampaignTarget(models.Model):
    """A number a campaign is chasing, kept apart from what pays.

    The target is this row; what counts is the metric (services/campaign_board);
    what it pays, if anything, is a CampaignProduct line on the same product. A
    metric with no line reads "Incentive: to be announced", and a line can be
    added later on the builder with no code change. A row with ``by_date`` is a
    checkpoint (a fort): recognition only, reached when the total from the
    campaign's start to that date meets ``value``.
    """

    METRIC_CHOICES = [
        ("aum", "AUM"),
        ("live_sip", "Live SIP book"),
        ("sip", "SIP sold"),
        ("cob", "COB"),
        ("accounts", "New accounts"),
        ("health", "Fresh health premium"),
        ("life", "New life premium"),
    ]
    # The products a metric reads, by catalog code; sub-products roll up.
    PRODUCT_CODES = {"sip": "SIP", "cob": "COB", "health": "HEALTH_INS", "life": "LIFE_INS"}
    TYPED = {"aum", "live_sip"}  # no feed: the achieved figure is typed in
    PER_CHOICES = [("employee", "Per employee"), ("team", "Team")]
    PERIOD_CHOICES = [("campaign", "Whole campaign"), ("month", "Each month")]

    campaign = models.ForeignKey(Campaign, on_delete=models.CASCADE, related_name="targets")
    metric = models.CharField(max_length=12, choices=METRIC_CHOICES)
    label = models.CharField(max_length=100, blank=True, help_text="e.g. 'तोरणा (Torna)' on a checkpoint")
    value = models.DecimalField(max_digits=16, decimal_places=2, null=True, blank=True,
                                help_text="Blank = no target yet; the achieved figure still shows.")
    per = models.CharField(max_length=10, choices=PER_CHOICES, default="employee")
    period = models.CharField(max_length=10, choices=PERIOD_CHOICES, default="campaign")
    by_date = models.DateField(null=True, blank=True, help_text="Set = a checkpoint to reach by this date.")
    base_value = models.DecimalField(max_digits=16, decimal_places=2, null=True, blank=True,
                                     help_text="Where the figure stood at the start (Live SIP).")
    actual_value = models.DecimalField(max_digits=16, decimal_places=2, null=True, blank=True,
                                       help_text="The latest figure, typed in (AUM, Live SIP).")
    actual_on = models.DateField(null=True, blank=True)

    class Meta:
        ordering = ["by_date", "id"]

    def __str__(self):
        return f"{self.campaign.name} – {self.label or self.get_metric_display()}"


def campaign_product_overlaps(product_ref, start_date, end_date, exclude_campaign_id=None):
    """True if `product_ref` is already covered by another campaign whose date
    window intersects [start_date, end_date]. Two ranges overlap when each
    starts on or before the other ends."""
    if not product_ref or not start_date or not end_date:
        return False
    qs = CampaignProduct.objects.filter(
        product_ref=product_ref,
        campaign__start_date__lte=end_date,
        campaign__end_date__gte=start_date,
    )
    if exclude_campaign_id is not None:
        qs = qs.exclude(campaign_id=exclude_campaign_id)
    return qs.exists()
