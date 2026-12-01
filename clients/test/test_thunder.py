"""Thunder search (navbar Ctrl K palette) and Thunder AI (the chat).

Pins: the page registry matches typos/synonyms and honours the menu's gates;
record search is scoped like the list screens; the AI's tools are read-only
and never reach a password hash or push token; the tool loop feeds results
back and audits every question; everyone can ask, but an employee reads only
what their own screens show and nobody but an admin reads a salary
(ScopeTests); it degrades to a message when ANTHROPIC_API_KEY is unset. The Claude client is faked.

Run: .venv/bin/python manage.py test clients.test.test_thunder
"""
import json
from types import SimpleNamespace as NS
from unittest import mock

from django.contrib.auth.models import User
from django.test import Client as TestClient, TestCase
from django.urls import reverse

from clients.models import (AuditLog, Client, Employee, InsurancePolicy, Lead, LeadRemark, Product, Sale, Task,
                            TaskComment)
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
    return NS(messages=NS(create=create)), create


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
        reply, used, drafts = assistant.ask([{"role": "user", "text": "find meera"}], self.admin.user, ADMIN_NAV,
                                            client=fake)
        self.assertEqual((reply, used, drafts), ("Found her.", ["search"], []))
        # [question, tool call, tool results, answer] — the mock holds the same growing list
        result = create.call_args_list[1].kwargs["messages"][2]["content"][0]
        self.assertEqual(result["tool_use_id"], "tu1")
        self.assertIn("Meera Kulkarni", result["content"])
        self.assertEqual(create.call_args.kwargs["model"], "claude-haiku-5-5")

    def test_a_bad_tool_call_comes_back_as_an_error_not_a_crash(self):
        fake, create = _fake_claude(
            NS(stop_reason="tool_use", content=[
                NS(type="tool_use", id="tu1", name="query", input={"model": "Nope"})]),
            NS(stop_reason="end_turn", content=[NS(type="text", text="ok")]),
        )
        assistant.ask([{"role": "user", "text": "x"}], self.admin.user, ADMIN_NAV, client=fake)
        result = create.call_args_list[1].kwargs["messages"][2]["content"][0]
        self.assertTrue(result["is_error"])

    def test_everyone_asks_audited_and_unconfigured_is_a_message(self):
        with mock.patch.dict("os.environ", {"ANTHROPIC_API_KEY": ""}):
            for user in (self.admin.user, self.emp.user):
                r = self._post(user, [{"role": "user", "text": "Drive link for Meera"}])
                self.assertTrue(r.json()["ok"])
                self.assertIn("isn't set up", r.json()["reply"])
        self.assertEqual(AuditLog.objects.filter(action="assistant.ask", summary="Drive link for Meera").count(), 2)

    def test_the_app_door_is_the_same_view(self):
        with mock.patch.dict("os.environ", {"ANTHROPIC_API_KEY": ""}):
            for name in ("clients:thunder_ask", "clients:app_thunder_ask"):
                c = TestClient()
                c.force_login(self.emp.user)
                r = c.post(reverse(name), json.dumps({"messages": [{"role": "user", "text": "hi"}]}),
                           content_type="application/json")
                self.assertEqual(r.status_code, 200, name)
                self.assertIn("isn't set up", r.json()["reply"])

    def test_history_must_end_on_a_question(self):
        r = self._post(self.admin.user, [{"role": "assistant", "text": "hello"}])
        self.assertEqual(r.status_code, 400)


