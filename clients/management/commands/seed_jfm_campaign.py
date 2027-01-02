"""Create the JFM 2027 campaign (1 Jan – 31 Mar 2027), switched off.

Manual tool, not a cron. Switched off is the draft: nothing is paid, employees
see nothing, and 1 Jan arriving changes neither. An admin switches it on from
the campaign's Preview page, which shows the money that moves first.

Safe to re-run: it only fills in what is missing — the campaign, its targets
(if it has none), the SIP / COB later parts (if blank) and the Health / Life lines — so
an admin's edits on the builder and the Preview page are never overwritten.
``--campaign <id>`` fills in an existing campaign that has been renamed.
"""
from datetime import date
from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from clients.models import (Campaign, CampaignProduct, CampaignSlab, CampaignTarget, Product,
                            campaign_product_overlaps)
from clients.services.campaigns import reprice

NAME = "JFM 2027"
START, END = date(2027, 1, 1), date(2027, 3, 31)
DESCRIPTION = (
    "Theme: Chhatrapati Shivaji Maharaj.\n"
    "SIP: your Jan–Mar total decides your rank, and that rank's rate is paid on the whole total — "
    "half now, half 6 months after the sale.\n"
    "COB: 0.09% (90 pts per ₹1,00,000) when the sale is approved; a further 0.18% falls due "
    "12 months after the transfer.\n"
    "New accounts: 100 pts for each client added in the campaign whose first SIP is approved."
)
# Points per ₹1,000 of SIP, by the employee's campaign total. Whole-rupee
# thresholds, as everywhere in the builder: "above ₹1,50,000" starts at
# ₹1,50,001, so ₹1,50,000 exactly is still मावळा.
SIP_RANKS = [
    (0, 50, "मावळा (Mavala)"),
    (150001, 60, "शिलेदार (Shiledar)"),
    (300001, 70, "जुमलेदार (Jumledar)"),
    (600001, 75, "सुभेदार (Subhedar)"),
    (1000000, 80, "सरनोबत (Sarnobat)"),
]
COB_POINTS_PER_LAKH = 90  # Part 1, 0.09%
COB_LATER_PER_LAKH, COB_LATER_MONTHS = 180, 12  # Part 2, 0.18% a year on — listed, not credited
ACCOUNT_POINTS = 100  # per client added in the window with a first approved SIP
SIP_LATER_PERCENT, SIP_LATER_MONTHS = 50, 6  # the same points, half of them six months on
# In the campaign, paid by their regular incentive exactly as before (owner's
# call 2026-12-31): shown on its builder, cards and board, never re-priced.
REGULAR_LINES = ("HEALTH_INS", "LIFE_INS")

# (metric, label, target, per, period, by_date, start figure). A blank target
# = not decided yet: the achieved figure still shows. Health and life carry no
# campaign line, so they keep the regular incentive ("to be announced").
TARGETS = [
    ("aum", "AUM", None, "team", "campaign", None, None),
    ("live_sip", "Live SIP book", 19658771, "team", "campaign", None, 16658771),
    ("sip", "SIP sold", 1000000, "employee", "campaign", None, None),
    ("cob", "COB", None, "team", "campaign", None, None),
    ("accounts", "New accounts", 25, "employee", "month", None, None),
    ("health", "Fresh health premium", 600000, "team", "month", None, None),
    ("life", "New life premium", 400000, "employee", "month", None, None),
    # The forts: won separately for SIP and for accounts. Recognition only.
    ("sip", "तोरणा (Torna)", 250000, "employee", "campaign", date(2027, 1, 31), None),
    ("accounts", "तोरणा (Torna)", 25, "employee", "campaign", date(2027, 1, 31), None),
    ("sip", "राजगड (Rajgad)", 600000, "employee", "campaign", date(2027, 2, 28), None),
    ("accounts", "राजगड (Rajgad)", 50, "employee", "campaign", date(2027, 2, 28), None),
    ("sip", "रायगड (Raigad)", 1000000, "employee", "campaign", date(2027, 3, 31), None),
    ("accounts", "रायगड (Raigad)", 75, "employee", "campaign", date(2027, 3, 31), None),
]


