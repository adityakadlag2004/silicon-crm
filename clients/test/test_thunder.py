"""Thunder search (navbar Ctrl K palette) and Thunder AI (admin chat).

Pins: the page registry matches typos/synonyms and honours the menu's gates;
record search is scoped like the list screens; the AI's tools are read-only
and never reach a password hash or push token; the tool loop feeds results
back and audits every question; the bot is admin-only and degrades to a
message when ANTHROPIC_API_KEY is unset. The Claude client is faked.

Run: .venv/bin/python manage.py test clients.test.test_thunder
"""
import json
from types import SimpleNamespace as NS
from unittest import mock

from django.contrib.auth.models import User
from django.test import Client as TestClient, TestCase
from django.urls import reverse

from clients.models import AuditLog, Client, Employee, InsurancePolicy, Lead, Task, TaskComment
from clients.services import assistant, thunder

ADMIN_NAV = {"is_admin": True, "dashboard_admin": True, "can_approve": True, "can_incentives": True,
             "can_leads": True, "show_settings": True, "show_admin_reports": True, "reports_business": True,
             "reports_performance": True, "show_bulk_reassign": True, "show_tasks_categories": True,
             "can_analysis": True}
EMPLOYEE_NAV = {"is_employee": True, "can_leads": True, "show_my_clients": True, "can_analysis": True}


def _employee(username, role="employee", first=""):
    user = User.objects.create_user(username=username, password="x", first_name=first)
    return Employee.objects.create(user=user, role=role, salary=0, active=True)


def _labels(q, nav):
    return [p["label"] for p in thunder.search_modules(q, nav)]


class PageSearchTests(TestCase):
    def test_every_registry_entry_resolves(self):
        for nav in (ADMIN_NAV, EMPLOYEE_NAV):
            for m in thunder._modules():
                thunder._url(m["target"], nav)  # NoReverseMatch would raise

    def test_typos_words_and_synonyms_land(self):
        self.assertIn("All Renewals", _labels("renwl", ADMIN_NAV))
        self.assertEqual(_labels("ap sale", ADMIN_NAV)[0], "Approve Sales")
        self.assertEqual(_labels("mediclaim", ADMIN_NAV)[0], "Insurance Tracker")
        self.assertEqual(_labels("kyc", ADMIN_NAV)[0], "KYC Issues")
        self.assertIn("Tax Harvesting", _labels("ltcg", ADMIN_NAV))

    def test_every_typed_word_must_match(self):
        self.assertEqual(_labels("renewal zzzz", ADMIN_NAV), [])

    def test_pages_the_menu_hides_are_not_offered(self):
        for q in ("approve", "audit log", "incentive payout", "manager rights"):
            self.assertEqual(_labels(q, EMPLOYEE_NAV), [], q)
        self.assertIn("Audit Log", _labels("audit log", ADMIN_NAV))

    def test_role_dependent_urls(self):
        dash = thunder.search_modules("dashboard", ADMIN_NAV)[0]["url"]
        self.assertEqual(dash, reverse("clients:admin_dashboard"))
        self.assertEqual(thunder.search_modules("dashboard", EMPLOYEE_NAV)[0]["url"],
                         reverse("clients:employee_dashboard"))


class RecordSearchTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.emp = _employee("th_emp")
        cls.other = _employee("th_other")
        cls.admin = _employee("th_admin", role="admin", first="Asha")
        cls.client_ = Client.objects.create(name="Rajesh Kumar Sharma", phone="9876543210")
        cls.mine = Lead.objects.create(customer_name="Sharma Lead Mine", assigned_to=cls.emp)
        cls.theirs = Lead.objects.create(customer_name="Sharma Lead Theirs", assigned_to=cls.other)
        InsurancePolicy.objects.create(client=cls.client_, policy_number="HL778899", insurer="Star",
                                       insurance_type="health")

    def _kinds(self, q, user, nav):
        return [(r["kind"], r["label"]) for r in thunder.search_records(q, user, nav)]

    def test_name_words_in_any_order_and_phone_digits(self):
        self.assertIn(("client", "Rajesh Kumar Sharma"), self._kinds("sharma rajesh", self.admin.user, ADMIN_NAV))
        self.assertIn(("client", "Rajesh Kumar Sharma"), self._kinds("98765", self.admin.user, ADMIN_NAV))

    def test_policy_number(self):
        self.assertIn(("policy", "HL778899"), self._kinds("hl7788", self.admin.user, ADMIN_NAV))

    def test_an_employee_sees_only_their_leads_and_no_team(self):
        found = self._kinds("sharma", self.emp.user, EMPLOYEE_NAV)
        self.assertIn(("lead", "Sharma Lead Mine"), found)
        self.assertNotIn(("lead", "Sharma Lead Theirs"), found)
        self.assertEqual(self._kinds("asha", self.emp.user, EMPLOYEE_NAV), [])
        self.assertIn("employee", [k for k, _ in self._kinds("asha", self.admin.user, ADMIN_NAV)])

    def test_endpoint(self):
        c = TestClient()
        c.force_login(self.emp.user)
        data = c.get(reverse("clients:thunder_search"), {"q": "renewal"}).json()
        self.assertIn("All Renewals", [p["label"] for p in data["pages"]])
        self.assertEqual(TestClient().get(reverse("clients:thunder_search")).status_code, 302)


class AssistantToolTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.a = _employee("ai_a", first="Anil")
        cls.b = _employee("ai_b", first="Bina")
        cls.client_ = Client.objects.create(name="Sunita Joshi", mapped_to=cls.a)
        t1 = Task.objects.create(title="Collect KYC", client=cls.client_, assigned_to=cls.a,
                                 assign_group="g1", status="pending")
        Task.objects.create(title="Collect KYC", client=cls.client_, assigned_to=cls.b,
                            assign_group="g1", status="completed")
        TaskComment.objects.create(task=t1, author=cls.a.user, body="Called, PAN copy tomorrow")

    def test_query_never_reaches_hidden_fields_or_models(self):
        for bad in (dict(model="User", fields=["password"]),
                    dict(model="Client", filters={"mapped_to__user__password__startswith": "p"}),
                    dict(model="User", order_by=["-password"]),
                    dict(model="PushDevice")):
            with self.assertRaises(assistant.ToolError):
                assistant.tool_query(**bad)
        self.assertNotIn("password", assistant.tool_query("User")["rows"][0])
        self.assertNotIn("password:", assistant.schema_text())

    def test_query_rows_carry_links_and_aggregates_work(self):
        out = assistant.tool_query("Client", filters={"name__icontains": "sunita"}, fields=["name"])
        self.assertEqual(out["rows"][0]["url"], reverse("clients:client_profile", args=[self.client_.id]))
        agg = assistant.tool_query("Task", aggregate={"n": "count:id"})
        self.assertEqual(agg["aggregate"]["n"], 2)

    def test_overview_folds_a_group_task_and_gives_a_drive_link(self):
        o = assistant.tool_client_overview(self.client_.id)
        self.assertIsNone(o["client"]["drive_folder_url"])
        self.assertEqual(o["client"]["drive_link"], reverse("clients:client_drive_folder", args=[self.client_.id]))
        self.assertEqual(len(o["open_tasks"]), 1)
        task = o["open_tasks"][0]
        self.assertEqual(sorted(a["status"] for a in task["assignees"]), ["completed", "pending"])
        self.assertEqual(task["latest_comments"][0]["text"], "Called, PAN copy tomorrow")

        Client.objects.filter(pk=self.client_.pk).update(drive_folder_url="https://drive.google.com/x")
        self.assertEqual(assistant.tool_client_overview(self.client_.id)["client"]["drive_folder_url"],
                         "https://drive.google.com/x")


