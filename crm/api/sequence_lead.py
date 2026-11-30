"""The lead page's Sequences card: which sequences a lead is in, and Resume / Pause /
Stop / Move to the next sequence without leaving the lead.

Why (Dennis, 2026-11-03, Manuel Lago CRM-LEAD-2026-01449): a text reply paused
his New Lead 10-Day on Sep 28. Paused never resumes by itself and never finishes,
so it never handed him to Long-Term Follow-Up — and the only Resume button was in
the sequence's Enrollments table, which loads 99 of 803 rows (he was #495) and
lists lead IDs, not names. 13 leads were stuck like that.

`move_next` is the handoff the runner makes when a sequence finishes
(`chain_next`), done by hand: stop this enrollment, enroll the lead in the
sequence's `then_enroll` target under the same gates
(`sequence_booking.enroll_next`), and cancel the engine's open tasks on the lead
if nothing else is still running.
"""

from datetime import datetime, time, timedelta

import frappe
from frappe.utils import getdate, now_datetime

from crm.api import sequence_booking as sb

ACTIONS = ("resume", "pause", "stop", "move_next")
_REASON_MARKS = ("auto-paused:", "PAUSED by fail-safe:", "auto-stopped:", "stopped:", "paused:", "resumed:")


def step_groups(steps) -> list:
	"""Pure: for each flat step row, its 1-based group number. Consecutive rows
	with the same type+subject+message are one step with several paths (the
	sequence editor groups them the same way)."""
	out, key_prev, n = [], None, 0
	for st in steps or []:
		key = (st.get("step_type"), st.get("subject"), st.get("message"))
		if key != key_prev:
			n += 1
			key_prev = key
		out.append(n)
	return out


def progress(current_step, groups) -> tuple:
	"""Pure: (steps done, total steps) in grouped terms. `current_step` is the
	flat count of rows already run."""
	total = groups[-1] if groups else 0
	done = 0
	if current_step and groups:
		done = groups[min(int(current_step), len(groups)) - 1]
	return done, total


def reason(log) -> str:
	"""Pure: the human part of `last_log` ("Text reply received"), else ''."""
	if not log:
		return ""
	for mark in _REASON_MARKS:
		i = log.find(mark)
		if i >= 0:
			return log[i + len(mark):].strip()
	return ""


def fits_status(lead_status, allowed) -> bool:
	"""Pure: does a sequence with these lead_statuses run for a lead in
	`lead_status`? Blank list = any status."""
	return not allowed or (lead_status or "") in allowed


def actions_for(status, nxt, already_in_next, other_live=False, fits=True, next_fits=True) -> list:
	"""Pure: what the card offers for an enrollment.

	A Stopped one can be resumed where it left off (Dennis, 2026-11-30: stopped
	Long-Term Follow-Up by accident and the buttons were gone), but only while no
	other sequence is running or paused on the lead — two at once would double
	the texts. Completed ones are done.

	Only sequences that run in the lead's current status get buttons (Exe,
	2026-11-30): a Called No Answer lead shows resume/stop for its Called No
	Answer sequences, a Follow Up lead only the Follow-Up Nudges choices. The
	others would be paused by the runner anyway; they are listed, without
	buttons. "Move to <next>" is likewise offered only when the next one fits."""
	if not fits:
		return []
	if status == "Active":
		out = ["pause", "stop"]
	elif status == "Paused":
		out = ["resume", "stop"]
	elif status == "Stopped" and not other_live:
		return ["resume"]
	else:
		return []
	if nxt and not already_in_next and next_fits:
		out.insert(0, "move_next")
	return out


def _check(lead):
	frappe.has_permission("CRM Lead", "write", lead, throw=True)


def _blocking(rows, lead_status) -> list:
	"""Names of the enrollments that block resuming a Stopped one: Active ones,
	and Paused ones that run in the lead's current status (a rep could resume
	them). One Paused for another status stays paused: nothing auto-resumes."""
	return [
		r.name
		for r in rows
		if r.status == "Active" or (r.status == "Paused" and fits_status(lead_status, _statuses(r.sequence)))
	]


def _statuses(sequence) -> list:
	return sb.parse_statuses(frappe.db.get_value("CRM Sequence", sequence, "lead_statuses"))


