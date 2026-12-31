"""Create the JFM 2027 campaign (1 Jan – 31 Mar 2027), switched off.

Manual tool, not a cron. Switched off is the draft: nothing is paid, employees
see nothing, and 1 Jan arriving changes neither. An admin switches it on from
the campaign's Preview page, which shows the money that moves first.

Safe to re-run: if a campaign of this name exists it changes nothing, so an
admin's later edits on the builder are never overwritten.
"""
from datetime import date
from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from clients.models import Campaign, CampaignProduct, CampaignSlab, Product, campaign_product_overlaps

NAME = "JFM 2027"
START, END = date(2027, 1, 1), date(2027, 3, 31)
DESCRIPTION = (
    "Theme: Chhatrapati Shivaji Maharaj.\n"
    "SIP: your Jan–Mar total decides your rank, and that rank's rate is paid on the whole total.\n"
    "COB: 0.09% (90 pts per ₹1,00,000) when the sale is approved; a further 0.18% falls due "
    "12 months after the transfer."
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


class Command(BaseCommand):
    help = "Create the JFM 2027 campaign switched off (a draft). Changes nothing if it exists."

    def handle(self, *args, **opts):
        if Campaign.objects.filter(name=NAME).exists():
            self.stdout.write(f"'{NAME}' already exists — nothing changed.")
            return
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