class ChangeTests(TestCase):
    """The bot drafts; only a person's Confirm writes, once, through the shared services."""

    @classmethod
    def setUpTestData(cls):
        cls.admin = _employee("ch_admin", role="admin")
        cls.other_admin = _employee("ch_admin2", role="admin")
        cls.emp = _employee("ch_emp", first="Priya")
        cls.client_ = Client.objects.create(name="Kiran Desai")
        cls.lead = Lead.objects.create(customer_name="Mohan Lal", assigned_to=cls.emp, stage="prospect")

    def _confirm(self, user, token):
        c = TestClient()
        c.force_login(user)
        return c.post(reverse("clients:thunder_act"), json.dumps({"token": token}),
                      content_type="application/json")

    def test_drafting_writes_nothing_and_confirm_writes_once(self):
        card = assistant.draft("propose_task", {
            "title": "Collect PAN copy", "assignee_ids": [self.emp.id], "client_id": self.client_.id,
            "due_date": "2030-01-15", "due_time": "11:00", "priority": "high"}, self.admin.user)
        self.assertIn("Assigned to: Priya", card["lines"])
        self.assertIn("Client: Kiran Desai", card["lines"])
        self.assertFalse(Task.objects.filter(title="Collect PAN copy").exists())

        r = self._confirm(self.admin.user, card["token"])
        self.assertEqual(r.status_code, 200, r.content)
        task = Task.objects.get(title="Collect PAN copy")
        self.assertEqual((task.assigned_to, task.client, task.priority, task.created_by),
                         (self.emp, self.client_, "high", self.admin.user))
        self.assertTrue(AuditLog.objects.filter(action="assistant.act").exists())
        self.assertEqual(self._confirm(self.admin.user, card["token"]).status_code, 400)  # a double tap
        self.assertEqual(Task.objects.filter(title="Collect PAN copy").count(), 1)

    def test_a_token_is_for_its_own_admin_and_cannot_be_forged(self):
        card = assistant.draft("propose_lead_remark", {"lead_id": self.lead.id, "text": "Wants a term plan"},
                               self.admin.user)
        self.assertEqual(self._confirm(self.other_admin.user, card["token"]).status_code, 400)
        self.assertEqual(self._confirm(self.admin.user, card["token"] + "x").status_code, 400)
        self.assertEqual(self._confirm(self.emp.user, card["token"]).status_code, 400)
        self.assertFalse(LeadRemark.objects.filter(lead=self.lead).exists())
        self.assertEqual(self._confirm(self.admin.user, card["token"]).status_code, 200)
        self.assertTrue(LeadRemark.objects.filter(lead=self.lead, text="Wants a term plan").exists())

    def test_task_update_and_lead_moves_go_through_the_services(self):
        task = Task.objects.create(title="Call back", assigned_to=self.emp, created_by=self.admin.user)
        card = assistant.draft("propose_task_update", {"task_id": task.id, "status": "completed",
                                                       "comment": "Done on call"}, self.admin.user)
        self._confirm(self.admin.user, card["token"])
        task.refresh_from_db()
        self.assertEqual(task.status, "completed")
        self.assertTrue(TaskComment.objects.filter(task=task, body="Done on call").exists())

        card = assistant.draft("propose_lead_stage", {"lead_id": self.lead.id, "stage": "approach"}, self.admin.user)
        self.assertIn("Stage: Prospect", card["lines"][1])
        self._confirm(self.admin.user, card["token"])
        self.lead.refresh_from_db()
        self.assertEqual(self.lead.stage, "approach")
        self.assertTrue(self.lead.stage_events.filter(to_stage="approach").exists())

        card = assistant.draft("propose_lead_followup", {"lead_id": self.lead.id, "date": "2030-02-01",
                                                         "time": "10:30", "note": "Send quote"}, self.admin.user)
        self._confirm(self.admin.user, card["token"])
        self.assertTrue(Task.objects.filter(source_kind="lead", source_id=self.lead.id).exists())

    def test_bad_drafts_are_refused_before_any_card(self):
        for name, args in [
            ("propose_task", {"title": "x", "assignee_ids": [999999]}),
            ("propose_task", {"title": ""}),
            ("propose_task_update", {"task_id": 999999, "status": "completed"}),
            ("propose_lead_stage", {"lead_id": self.lead.id, "stage": "won"}),
            ("propose_lead_followup", {"lead_id": self.lead.id, "date": "2020-01-01", "time": "10:00"}),
        ]:
            with self.assertRaises(assistant.ToolError, msg=name):
                assistant.draft(name, args, self.admin.user)

    def test_the_loop_hands_drafts_back_without_writing(self):
        fake, _ = _fake_claude(
            NS(stop_reason="tool_use", content=[NS(type="tool_use", id="t1", name="propose_task",
                                                   input={"title": "Ring Kiran", "assignee_ids": [self.emp.id]})]),
            NS(stop_reason="end_turn", content=[NS(type="text", text="Ready to confirm below.")]),
        )
        reply, used, drafts = assistant.ask([{"role": "user", "text": "task for priya"}], self.admin.user,
                                            ADMIN_NAV, client=fake)
        self.assertEqual((used, len(drafts), drafts[0]["title"]), (["propose_task"], 1, "Create task"))
        self.assertFalse(Task.objects.filter(title="Ring Kiran").exists())


class ShellTests(TestCase):
    def test_everyone_gets_the_palette_and_the_ai(self):
        admin, emp = _employee("sh_admin", role="admin"), _employee("sh_emp")
        c = TestClient()
        c.force_login(emp.user)
        html = c.get(reverse("clients:employee_dashboard")).content.decode()
        self.assertIn('id="thunder"', html)
        self.assertIn('id="thunderAi"', html)
        c.force_login(admin.user)
        html = c.get(reverse("clients:admin_dashboard")).content.decode()
        self.assertIn('id="thunderAi"', html)