def _check_can_run(lead, sequence):
	"""Refuse to restart a sequence the runner would only pause or stop again."""
	row = frappe.db.get_value("CRM Lead", lead, ["status", "converted"], as_dict=True)
	allowed = sb.parse_statuses(frappe.db.get_value("CRM Sequence", sequence, "lead_statuses"))
	if row and row.converted:
		frappe.throw("This lead was converted; {0} can't run on it.".format(sequence))
	if row and allowed and (row.status or "") not in allowed:
		frappe.throw(
			"{0} only runs for leads in {1}; this lead is {2}.".format(
				sequence, " / ".join(allowed), row.status or "no status"
			)
		)


@frappe.whitelist()
def for_lead(lead):
	"""Every enrollment of `lead`, newest first, with progress and actions."""
	frappe.has_permission("CRM Lead", "read", lead, throw=True)
	rows = frappe.get_all(
		"CRM Sequence Enrollment",
		filters={"lead": lead},
		fields=["name", "sequence", "status", "current_step", "next_run", "last_log", "creation"],
		order_by="creation desc",
	)
	enrolled = {r.sequence for r in rows}
	lead_status = frappe.db.get_value("CRM Lead", lead, "status")
	live = _blocking(rows, lead_status)
	out = []
	for r in rows:
		try:
			seq = frappe.get_cached_doc("CRM Sequence", r.sequence)
			groups = step_groups([s.as_dict() for s in seq.steps])
			nxt = seq.get("then_enroll") or None
		except frappe.DoesNotExistError:
			groups, nxt = [], None
		done, total = progress(r.current_step, groups)
		fits = fits_status(lead_status, _statuses(r.sequence))
		next_fits = bool(nxt) and fits_status(lead_status, _statuses(nxt))
		out.append(
			{
				"name": r.name,
				"sequence": r.sequence,
				"status": r.status,
				"done": done,
				"total": total,
				"next_run": r.next_run,
				"reason": reason(r.last_log),
				"last_log": r.last_log,
				"then_enroll": nxt,
				"fits": fits,
				"runs_in": _statuses(r.sequence),
				"actions": actions_for(
					r.status, nxt, nxt in enrolled, bool([n for n in live if n != r.name]), fits, next_fits
				),
			}
		)
	return out


@frappe.whitelist(methods=["POST"])
def set_state(enrollment, action):
	"""Resume / pause / stop an enrollment, or move the lead to the next sequence."""
	if action not in ACTIONS:
		frappe.throw("Unknown action")
	enr = frappe.get_doc("CRM Sequence Enrollment", enrollment)
	_check(enr.lead)
	user = frappe.session.user
	now = now_datetime()
	others = frappe.get_all(
		"CRM Sequence Enrollment",
		filters={"lead": enr.lead, "status": ["in", list(LIVE)], "name": ["!=", enr.name]},
		fields=["name", "sequence", "status"],
	)
	others_live = [r.sequence for r in others if r.name in _blocking(others, frappe.db.get_value("CRM Lead", enr.lead, "status"))]
	if enr.status == "Stopped" and action == "resume" and others_live:
		frappe.throw("{0} is still running on this lead. Stop it first.".format(others_live[0]))
	if action == "resume":
		# names the lead's status when that is why it can't resume
		_check_can_run(enr.lead, enr.sequence)
	if action not in actions_for(enr.status, sb.next_sequence(enr.sequence), False, bool(others_live)):
		frappe.throw("This sequence is {0}; it can't be changed that way.".format(enr.status))

	if action == "resume":
		vals = {"status": "Active", "last_log": "{0} resumed: by {1}".format(now, user)}
		# a step overdue for weeks would fire at once; that is the step the rep is
		# resuming. A Stopped one picks up at the step after the last one it ran.
	elif action == "pause":
		vals = {"status": "Paused", "last_log": "{0} paused: by {1}".format(now, user)}
	elif action == "stop":
		vals = {"status": "Stopped", "last_log": "{0} stopped: by {1}".format(now, user)}
	else:
		nxt = sb.next_sequence(enr.sequence)
		if frappe.db.exists("CRM Sequence Enrollment", {"lead": enr.lead, "sequence": nxt}):
			frappe.throw("This lead is already in {0}.".format(nxt))
		if not sb.enroll_next(enr.lead, nxt, enr.sequence, why="moved by {0}".format(user)):
			status = frappe.db.get_value("CRM Lead", enr.lead, "status")
			frappe.throw("{0} doesn't run for leads in {1}.".format(nxt, status))
		vals = {"status": "Stopped", "last_log": "{0} stopped: moved to {1} by {2}".format(now, nxt, user)}

	frappe.db.set_value("CRM Sequence Enrollment", enr.name, vals)
	if action in ("stop", "move_next"):
		# the old sequence's open tasks go; the next one schedules its own (first
		# Long-Term call is a week out). Left alone while another sequence runs.
		others = frappe.get_all(
			"CRM Sequence Enrollment",
			filters={"lead": enr.lead, "status": "Active", "name": ["!=", enr.name]},
			pluck="sequence",
		)
		if should_cancel_tasks(action, others, sb.next_sequence(enr.sequence)):
			sb.cancel_engine_tasks(enr.lead)
	return for_lead(enr.lead)


