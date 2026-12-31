"""Campaign 'Slab rate': the employee's TOTAL SIP in the window picks the
points per ₹1,000 (50 / 60 / 70 / 75), paid on the whole total."""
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
            unit_amount=Decimal("1000"),
        )
        for threshold, rate in (("0", "50"), ("50001", "60"), ("100001", "70"), ("200001", "75")):
            CampaignSlab.objects.create(campaign_product=cls.cp, threshold=Decimal(threshold), payout=Decimal(rate))

    def _sale(self, amount, status="approved"):
        return Sale.objects.create(client=self.cust, employee=self.emp, product="CR SIP", product_ref=self.sip,
                                   amount=Decimal(amount), status=status, date=DAY)

    def _paid(self):
        return Sale.objects.filter(employee=self.emp).aggregate(t=Sum("points"))["t"]

    def test_crossing_a_slab_reprices_every_point(self):
        first = self._sale("40000")                 # 40 × 50
        self.assertEqual(first.points, Decimal("2000"))
        second = self._sale("20000")                # ₹60,000 → 60 × 60 = 3600 in all
        self.assertEqual(second.points, Decimal("1600"))
        self.assertEqual(self._paid(), Decimal("3600"))

        second.status = Sale.STATUS_REJECTED        # back to ₹40,000 → 50 again
        second.save()
        recompute_sibling_sales(second)
        self.assertEqual(self._paid(), Decimal("2000"))

    def test_slab_edges(self):
        self.assertEqual(self._sale("50000").points, Decimal("2500"))    # ₹50,000 is still 5%
        self._sale("150001")                                             # ₹2,00,001 → 7.5% on all of it
        self.assertEqual(self._paid(), Decimal("15000.075"))

    def test_builder_accepts_rate_and_a_zero_point_slab(self):
        self.client.force_login(self.user)
        # Set up as the builder makes it: a draft, so its edits need no confirming.
        camp = Campaign.objects.create(name="Next", start_date=date(2027, 1, 1), end_date=date(2027, 1, 31),
                                       is_active=False)
        r = self.client.post(reverse("clients:add_campaign_product", args=[camp.id]), json.dumps(
            {"product_id": self.sip.id, "benefit_type": "rate", "unit_amount": "1000"}),
            content_type="application/json")
        self.assertEqual(r.status_code, 200, r.content)
        cp_id = r.json()["product"]["id"]
        r = self.client.post(reverse("clients:add_campaign_slab", args=[cp_id]),
                             json.dumps({"threshold": "0", "payout": "50"}), content_type="application/json")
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
        self.assertIn("₹10,001 more → 60 pts per ₹1,000 on all of it", html)
        self.assertIn("₹40,000 · 50 pts per ₹1,000", html)
        # The whole ladder opens under "See all slabs", the employee's slab marked.
        self.assertIn("See all slabs", html)
        self.assertIn("₹50,001 – ₹1,00,000", html)
        self.assertIn("₹2,00,001+", html)
        self.assertIn('class="is-current"', html)

        # The app home gets the same ladder and the same standing.
        camp = self.client.get(reverse("clients:app_dashboard")).json()["active_campaigns"][0]
        p = camp["products"][0]
        self.assertEqual((p["sold"], p["earned"], p["next_threshold"], p["next_payout"]), (40000, 2000, 50001, 60))
        self.assertEqual([(sl["from"], sl["to"], sl["payout"], sl["current"]) for sl in p["slabs"]][:2],
                         [(0, 50000, 50, True), (50001, 100000, 60, False)])

        # Thunder AI is told what is live, and an employee may read the slabs.
        from clients.services import assistant
        self.assertIn("Live campaigns today: SIP League", assistant._system(rep.user, assistant.Scope(rep.user))[1]["text"])
        self.assertTrue(assistant.Scope(rep.user).readable("CampaignSlab"))
