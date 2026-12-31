"""Campaigns page: Live standings, History, and the slab pool rolling up.

A campaign is run on a main product, so its slab total pools every
sub-product under it — Mediclaim and PA together for a Health target.
The scoreboard reads Sale.campaign: exactly what the campaign paid.
"""
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from clients.models import Campaign, CampaignProduct, CampaignSlab, Client, Employee, Product, Sale
from clients.services import campaigns as svc


class CampaignStatsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.today = timezone.localdate()
        cls.admin = User.objects.create_user("cs_admin", password="x", first_name="Asha")
        Employee.objects.create(user=cls.admin, role="admin", active=True)
        cls.rep = Employee.objects.create(user=User.objects.create_user("cs_rep", first_name="Ravi"),
                                          role="employee", active=True)
        cls.rep2 = Employee.objects.create(user=User.objects.create_user("cs_rep2", first_name="Meera"),
                                           role="employee", active=True)
        cls.main = Product.objects.create(name="CS Cover", code="CSCOV", display_order=1)
        cls.sub_a = Product.objects.create(name="CS Plan A", code="CSA", parent=cls.main, display_order=2)
        cls.sub_b = Product.objects.create(name="CS Plan B", code="CSB", parent=cls.main, display_order=3)
        cls.cust = Client.objects.create(name="CS Client", mapped_to=cls.rep)

        cls.live = Campaign.objects.create(name="Winter Push", start_date=cls.today - timedelta(days=4),
                                           end_date=cls.today + timedelta(days=5))
        cls.cp = CampaignProduct.objects.create(campaign=cls.live, product_ref=cls.main,
                                                benefit_type=CampaignProduct.BENEFIT_TARGET)
        CampaignSlab.objects.create(campaign_product=cls.cp, threshold=Decimal("100000"),
                                    payout=Decimal("5000"), label="Gold")
        CampaignSlab.objects.create(campaign_product=cls.cp, threshold=Decimal("200000"),
                                    payout=Decimal("12000"))

        cls.old = Campaign.objects.create(name="Monsoon Drive", start_date=cls.today - timedelta(days=90),
                                          end_date=cls.today - timedelta(days=60))
        CampaignProduct.objects.create(campaign=cls.old, product_ref=cls.main, unit_amount=Decimal("1000"),
                                       points_per_unit=Decimal("10"))

    def _sale(self, emp, product, amount, days_ago=0, status=Sale.STATUS_APPROVED):
        return Sale.objects.create(client=self.cust, employee=emp, product=product.name, product_ref=product,
                                   amount=Decimal(amount), status=status,
                                   date=self.today - timedelta(days=days_ago))

    def test_slab_pools_every_sub_product_of_the_campaign_product(self):
        """₹60,000 of Plan A + ₹50,000 of Plan B is ₹1.1L on the campaign — Gold."""
        self._sale(self.rep, self.sub_a, "60000")
        b = self._sale(self.rep, self.sub_b, "50000")
        self.assertEqual(b.campaign_id, self.live.id)
        self.assertEqual(b.points, Decimal("5000"))

    def test_dashboard_card_counts_sub_product_sales(self):
        self._sale(self.rep, self.sub_a, "60000")
        row = svc.live_challenges(self.rep, self.today)[0]
        self.assertEqual(row["cumulative"], Decimal("60000"))

    def test_scoreboard_totals_lines_and_ranking(self):
        self._sale(self.rep, self.sub_a, "60000")
        self._sale(self.rep, self.sub_b, "50000")                       # rep: Gold, 5,000 pts
        self._sale(self.rep2, self.sub_a, "30000")                      # rep2: below Gold
        self._sale(self.rep2, self.sub_a, "90000", status=Sale.STATUS_PENDING)
        self._sale(self.rep2, self.sub_a, "500000", status=Sale.STATUS_REJECTED)   # never counted
        self._sale(self.rep, self.sub_a, "40000", days_ago=30)          # between campaigns
        self._sale(self.rep2, self.sub_b, "20000", days_ago=70)         # old: 20 units × 10

        boards = {b["campaign"].pk: b for b in svc.scoreboard(
            Campaign.objects.prefetch_related("products__slabs", "products__product_ref"), self.today)}
        live = boards[self.live.pk]
        self.assertEqual(live["status"], "live")
        self.assertEqual((live["sales"], live["sold"], live["earned"]), (3, Decimal("140000"), Decimal("5000")))
        self.assertEqual(live["pending_sales"], 1)
        self.assertEqual([line["product"] for line in live["lines"]], ["CS Cover"])
        self.assertEqual(live["lines"][0]["sold"], Decimal("140000"))

        first, second = live["staff"]
        self.assertEqual((first["employee"], first["earned"]), (self.rep, Decimal("5000")))
        self.assertEqual(first["standings"][0]["current"]["label"], "Gold")
        self.assertEqual(first["standings"][0]["amount_to_next"], Decimal("90000"))
        self.assertEqual(second["employee"], self.rep2)
        self.assertIsNone(second["standings"][0]["current"])
        self.assertEqual(second["standings"][0]["amount_to_next"], Decimal("70000"))

        old = boards[self.old.pk]
        self.assertEqual((old["status"], old["sold"], old["earned"]), ("ended", Decimal("20000"), Decimal("200")))

    def test_page_tabs(self):
        self._sale(self.rep, self.sub_a, "120000")
        self.client.force_login(self.admin)
        url = reverse("clients:manage_campaigns")

        html = self.client.get(url).content.decode()                    # live is the default
        self.assertIn("Winter Push", html)
        self.assertIn("Staff standings", html)
        self.assertIn("Ravi", html)
        self.assertIn("5,000", html)
        self.assertNotIn("Monsoon Drive", html)

        html = self.client.get(url + "?view=history").content.decode()
        self.assertIn("Monsoon Drive", html)
        self.assertNotIn("Winter Push", html)

        html = self.client.get(url + "?view=builder").content.decode()
        self.assertIn('id="campaign-card-%d"' % self.live.id, html)
        self.assertIn('id="campaign-card-%d"' % self.old.id, html)

    def test_builder_is_the_default_when_nothing_is_live(self):
        Campaign.objects.filter(pk=self.live.pk).update(is_active=False)
        self.client.force_login(self.admin)
        r = self.client.get(reverse("clients:manage_campaigns"))
        self.assertEqual(r.context["view"], "builder")
        # Switched off inside its window is a draft: on the builder, not live and not history.
        self.assertEqual({b["campaign"].name for b in r.context["history"]}, {"Monsoon Drive"})
        self.assertEqual(r.context["live"], [])
        self.assertIn("Draft – not live", self.client.get(reverse("clients:manage_campaigns") + "?view=builder")
                      .content.decode())

    def test_employees_cannot_open_it(self):
        self.client.force_login(self.rep.user)
        r = self.client.get(reverse("clients:manage_campaigns"))
        self.assertEqual(r.status_code, 302)
