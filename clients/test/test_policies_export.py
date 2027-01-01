"""Insurance Tracker → Export Excel: the tab and filters on screen, every
policy, full numbers, the reminder's employee, roll-ups that add up.

Run: .venv/bin/python manage.py test clients.test.test_policies_export
"""
from datetime import date, timedelta
from decimal import Decimal
from io import BytesIO

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from openpyxl import load_workbook

from clients.models import AuditLog, Client, Employee, InsurancePolicy, Renewal


def _emp(username, first):
    user = User.objects.create_user(username, password="x", first_name=first)
    return Employee.objects.create(user=user, role="employee", salary=0, active=True)


class PoliciesExportTests(TestCase):
    def setUp(self):
        self.raj = _emp("raj", "Raj")
        self.meera = _emp("meera", "Meera")
        self.mapped = Client.objects.create(name="Asha Patil", phone="9990001111", mapped_to=self.raj)
        self.unmapped = Client.objects.create(name="Vijay Rao", phone="9990002222")
        today = timezone.localdate()
        self.soon = self._policy(self.mapped, "h-001", "health", "Star", "500000", "12000",
                                 today + timedelta(days=10))
        self._policy(self.unmapped, "H-002", "health", "Care", "300000", "8000",
                     today + timedelta(days=90), rm=self.meera)
        self._policy(self.mapped, "L-001", "life", "LIC", "10000000", "40000",
                     today + timedelta(days=200))
        self._policy(self.unmapped, "H-003", "health", "Star", "200000", "5000",
                     today - timedelta(days=40), status="lapsed")
        for on in (date(2026, 1, 5), date(2026, 12, 5)):
            Renewal.objects.create(client=self.mapped, policy=self.soon, product_type="health_insurance",
                                   renewal_date=on, frequency="yearly", premium_amount=Decimal("12000"),
                                   premium_collected_on=on)
        self.client.force_login(self.raj.user)

    def _policy(self, client, number, kind, insurer, cover, premium, end, status="active", rm=None):
        return InsurancePolicy.objects.create(
            client=client, policy_number=number, insurance_type=kind, insurer=insurer,
            sum_insured=Decimal(cover), premium_amount=Decimal(premium), end_date=end,
            status=status, relationship_manager=rm)

    def _export(self, **params):
        resp = self.client.get(reverse("clients:policy_list"), {"export": "xlsx", **params})
        self.assertEqual(resp.status_code, 200)
        self.assertIn("spreadsheetml", resp["Content-Type"])
        return load_workbook(BytesIO(resp.content))

    @staticmethod
    def _rows(ws, skip):
        return [r for r in ws.iter_rows(min_row=skip + 1, values_only=True) if any(r)]

    def test_the_health_tab_exports_every_policy_with_rollups_that_add_up(self):
        wb = self._export(type="health")
        self.assertEqual(wb.sheetnames, ["Summary", "Policies", "By insurer", "By employee",
                                         "Renewals by month"])
        sheet = wb["Policies"]
        head = [c.value for c in sheet[3]]
        rows = [dict(zip(head, r)) for r in self._rows(sheet, 3)]
        self.assertEqual([r["Policy number"] for r in rows], ["H-001", "H-002", "H-003"])  # tracker order
        first = rows[0]
        self.assertEqual(first["Looked after by"], "Raj")           # the client's mapped employee
        self.assertEqual(first["Renewals logged"], 2)                # not multiplied by the join
        self.assertEqual(first["Last premium collected"].date(), date(2026, 12, 5))
        self.assertEqual(first["Days to renewal"], 10)
        self.assertEqual(rows[1]["Looked after by"], "Meera")        # falls back to the RM
        self.assertIsNone(rows[2]["Days to renewal"])                # lapsed: no countdown

        by_insurer = {r[0]: r for r in self._rows(wb["By insurer"], 1)}
        self.assertEqual(by_insurer["Star"][1:4], (2, 1, 1))         # policies, active, lapsed
        self.assertEqual(by_insurer["All insurers"][-2:], (800000, 20000))   # active only
        summary = {r[0]: r for r in self._rows(wb["Summary"], 0)}
        self.assertEqual(summary["Book"][1], "Health")
        self.assertEqual(sum(r[1] for r in self._rows(wb["Renewals by month"], 2)), 2)
        log = AuditLog.objects.get(action="policies.exported")
        self.assertEqual((log.actor, log.details["rows"]), (self.raj.user, 3))

    def test_the_renewing_window_and_status_carry_into_the_file(self):
        wb = self._export(expiring="1")
        self.assertEqual([r[3] for r in self._rows(wb["Policies"], 3)], ["H-001"])
        wb = self._export(status="lapsed")
        self.assertEqual([r[3] for r in self._rows(wb["Policies"], 3)], ["H-003"])

    def test_the_page_links_the_export_with_its_own_filters(self):
        resp = self.client.get(reverse("clients:policy_list"), {"type": "life", "status": "active"})
        self.assertContains(resp, "type=life&amp;status=active&amp;export=xlsx")
