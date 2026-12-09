"""crm.api.knock.worked: is a teammate already working this seller?

What must hold (Dennis, 2026-12-09): Knock skips a CRM seller at import, and
stops its automated texts, when the lead has an open task or a person texted
or called the number in the last 45 days. Sequence texts (the CRM's and
Knock's AI) and Knock's own mirrored texts never count as a person; a closed
task never counts; a number nobody touched comes back absent.
"""

import unittest
from datetime import datetime

from crm.tests.frappe_shim import install

shim = install()

from crm.api import knock  # noqa: E402

SHIRLEY = "3195729504"
OTHER = "5125550199"
NAMES = {"dennis.szafran@groundworkpro.com": "Dennis"}


def ask(key, digits, crm_id=""):
	return knock.Ask(key, digits, crm_id)


class Reasons(unittest.TestCase):
	def test_untouched_number_is_not_worked(self):
		out = knock.worked_reasons([ask("a", OTHER)], [], [], [], [], NAMES)
		self.assertEqual(out, {})

	def test_open_task_wins_and_names_owner_and_due(self):
		tasks = [{"reference_docname": "CRM-LEAD-2026-00158", "title": "Follow up",
			"assigned_to": "dennis.szafran@groundworkpro.com", "due_date": datetime(2027, 1, 9, 9)}]
		calls = [{"digits": SHIRLEY, "reference_docname": "", "user": "dennis.szafran@groundworkpro.com",
			"at": datetime(2026, 12, 1)}]
		out = knock.worked_reasons(
			[ask("k1", SHIRLEY)], [("CRM-LEAD-2026-00158", SHIRLEY)], tasks, [], calls, NAMES)
		self.assertEqual(out, {"k1": "open task “Follow up” for Dennis, due Jan 9"})

	def test_task_found_through_crm_id_without_phone_match(self):
		tasks = [{"reference_docname": "CRM-LEAD-2026-00001", "title": "Call", "assigned_to": "", "due_date": None}]
		out = knock.worked_reasons([ask("k", OTHER, "CRM-LEAD-2026-00001")], [], tasks, [], [], NAMES)
		self.assertEqual(out, {"k": "open task “Call” for A teammate"})

	def test_newest_activity_by_number(self):
		texts = [{"digits": SHIRLEY, "reference_docname": None, "user": "dennis.szafran@groundworkpro.com",
			"at": datetime(2026, 11, 11, 10)}]
		calls = [{"digits": SHIRLEY, "reference_docname": None, "user": "dennis.szafran@groundworkpro.com",
			"at": datetime(2026, 11, 9, 10)}]
		out = knock.worked_reasons([ask("k", SHIRLEY)], [], [], texts, calls, NAMES)
		self.assertEqual(out, {"k": "Dennis texted them Nov 11"})

	def test_activity_on_the_lead_under_another_number(self):
		calls = [{"digits": OTHER, "reference_docname": "CRM-LEAD-2026-00158", "user": "x@y", "at": "2026-11-20 10:00:00"}]
		out = knock.worked_reasons(
			[ask("k", SHIRLEY)], [("CRM-LEAD-2026-00158", SHIRLEY)], [], [], calls, NAMES)
		self.assertEqual(out, {"k": "A teammate called them Nov 20"})

	def test_others_activity_does_not_leak(self):
		calls = [{"digits": OTHER, "reference_docname": "CRM-LEAD-2026-09999", "user": "x", "at": "2026-11-20"}]
		out = knock.worked_reasons([ask("k", SHIRLEY)], [], [], [], calls, NAMES)
		self.assertEqual(out, {})


class Payload(unittest.TestCase):
	def test_parse(self):
		asks, days = knock.parse_worked({"numbers": [
			{"key": "CRM-LEAD-2026-00158", "phone": "+1 (319) 572-9504", "crm_id": "CRM-LEAD-2026-00158"},
			{"key": "x", "phone": "+15125550199", "crm_id": "DRY-RUN-x"},
		]})
		self.assertEqual(days, 45)
		self.assertEqual(asks[0], knock.Ask("CRM-LEAD-2026-00158", SHIRLEY, "CRM-LEAD-2026-00158"))
		self.assertEqual(asks[1].crm_id, "")

	def test_refuses_bad_input(self):
		for bad in ({}, {"numbers": "x"}, {"numbers": [{"phone": "1"}]}, {"numbers": [], "days": 0},
				{"numbers": [{"key": str(i)} for i in range(knock.WORKED_MAX + 1)]}):
			with self.assertRaises(ValueError):
				knock.parse_worked(bad)


class Endpoint(unittest.TestCase):
	def setUp(self):
		self.was = (shim.session.user, shim.has_permission)
		shim.session.user = "knock@groundworkpro.com"
		shim.has_permission = lambda *a, **k: True

	def tearDown(self):
		shim.session.user, shim.has_permission = self.was

	def test_guest_refused(self):
		shim.session.user = "Guest"
		with self.assertRaises(Exception):
			knock.worked({"numbers": []})

	def test_nothing_to_look_up_asks_nothing(self):
		shim.db.sql.reset_mock()
		self.assertEqual(knock.worked({"numbers": [{"key": "a", "phone": "12"}]}), {"worked": {}, "days": 45})
		shim.db.sql.assert_not_called()

	def test_human_sql_excludes_sequence_and_knock_rows(self):
		import inspect
		src = inspect.getsource(knock._human_activity)
		self.assertIn("!= 'Sequence'", src)
		self.assertIn("not like 'knock-text-%%'", src)
		self.assertIn("type = 'Outgoing' or status = 'Completed'", src)


if __name__ == "__main__":
	unittest.main()