def _fake_claude(*responses):
    create = mock.Mock(side_effect=list(responses))
    return NS(beta=NS(messages=NS(create=create))), create


class AskTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = _employee("ask_admin", role="admin")
        cls.emp = _employee("ask_emp")
        cls.client_ = Client.objects.create(name="Meera Kulkarni")

    def _post(self, user, messages):
        c = TestClient()
        c.force_login(user)
        return c.post(reverse("clients:thunder_ask"), json.dumps({"messages": messages}),
                      content_type="application/json")

    def test_tool_loop_feeds_results_back_and_returns_the_answer(self):
        fake, create = _fake_claude(
            NS(stop_reason="tool_use", content=[
                NS(type="tool_use", id="tu1", name="search", input={"text": "meera"})]),
            NS(stop_reason="end_turn", content=[NS(type="thinking", thinking=""), NS(type="text", text="Found her.")]),
        )
        reply, used = assistant.ask([{"role": "user", "text": "find meera"}], self.admin.user, ADMIN_NAV, client=fake)
        self.assertEqual((reply, used), ("Found her.", ["search"]))
        # [question, tool call, tool results, answer] — the mock holds the same growing list
        result = create.call_args_list[1].kwargs["messages"][2]["content"][0]
        self.assertEqual(result["tool_use_id"], "tu1")
        self.assertIn("Meera Kulkarni", result["content"])
        self.assertEqual(create.call_args.kwargs["model"], "claude-sonnet-5-5")

    def test_a_bad_tool_call_comes_back_as_an_error_not_a_crash(self):
        fake, create = _fake_claude(
            NS(stop_reason="tool_use", content=[
                NS(type="tool_use", id="tu1", name="query", input={"model": "Nope"})]),
            NS(stop_reason="end_turn", content=[NS(type="text", text="ok")]),
        )
        assistant.ask([{"role": "user", "text": "x"}], self.admin.user, ADMIN_NAV, client=fake)
        result = create.call_args_list[1].kwargs["messages"][2]["content"][0]
        self.assertTrue(result["is_error"])

    def test_admin_only_audited_and_unconfigured_is_a_message(self):
        self.assertEqual(self._post(self.emp.user, [{"role": "user", "text": "hi"}]).status_code, 403)
        with mock.patch.dict("os.environ", {"ANTHROPIC_API_KEY": ""}):
            r = self._post(self.admin.user, [{"role": "user", "text": "Drive link for Meera"}])
        self.assertTrue(r.json()["ok"])
        self.assertIn("isn't set up", r.json()["reply"])
        self.assertTrue(AuditLog.objects.filter(action="assistant.ask", summary="Drive link for Meera").exists())

    def test_the_app_door_is_the_same_view(self):
        for name in ("clients:thunder_ask", "clients:app_thunder_ask"):
            c = TestClient()
            c.force_login(self.emp.user)
            r = c.post(reverse(name), json.dumps({"messages": [{"role": "user", "text": "hi"}]}),
                       content_type="application/json")
            self.assertEqual(r.status_code, 403, name)
            self.assertIn("error", r.json())  # the app shows this sentence, not "session expired"

    def test_history_must_end_on_a_question(self):
        r = self._post(self.admin.user, [{"role": "assistant", "text": "hello"}])
        self.assertEqual(r.status_code, 400)


class ShellTests(TestCase):
    def test_everyone_gets_the_palette_only_admins_get_the_ai(self):
        admin, emp = _employee("sh_admin", role="admin"), _employee("sh_emp")
        c = TestClient()
        c.force_login(emp.user)
        html = c.get(reverse("clients:employee_dashboard")).content.decode()
        self.assertIn('id="thunder"', html)
        self.assertNotIn('id="thunderAi"', html)
        c.force_login(admin.user)
        html = c.get(reverse("clients:admin_dashboard")).content.decode()
        self.assertIn('id="thunderAi"', html)
