"""The employee dashboard's game layer (services/outlook).

Every figure it shows must be the incentive engine's own: the volumes are
period_totals', the next-step rewards are project()'s, a campaign's are the
slab maths'. A promise payroll won't keep is worse than no game at all.
"""
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from clients.models import (Campaign, CampaignProduct, CampaignSlab, Client, Employee,
                            IncentiveRule, Product, Sale)
from clients.services import campaigns, incentives as inc, outlook


class OutlookTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.today = timezone.localdate()
        cls.health, _ = Product.objects.get_or_create(code="HEALTH_INS", defaults={"name": "Health Insurance"})
        cls.life, _ = Product.objects.get_or_create(code="LIFE_INS", defaults={"name": "Life Insurance"})
        call_command("seed_incentive_structure")
        cls.health_rule = IncentiveRule.objects.get(product_ref=cls.health)
        cls.life_rule = IncentiveRule.objects.get(product_ref=cls.life)
        cls.emp = Employee.objects.create(user=User.objects.create_user("gx_rep", first_name="Gita"),
                                          role="employee", active=True, salary=Decimal("1000"))
        cls.rival = Employee.objects.create(user=User.objects.create_user("gx_rival"), role="employee", active=True)
        cls.cust = Client.objects.create(name="GX Client", mapped_to=cls.emp)

    def _sale(self, product, amount, emp=None, **kw):
        return Sale.objects.create(client=self.cust, employee=emp or self.emp, product=product.name,
                                   product_ref=product, amount=Decimal(amount), date=self.today,
                                   status=Sale.STATUS_APPROVED, **kw)

    def _outlook(self):
        ch = campaigns.live_challenges(self.emp, self.today)
        return outlook.outlook(self.emp, self.today, ch, earned=Decimal("0"), sales_points=Decimal("0"),
                               pending=Decimal("0"), salary=self.emp.salary, attainment=Decimal("0"),
                               elapsed_wd=5, working_days=21), ch

    def test_volumes_are_period_totals_own_figures(self):
        self._sale(self.health, "30000", policy_type="fresh")
        self._sale(self.health, "20000", policy_type="port")            # never lifts the band
        self._sale(self.health, "60000", policy_type="fresh", policy_years=2)   # one year counts
        self._sale(self.life, "290000")
        rules = [self.health_rule, self.life_rule]
        got = outlook.rule_volumes(rules, self.emp, self.today)
        self.assertEqual(got[self.health_rule.pk], Decimal("60000"))
        for r, health in ((self.health_rule, True), (self.life_rule, False)):
            self.assertEqual(got[r.pk], inc.period_totals(r, self.emp, self.today, is_health=health)[0])

    def test_a_band_move_is_the_whole_month_re_rated(self):
        self._sale(self.health, "45000", policy_type="fresh")           # 2% band
        move = next(m for m in self._outlook()[0]["moves"] if m["kind"] == "band")
        self.assertEqual(move["gap"], Decimal("5000"))
        self.assertEqual(move["worth"], Decimal("225"))                  # 50,000 × 2.25% − 45,000 × 2%
        self.assertEqual(move["worth"], inc.project(self.health_rule, Decimal("45000"), move["gap"])["added"])

    def test_the_life_rung_carries_the_years_prize(self):
        self._sale(self.life, "290000")
        g = self._outlook()[0]
        move = next(m for m in g["moves"] if m["kind"] == "ladder")
        self.assertEqual((move["gap"], move["worth"]), (Decimal("10000"), Decimal("3175")))   # 175 base + 3,000
        self.assertIn("paid after", move["note"])
        self.assertLessEqual(move["aim"], move["deadline"])              # the pace aims at this month

    def test_a_live_campaign_replaces_its_rule_and_ranks_unnamed(self):
        camp = Campaign.objects.create(name="Health Sprint", start_date=self.today - timedelta(days=2),
                                       end_date=self.today + timedelta(days=3))
        cp = CampaignProduct.objects.create(campaign=camp, product_ref=self.health,
                                            benefit_type=CampaignProduct.BENEFIT_TARGET)
        CampaignSlab.objects.create(campaign_product=cp, threshold=Decimal("50000"), payout=Decimal("2000"))
        CampaignSlab.objects.create(campaign_product=cp, threshold=Decimal("100000"), payout=Decimal("5000"))
        self._sale(self.health, "60000", policy_type="fresh")
        self._sale(self.health, "80000", emp=self.rival, policy_type="fresh")

        g, ch = self._outlook()
        row = ch[0]
        self.assertEqual((row["rank"], row["field"], row["gap_up"]), (2, 2, Decimal("20000")))
        self.assertEqual((row["amount_to_next"], row["worth_next"]), (Decimal("40000"), Decimal("3000")))
        kinds = [m["kind"] for m in g["moves"]]
        self.assertIn("campaign", kinds)
        self.assertNotIn("band", kinds)                                  # the Health rule isn't paying now
        self.assertTrue(any(t["key"] == f"c{cp.pk}-50000" for t in g["trophies"]))
        self.assertEqual(g["dial"][0]["label"], "Health Insurance · Health Sprint")
        self.assertEqual(campaigns.campaign_value(cp, Decimal("60000")), Decimal("2000"))

    def test_trophies_and_streak(self):
        self._sale(self.health, "30000", policy_type="fresh")
        g = outlook.outlook(self.emp, self.today, [], earned=Decimal("1500"), sales_points=Decimal("600"),
                            pending=Decimal("0"), salary=self.emp.salary, attainment=Decimal("100"),
                            elapsed_wd=5, working_days=21)
        keys = {t["key"] for t in g["trophies"]}
        month = f"{self.today:%Y%m}"
        self.assertIn(f"r{self.health_rule.pk}-{month}-25000", keys)    # the 2% band
        self.assertIn(f"s{month}", keys)                                 # salary line crossed
        self.assertIn(f"t{month}", keys)                                 # target met
        self.assertEqual(g["streak"], {"weeks": 1, "this_week": True})
        self.assertEqual(g["pace"], Decimal("1500") / 5 * 21)

    def test_dashboard_leads_with_campaigns_then_the_game(self):
        camp = Campaign.objects.create(name="SIP Sprint", start_date=self.today, end_date=self.today + timedelta(days=1))
        CampaignProduct.objects.create(campaign=camp, product_ref=self.health, unit_amount=Decimal("1000"),
                                       points_per_unit=Decimal("50"))
        self._sale(self.life, "290000")
        self.client.force_login(self.emp.user)
        html = self.client.get(reverse("clients:employee_dashboard")).content.decode()
        arena, game, overview = (html.index('class="campaign-arena'), html.index('class="gx"'),
                                 html.index('class="edash"'))
        self.assertLess(arena, game)
        self.assertLess(game, overview)
        self.assertIn("Today's mission", html)
        self.assertIn("data-ends=", html)                                # last two days tick down
        self.assertIn("× your normal points", html)                     # 50 per ₹1,000 vs the 1.5% band
