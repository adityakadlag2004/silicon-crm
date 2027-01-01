"""All Sales → Export Excel: every row the filters select, same scope as the
page, sub-products rolled up, and roll-up sheets that add up to the detail.

Run: .venv/bin/python manage.py test clients.test.test_sales_export
"""
from datetime import date
from decimal import Decimal
from io import BytesIO

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from openpyxl import load_workbook

from clients.models import AuditLog, Client, Employee, Product, Sale


def _emp(username, role="employee", first=""):
    user = User.objects.create_user(username, password="x", first_name=first)
    return Employee.objects.create(user=user, role=role, salary=0, active=True)


class SalesExportTests(TestCase):
    def setUp(self):
        self.admin = _emp("boss", "admin", "Boss")
        self.raj = _emp("raj", first="Raj")
        self.rajesh = _emp("rajesh", first="Rajesh")
        self.client_obj = Client.objects.create(name="Asha Patil", phone="9990001111")
        self.sip, _ = Product.objects.get_or_create(
            code="SIP", defaults={"name": "SIP", "domain": Product.DOMAIN_SALE})
        self.life, _ = Product.objects.get_or_create(
            code="LIFE_INS", defaults={"name": "Life Insurance", "domain": Product.DOMAIN_SALE})
        self.term = Product.objects.create(name="Term Plan", code="TERM", parent=self.life,
                                           domain=Product.DOMAIN_SALE)
        self._sale(self.raj, self.sip, "10000", date(2027, 1, 5))
        self._sale(self.raj, self.term, "25000", date(2027, 1, 9), policy_number="T1")
        self._sale(self.rajesh, self.sip, "5000", date(2027, 1, 20), status="pending")
        self._sale(self.rajesh, self.sip, "7000", date(2026, 12, 30))   # last month

    def _sale(self, emp, product, amount, on, status="approved", **kw):
        if product.is_insurance:
            kw.setdefault("policy_date", on)
        return Sale.objects.create(client=self.client_obj, employee=emp, product=product.name,
                                   product_ref=product, amount=Decimal(amount), status=status,
                                   date=on, **kw)

    def _export(self, who, **params):
        self.client.force_login(who.user)
        resp = self.client.get(reverse("clients:all_sales"), {"export": "xlsx", **params})
        self.assertEqual(resp.status_code, 200)
        self.assertIn("spreadsheetml", resp["Content-Type"])
        return load_workbook(BytesIO(resp.content))

    @staticmethod
    def _rows(ws, skip):
        return [r for r in ws.iter_rows(min_row=skip + 1, values_only=True) if any(r)]

    def test_a_month_exports_every_sale_in_it_with_rollups_that_add_up(self):
        wb = self._export(self.admin, month="2027-01")
        self.assertEqual(wb.sheetnames, ["Summary", "Sales", "By employee", "By product",
                                         "Employee x Product"])
        sales = wb["Sales"]
        head = [c.value for c in sales[3]]
        rows = [dict(zip(head, r)) for r in self._rows(sales, 3)]
        self.assertEqual(len(rows), 3)                       # December's sale is out
        term = next(r for r in rows if r["Plan / sub-product"] == "Term Plan")
        self.assertEqual(term["Product"], "Life Insurance")  # rolled up to its category
        self.assertEqual(term["Policy number"], "T1")
        self.assertIn("Margin % (locked)", head)             # admin sees the firm's rate
        self.assertTrue(str(sales["A2"].value).startswith("=SUBTOTAL(103"))  # follows the filter

        by_emp = {r[1]: r for r in self._rows(wb["By employee"], 1)}
        self.assertEqual(by_emp["raj"][3:6], (2, 2, 35000))          # sales, approved, approved ₹
        self.assertEqual(by_emp["rajesh"][6:8], (1, 5000))           # pending, pending ₹
        self.assertEqual(by_emp[None][0], "All employees")             # the totals row
        by_prod = {r[0]: r for r in self._rows(wb["By product"], 1)}
        self.assertEqual(by_prod["SIP"][3], 10000)                   # approved only
        self.assertEqual(by_prod["Life Insurance"][3], 25000)
        matrix = self._rows(wb["Employee x Product"], 2)
        self.assertEqual(matrix[-1][0], "Total")
        self.assertEqual(matrix[-1][-1], 35000)

        summary = {r[0]: r for r in self._rows(wb["Summary"], 0)}
        self.assertEqual(summary["Period"][1], "01 Jan 2027 – 31 Jan 2027")
        self.assertEqual(summary["Approved"][1:3], (2, 35000))
        log = AuditLog.objects.get(action="sales.exported")
        self.assertEqual((log.actor, log.details["rows"]), (self.admin.user, 3))

    def test_employee_and_product_filters_are_exact_and_roll_up(self):
        wb = self._export(self.admin, month="2027-01", employee="raj")
        self.assertEqual({r[5] for r in self._rows(wb["Sales"], 3)}, {"raj"})  # not rajesh
        wb = self._export(self.admin, month="2027-01", product="Life Insurance")
        self.assertEqual([r[10] for r in self._rows(wb["Sales"], 3)], ["Term Plan"])

    def test_an_employee_exports_only_their_own_sales_without_the_margin(self):
        wb = self._export(self.rajesh, start_date="2026-12-01", end_date="2027-01-31")
        sales = wb["Sales"]
        self.assertEqual({r[5] for r in self._rows(sales, 3)}, {"rajesh"})
        self.assertNotIn("Margin % (locked)", [c.value for c in sales[3]])
        summary = {r[0]: r for r in self._rows(wb["Summary"], 0)}
        self.assertEqual(summary["Scope"][1], "Own sales only")

    def test_the_month_picker_sets_the_list_range(self):
        self.client.force_login(self.admin.user)
        resp = self.client.get(reverse("clients:all_sales"), {"month": "2026-12"})
        self.assertEqual((resp.context["start_date"], resp.context["end_date"]),
                         (date(2026, 12, 1), date(2026, 12, 31)))
        self.assertEqual(len(resp.context["sales"]), 1)
        self.assertContains(resp, 'value="xlsx"')
