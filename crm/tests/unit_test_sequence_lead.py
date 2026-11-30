"""Lead page Sequences card: progress, pause reason, actions, and set_state."""

import sys
import types
import unittest
from types import SimpleNamespace

from crm.tests.frappe_shim import install

shim = install()

from crm.api import sequence_booking as sb  # noqa: E402
from crm.api import sequence_lead as sl  # noqa: E402


def _step(t, subject, message=""):
	return {"step_type": t, "subject": subject, "message": message}


class PureTests(unittest.TestCase):
	def test_branching_rows_are_one_step(self):
		steps = [_step("Text", "a"), _step("Call", "b"), _step("Call", "b"), _step("Text", "c")]
		self.assertEqual(sl.step_groups(steps), [1, 2, 2, 3])
		self.assertEqual(sl.step_groups([]), [])

	def test_progress(self):
		groups = [1, 2, 2, 3]
		self.assertEqual(sl.progress(0, groups), (0, 3))
		self.assertEqual(sl.progress(None, groups), (0, 3))
		self.assertEqual(sl.progress(3, groups), (2, 3))
		self.assertEqual(sl.progress(9, groups), (3, 3))
		self.assertEqual(sl.progress(2, []), (0, 0))

	def test_reason(self):
		self.assertEqual(
			sl.reason("2026-09-28 15:45:01.605335 auto-paused: Text reply received"), "Text reply received"
		)
		self.assertEqual(sl.reason("2026-11-03 10:00:00 resumed: by dennis"), "by dennis")
		self.assertEqual(sl.reason(""), "")
		self.assertEqual(sl.reason(None), "")

	def test_actions(self):
		self.assertEqual(sl.actions_for("Paused", "Long-Term Follow-Up", False), ["move_next", "resume", "stop"])
		self.assertEqual(sl.actions_for("Paused", "Long-Term Follow-Up", True), ["resume", "stop"])
		self.assertEqual(sl.actions_for("Active", None, False), ["pause", "stop"])
		# a Stopped one can be resumed unless another sequence is live on the lead
		self.assertEqual(sl.actions_for("Stopped", "Long-Term Follow-Up", False), ["resume"])
		self.assertEqual(sl.actions_for("Stopped", None, False, other_live=True), [])
		# only sequences for the lead's current status get buttons
		self.assertEqual(sl.actions_for("Stopped", None, False, fits=False), [])
		self.assertEqual(sl.actions_for("Active", None, False, fits=False), [])
		self.assertEqual(sl.actions_for("Paused", "LT", False, next_fits=False), ["resume", "stop"])
		self.assertTrue(sl.fits_status("Called No Answer", ["New", "Called No Answer"]))
		self.assertFalse(sl.fits_status("Follow Up", ["New", "Called No Answer"]))
		self.assertTrue(sl.fits_status("Follow Up", []))
		self.assertEqual(sl.actions_for("Completed", None, False), [])

	def test_should_cancel_tasks(self):
		self.assertTrue(sl.should_cancel_tasks("stop", [], None))
		self.assertFalse(sl.should_cancel_tasks("stop", ["Other"], None))
		self.assertTrue(sl.should_cancel_tasks("move_next", ["LT"], "LT"))
		self.assertFalse(sl.should_cancel_tasks("move_next", ["LT", "Other"], "LT"))


