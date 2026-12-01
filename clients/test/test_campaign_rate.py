"""Campaign 'Points with ₹-per-point slabs': ₹100 of SIP = 1 point, and the
employee's TOTAL campaign points pick the ₹/point paid on every point."""
import json
from datetime import date
from decimal import Decimal

from django.contrib.auth.models import User
from django.db.models import Sum
from django.test import TestCase
from django.urls import reverse

from clients.models import Campaign, CampaignProduct, CampaignSlab, Client, Employee, Product, Sale
from clients.services.sales import recompute_sibling_sales

DAY = date(2026, 12, 10)


class CampaignRateSlabTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user("cr_admin", password="x")
        cls.emp = Employee.objects.create(user=cls.user, role="admin", active=True)
        cls.sip = Product.objects.create(name="CR SIP", code="CRSIP", display_order=1)
        cls.cust = Client.objects.create(name="CR C", mapped_to=cls.emp)
        camp = Campaign.objects.create(name="SIP League", start_date=date(2026, 12, 1), end_date=date(2026, 12, 31))
        cls.cp = CampaignProduct.objects.create(
            campaign=camp, product_ref=cls.sip, benefit_type=CampaignProduct.BENEFIT_RATE,
            unit_amount=Decimal("100"), points_per_unit=Decimal("1"),
        )
        for threshold, rate in (("0", "5"), ("501", "6"), ("1001", "7"), ("2001", "7.5")):
            CampaignSlab.objects.create(campaign_product=cls.cp, threshold=Decimal(threshold), payout=Decimal(rate))

    def _sale(self, amount, status="approved"):
        return Sale.objects.create(client=self.cust, employee=self.emp, product="CR SIP", product_ref=self.sip,
                                   amount=Decimal(amount), status=status, date=DAY)

    def _paid(self):
        return Sale.objects.filter(employee=self.emp).aggregate(t=Sum("points"))["t"]

    def test_crossing_a_slab_reprices_every_point(self):
        first = self._sale("40000")                 # 400 pts × ₹5
        self.assertEqual(first.points, Decimal("2000"))
        second = self._sale("20000")                # 600 pts × ₹6 = 3600 in all
        self.assertEqual(second.points, Decimal("1600"))
        self.assertEqual(self._paid(), Decimal("3600"))

        second.status = Sale.STATUS_REJECTED        # back under 501 → ₹5 again
        second.save()
        recompute_sibling_sales(second)
        self.assertEqual(self._paid(), Decimal("2000"))

    def test_century(self):
        self.assertEqual(self._sale("250000").points, Decimal("18750"))  # 2500 × ₹7.50

    def test_builder_accepts_rate_and_a_zero_point_slab(self):
        self.client.force_login(self.user)
        camp = Campaign.objects.create(name="Next", start_date=date(2027, 1, 1), end_date=date(2027, 1, 31))
        r = self.client.post(reverse("clients:add_campaign_product", args=[camp.id]), json.dumps(
            {"product_id": self.sip.id, "benefit_type": "rate", "unit_amount": "100", "points_per_unit": "1"}),
            content_type="application/json")
        self.assertEqual(r.status_code, 200, r.content)
        cp_id = r.json()["product"]["id"]
        r = self.client.post(reverse("clients:add_campaign_slab", args=[cp_id]),
                             json.dumps({"threshold": "0", "payout": "5"}), content_type="application/json")
        self.assertEqual(r.status_code, 200, r.content)

    def test_dashboard_card_shows_rate_and_next_slab(self):
        from datetime import timedelta
        from django.utils.timezone import now
        today = now().date()
        rep = Employee.objects.create(user=User.objects.create_user("cr_rep"), role="employee", active=True)
        Campaign.objects.filter(pk=self.cp.campaign_id).update(start_date=today - timedelta(days=1),
                                                                end_date=today + timedelta(days=5))
        Sale.objects.create(client=self.cust, employee=rep, product="CR SIP", product_ref=self.sip,
                            amount=Decimal("40000"), status="approved", date=today)
        self.client.force_login(rep.user)
        html = self.client.get(reverse("clients:employee_dashboard")).content.decode()
        self.assertIn("101 more pts → ₹6 on every point", html)   # 400 pts, next slab 501
        self.assertIn("400 pts · ₹5/pt", html)
