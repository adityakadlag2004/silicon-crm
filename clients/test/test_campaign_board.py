"""JFM 2027, phase 2: the targets, the forts, new accounts, the later COB part,
the board and the calculators. The cases are the owner's own."""
from datetime import date, datetime
from decimal import Decimal
from unittest import mock

from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from clients.models import AuditLog, Campaign, CampaignTarget, Client, Employee, IncentiveRule, Product, Sale
from clients.services import campaign_board

D = Decimal


def _today(d):
    return mock.patch("django.utils.timezone.localdate", return_value=d)


def _quiet(*args):
    call_command(*args, stdout=open("/dev/null", "w"))


class BoardTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        def emp(name, role, first):
            u = User.objects.create_user(name, password="x", first_name=first)
            return Employee.objects.create(user=u, role=role, active=True)
        cls.admin = emp("cb_admin", "admin", "Owner")
        cls.rep, cls.rep2 = emp("cb_rep", "employee", "Ravi"), emp("cb_rep2", "employee", "Sneha")
        cls.p = {code: Product.objects.get_or_create(code=code, defaults={"name": name})[0]
                 for code, name in (("SIP", "SIP"), ("COB", "COB"), ("HEALTH_INS", "Health Insurance"),
                                    ("LIFE_INS", "Life Insurance"))}
        cls.sip_rule, _ = IncentiveRule.objects.update_or_create(
            product="SIP", defaults={"product_ref": cls.p["SIP"], "unit_amount": D("1000"),
                                     "points_per_unit": D("1"), "active": True})
        cls.cob_rule, _ = IncentiveRule.objects.update_or_create(
            product="COB", defaults={"product_ref": cls.p["COB"], "unit_amount": D("100000"),
                                     "points_per_unit": D("250"), "active": True})
        # Health and Life keep their regular incentive through the campaign:
        # flat 2% / 1.75% here, so the points are easy to read.
        for code, name, pts in (("HEALTH_INS", "Health Insurance", "20"), ("LIFE_INS", "Life Insurance", "17.5")):
            IncentiveRule.objects.update_or_create(
                product=name, defaults={"product_ref": cls.p[code], "unit_amount": D("1000"),
                                        "points_per_unit": D(pts), "active": True})
        cls.old = cls._client("Old Client", date(2026, 11, 1), pan="ABCDE1234F")
        _quiet("seed_jfm_campaign")
        cls.camp = Campaign.objects.get(name="JFM 2027")

    @classmethod
    def _client(cls, name, created, pan=None, mapped=None):
        c = Client.objects.create(name=name, pan=pan, mapped_to=mapped or cls.rep)
        Client.objects.filter(pk=c.pk).update(created_at=timezone.make_aware(datetime.combine(created, datetime.min.time().replace(hour=11))))
        # Fresh from the database: a sale's signal saves the whole client row,
        # so a stale copy would write today's created_at back over the update.
        return Client.objects.get(pk=c.pk)

    def _sale(self, code, amount, on, client=None, emp=None, status=Sale.STATUS_APPROVED, **kw):
        p = self.p[code]
        return Sale.objects.create(client=client or self.old, employee=emp or self.rep, product=p.name,
                                   product_ref=p, amount=D(amount), status=status, date=on, **kw)

    def _live(self):
        Campaign.objects.filter(pk=self.camp.pk).update(is_active=True)
        self.camp.refresh_from_db()

    def _row(self, b, emp):
        return next(r for r in b["standings"] if r["employee"].pk == emp.pk)

    # ── Seed ───────────────────────────────────────────────────────────────
    def test_seed_adds_targets_forts_and_cob_part_2_once(self):
        self.assertEqual(self.camp.targets.count(), 13)
        self.assertEqual(self.camp.targets.filter(by_date__isnull=False).count(), 6)
        cob = self.camp.products.get(product_ref__code="COB")
        self.assertEqual((cob.later_points_per_unit, cob.later_months), (D("180"), 12))
        _quiet("seed_jfm_campaign")
        self.assertEqual(self.camp.targets.count(), 13)

    # ── New accounts (section 8 / 13) ──────────────────────────────────────
    def test_new_accounts(self):
        kyc_only = self._client("KYC only", date(2027, 1, 10))
        feb = self._client("First SIP in Feb", date(2027, 1, 20))
        self._sale("SIP", "5000", date(2027, 2, 5), client=feb)
        both = self._client("SIP and Health", date(2027, 1, 12))
        self._sale("SIP", "5000", date(2027, 1, 15), client=both)
        self._sale("HEALTH_INS", "20000", date(2027, 1, 20), client=both, policy_type="fresh")
        self._sale("SIP", "5000", date(2027, 1, 18))                         # existing client's new SIP
        dup = self._client("Same PAN again", date(2027, 1, 15), pan="abcde1234f")
        self._sale("SIP", "5000", date(2027, 1, 16), client=dup)
        waiting = self._client("Sale not approved", date(2027, 1, 22))
        self._sale("SIP", "5000", date(2027, 1, 23), client=waiting, status=Sale.STATUS_PENDING)

        health_only = self._client("Health only", date(2027, 1, 14))
        self._sale("HEALTH_INS", "20000", date(2027, 1, 15), client=health_only, policy_type="fresh")
        life_then_sip = self._client("Life, then a SIP", date(2027, 1, 14))
        self._sale("LIFE_INS", "20000", date(2027, 1, 15), client=life_then_sip, emp=self.rep2)
        self._sale("SIP", "5000", date(2027, 2, 6), client=life_then_sip, emp=self.rep2)

        active, pending = campaign_board.new_accounts(self.camp)
        self.assertEqual({(a["client"].pk, a["on"]) for a in active}, {
            (feb.pk, date(2027, 2, 5)), (both.pk, date(2027, 1, 15)), (life_then_sip.pk, date(2027, 2, 6))})
        self.assertEqual({c.pk for c in pending}, {kyc_only.pk, waiting.pk, health_only.pk})
        jan = self._row(campaign_board.board(self.camp, date(2027, 1, 31)), self.rep)
        self.assertEqual((jan["accounts"], jan["accounts_month"]), (D("2"), D("1")))  # Feb's not in January
        feb_row = self._row(campaign_board.board(self.camp, date(2027, 2, 10)), self.rep)
        self.assertEqual(feb_row["accounts_month"], D("1"))                          # counted in February

    def test_a_new_account_pays_100_once_everywhere_earnings_show(self):
        from clients.services import campaigns as svc, incentives
        new = self._client("Brand New", date(2027, 1, 5))
        jan = (date(2027, 1, 1), date(2027, 1, 31))
        first = self._sale("SIP", "10000", date(2027, 1, 6), client=new)
        self.assertEqual(incentives.accrued_points(self.rep, *jan), D("0"))       # a draft pays nothing
        self._live()
        self._sale("SIP", "10000", date(2027, 1, 7), client=new)                  # a second SIP adds no account
        self._sale("SIP", "10000", date(2027, 1, 8))                              # an old client's SIP
        self.assertEqual(incentives.accrued_points(self.rep, *jan), D("100"))
        self.assertEqual(incentives.accrued_points(None, *jan), D("100"))
        self.assertEqual(incentives.accrued_points(self.rep2, *jan), D("0"))
        self.assertEqual(incentives.accrued_points(self.rep, date(2027, 2, 1), date(2027, 2, 28)), D("0"))
        row = self._row(campaign_board.board(self.camp, date(2027, 1, 20)), self.rep)
        # ₹30,000 SIP at 5% = 1,500, half now — and the account's 100, all now.
        self.assertEqual((row["points_total"], row["campaign_total"]), (D("850"), D("1600")))
        score = svc.scoreboard([Campaign.objects.prefetch_related("products__slabs", "products__product_ref")
                                .get(pk=self.camp.pk)], date(2027, 1, 20))[0]
        line = next(l for l in score["lines"] if l["product"] == "New accounts")
        self.assertEqual((line["sales"], line["earned"], score["staff"][0]["sales"]), (1, D("100"), 2))  # the two SIPs priced live

        self.client.force_login(self.admin.user)
        with _today(date(2027, 1, 20)):
            pay = self.client.get(reverse("clients:incentive_payout"), {"month": 1, "year": 2027})
            mine = next(r for r in pay.context["rows"] if r["employee"] == self.rep)
            self.assertEqual(mine["total"] - mine["base"], D("100"))
            self.assertContains(self.client.get(reverse("clients:campaign_board") + "?tab=accounts"), "Brand New")
            preview = self.client.get(reverse("clients:campaign_preview", args=[self.camp.id]))
            self.assertEqual((preview.context["rows"][0]["accounts"], preview.context["rows"][0]["from_start"]),
                             (1, D("850")))
            self.assertEqual(self.client.get(reverse("clients:admin_dashboard")).status_code, 200)
            self.client.force_login(self.rep.user)
            self.assertContains(self.client.get(reverse("clients:employee_dashboard")), "Brand New · new account")
        # Rejecting its SIPs takes the account, and its points, away.
        Sale.objects.filter(client=new).update(status=Sale.STATUS_REJECTED)
        self.assertEqual(incentives.accrued_points(self.rep, *jan), D("0"))
        self.assertEqual(first.client_id, new.pk)

    def test_points_add_up_over_the_whole_campaign_and_never_reset_monthly(self):
        self._live()
        for m in (1, 2, 3):
            c = self._client(f"New in month {m}", date(2027, m, 5))
            self._sale("SIP", "100000", date(2027, m, 6), client=c)
            self._sale("COB", "1000000", date(2027, m, 7))
            self._sale("HEALTH_INS", "10000", date(2027, m, 8), policy_type="fresh")
            self._sale("LIFE_INS", "10000", date(2027, m, 9))
        row = self._row(campaign_board.board(self.camp, date(2027, 3, 31)), self.rep)
        # ₹3L SIP at the campaign-wide 6% rank, not three months of ₹1L at 5%.
        self.assertEqual({p["key"]: p["total"] for p in row["points"]}, {
            "sip": D("18000"), "cob": D("8100"), "health": D("600"), "life": D("525"), "accounts": D("300")})
        self.assertEqual(row["campaign_total"], D("27525"))

    def test_account_points_are_set_on_the_builder(self):
        self.client.force_login(self.admin.user)
        url = reverse("clients:update_campaign", args=[self.camp.id])
        for sent, kept in (("150", D("150")), ("-5", D("150")), ("", None)):
            self.client.post(url, '{"account_points": "%s"}' % sent, content_type="application/json")
            self.camp.refresh_from_db()
            self.assertEqual(self.camp.account_points, kept)

    def test_25_active_in_january_wins_torna_for_accounts_only(self):
        for i in range(25):
            c = self._client(f"New {i}", date(2027, 1, 5))
            self._sale("SIP", "1000", date(2027, 1, 6), client=c)
        row = self._row(campaign_board.board(self.camp, date(2027, 2, 1)), self.rep)
        forts = {(f["metric"], f["label"]): f["state"] for f in row["forts"]}
        self.assertEqual(forts[("accounts", "तोरणा (Torna)")], "won")
        self.assertEqual(forts[("sip", "तोरणा (Torna)")], "missed")            # ₹25,000 SIP by 31 Jan
        self.assertEqual(forts[("accounts", "राजगड (Rajgad)")], "open")
        b = campaign_board.board(self.camp, date(2027, 2, 1))
        card = next(c for c in b["cards"] if c["metric"] == "accounts")
        self.assertEqual(card["incentive"], "100 pts per new client with a SIP")
        self.assertEqual((card["goal"], card["month_goal"]), (D("150"), D("50")))  # 25 × 2 people (× 3 months)

    # ── SIP ranks and forts ────────────────────────────────────────────────
    def test_sip_rank_and_torna(self):
        self._sale("SIP", "250000", date(2027, 1, 20))
        row = self._row(campaign_board.board(self.camp, date(2027, 1, 25)), self.rep)
        self.assertEqual((row["rank"], row["sip_points"]), ("शिलेदार (Shiledar)", D("7500")))
        self.assertEqual((row["to_next"], row["next_rank"]), (D("50001"), "जुमलेदार (Jumledar)"))
        torna = next(f for f in row["forts"] if f["metric"] == "sip" and f["by_date"] == date(2027, 1, 31))
        self.assertEqual(torna["state"], "won")

    # ── Traction cards ─────────────────────────────────────────────────────
    def test_traction_cards(self):
        self._sale("HEALTH_INS", "400000", date(2027, 1, 10), policy_type="fresh")
        self._sale("HEALTH_INS", "100000", date(2027, 1, 11), policy_type="port")            # Port: not fresh
        self._sale("HEALTH_INS", "200000", date(2027, 1, 12), policy_type="fresh", policy_years=2)  # one year counts
        self._sale("HEALTH_INS", "90000", date(2027, 1, 13), policy_type="fresh", emp=self.admin)   # team = everyone
        self._sale("LIFE_INS", "100000", date(2027, 1, 14))
        self._sale("COB", "1600000", date(2027, 1, 15))
        CampaignTarget.objects.filter(campaign=self.camp, metric="live_sip").update(actual_value=D("17658771"))
        cards = {c["metric"]: c for c in campaign_board.board(self.camp, date(2027, 1, 20))["cards"]}
        h = cards["health"]
        self.assertEqual((h["month_achieved"], h["month_goal"], h["goal"]), (D("590000"), D("600000"), D("1800000")))
        self.assertEqual(h["incentive"], "Regular incentive — unchanged")
        self.assertEqual(cards["life"]["incentive"], "Regular incentive — unchanged")
        self.assertEqual((cards["life"]["achieved"], cards["life"]["goal"]), (D("100000"), D("2400000")))
        self.assertEqual(cards["sip"]["goal"], D("2000000"))                 # ₹10L × 2 people
        self.assertEqual((cards["cob"]["achieved"], cards["cob"]["goal"]), (D("1600000"), None))
        self.assertAlmostEqual(float(cards["live_sip"]["pct"]), 33.33, places=1)  # ₹10L of the ₹30L climb
        self.assertEqual(cards["aum"]["achieved"], None)

    # ── Every point earned in the window shows ─────────────────────────────
    def test_health_and_life_keep_their_regular_points_and_show_on_the_campaign(self):
        self._live()
        self._sale("SIP", "250000", date(2027, 1, 10))                       # campaign: 6% → 15,000, half now
        self._sale("COB", "1600000", date(2027, 1, 11))                      # campaign: 0.09% → 1,440
        health = self._sale("HEALTH_INS", "100000", date(2027, 1, 12), policy_type="fresh")
        life = self._sale("LIFE_INS", "100000", date(2027, 1, 13))
        self._sale("HEALTH_INS", "100000", date(2027, 1, 14), policy_type="port")  # Port earns nothing
        self.assertEqual((health.campaign_id, health.points), (None, D("2000")))   # regular rule, unchanged
        self.assertEqual((life.campaign_id, life.points), (None, D("1750")))
        b = campaign_board.board(self.camp, date(2027, 1, 20))
        row = self._row(b, self.rep)
        self.assertEqual({p["key"]: p["value"] for p in row["points"]},
                         {"sip": D("7500"), "cob": D("1440"), "health": D("2000"), "life": D("1750"),
                          "accounts": D("0")})
        self.assertEqual((row["points_total"], row["campaign_total"], b["leaders"]["campaign_total"]["employee"]),
                         (D("12690"), D("23070"), self.rep))
        self.client.force_login(self.rep2.user)
        with _today(date(2027, 1, 20)):
            r = self.client.get(reverse("clients:campaign_board"))
        self.assertEqual(r.context["tab"], "points")                         # opens on all points
        self.assertContains(r, "23,070")
        self.client.force_login(self.rep.user)
        with _today(date(2027, 1, 20)):
            dash = self.client.get(reverse("clients:employee_dashboard")).content.decode()
        self.assertIn("points in the campaign", dash)
        self.assertIn("23,070", dash)

    def test_each_product_shows_the_slab_it_has_reached(self):
        """Display only: SIP reads the campaign's rank, Health and Life their
        regular rule's own slabs exactly as they are, COB has none."""
        from clients.models import IncentiveSlab
        health = IncentiveRule.objects.get(product="Health Insurance")
        health.slab_mode, health.slab_period = "rate", "month"
        health.save()
        for t, pay in ((0, "1.50"), (25000, "2.00"), (50000, "2.25"), (100000, "2.75")):
            IncentiveSlab.objects.create(rule=health, threshold=D(t), payout=D(pay), label=f"{pay}% band")
        life = IncentiveRule.objects.get(product="Life Insurance")
        life.slab_period = "fy"
        life.save()
        for t, pay in ((300000, "3000"), (600000, "5000")):
            IncentiveSlab.objects.create(rule=life, threshold=D(t), payout=D(pay), label=f"₹{t:,} FY")
        self._live()
        self._sale("SIP", "250000", date(2027, 1, 10))
        self._sale("COB", "1600000", date(2027, 1, 11))
        self._sale("HEALTH_INS", "60000", date(2027, 1, 12), policy_type="fresh")
        self._sale("HEALTH_INS", "90000", date(2026, 12, 20), policy_type="fresh")   # December's band, not January's
        self._sale("LIFE_INS", "200000", date(2026, 11, 5))                          # same April–March year: counts
        self._sale("LIFE_INS", "150000", date(2027, 1, 13))
        row = self._row(campaign_board.board(self.camp, date(2027, 1, 20)), self.rep)
        slabs = {p["key"]: p["slab"] for p in row["points"]}
        self.assertEqual((slabs["sip"]["name"], slabs["sip"]["next"], slabs["sip"]["gap"]),
                         ("शिलेदार (Shiledar)", "जुमलेदार (Jumledar)", D("50001")))
        self.assertIsNone(slabs["cob"])
        self.assertEqual((slabs["health"]["name"], slabs["health"]["period"], slabs["health"]["next"],
                          slabs["health"]["gap"]), ("2.25% band", "Jan", "2.75% band", D("40000")))
        self.assertEqual((slabs["life"]["name"], slabs["life"]["prize"], slabs["life"]["next"],
                          slabs["life"]["gap"], slabs["life"]["period"]),
                         ("₹300,000 FY", D("3000"), "₹600,000 FY", D("250000"), "FY 2026–27"))
        self.client.force_login(self.rep2.user)
        with _today(date(2027, 1, 20)):
            html = self.client.get(reverse("clients:campaign_board")).content.decode()
        for text in ("शिलेदार (Shiledar)", "2.25% band", "₹300,000 FY", "paid after March"):
            self.assertIn(text, html)
        self.client.force_login(self.rep.user)
        with _today(date(2027, 1, 20)):
            dash = self.client.get(reverse("clients:employee_dashboard")).content.decode()
        self.assertIn("2.25% band", dash)
        self.assertIn("₹300,000 FY", dash)

    # ── Health and Life are IN the campaign, on their regular incentive ───
    def test_health_and_life_lines_show_in_the_campaign_and_pay_as_before(self):
        from clients.models import CampaignProduct
        from clients.services import campaigns as svc
        regular = {cp.product_ref.code: cp for cp in self.camp.products.filter(benefit_type="regular")}
        self.assertEqual(set(regular), {"HEALTH_INS", "LIFE_INS"})               # the seed put them in
        health = self._sale("HEALTH_INS", "100000", date(2027, 1, 12), policy_type="fresh")
        self.client.force_login(self.admin.user)
        with _today(date(2027, 1, 20)):
            self.client.post(reverse("clients:campaign_switch", args=[self.camp.id]), {"to": "on", "confirm": "yes"})
        self.camp.refresh_from_db()
        log = AuditLog.objects.filter(summary__contains="switched on").latest("created_at")
        self.assertEqual(log.details["after"]["repriced_sales"], 0)              # a regular line re-prices nothing
        life = self._sale("LIFE_INS", "100000", date(2027, 1, 13))
        for sale in (Sale.objects.get(pk=health.pk), life):
            self.assertIsNone(sale.campaign_id)                                  # the regular rule priced it
        self.assertEqual((Sale.objects.get(pk=health.pk).points, life.points), (D("2000"), D("1750")))

        cards = {c["product"]: c for c in svc.live_challenges(self.rep, date(2027, 1, 20))}
        self.assertEqual((cards["Health Insurance"]["benefit_type"], cards["Health Insurance"]["earned_points"]),
                         ("regular", D("2000")))
        self.assertEqual(cards["Life Insurance"]["earned_points"], D("1750"))
        board = svc.scoreboard([Campaign.objects.prefetch_related("products__slabs", "products__product_ref")
                                .get(pk=self.camp.pk)], date(2027, 1, 20))[0]
        lines = {l["product"]: l for l in board["lines"]}
        self.assertEqual((lines["Health Insurance"]["sold"], lines["Health Insurance"]["earned"]),
                         (D("100000"), D("2000")))
        self.assertEqual(board["staff"][0]["earned"], D("3750"))

        with _today(date(2027, 1, 20)):
            html = self.client.get(reverse("clients:manage_campaigns") + "?view=live").content.decode()
            self.assertIn("Regular incentive (unchanged)", html)
            preview = self.client.get(reverse("clients:campaign_preview", args=[self.camp.id]))
            self.assertContains(preview, "Its regular incentive pays it, unchanged")
            self.client.force_login(self.rep.user)
            dash = self.client.get(reverse("clients:employee_dashboard"))
            app = self.client.get(reverse("clients:app_dashboard")).json()
        self.assertContains(dash, "Regular incentive — unchanged")
        app_products = {p["product"] for c in app["active_campaigns"] for p in c["products"]}
        self.assertEqual(app_products, {"SIP", "COB"})                           # the app has no card for it yet

    def test_a_regular_line_needs_no_unit_and_the_calculators_keep_the_rule(self):
        from clients.models import CampaignProduct
        CampaignProduct.objects.filter(campaign=self.camp, benefit_type="regular").delete()
        self.client.force_login(self.admin.user)
        r = self.client.post(reverse("clients:add_campaign_product", args=[self.camp.id]),
                             '{"product_id": %d, "benefit_type": "regular"}' % self.p["HEALTH_INS"].id,
                             content_type="application/json")
        self.assertEqual(r.status_code, 200, r.content)
        rule = IncentiveRule.objects.get(product="Health Insurance")
        r = self.client.get(reverse("clients:incentive_structure"),
                            {"rule": rule.id, "amount": "100000", "campaign": self.camp.id})
        self.assertEqual(r.context["trial"]["result"]["total"], D("2000"))      # the regular 2%
        self.assertIn("regular incentive, unchanged", r.context["trial"]["result"]["basis"])
        self._live()
        self.client.force_login(self.rep.user)
        with _today(date(2027, 1, 20)):
            r = self.client.get(reverse("clients:incentive_calculator"), {"rule_0": rule.id, "amount_0": "100000"})
        line = next(l for l in r.context["lines"] if l["rule"].pk == rule.pk)
        self.assertNotIn("campaign", line)                                       # quoted off the rule

    # ── COB part 2 ─────────────────────────────────────────────────────────
    def test_cob_part_2_is_listed_a_year_on(self):
        self._live()
        sale = self._sale("COB", "1600000", date(2027, 2, 10))
        self.assertEqual(sale.points, D("1440"))                              # Part 1, February
        self._sale("COB", "1000000", date(2027, 3, 1))
        later = campaign_board.board(self.camp, date(2027, 3, 5))["later"]
        self.assertEqual([(r["due"], r["points"]) for r in later],
                         [(date(2028, 2, 10), D("2880.00")), (date(2028, 3, 1), D("1800.00"))])
        self.assertEqual(self._row(campaign_board.board(self.camp, date(2027, 3, 5)), self.rep)["cob_later"], D("4680"))

    def test_points_split_by_product_into_now_and_later(self):
        """The slab decides SIP's points; half is paid now and half 6 months on
        — the same points, split by time. COB is split at 12 months."""
        self._live()
        sip = self._sale("SIP", "250000", date(2027, 1, 10))
        self._sale("COB", "1600000", date(2027, 1, 11))
        self._sale("LIFE_INS", "100000", date(2027, 1, 13))
        self.assertEqual(sip.points, D("7500"))                               # only the half paid now is credited
        b = campaign_board.board(self.camp, date(2027, 1, 20))
        row = self._row(b, self.rep)
        self.assertEqual(b["later_horizons"], [6, 12])
        self.assertEqual({p["key"]: (p["value"], p["later"], p["total"]) for p in row["points"]}, {
            "sip": (D("7500"), [D("7500"), None], D("15000")),
            "cob": (D("1440"), [None, D("2880")], D("4320")),
            "health": (D("0"), [None, None], D("0")),
            "life": (D("1750"), [None, None], D("1750")),
            "accounts": (D("0"), [None, None], D("0"))})
        self.assertEqual((row["campaign_total"], row["points_total"], row["later"]),
                         (D("21070"), D("10690"), [D("7500"), D("2880")]))
        self.assertEqual((b["team"]["total"], b["team"]["now"]), (D("21070"), D("10690")))
        self.assertEqual(b["team"]["points"], [D("15000"), D("4320"), D("0"), D("1750"), D("0")])  # totals, like the rows
        self.assertEqual(b["team"]["now"] + sum(b["team"]["later"]), b["team"]["total"])
        self.assertEqual([(d["month"], d["points"], d["products"]) for d in row["due"]],
                         [(date(2027, 7, 1), D("7500"), "SIP"), (date(2028, 1, 1), D("2880"), "COB")])
        with _today(date(2027, 1, 20)):
            self.client.force_login(self.rep.user)
            dash = self.client.get(reverse("clients:employee_dashboard"))
            board = self.client.get(reverse("clients:campaign_board"))
            dates = self.client.get(reverse("clients:campaign_board") + "?tab=later")
        for page in (board, dash):
            for text in ("After 6 months", "After 12 months", "21,070", "10,690", "7,500", "2,880"):
                self.assertContains(page, text)
        self.assertContains(dash, "Jul 2027")
        self.assertContains(dates, "10 Jul 2027")

    def test_the_schedule_adds_up_when_a_sale_reaches_a_new_slab(self):
        """₹1L then ₹1L: the second lifts both to 6%, so its later part carries
        the step-up — exactly as its points now do."""
        self._live()
        sales = [self._sale("SIP", "100000", d) for d in (date(2027, 1, 10), date(2027, 2, 10))]
        b = campaign_board.board(self.camp, date(2027, 2, 20))
        self.assertEqual([l["points"] for l in b["later"]], [s.points for s in sales])
        self.assertEqual([l["points"] for l in b["later"]], [D("2500"), D("3500")])
        self.assertEqual(self._row(b, self.rep)["sip_later"], D("6000"))

    # ── Who sees the board ─────────────────────────────────────────────────
    def test_a_draft_board_is_the_admins_alone(self):
        self._sale("SIP", "250000", date(2027, 1, 20))
        url = reverse("clients:campaign_board")
        with _today(date(2027, 1, 25)):
            self.client.force_login(self.rep.user)
            for q in ("", f"?id={self.camp.id}"):
                html = self.client.get(url + q).content.decode()
                self.assertIn("No campaign is running", html)
                self.assertNotIn("JFM 2027", html)
            self.client.force_login(self.admin.user)
            html = self.client.get(url + f"?id={self.camp.id}").content.decode()
        self.assertIn("DRAFT – NOT LIVE", html)
        self.assertIn("JFM 2027", html)

    def test_live_board_shows_everyone_everything(self):
        self._live()
        self._sale("SIP", "250000", date(2027, 1, 20), emp=self.rep2)
        self.client.force_login(self.rep.user)
        with _today(date(2027, 1, 25)):
            r = self.client.get(reverse("clients:campaign_board"))
            self.assertContains(r, "Sneha")
            self.assertContains(r, "2,50,000")
            self.assertContains(self.client.get(reverse("clients:campaign_board") + "?tab=sip"), "शिलेदार")
            self.assertContains(self.client.get(reverse("clients:campaign_board") + "?tab=accounts"), "Pending")
            dash = self.client.get(reverse("clients:employee_dashboard")).content.decode()
        self.assertIn("Leaderboard", dash)
        self.assertIn("SIP sold", dash)

    def test_dashboard_card_waits_for_the_switch(self):
        self.client.force_login(self.rep.user)
        with _today(date(2027, 1, 25)):
            dash = self.client.get(reverse("clients:employee_dashboard")).content.decode()
        self.assertNotIn("mc-card", dash)
        self.assertNotIn("JFM 2027", dash)

    # ── Editing targets ────────────────────────────────────────────────────
    def test_targets_edit_freely_in_draft_and_need_confirming_live(self):
        t = CampaignTarget.objects.get(campaign=self.camp, metric="aum")
        url = reverse("clients:campaign_target_save", args=[self.camp.id])
        data = {"target_id": t.id, "metric": "aum", "label": "AUM", "per": "team", "period": "campaign",
                "value": "500000000"}
        self.client.force_login(self.rep.user)
        self.client.post(url, data)
        t.refresh_from_db()
        self.assertIsNone(t.value)                                            # an employee can't
        self.client.force_login(self.admin.user)
        self.client.post(url, data)
        t.refresh_from_db()
        self.assertEqual(t.value, D("500000000"))
        self._live()
        self.client.post(url, {**data, "value": "600000000"})
        t.refresh_from_db()
        self.assertEqual(t.value, D("500000000"))                             # live: not without Confirm
        self.client.post(url, {**data, "value": "600000000", "confirm_live": "yes"})
        t.refresh_from_db()
        self.assertEqual(t.value, D("600000000"))
        log = AuditLog.objects.filter(summary__contains="target saved").latest("created_at")
        self.assertEqual((log.details["before"]["value"], log.details["after"]["value"]), ("500000000.00", "600000000"))
        self.client.post(url, {"target_id": t.id, "delete": "1", "confirm_live": "yes"})
        self.assertFalse(CampaignTarget.objects.filter(pk=t.pk).exists())

    # ── The calculators ────────────────────────────────────────────────────
    def test_employee_calculator_quotes_the_live_campaign(self):
        self._live()
        self._sale("SIP", "250000", date(2027, 1, 20))
        self.client.force_login(self.rep.user)
        with _today(date(2027, 1, 25)):
            r = self.client.get(reverse("clients:incentive_calculator"),
                                {"rule_0": self.sip_rule.id, "amount_0": "50000"})
        line = next(l for l in r.context["lines"] if l["rule"].pk == self.sip_rule.pk)
        self.assertEqual((line["campaign"], line["added"]), ("JFM 2027", D("1500")))  # half of ₹3L at 6% − ₹2.5L at 6%
        self.assertContains(r, "शिलेदार")

    def test_try_a_sale_under_the_campaign(self):
        self.client.force_login(self.admin.user)
        url = reverse("clients:incentive_structure")
        r = self.client.get(url, {"rule": self.sip_rule.id, "amount": "100000", "prior_volume": "500000",
                                  "campaign": self.camp.id})
        self.assertEqual(r.context["trial"]["result"]["total"], D("3500"))     # half of ₹6L at 7% − ₹5L at 7%
        self.assertIn("3,500 pts falls due 6 months", r.context["trial"]["result"]["basis"])
        r = self.client.get(url, {"rule": self.cob_rule.id, "amount": "1600000", "campaign": self.camp.id})
        self.assertEqual(r.context["trial"]["result"]["total"], D("1440"))
        self.assertIn("2,880", r.context["trial"]["result"]["basis"])
        r = self.client.get(url, {"rule": self.sip_rule.id, "amount": "100000"})
        self.assertEqual(r.context["trial"]["result"]["total"], D("100"))      # regular rules still there