# --- Follow-Up Nudges --------------------------------------------------------
# Exe, 2026-11-26: Follow Up leads a rep has spoken to but who went quiet had no
# sequence at all (100 of 125 never enrolled; the Today board just nagged them
# daily). Called No Answer leads get automatic texts in Long-Term Follow-Up;
# these get their own long-term texts, worded as picking the conversation back
# up. A rep moves a lead in by hand from the Sequences card (never automatic).
#
# Moving a lead in is the rep saying "I'm done chasing this one myself":
# - its other running/paused enrollments are Stopped (their engine tasks go),
# - the rep's own open tasks on it are Canceled, because the runner never texts
#   a lead with an open rep task (deploy repo, Germán 2026-11-24) and the nudges
#   would otherwise wait forever behind an old "call back" to-do.
# Today's board card for the lead is Skipped (outcome Other, note "Moved to
# Follow-Up Nudges"); from the next morning an Active enrollment keeps it off
# the board. "Start later" (below) is the exception for leads with dated tasks.
# A seller reply pauses it (sequence-events webhook) and a status change out of
# Follow Up pauses it (sequence_status), like every other sequence. Booking a
# new task later only holds the texts until it is closed.

NUDGE_SEQUENCE = "Follow-Up Nudges"
LIVE = ("Active", "Paused")


def nudge_allowed(lead_status, allowed_statuses, enabled, converted, existing_status) -> bool:
	"""Pure: may this lead be moved into the nudges now?"""
	if not enabled or converted:
		return False
	if allowed_statuses and (lead_status or "") not in allowed_statuses:
		return False
	return existing_status not in LIVE


def _nudge_state(lead):
	seq = frappe.db.get_value("CRM Sequence", NUDGE_SEQUENCE, ["enabled", "lead_statuses"], as_dict=True)
	row = frappe.db.get_value("CRM Lead", lead, ["status", "converted"], as_dict=True)
	existing = frappe.db.get_value(
		"CRM Sequence Enrollment", {"lead": lead, "sequence": NUDGE_SEQUENCE}, ["name", "status"], as_dict=True
	)
	ok = bool(seq and row) and nudge_allowed(
		row.status,
		sb.parse_statuses(seq.lead_statuses),
		seq.enabled,
		row.converted,
		existing.status if existing else None,
	)
	return ok, existing


def _open_rep_tasks(lead) -> list:
	return frappe.get_all(
		"CRM Task",
		filters={
			"reference_doctype": "CRM Lead",
			"reference_docname": lead,
			# the runner's has_open_rep_task test, exactly
			"owner": ["!=", "Administrator"],
			"status": ["not in", list(sb.CLOSED)],
		},
		pluck="name",
	)


# Scheduled start (Exe/Dennis, 2026-11-30): a lead with a dated follow-up task
# isn't ready for texts now but shouldn't be forgotten after it either. "Start on <date>" enrolls it today with the first nudge on that date
# (the runner fires step 1 at next_run when next_run is set) and leaves the
# rep's tasks alone. A text that comes due while a rep task is still open is
# skipped by the runner, so the suggested date is after the last open task.
DEFAULT_DELAY_DAYS = 30
MAX_DELAY_DAYS = 366
START_HOUR = 10  # the drainer still moves it into the seller's texting hours


def suggest_start(today, task_dues=()) -> str:
	"""Pure: a month out, or the day after the last open task if that is later."""
	today = getdate(today)
	best = today + timedelta(days=DEFAULT_DELAY_DAYS)
	for due in task_dues or []:
		if due:
			best = max(best, getdate(due) + timedelta(days=1))
	return str(min(best, today + timedelta(days=MAX_DELAY_DAYS)))


