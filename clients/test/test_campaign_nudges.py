"""The daily campaign nudges (services/campaign_nudges): forts 7 and 2 days out
for anyone half-way there, the chase on clients added a week ago with no sale,
Monday standings and figures, the Shiv Jayanti leaders — and nothing at all
from a switched-off campaign."""
from datetime import date, datetime
from decimal import Decimal

from django.conf import settings
from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from clients.models import Campaign, CampaignTarget, Client, Employee, IncentiveRule, Notification, Product, Sale, Task
from clients.services import campaign_nudges

D = Decimal


class NudgeTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        def emp(name, role, first):
            u = User.objects.create_user(name, password="x", first_name=first)
            return Employee.objects.create(user=u, role=role, active=True)
        cls.admin = emp("cn_admin", "admin", "Owner")
        cls.rep, cls.rep2 = emp("cn_rep", "employee", "Ravi"), emp("cn_rep2", "employee", "Sneha")
        cls.sip, _ = Product.objects.get_or_create(code="SIP", defaults={"name": "SIP"})
        Product.objects.get_or_create(code="COB", defaults={"name": "COB"})
        IncentiveRule.objects.update_or_create(product="SIP", defaults={
            "product_ref": cls.sip, "unit_amount": D("1000"), "points_per_unit": D("1"), "active": True})
        cls.old = Client.objects.create(name="Old Client", mapped_to=cls.rep)
        Client.objects.filter(pk=cls.old.pk).update(created_at=cls._at(date(2026, 11, 1)))
        call_command("seed_jfm_campaign", stdout=open("/dev/null", "w"))
        cls.camp = Campaign.objects.get(name="JFM 2027")

    @staticmethod
    def _at(d):
        return timezone.make_aware(datetime.combine(d, datetime.min.time().replace(hour=11)))

    def _live(self):
        Campaign.objects.filter(pk=self.camp.pk).update(is_active=True)

    def _sip(self, amount, on, emp=None, client=None):
        return Sale.objects.create(client=client or Client.objects.get(pk=self.old.pk), employee=emp or self.rep,
                                   product="SIP", product_ref=self.sip, amount=D(amount),
                                   status=Sale.STATUS_APPROVED, date=on)

    def _client(self, name, created, mapped):
        c = Client.objects.create(name=name, mapped_to=mapped)
        Client.objects.filter(pk=c.pk).update(created_at=self._at(created))
        return Client.objects.get(pk=c.pk)

    def _campaign_tasks(self, **kw):
        return Task.objects.filter(category__name="Campaign", **kw)

    def _campaign_notes(self):
        """Only the campaign's own: approving a sale raises notifications of its own."""
        return Notification.objects.filter(link="/clients/campaigns/board/")

    def test_a_switched_off_campaign_sends_nothing(self):
        self._sip("150000", date(2027, 1, 10))
        self._client("Pending", date(2027, 1, 2), self.rep)
        out = campaign_nudges.run(date(2027, 1, 25))                      # a Monday, 6 days before तोरणा
        self.assertEqual(set(out.values()), {0})
        self.assertFalse(self._campaign_tasks().exists())
        self.assertFalse(self._campaign_notes().exists())

    def test_fort_nudges_at_7_and_2_days_for_those_half_way(self):
        self._live()
        self._sip("150000", date(2027, 1, 10))                            # 60% of तोरणा's ₹2,50,000
        self._sip("50000", date(2027, 1, 10), emp=self.rep2)              # 20%: too far for a nudge
        campaign_nudges.run(date(2027, 1, 25))
        nudges = self._campaign_tasks(title__contains="तोरणा")
        self.assertEqual([t.assigned_to for t in nudges.all()], [self.rep])  # .all(): count() below re-queries
        t = nudges.get()
        self.assertIn("₹1,00,000 more SIP by 31 Jan", t.title)
        self.assertEqual((t.due_date, t.due_time, t.priority), (date(2027, 1, 25), campaign_nudges.FORT_TIME, "medium"))
        campaign_nudges.run(date(2027, 1, 26))                            # same stage: nothing new
        self.assertEqual(nudges.count(), 1)
        campaign_nudges.run(date(2027, 1, 30))                            # 1 day out: the second ring
        self.assertEqual(nudges.count(), 2)
        self._sip("100000", date(2027, 1, 30))                            # fort won: no more
        campaign_nudges.run(date(2027, 1, 31))
        self.assertEqual(nudges.count(), 2)

    def test_pending_accounts_are_chased_a_week_on_and_close_on_their_first_sale(self):
        self._live()
        mine = self._client("Added by Ravi", date(2027, 1, 3), self.rep)
        nobody = self._client("Unmapped", date(2027, 1, 3), None)
        campaign_nudges.run(date(2027, 1, 9))                             # six days: not yet
        self.assertFalse(self._campaign_tasks(assign_group__startswith="pacc:").exists())
        campaign_nudges.run(date(2027, 1, 10))
        chase = self._campaign_tasks(assign_group=f"pacc:{mine.pk}").get()
        self.assertEqual((chase.assigned_to, chase.client_id, chase.due_time), (self.rep, mine.pk, campaign_nudges.PENDING_TIME))
        self.assertEqual([t.assigned_to for t in self._campaign_tasks(assign_group=f"pacc:{nobody.pk}")], [self.admin])
        campaign_nudges.run(date(2027, 1, 11))                            # once per client
        self.assertEqual(self._campaign_tasks(assign_group__startswith="pacc:").count(), 2)
        self._sip("5000", date(2027, 1, 12), client=mine)                 # its first sale
        campaign_nudges.run(date(2027, 1, 12))
        chase.refresh_from_db()
        self.assertEqual(chase.status, Task.STATUS_COMPLETED)

    def test_monday_standings_and_the_figures_reminder(self):
        self._live()
        self._sip("250000", date(2027, 1, 5))
        campaign_nudges.run(date(2027, 1, 12))                            # a Tuesday: nothing weekly
        self.assertFalse(self._campaign_notes().exists())
        campaign_nudges.run(date(2027, 1, 11))
        week = Notification.objects.filter(title__contains="your week (11 Jan)")
        self.assertEqual({n.recipient for n in week}, {self.rep.user, self.rep2.user})
        mine = week.get(recipient=self.rep.user).body
        self.assertIn("15,000 pts — #1 of 2", mine)
        self.assertIn("शिलेदार", mine)
        self.assertIn("forts won: तोरणा (Torna)", mine)
        figures = self._campaign_tasks(assign_group__startswith="cfig:")
        self.assertEqual([t.assigned_to for t in figures], [self.admin])
        campaign_nudges.run(date(2027, 1, 11))                            # a re-run sends nothing twice
        self.assertEqual((week.count(), figures.count()), (2, 1))
        CampaignTarget.objects.filter(campaign=self.camp, metric__in=["aum", "live_sip"]).update(
            actual_value=D("1"), actual_on=date(2027, 1, 15))
        campaign_nudges.run(date(2027, 1, 18))                            # typed this week: no reminder
        self.assertEqual(figures.count(), 1)

    def test_shiv_jayanti_names_the_leaders_to_everyone(self):
        self._live()
        self._sip("300000", date(2027, 2, 10))
        campaign_nudges.run(date(2027, 2, 18))
        self.assertFalse(Notification.objects.filter(title__contains="शिवजयंती").exists())
        campaign_nudges.run(date(2027, 2, 19))
        leaders = Notification.objects.filter(title__contains="शिवजयंती")
        self.assertEqual({n.recipient for n in leaders}, {self.admin.user, self.rep.user, self.rep2.user})
        self.assertIn("SIP: ", leaders.first().body)
        self.assertIn("₹3,00,000", leaders.first().body)

    def test_it_runs_every_morning(self):
        self.assertIn(("50 3 * * *", "django.core.management.call_command", ["campaign_nudges"]), settings.CRONJOBS)
        call_command("campaign_nudges", stdout=open("/dev/null", "w"))
