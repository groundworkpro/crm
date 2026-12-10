"""Agent leads (crm/api/agents.py): real-estate agents from Knock's agent
outreach, kept apart from the seller pipeline (Exe, 2026-12-10).

What must hold: agents are out of the team's Leads list / kanban unless a view
asks for them; only a Tier 1 agent (sent a house) makes a Today card, and no
agent ever gets the "no next step" nudge; Knock's sync marks a lead an agent
and carries the tier, never un-marking one; a Tier 2 / 3 agent's recent call
from Exe doesn't stop the AI's check-ins; Knock's handoff calls are recognised.
"""

import unittest
from datetime import date
from types import SimpleNamespace

from crm.tests.frappe_shim import install

shim = install()

from crm.api import agents, daily_standup, knock  # noqa: E402


class Visibility(unittest.TestCase):
	def setUp(self):
		shim.db.columns = {"CRM Lead": {"is_agent", "agent_tier"}}

	def tearDown(self):
		shim.db.columns = {}

	def test_team_views_drop_agents(self):
		f = {"status": "New"}
		agents.apply_agent_visibility("CRM Lead", f)
		self.assertEqual(f, {"status": "New", "is_agent": ["!=", 1]})

	def test_agents_view_opts_out(self):
		for f in ({"is_agent": 1}, {"agent_tier": agents.TIER_1}):
			before = dict(f)
			agents.apply_agent_visibility("CRM Lead", f)
			self.assertEqual(f, before)

	def test_other_doctypes_and_old_sites_untouched(self):
		f = {}
		agents.apply_agent_visibility("CRM Deal", f)
		self.assertEqual(f, {})
		shim.db.columns = {}
		agents.apply_agent_visibility("CRM Lead", f)
		self.assertEqual(f, {})


def row(**kw):
	base = dict(status="Future Follow Up", next_future_due=None, tasks_due_now=0, due_task_title=None,
		in_sequence=False, last_call=None, last_contact=None, reply_snippet=None, is_agent=1, agent_tier=None)
	base.update(kw)
	return SimpleNamespace(**base)


class TodayCard(unittest.TestCase):
	today = date(2026, 12, 10)

	def test_tier_1_is_due_weekly_even_with_a_later_task(self):
		for last in (None, "2026-12-03", "2026-11-01"):
			phase, need, due, reason = daily_standup._classify(
				row(agent_tier=agents.TIER_1, next_future_due="2026-12-20", last_contact=last), self.today)
			self.assertEqual((phase, need, due), ("agent", 1, True), last)
			self.assertTrue(reason.startswith("Agent · Tier 1"))
		phase, _, due, _ = daily_standup._classify(row(agent_tier=agents.TIER_1, last_contact="2026-12-04"), self.today)
		self.assertEqual((phase, due), ("agent_quiet", False))

	def test_old_labels_from_knock_are_renamed(self):
		t = thread(is_agent=True, agent_tier="Tier 3 · Keep in touch")
		self.assertEqual(t.agent_tier, agents.TIER_3)

	def test_other_tiers_get_no_card_and_no_nudge(self):
		for tier in (None, "", agents.TIER_2, agents.TIER_3, agents.NOT_INTERESTED):
			phase, _, due, _ = daily_standup._classify(row(agent_tier=tier, tasks_due_now=1), self.today)
			self.assertFalse(due, tier)
			self.assertNotEqual(phase, "nudge")

	def test_unanswered_reply_still_shows(self):
		phase, _, due, _ = daily_standup._classify(row(agent_tier=agents.TIER_3, reply_snippet="got one"), self.today)
		self.assertEqual((phase, due), ("task", True))

	def test_seller_unchanged(self):
		phase, _, due, _ = daily_standup._classify(row(is_agent=0), self.today)
		self.assertEqual((phase, due), ("nudge", True))


class Doc(dict):
	def get(self, k, d=None):
		return super().get(k, d)


def thread(**kw):
	p = {"knock_id": "k1", "revision": 1, "phone": "+15125550199", "owner_email": "", "messages": []}
	p.update(kw)
	return knock.parse_payload(p)


class KnockSync(unittest.TestCase):
	def test_payload_tier_must_be_a_known_label_on_an_agent(self):
		for bad in (dict(is_agent=True, agent_tier="Tier 9"), dict(is_agent=False, agent_tier=agents.TIER_1),
				dict(is_agent="yes")):
			with self.assertRaises(ValueError, msg=bad):
				thread(**bad)
		t = thread(is_agent=True, agent_tier=agents.TIER_2)
		self.assertEqual((t.is_agent, t.agent_tier), (True, agents.TIER_2))
		self.assertEqual((thread().is_agent, thread().agent_tier), (False, ""))

	def test_changes(self):
		t = thread(is_agent=True, agent_tier=agents.TIER_1)
		self.assertEqual(knock.agent_changes(t, Doc(), True), {"is_agent": 1, "agent_tier": agents.TIER_1})
		self.assertEqual(knock.agent_changes(t, Doc(is_agent=1, agent_tier=agents.TIER_1), True), {})
		# A blank tier leaves Exe's alone; a seller thread never un-marks an agent.
		self.assertEqual(knock.agent_changes(thread(is_agent=True), Doc(is_agent=1, agent_tier=agents.TIER_3), True), {})
		self.assertEqual(knock.agent_changes(thread(), Doc(is_agent=1), True), {})
		# Site without the fields.
		self.assertEqual(knock.agent_changes(t, Doc(), False), {})


class Worked(unittest.TestCase):
	def test_handed_back_agent_is_not_held_by_exes_own_call(self):
		calls = [{"digits": "3365091907", "reference_docname": "L1", "user": "x", "at": "2026-12-09 10:00:00"}]
		leads = [("L1", "3365091907")]
		ask = [knock.Ask("k", "3365091907")]
		self.assertIn("k", knock.worked_reasons(ask, leads, [], [], calls, {}))
		self.assertEqual(knock.worked_reasons(ask, leads, [], [], calls, {}, {"L1"}), {})
		task = [{"reference_docname": "L1", "title": "Call", "assigned_to": "", "due_date": None}]
		self.assertIn("k", knock.worked_reasons(ask, leads, task, [], calls, {}, {"L1"}))


class Handoff(unittest.TestCase):
	def test_titles(self):
		self.assertTrue(agents.is_handoff_title("Call Jim · Knock handoff"))
		self.assertTrue(agents.is_handoff_title("Call Jim · asked for this time"))
		self.assertFalse(agents.is_handoff_title("Call Jim back about 437 Valleymeade"))


if __name__ == "__main__":
	unittest.main()