class SetStateTests(unittest.TestCase):
	def patch(self, obj, name, value):
		orig = getattr(obj, name)
		setattr(obj, name, value)
		self.addCleanup(setattr, obj, name, orig)

	def setUp(self):
		self.enr = SimpleNamespace(name="ENR-1", lead="LEAD-1", sequence="New Lead 10-Day", status="Paused")
		self.patch(shim, "get_doc", lambda *a, **k: self.enr)
		self.patch(sb, "next_sequence", lambda seq: {"New Lead 10-Day": "Long-Term Follow-Up"}.get(seq))
		self.writes, self.enrolled, self.canceled = [], [], []
		self.patch(shim.db, "set_value", lambda dt, name, vals, **k: self.writes.append((name, vals)))
		self.patch(shim.db, "exists", lambda *a, **k: False)
		self.patch(shim, "get_all", lambda *a, **k: [])
		self.patch(sb, "enroll_next", lambda lead, nxt, frm, why="": self.enrolled.append((lead, nxt, why)) or True)
		self.patch(sb, "cancel_engine_tasks", lambda lead: self.canceled.append(lead) or [])
		self.patch(sl, "for_lead", lambda lead: ["refreshed", lead])

	def test_move_next_stops_and_enrolls(self):
		out = sl.set_state("ENR-1", "move_next")
		self.assertEqual(out, ["refreshed", "LEAD-1"])
		self.assertEqual(self.enrolled[0][:2], ("LEAD-1", "Long-Term Follow-Up"))
		self.assertEqual(self.writes[0][1]["status"], "Stopped")
		self.assertIn("moved to Long-Term Follow-Up", self.writes[0][1]["last_log"])
		self.assertEqual(self.canceled, ["LEAD-1"])

	def test_move_next_refused_when_gates_fail(self):
		self.patch(sb, "enroll_next", lambda *a, **k: False)
		self.patch(shim.db, "get_value", lambda *a, **k: "Follow Up")
		with self.assertRaises(shim.ValidationError):
			sl.set_state("ENR-1", "move_next")
		self.assertEqual(self.writes, [])

	def test_resume(self):
		sl.set_state("ENR-1", "resume")
		self.assertEqual(self.writes[0][1]["status"], "Active")
		self.assertEqual(self.canceled, [])

	def test_wrong_state_refused(self):
		self.enr.status = "Completed"
		with self.assertRaises(shim.ValidationError):
			sl.set_state("ENR-1", "resume")
		self.enr.status = "Stopped"
		with self.assertRaises(shim.ValidationError):
			sl.set_state("ENR-1", "pause")
		with self.assertRaises(shim.ValidationError):
			sl.set_state("ENR-1", "bogus")

	def _lead(self, status="Called No Answer", converted=0, statuses="New\nCalled No Answer"):
		def get_value(dt, name, fields=None, as_dict=False):
			if dt == "CRM Lead":
				return status if fields == "status" else SimpleNamespace(status=status, converted=converted)
			if name == "Follow-Up Nudges":
				return "Follow Up"
			return statuses

		self.patch(shim.db, "get_value", get_value)

	def test_resume_stopped(self):
		self.enr.status = "Stopped"
		self._lead()
		sl.set_state("ENR-1", "resume")
		self.assertEqual(self.writes[0][1]["status"], "Active")
		self.assertIn("resumed: by", self.writes[0][1]["last_log"])
		self.assertEqual(self.canceled, [])

	def test_resume_paused_refused_outside_statuses(self):
		self._lead(status="Follow Up")
		with self.assertRaises(shim.ValidationError):
			sl.set_state("ENR-1", "resume")
		self.assertEqual(self.writes, [])

	def test_resume_stopped_refused_while_another_runs(self):
		self.enr.status = "Stopped"
		self._lead()
		self.patch(shim, "get_all", lambda *a, **k: [SimpleNamespace(name="E9", sequence="Seller Outreach (Default)", status="Paused")])
		with self.assertRaises(shim.ValidationError) as cm:
			sl.set_state("ENR-1", "resume")
		self.assertIn("Seller Outreach", str(cm.exception))
		self.assertEqual(self.writes, [])

	def test_resume_stopped_past_a_sequence_paused_for_another_status(self):
		# Follow-Up Nudges paused when the lead went back to Called No Answer
		self.enr.status = "Stopped"
		self._lead()
		self.patch(shim, "get_all", lambda *a, **k: [SimpleNamespace(name="E9", sequence="Follow-Up Nudges", status="Paused")])
		sl.set_state("ENR-1", "resume")
		self.assertEqual(self.writes[0][1]["status"], "Active")

	def test_resume_stopped_refused_outside_statuses(self):
		self.enr.status = "Stopped"
		self._lead(status="Follow Up")
		with self.assertRaises(shim.ValidationError) as cm:
			sl.set_state("ENR-1", "resume")
		self.assertIn("Called No Answer", str(cm.exception))
		self._lead(converted=1)
		with self.assertRaises(shim.ValidationError):
			sl.set_state("ENR-1", "resume")
		self.assertEqual(self.writes, [])


