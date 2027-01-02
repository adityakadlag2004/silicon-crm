"""JFM 2027 campaign, phase 1: a switched-off campaign is a draft that pays
nothing and shows nothing; an admin switches it on from its Preview, which
re-prices the window so no sale is paid twice; a live campaign changes only on
a confirmed, audited request. The SIP and COB figures are the owner's own
worked examples."""
import json
from datetime import date
from decimal import Decimal
from unittest import mock

from django.contrib.auth.models import User
from django.core.management import call_command
from django.db.models import Sum
from django.test import TestCase
from django.urls import reverse

from clients.models import (AuditLog, Campaign, CampaignProduct, CampaignSlab, Client, Employee,
                            IncentiveRule, Product, Sale)
from clients.services import assistant
from clients.services import campaigns as svc

JAN, FEB, MAR = date(2027, 1, 15), date(2027, 2, 15), date(2027, 3, 15)


def _today(d):
    return mock.patch("django.utils.timezone.localdate", return_value=d)


class JfmTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        def emp(name, role):
            return Employee.objects.create(user=User.objects.create_user(name, password="x"), role=role, active=True)
        cls.admin, cls.manager, cls.rep = emp("jfm_admin", "admin"), emp("jfm_mgr", "manager"), emp("jfm_rep", "employee")
        cls.rep2 = emp("jfm_rep2", "employee")
        cls.sip, _ = Product.objects.get_or_create(code="SIP", defaults={"name": "SIP"})
        cls.cob, _ = Product.objects.get_or_create(code="COB", defaults={"name": "COB"})
        # The regular rules the campaign replaces: 1 pt per ₹1,000 SIP, 0.25% COB.
        for product, unit, pts in ((cls.sip, "1000", "1"), (cls.cob, "100000", "250")):
            IncentiveRule.objects.update_or_create(
                product=product.name, defaults={"product_ref": product, "unit_amount": Decimal(unit),
                                                "points_per_unit": Decimal(pts), "active": True})
        cls.cust = Client.objects.create(name="JFM Client", mapped_to=cls.rep)
        # A client from before the campaign, whatever day the tests run on.
        Client.objects.filter(pk=cls.cust.pk).update(created_at="2026-11-01T12:00:00+05:30")
        cls.cust.refresh_from_db()
        call_command("seed_jfm_campaign", stdout=open("/dev/null", "w"))
        cls.camp = Campaign.objects.get(name="JFM 2027")
        cls.sip_line = cls.camp.products.get(product_ref=cls.sip)
        cls.cob_line = cls.camp.products.get(product_ref=cls.cob)

    def _sale(self, product, amount, on, emp=None, status=Sale.STATUS_APPROVED):
        return Sale.objects.create(client=self.cust, employee=emp or self.rep, product=product.name,
                                   product_ref=product, amount=Decimal(amount), status=status, date=on)

    def _switch_on(self, **extra):
        self.client.force_login(self.admin.user)
        return self.client.post(reverse("clients:campaign_switch", args=[self.camp.id]),
                                {"to": "on", "confirm": "yes", **extra})

    def _points(self, **filters):
        return Sale.objects.filter(**filters).aggregate(t=Sum("points"))["t"] or Decimal("0")

    # ── The seeded campaign ────────────────────────────────────────────────
    def test_seed_creates_a_draft_and_a_rerun_changes_nothing(self):
        self.assertFalse(self.camp.is_active)
        self.assertEqual((self.camp.start_date, self.camp.end_date), (date(2027, 1, 1), date(2027, 3, 31)))
        self.assertEqual([s.label for s in self.sip_line.slabs.order_by("threshold")],
                         ["मावळा (Mavala)", "शिलेदार (Shiledar)", "जुमलेदार (Jumledar)",
                          "सुभेदार (Subhedar)", "सरनोबत (Sarnobat)"])
        self.assertEqual((self.cob_line.unit_amount, self.cob_line.points_per_unit), (Decimal("100000"), Decimal("90")))
        call_command("seed_jfm_campaign", stdout=open("/dev/null", "w"))
        self.assertEqual(Campaign.objects.filter(name="JFM 2027").count(), 1)
        self.assertEqual(CampaignSlab.objects.filter(campaign_product__campaign=self.camp).count(), 5)

    def test_sip_total_incentive_table(self):
        for total, pays, rank in (("150000", "7500", "मावळा"), ("300000", "18000", "शिलेदार"),
                                  ("600000", "42000", "जुमलेदार"), ("800000", "60000", "सुभेदार"),
                                  ("1000000", "80000", "सरनोबत")):
            with self.subTest(total=total):
                now, later = (f(self.sip_line, Decimal(total)) for f in (svc.campaign_value, svc.later_value))
                self.assertEqual((now + later, now), (Decimal(pays), Decimal(pays) / 2))  # half now, no extra
                self.assertIn(rank, svc.rank_of(self.sip_line, Decimal(total)))

    # ── Draft ──────────────────────────────────────────────────────────────
    def test_draft_after_1_jan_still_pays_the_regular_incentive(self):
        sale = self._sale(self.sip, "250000", JAN)
        self.assertIsNone(sale.campaign)
        self.assertEqual(sale.points, Decimal("250"))        # regular 1 pt per ₹1,000
        cob = self._sale(self.cob, "1000000", JAN)
        self.assertEqual(cob.points, Decimal("2500"))        # regular 0.25%

    def test_draft_is_invisible_to_employees(self):
        self._sale(self.sip, "250000", JAN)
        self.assertEqual(svc.live_challenges(self.rep, JAN), [])
        self.client.force_login(self.rep.user)
        for url in (reverse("clients:manage_campaigns"), reverse("clients:campaign_preview", args=[self.camp.id])):
            self.assertEqual(self.client.get(url).status_code, 302, url)
        with _today(JAN):
            html = self.client.get(reverse("clients:employee_dashboard")).content.decode()
        self.assertNotIn("JFM 2027", html)
        # Thunder AI: an employee reads live campaigns only; the admin reads the draft.
        for model in ("Campaign", "CampaignProduct", "CampaignSlab"):
            self.assertEqual(assistant.tool_query(model, scope=assistant.Scope(self.rep.user))["rows"], [], model)
        self.assertTrue(assistant.tool_query("Campaign", scope=assistant.Scope(self.admin.user))["rows"])

    def test_preview_changes_nothing(self):
        sales = [self._sale(self.sip, "250000", JAN), self._sale(self.cob, "1600000", FEB)]
        audit = AuditLog.objects.count()
        self.client.force_login(self.admin.user)
        url = reverse("clients:campaign_preview", args=[self.camp.id])
        r = self.client.get(url, {f"try_{self.sip_line.pk}": "800000", f"try_{self.cob_line.pk}": "1600000"})
        self.assertEqual(r.status_code, 200)
        html = r.content.decode()
        self.assertIn("DRAFT – NOT LIVE", html)
        self.assertIn("30,000 pts", html)                    # ₹8,00,000 SIP, the half paid now
        self.assertIn("1,440 pts", html)                     # ₹16,00,000 COB, Part 1
        row = r.context["rows"][0]
        self.assertEqual((row["now"], row["from_start"]), (Decimal("250") + Decimal("4000"), Decimal("7500") + Decimal("1440")))
        for s in sales:
            fresh = Sale.objects.get(pk=s.pk)
            self.assertEqual((fresh.points, fresh.campaign_id), (s.points, None))
        self.assertFalse(Campaign.objects.get(pk=self.camp.pk).is_active)
        self.assertEqual(AuditLog.objects.count(), audit)

    # ── Switching on ───────────────────────────────────────────────────────
    def test_switching_on_replaces_the_regular_rate_and_never_pays_both(self):
        jan = self._sale(self.sip, "250000", JAN)
        self._sale(self.sip, "350000", FEB)
        cob = self._sale(self.cob, "1600000", FEB)
        self._sale(self.sip, "50000", FEB, status=Sale.STATUS_PENDING)
        with _today(date(2026, 12, 30)):
            self._switch_on()
        self.camp.refresh_from_db()
        self.assertTrue(self.camp.is_active)
        sip = Sale.objects.filter(product_ref=self.sip, status=Sale.STATUS_APPROVED)
        self.assertEqual(set(sip.values_list("campaign_id", flat=True)), {self.camp.id})
        self.assertEqual(self._points(product_ref=self.sip, status=Sale.STATUS_APPROVED), Decimal("21000"))  # half of ₹6L at 7%
        self.assertEqual(Sale.objects.get(pk=cob.pk).points, Decimal("1440"))
        # The earlier sale keeps exactly what it carried; the newest takes the difference.
        self.assertEqual(Sale.objects.get(pk=jan.pk).points, jan.points)
        log = AuditLog.objects.get(action="campaign.changed", summary__contains="switched on")
        self.assertEqual(log.details["after"]["repriced_sales"], 4)
        self.assertEqual(svc.live_challenges(self.rep, JAN)[0]["campaign"], "JFM 2027")

    def test_sip_running_total_with_it_live(self):
        self._switch_on()
        jan = self._sale(self.sip, "250000", JAN)
        feb = self._sale(self.sip, "350000", FEB)
        mar = self._sale(self.sip, "400000", MAR)
        self.assertEqual((jan.points, feb.points, mar.points), (Decimal("7500"), Decimal("13500"), Decimal("19000")))
        for upto, earned in ((JAN, "7500"), (FEB, "21000"), (MAR, "40000")):
            self.assertEqual(self._points(employee=self.rep, date__lte=upto), Decimal(earned))

    def test_changing_the_split_live_reprices_what_is_booked(self):
        self._switch_on()
        for on in (JAN, FEB):
            self._sale(self.sip, "100000", on)
        self.assertEqual(self._points(), Decimal("6000"))    # half of ₹2L at 6%
        url = reverse("clients:update_campaign_product", args=[self.sip_line.pk])
        self.client.force_login(self.admin.user)
        for pct, left in (("", "12000"), ("50", "6000")):
            r = self.client.post(url, '{"later_percent": "%s", "later_months": "6", "confirm_live": true}' % pct,
                                 content_type="application/json")
            self.assertEqual(r.status_code, 200, r.content)
            self.assertEqual(self._points(), Decimal(left))
        r = self.client.post(url, '{"later_percent": "100", "confirm_live": true}', content_type="application/json")
        self.assertEqual(r.status_code, 400)

    def test_cob_part_1(self):
        self._switch_on()
        for amount, pays in (("1600000", "1440"), ("2500000", "2250"), ("1000000", "900"), ("5000000", "4500")):
            with self.subTest(amount=amount):
                self.assertEqual(self._sale(self.cob, amount, FEB).points, Decimal(pays))
        Sale.objects.all().delete()
        for emp in (self.rep, self.rep2):
            self._sale(self.cob, "50000000", FEB, emp=emp)          # ₹10 crore across the team
        self.assertEqual(self._points(), Decimal("90000"))

    def test_switching_on_late_can_count_from_today(self):
        early = self._sale(self.sip, "250000", date(2027, 1, 5))
        with _today(date(2027, 1, 20)):
            self.client.force_login(self.admin.user)
            preview = self.client.get(reverse("clients:campaign_preview", args=[self.camp.id]))
            self.assertEqual(preview.context["totals"]["from_start"], Decimal("7500"))
            self.assertEqual(preview.context["totals"]["from_today"], Decimal("250"))
            self._switch_on(count_from="today")
        self.camp.refresh_from_db()
        self.assertEqual(self.camp.start_date, date(2027, 1, 20))
        early.refresh_from_db()
        self.assertEqual((early.campaign_id, early.points), (None, Decimal("250")))
        self.assertEqual(self._sale(self.sip, "100000", date(2027, 1, 25)).campaign_id, self.camp.id)

    def test_only_a_confirmed_admin_switches_it(self):
        url = reverse("clients:campaign_switch", args=[self.camp.id])
        for who, data in ((self.manager, {"to": "on", "confirm": "yes"}), (self.rep, {"to": "on", "confirm": "yes"}),
                          (self.admin, {"to": "on"})):
            self.client.force_login(who.user)
            self.client.post(url, data)
            self.assertFalse(Campaign.objects.get(pk=self.camp.pk).is_active, who)
        # Nor through the builder's update endpoint (the app's old switch).
        self.client.force_login(self.admin.user)
        r = self.client.post(reverse("clients:update_campaign", args=[self.camp.id]),
                             json.dumps({"is_active": True}), content_type="application/json")
        self.assertEqual(r.status_code, 400)
        self.assertFalse(Campaign.objects.get(pk=self.camp.pk).is_active)

    def test_an_ended_campaign_cannot_be_switched_off(self):
        self._switch_on()
        with _today(date(2027, 4, 5)):
            self.client.post(reverse("clients:campaign_switch", args=[self.camp.id]), {"to": "off", "confirm": "yes"})
        self.assertTrue(Campaign.objects.get(pk=self.camp.pk).is_active)

    # ── Builder ────────────────────────────────────────────────────────────
    def test_a_new_campaign_starts_as_a_draft(self):
        self.client.force_login(self.admin.user)
        r = self.client.post(reverse("clients:add_campaign"), json.dumps(
            {"name": "AMJ 2027", "start_date": "2027-04-01", "end_date": "2027-06-30"}),
            content_type="application/json")
        self.assertFalse(Campaign.objects.get(pk=r.json()["campaign"]["id"]).is_active)
        self.assertEqual(svc.status(Campaign.objects.get(name="AMJ 2027"), JAN), "draft")

    def test_a_draft_edits_freely_and_a_live_edit_needs_confirming(self):
        slab = self.sip_line.slabs.get(threshold=0)
        url = reverse("clients:update_campaign_slab", args=[slab.id])
        self.client.force_login(self.admin.user)
        self.assertEqual(self.client.post(url, json.dumps({"payout": "51"}), content_type="application/json").status_code, 200)
        self._switch_on()
        r = self.client.post(url, json.dumps({"payout": "52"}), content_type="application/json")
        self.assertEqual((r.status_code, r.json()["confirm_live"]), (409, True))
        slab.refresh_from_db()
        self.assertEqual(slab.payout, Decimal("51"))
        r = self.client.post(url, json.dumps({"payout": "52", "confirm_live": True}), content_type="application/json")
        self.assertEqual(r.status_code, 200)
        log = AuditLog.objects.filter(summary__contains="slab updated").latest("created_at")
        self.assertEqual((log.details["before"]["payout"], log.details["after"]["payout"], log.details["live"]),
                         ("51.00", "52", True))