class ScopeTests(TestCase):
    """Everyone can ask; each person reads what their own screens show, and only admins read salaries."""

    @classmethod
    def setUpTestData(cls):
        cls.admin = _employee("sc_admin", role="admin")
        cls.mgr = _employee("sc_mgr", role="manager")
        cls.me = _employee("sc_me", first="Ravi")
        cls.other = _employee("sc_other", first="Sana")
        Employee.objects.filter(pk=cls.other.pk).update(salary=55000)
        cls.mine = Client.objects.create(name="Asha Rao", mapped_to=cls.me)
        cls.theirs = Client.objects.create(name="Vikram Shah", mapped_to=cls.other)
        product = Product.objects.create(name="Term Plan", code="TERM_SC")
        for emp, client, amount in ((cls.me, cls.mine, 1000), (cls.other, cls.theirs, 9000)):
            Sale.objects.create(client=client, employee=emp, product_ref=product, product="Term Plan",
                                amount=amount, date="2026-11-01", status="approved")
        cls.my_lead = Lead.objects.create(customer_name="My Lead", assigned_to=cls.me)
        cls.their_lead = Lead.objects.create(customer_name="Their Lead", assigned_to=cls.other)
        cls.their_task = Task.objects.create(title="Their task", client=cls.mine, assigned_to=cls.other,
                                             created_by=cls.other.user)
        cls.my_task = Task.objects.create(title="My task", client=cls.mine, assigned_to=cls.me,
                                          created_by=cls.admin.user)

    def q(self, user, model, **kw):
        return assistant.tool_query(model, scope=assistant.Scope(user), **kw)

    def test_an_employee_reads_only_their_own_rows(self):
        me = self.me.user
        self.assertEqual(self.q(me, "Sale", aggregate={"t": "sum:amount"})["aggregate"]["t"], 1000)
        self.assertEqual([r["customer_name"] for r in self.q(me, "Lead", fields=["customer_name"])["rows"]],
                         ["My Lead"])
        self.assertEqual([r["title"] for r in self.q(me, "Task", fields=["title"])["rows"]], ["My task"])
        self.assertEqual(self.q(me, "Client")["count"], 2)  # every client, as on the profile
        self.assertEqual(self.q(self.admin.user, "Sale", aggregate={"t": "sum:amount"})["aggregate"]["t"], 10000)

    def test_an_employee_cannot_reach_other_rows_through_a_link(self):
        me = self.me.user
        for model, kw in [
            ("Client", {"aggregate": {"t": "sum:sales__amount"}}),        # back through a link: firm total
            ("Client", {"filters": {"sales__amount__gt": 0}}),
            ("Employee", {"group_by": ["first_name"], "aggregate": {"t": "sum:sales__points"}}),
            ("InsurancePolicy", {"fields": ["source_sale__points"]}),       # open -> someone's sale
            ("AuditLog", {}), ("Expense", {}), ("ProductMarginSlab", {}),  # not theirs at all
        ]:
            with self.assertRaises(assistant.ToolError, msg=(model, kw)):
                self.q(me, model, **kw)
        # forward from their own rows still works
        self.assertEqual(self.q(me, "Sale", fields=["client__name"])["rows"][0]["client__name"], "Asha Rao")

    def test_salary_is_admin_only(self):
        for user in (self.me.user, self.mgr.user):
            for kw in ({"fields": ["salary"]}, {"aggregate": {"t": "sum:salary"}}, {"filters": {"salary__gt": 0}}):
                with self.assertRaises(assistant.ToolError):
                    self.q(user, "Employee", **kw)
            with self.assertRaises(assistant.ToolError):
                self.q(user, "Sale", fields=["employee__salary"])
            self.assertNotIn("salary", self.q(user, "Employee")["rows"][0])
            self.assertNotIn("salary:", assistant.schema_text(assistant.Scope(user)))
        self.assertEqual(self.q(self.mgr.user, "Sale", aggregate={"t": "sum:amount"})["aggregate"]["t"], 10000)
        self.assertEqual(self.q(self.admin.user, "Employee", filters={"pk": self.other.pk},
                                fields=["salary"])["rows"][0]["salary"], 55000)

    def test_overview_and_drafts_are_scoped(self):
        o = assistant.tool_client_overview(self.mine.id, assistant.Scope(self.me.user))
        self.assertEqual([t["title"] for t in o["open_tasks"]], ["My task"])
        self.assertEqual(len(o["portfolio_from_approved_sales"]), 1)  # the profile is open to all
        for name, args in [("propose_lead_remark", {"lead_id": self.their_lead.id, "text": "x"}),
                           ("propose_task_update", {"task_id": self.their_task.id, "comment": "x"})]:
            with self.assertRaises(assistant.ToolError, msg=name):
                assistant.draft(name, args, self.me.user)
        assistant.draft("propose_lead_remark", {"lead_id": self.my_lead.id, "text": "ok"}, self.me.user)
        card = assistant.draft("propose_task", {"title": "For Sana", "assignee_ids": [self.other.id]}, self.me.user)
        c = TestClient()
        c.force_login(self.me.user)
        r = c.post(reverse("clients:thunder_act"), json.dumps({"token": card["token"]}),
                   content_type="application/json")
        self.assertEqual(r.status_code, 200)
        self.assertTrue(Task.objects.filter(title="For Sana", assigned_to=self.other,
                                            created_by=self.me.user).exists())
