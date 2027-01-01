"""Renewals → Export Excel: the rows on screen (tab, window, filters), same
scope as the page, plans rolled up, roll-ups that add up to the detail.

Run: .venv/bin/python manage.py test clients.test.test_renewals_export
"""
from datetime import date
from decimal import Decimal
from io import BytesIO

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from openpyxl import load_workbook

from clients.models import AuditLog, Client, Employee, Product, Renewal


def _emp(username, role="employee", first=""):
    user = User.objects.create_user(username, password="x", first_name=first)
    return Employee.objects.create(user=user, role=role, salary=0, active=True)


class RenewalsExportTests(TestCase):
    def setUp(self):
        self.admin = _emp("boss", "admin", "Boss")
        self.raj = _emp("raj", first="Raj")
        self.rajesh = _emp("rajesh", first="Rajesh")
        self.client_obj = Client.objects.create(name="Asha Patil", phone="9990001111")
        self.health, _ = Product.objects.get_or_create(
            code="HEALTH_INS", defaults={"name": "Health Insurance", "domain": Product.DOMAIN_BOTH})
        self.life, _ = Product.objects.get_or_create(
            code="LIFE_INS", defaults={"name": "Life Insurance", "domain": Product.DOMAIN_BOTH})
        self.plan = Product.objects.create(name="PR Life Pro", code="PRLP", parent=self.life,
                                           domain=Product.DOMAIN_BOTH)
        self._renewal(self.raj, self.health, "12000", date(2027, 1, 5))
        self._renewal(self.raj, self.plan, "30000", date(2027, 1, 9), filed=True)
        self._renewal(self.rajesh, self.health, "8000", date(2027, 1, 20))
        self._renewal(self.rajesh, self.health, "9000", date(2026, 12, 30))   # last month

    def _renewal(self, emp, product, amount, on, filed=False):
        kind = "life_insurance" if product.is_life else "health_insurance"
        return Renewal.objects.create(client=self.client_obj, employee=emp, product_ref=product,
                                      product_type=kind, renewal_date=on, frequency="yearly",
                                      premium_amount=Decimal(amount), premium_collected_on=on,
                                      policy_doc_submitted=filed)

    def _export(self, who, **params):
        self.client.force_login(who.user)
        resp = self.client.get(reverse("clients:all_renewals"), {"export": "xlsx", **params})
        self.assertEqual(resp.status_code, 200)
        self.assertIn("spreadsheetml", resp["Content-Type"])
        return load_workbook(BytesIO(resp.content))

    @staticmethod
    def _rows(ws, skip):
        return [r for r in ws.iter_rows(min_row=skip + 1, values_only=True) if any(r)]

    def test_a_month_exports_every_renewal_in_it_with_rollups_that_add_up(self):
        wb = self._export(self.admin, month="2027-01")
        self.assertEqual(wb.sheetnames, ["Summary", "Renewals", "By employee", "By product",
                                         "Employee x Product"])
        sheet = wb["Renewals"]
        head = [c.value for c in sheet[3]]
        rows = [dict(zip(head, r)) for r in self._rows(sheet, 3)]
        self.assertEqual(len(rows), 3)                          # December's is out
        plan = next(r for r in rows if r["Plan / sub-product"] == "PR Life Pro")
        self.assertEqual((plan["Product"], plan["Type"], plan["Filed on Drive"]),
                         ("Life Insurance", "Life", "Yes"))
        self.assertEqual(plan["Next due"].date(), date(2028, 1, 9))   # one yearly cycle on
        self.assertEqual(plan["Due is estimated"], "Yes")
        self.assertTrue(str(sheet["A2"].value).startswith("=SUBTOTAL(103"))

        by_emp = {r[1]: r for r in self._rows(wb["By employee"], 1)}
        self.assertEqual(by_emp["raj"][3:7], (2, 42000, 1, 1))   # renewals, ₹, filed, not filed
        self.assertEqual(by_emp[None][3:5], (3, 50000))          # the totals row
        by_prod = {r[0]: r for r in self._rows(wb["By product"], 1)}
        self.assertEqual(by_prod["Health Insurance"][1:3], (2, 20000))
        self.assertEqual(self._rows(wb["Employee x Product"], 2)[-1][-1], 50000)

        summary = {r[0]: r for r in self._rows(wb["Summary"], 0)}
        self.assertEqual(summary["Period"][1], "Collected 01 Jan 2027 – 31 Jan 2027")
        self.assertEqual(summary["Health"][1:3], (2, 20000))
        self.assertEqual(summary["Life"][1:3], (1, 30000))
        log = AuditLog.objects.get(action="renewals.exported")
        self.assertEqual((log.actor, log.details["rows"]), (self.admin.user, 3))

    def test_the_tab_employee_and_product_carry_into_the_file(self):
        wb = self._export(self.admin, month="2027-01", type="health", employee="raj")
        self.assertEqual([(r[3], r[5]) for r in self._rows(wb["Renewals"], 3)], [("Health", "raj")])
        wb = self._export(self.admin, month="2027-01", product=str(self.life.pk))
        self.assertEqual([r[10] for r in self._rows(wb["Renewals"], 3)], ["PR Life Pro"])

    def test_an_employee_exports_only_their_own(self):
        wb = self._export(self.rajesh, period="all")
        self.assertEqual({r[5] for r in self._rows(wb["Renewals"], 3)}, {"rajesh"})
        summary = {r[0]: r for r in self._rows(wb["Summary"], 0)}
        self.assertEqual(summary["Scope"][1], "Own renewals only")

    def test_the_page_offers_the_export_with_its_own_filters(self):
        self.client.force_login(self.admin.user)
        resp = self.client.get(reverse("clients:all_renewals"), {"type": "life", "month": "2027-01"})
        self.assertEqual(resp.context["result_count"], 1)
        self.assertContains(resp, "type=life&amp;month=2027-01&amp;export=xlsx")