class Command(BaseCommand):
    help = "Create the JFM 2027 campaign switched off (a draft); re-running only fills in what is missing."

    def add_arguments(self, parser):
        parser.add_argument("--campaign", type=int,
                            help="Fill in this existing campaign (by id) instead of finding it by name.")

    def handle(self, *args, **opts):
        if opts.get("campaign"):
            camp = Campaign.objects.filter(pk=opts["campaign"]).first()
            if camp is None:
                raise CommandError(f"No campaign with id {opts['campaign']}.")
        else:
            camp = Campaign.objects.filter(name=NAME).first() or self._create()
        done = []
        with transaction.atomic():
            if not camp.targets.exists():
                CampaignTarget.objects.bulk_create(
                    CampaignTarget(campaign=camp, metric=m, label=label, per=per, period=period, by_date=by,
                                   value=None if v is None else Decimal(v),
                                   base_value=None if base is None else Decimal(base))
                    for m, label, v, per, period, by, base in TARGETS)
                done.append(f"{len(TARGETS)} targets")
            if camp.account_points is None:
                camp.account_points = Decimal(ACCOUNT_POINTS)
                camp.save(update_fields=["account_points"])
                done.append(f"{ACCOUNT_POINTS} pts per new account")
            cob = camp.products.filter(product_ref__code="COB", later_points_per_unit__isnull=True).first()
            if cob:
                cob.later_points_per_unit, cob.later_months = Decimal(COB_LATER_PER_LAKH), COB_LATER_MONTHS
                cob.save(update_fields=["later_points_per_unit", "later_months"])
                done.append("COB part 2")
            sip = camp.products.filter(product_ref__code="SIP", benefit_type=CampaignProduct.BENEFIT_RATE,
                                       later_percent__isnull=True).first()
            if sip:
                sip.later_percent, sip.later_months = Decimal(SIP_LATER_PERCENT), SIP_LATER_MONTHS
                sip.save(update_fields=["later_percent", "later_months"])
                done.append("SIP half after 6 months")
                if camp.is_active:  # sales already booked were credited in full
                    done.append(f"{reprice(camp, camp.start_date, camp.end_date)} sales re-priced")
            for code in REGULAR_LINES:
                product = Product.objects.filter(code=code, parent__isnull=True).first()
                if (product is None or camp.products.filter(product_ref=product).exists()
                        or campaign_product_overlaps(product, camp.start_date, camp.end_date,
                                                     exclude_campaign_id=camp.id)):
                    continue
                CampaignProduct.objects.create(campaign=camp, product_ref=product,
                                               benefit_type=CampaignProduct.BENEFIT_REGULAR)
                done.append(f"{product.name} (regular incentive)")
        self.stdout.write(f"'{camp.name}' (id {camp.id}): " + (", ".join(done) + " added." if done else "nothing to add."))

    def _create(self):
        sip = Product.objects.filter(code="SIP", parent__isnull=True).first()
        cob = Product.objects.filter(code="COB", parent__isnull=True).first()
        if not (sip and cob):
            raise CommandError("Needs the SIP and COB products (codes SIP and COB) in the catalog.")
        for product in (sip, cob):
            if campaign_product_overlaps(product, START, END):
                raise CommandError(f"{product.name} is already on another campaign overlapping these dates.")

        with transaction.atomic():
            camp = Campaign.objects.create(name=NAME, description=DESCRIPTION,
                                           start_date=START, end_date=END, is_active=False)
            line = CampaignProduct.objects.create(
                campaign=camp, product_ref=sip, benefit_type=CampaignProduct.BENEFIT_RATE,
                unit_amount=Decimal("1000"))
            CampaignSlab.objects.bulk_create(
                CampaignSlab(campaign_product=line, threshold=Decimal(t), payout=Decimal(p), label=label)
                for t, p, label in SIP_RANKS)
            CampaignProduct.objects.create(
                campaign=camp, product_ref=cob, benefit_type=CampaignProduct.BENEFIT_UNIT,
                unit_amount=Decimal("100000"), points_per_unit=Decimal(COB_POINTS_PER_LAKH))
        self.stdout.write(self.style.SUCCESS(
            f"Created '{NAME}' (id {camp.id}), switched off. Switch it on from its Preview page."))
        return camp