def parse_start(start_on, today):
	"""Pure: None for "now", else the start date; throws on a past/far date."""
	if not start_on:
		return None
	day = getdate(start_on)
	today = getdate(today)
	if day <= today:
		return None
	if day > today + timedelta(days=MAX_DELAY_DAYS):
		frappe.throw("Pick a start date within a year.")
	return day


def _open_task_dues(lead) -> list:
	return frappe.get_all(
		"CRM Task",
		filters={
			"reference_doctype": "CRM Lead",
			"reference_docname": lead,
			"owner": ["!=", "Administrator"],
			"status": ["not in", list(sb.CLOSED)],
		},
		pluck="due_date",
	)


@frappe.whitelist()
def nudge_offer(lead):
	"""The card's "Move to Follow-Up Nudges" offer, or None when it doesn't apply."""
	frappe.has_permission("CRM Lead", "read", lead, throw=True)
	ok, _existing = _nudge_state(lead)
	if not ok:
		return None
	dues = _open_task_dues(lead)
	return {
		"sequence": NUDGE_SEQUENCE,
		"open_tasks": len(dues),
		"suggested_start": suggest_start(now_datetime(), dues),
		"lead_status": frappe.db.get_value("CRM Lead", lead, "status"),
	}


@frappe.whitelist(methods=["POST"])
def start_nudges(lead, start_on=None):
	"""Move a Follow Up lead into Follow-Up Nudges (see the note above), now or,
	with `start_on`, with the first text on that date."""
	_check(lead)
	ok, existing = _nudge_state(lead)
	if not ok:
		status = frappe.db.get_value("CRM Lead", lead, "status")
		frappe.throw("{0} can't start for this lead (status {1}).".format(NUDGE_SEQUENCE, status))
	user = frappe.session.user
	now = now_datetime()
	start_day = parse_start(start_on, now)
	for r in frappe.get_all(
		"CRM Sequence Enrollment",
		filters={"lead": lead, "status": ["in", list(LIVE)], "sequence": ["!=", NUDGE_SEQUENCE]},
		fields=["name", "sequence"],
	):
		frappe.db.set_value(
			"CRM Sequence Enrollment",
			r.name,
			{"status": "Stopped", "last_log": "{0} stopped: moved to {1} by {2}".format(now, NUDGE_SEQUENCE, user)},
		)
	sb.cancel_engine_tasks(lead)
	log = "{0} enrolled: moved by {1}".format(now, user)
	next_run = None
	if start_day:
		# the rep's own tasks stay: they are the dated contacts before the nudges
		next_run = datetime.combine(start_day, time(START_HOUR))
		log += "; first text {0}".format(start_day)
	else:
		tasks = _open_rep_tasks(lead)
		for name in tasks:
			frappe.db.set_value("CRM Task", name, "status", "Canceled")
		if tasks:
			log += "; canceled rep tasks " + ",".join(tasks)
	if existing:
		# one enrollment per lead and sequence: a Stopped/Completed run starts over
		frappe.db.set_value(
			"CRM Sequence Enrollment",
			existing.name,
			{"status": "Active", "current_step": 0, "next_run": next_run, "last_log": log},
		)
	else:
		frappe.get_doc(
			{
				"doctype": "CRM Sequence Enrollment",
				"lead": lead,
				"sequence": NUDGE_SEQUENCE,
				"status": "Active",
				"next_run": next_run,
				"last_log": log,
			}
		).insert(ignore_permissions=True)
	if not start_day:
		try:
			from crm.api.today_board import skip_for_sequence

			skip_for_sequence(lead)
		except Exception:
			# best effort; don't leave the failed save's red message on a move
			# that did happen
			frappe.log_error(frappe.get_traceback(), "start_nudges: today card skip failed")
			if getattr(frappe.local, "message_log", None):
				frappe.local.message_log = []
	return for_lead(lead)


def should_cancel_tasks(action, other_active, nxt) -> bool:
	"""Pure: cancel the engine's open tasks when nothing else is running — for a
	move, the sequence just entered doesn't count."""
	others = [s for s in other_active if not (action == "move_next" and s == nxt)]
	return not others