try:
	import bs4  # noqa: F401

	_HAS_BS4 = True
except ImportError:
	_HAS_BS4 = False


class NudgeTests(unittest.TestCase):
	"""Follow-Up Nudges: a rep moves a quiet Follow Up lead in by hand."""

	def patch(self, obj, name, value):
		orig = getattr(obj, name)
		setattr(obj, name, value)
		self.addCleanup(setattr, obj, name, orig)

	def test_nudge_allowed(self):
		ok = sl.nudge_allowed
		self.assertTrue(ok("Follow Up", ["Follow Up"], 1, 0, None))
		self.assertTrue(ok("Follow Up", ["Follow Up"], 1, 0, "Stopped"))
		self.assertTrue(ok("Follow Up", ["Follow Up"], 1, 0, "Completed"))
		self.assertFalse(ok("Follow Up", ["Follow Up"], 1, 0, "Active"))
		self.assertFalse(ok("Follow Up", ["Follow Up"], 1, 0, "Paused"))
		self.assertFalse(ok("Called No Answer", ["Follow Up"], 1, 0, None))
		self.assertFalse(ok("Follow Up", ["Follow Up"], 0, 0, None))
		self.assertFalse(ok("Follow Up", ["Follow Up"], 1, 1, None))

	def _setup(self, existing=None, tasks=("TASK-9",)):
		self.writes, self.inserted, self.canceled = [], [], []

		def get_value(dt, filters, fields=None, as_dict=False):
			if dt == "CRM Sequence":
				return SimpleNamespace(enabled=1, lead_statuses="Follow Up")
			if dt == "CRM Lead":
				return SimpleNamespace(status="Follow Up", converted=0) if as_dict else "Follow Up"
			return existing

		def get_all(dt, filters=None, pluck=None, **k):
			if dt == "CRM Task":
				return ["2026-09-20 09:00:00"] * len(tasks) if pluck == "due_date" else list(tasks)
			return [SimpleNamespace(name="ENR-LT", sequence="Long-Term Follow-Up")]

		class Doc(dict):
			def insert(inner, **k):
				self.inserted.append(dict(inner))

		self.patch(shim.db, "get_value", get_value)
		self.patch(shim.db, "set_value", lambda dt, name, *a, **k: self.writes.append((dt, name, a)))
		self.patch(shim, "get_all", get_all)
		self.patch(shim, "get_doc", lambda d: Doc(d))
		self.patch(sb, "cancel_engine_tasks", lambda lead: self.canceled.append(lead) or [])
		self.patch(sl, "for_lead", lambda lead: ["refreshed", lead])
		# a stand-in module: the real today_board needs bs4, which the deploy
		# host's test runner doesn't have
		self.skipped = []
		fake = types.ModuleType("crm.api.today_board")
		fake.skip_for_sequence = lambda lead: self.skipped.append(lead) or []
		real = sys.modules.get("crm.api.today_board")
		sys.modules["crm.api.today_board"] = fake
		self.addCleanup(lambda: sys.modules.__setitem__("crm.api.today_board", real) if real else sys.modules.pop("crm.api.today_board", None))

	def test_offer(self):
		self._setup()
		offer = sl.nudge_offer("LEAD-1")
		self.assertEqual((offer["sequence"], offer["open_tasks"]), ("Follow-Up Nudges", 1))
		self.assertEqual(offer["suggested_start"], "2026-10-07")
		self._setup(existing=SimpleNamespace(name="ENR-N", status="Paused"))
		self.assertIsNone(sl.nudge_offer("LEAD-1"))

	def test_start_enrolls_stops_others_and_clears_rep_tasks(self):
		self._setup()
		self.assertEqual(sl.start_nudges("LEAD-1"), ["refreshed", "LEAD-1"])
		self.assertEqual(self.inserted[0]["sequence"], "Follow-Up Nudges")
		self.assertEqual(self.inserted[0]["status"], "Active")
		self.assertIn("canceled rep tasks TASK-9", self.inserted[0]["last_log"])
		stops = [w for w in self.writes if w[0] == "CRM Sequence Enrollment"]
		self.assertEqual(stops[0][1], "ENR-LT")
		self.assertEqual(stops[0][2][0]["status"], "Stopped")
		self.assertIn(("CRM Task", "TASK-9", ("status", "Canceled")), self.writes)
		self.assertEqual(self.canceled, ["LEAD-1"])
		self.assertEqual(self.skipped, ["LEAD-1"])

	@unittest.skipUnless(_HAS_BS4, "today_board needs bs4")
	def test_today_card_skipped_with_reason(self):
		from crm.api import today_board as tb

		saved, published = [], []
		card = SimpleNamespace(name="C1", state="To Call", lead="LEAD-1", for_date="2026-09-07")
		card.save = lambda **k: saved.append(dict(vars(card)))
		self.patch(shim, "get_all", lambda dt, filters=None, **k: ["C1"] if filters.get("state") == "To Call" else [])
		self.patch(shim, "get_doc", lambda dt, name: card)
		self.patch(tb, "_supports_outcome", lambda: True)
		self.patch(tb, "_supports_resolved_stamp", lambda: True)
		self.patch(tb, "_log_outcome_comment", lambda *a, **k: None)
		self.patch(tb, "_publish", lambda day: published.append(day))
		self.assertEqual(tb.skip_for_sequence("LEAD-1"), ["C1"])
		self.assertEqual(saved[0]["state"], "Skipped")
		# outcome is a Select: it must be one of its options (2026-11-30: the
		# bare "Moved to Follow-Up Nudges" failed every save)
		self.assertEqual(saved[0]["outcome"], "Other")
		self.assertEqual(saved[0]["outcome_note"], "Moved to Follow-Up Nudges")
		self.assertTrue(saved[0]["resolved_at"])
		self.assertEqual(len(published), 1)
		self.assertIn(tb.SEQUENCE_SKIP_OUTCOME, tb.SKIP_OUTCOMES)

	def test_start_later_keeps_rep_tasks(self):
		self._setup()
		sl.start_nudges("LEAD-1", start_on="2026-10-07")
		ins = self.inserted[0]
		self.assertEqual(str(ins["next_run"]), "2026-10-07 10:00:00")
		self.assertIn("first text 2026-10-07", ins["last_log"])
		self.assertNotIn(("CRM Task", "TASK-9", ("status", "Canceled")), self.writes)
		self.assertEqual(self.skipped, [])
		# other sequences still stop
		self.assertEqual([w[1] for w in self.writes if w[0] == "CRM Sequence Enrollment"], ["ENR-LT"])

	def test_start_date_rules(self):
		self.assertIsNone(sl.parse_start("", "2026-09-07"))
		self.assertIsNone(sl.parse_start("2026-09-07", "2026-09-07"))
		self.assertEqual(str(sl.parse_start("2026-09-08", "2026-09-07")), "2026-09-08")
		with self.assertRaises(shim.ValidationError):
			sl.parse_start("2028-01-01", "2026-09-07")
		self.assertEqual(sl.suggest_start("2026-09-07"), "2026-10-07")
		self.assertEqual(sl.suggest_start("2026-09-07", ["2026-11-01 09:00:00", None]), "2026-11-02")

	def test_start_restarts_a_stopped_run(self):
		self._setup(existing=SimpleNamespace(name="ENR-N", status="Stopped"), tasks=())
		sl.start_nudges("LEAD-1")
		self.assertEqual(self.inserted, [])
		restart = [w for w in self.writes if w[1] == "ENR-N"][0][2][0]
		self.assertEqual((restart["status"], restart["current_step"], restart["next_run"]), ("Active", 0, None))

	def test_start_refused_while_running(self):
		self._setup(existing=SimpleNamespace(name="ENR-N", status="Active"))
		with self.assertRaises(shim.ValidationError):
			sl.start_nudges("LEAD-1")
		self.assertEqual(self.inserted, [])


if __name__ == "__main__":
	unittest.main()
