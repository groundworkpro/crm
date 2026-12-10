"""Real-estate agent leads (Knock's "Agent outreach" campaign), kept apart from
the seller pipeline. Exe, 2026-12-10.

Knock texts agents so they bring us houses. Their CRM leads carry two custom
fields (ops: frappe-crm-deploy scripts/setup_agent_fields.py):

* `is_agent` (hidden Check): set by Knock's sync. An agent is out of the team's
  Leads list, kanban and counts (`apply_agent_visibility`, next to the parked
  import exclusion), out of the leads dashboard, and never auto-enrolled in a
  seller sequence. The "Agents" views filter on it and so see them.
* `agent_tier` (Select): where the agent stands. Tier 1 means they sent a
  house: it puts them on the owner's Today board (daily_standup._classify)
  until Exe reviews it. Tier 2 / 3 are the AI's check-in cadence (2 weeks /
  about a month); Not interested ends it. Both Knock's AI and Exe set it: a
  change made here is sent to Knock (`on_lead_update`), which books the AI's
  next check-in and gives the thread back to it; Knock's own changes come in
  through crm.api.knock.sync and are not echoed back.
"""
import json

import frappe

LEAD = "CRM Lead"
AGENT = "is_agent"
TIER = "agent_tier"

# Matt Beard's No Fluff tiers (Exe, 2026-12-10, "Match Matt"):
#   1  working a deal with us now, or has done one — manual, daily to weekly,
#      stays Tier 1 for good
#   2  sent an address that didn't work, or "check back in a couple of weeks"
#      — the AI checks in every 2 to 3 weeks
#   3  talked, nothing now, OK to follow up — the AI texts monthly
TIER_1 = "Tier 1 · Working a deal"
TIER_2 = "Tier 2 · Every 2–3 weeks"
TIER_3 = "Tier 3 · Monthly"
NOT_INTERESTED = "Not interested"
TIERS = (TIER_1, TIER_2, TIER_3, NOT_INTERESTED)
#: The first labels (live for an hour on 2026-12-10), still accepted from Knock.
OLD_LABELS = {
	"Tier 1 · Sent a house": TIER_1,
	"Tier 2 · Check back soon": TIER_2,
	"Tier 3 · Keep in touch": TIER_3,
}
#: Matt calls a Tier 1 agent "daily to weekly": a card once they've gone a
#: week without contact (an active deal has its own task cards).
TIER_1_EVERY_DAYS = 7
#: Knock's short codes for each label (POST /api/leads/<id>/agent-tier).
KNOCK_CODE = {TIER_1: "1", TIER_2: "2", TIER_3: "3", NOT_INTERESTED: "no"}

KNOCK_BASE = "https://knock.groundworkpro.com"


def has_fields() -> bool:
	return bool(frappe.db.has_column(LEAD, AGENT))


def is_tier_1(tier) -> bool:
	return (tier or "") == TIER_1


def apply_agent_visibility(doctype: str, filters: dict):
	"""Keep agents out of the team's Leads list, kanban and counts.

	Called from crm.api.doc.get_data on the merged filters, like
	lead_import.apply_import_visibility. A query that filters on either agent
	field (the Agents views) opts out and sees them."""
	if doctype != LEAD or not isinstance(filters, dict):
		return
	if AGENT in filters or TIER in filters:
		return
	if not has_fields():
		return
	filters[AGENT] = ["!=", 1]


def not_agent(query, Lead):
	"""The same exclusion for a frappe.qb query (NULL-safe)."""
	if not has_fields():
		return query
	return query.where(Lead.is_agent.isnull() | (Lead.is_agent != 1))


def agent_card(tier, ago, days_since=None):
	"""Today board verdict for an agent: (phase, calls, due, reason). Only
	Tier 1 (working a deal with us) is Exe's own follow-up, at least weekly:
	a card once `days_since` last contact (None = never) reaches a week.
	Everyone else is the AI's to check in with, so no "no next step" nudge."""
	if is_tier_1(tier):
		if days_since is None or days_since >= TIER_1_EVERY_DAYS:
			return ("agent", 1, True, f"Agent · Tier 1 · {ago}")
		return ("agent_quiet", 0, False, f"Agent · Tier 1 · {ago}")
	return ("agent_quiet", 0, False, f"Agent · {tier or 'no tier'}")


def is_handoff_title(title) -> bool:
	"""crm.api.knock.handoff_task's titles: "Call Jim · Knock handoff" /
	"Call Jim · asked for this time"."""
	t = title or ""
	return t.startswith("Call ") and (t.endswith("· Knock handoff") or t.endswith("· asked for this time"))


def close_handoff_tasks(lead) -> int:
	"""Exe moved the agent out of Tier 1 (a house that didn't work): Knock's open handoff calls on the
	agent are done. Left open they'd keep the agent on Today and, through
	crm.api.knock.worked, stop the AI's check-ins."""
	n = 0
	for t in frappe.get_all(
		"CRM Task",
		filters={
			"reference_doctype": LEAD,
			"reference_docname": lead,
			"status": ["not in", ("Done", "Canceled")],
		},
		fields=["name", "title"],
	):
		if is_handoff_title(t.title):
			frappe.db.set_value("CRM Task", t.name, "status", "Done")
			n += 1
	return n


def handed_back(tier) -> bool:
	"""Tier 2 / 3: the AI's to check in with."""
	return tier in (TIER_2, TIER_3)


# ── CRM → Knock ──────────────────────────────────────────────────────────────


def on_lead_update(doc, method=None):
	"""Exe changed an agent's tier in the CRM: close Knock's handoff calls once
	the house is reviewed, and tell Knock after commit. Knock's own changes
	arrive by db_set (crm.api.knock.sync), which runs no hooks, so they are
	not sent back."""
	if not doc.get(AGENT) or not doc.has_value_changed(TIER) or doc.get(TIER) not in KNOCK_CODE:
		return
	if not is_tier_1(doc.get(TIER)):
		close_handoff_tasks(doc.name)
	frappe.enqueue(
		"crm.api.agents.push_tier",
		queue="short",
		enqueue_after_commit=True,
		lead=doc.name,
		tier=doc.get(TIER),
		who=frappe.session.user,
	)


def knock_id(lead):
	"""The Knock thread id for this lead, from crm.api.knock's anchor comment."""
	for c in frappe.get_all(
		"Comment",
		filters={
			"reference_doctype": LEAD,
			"reference_name": lead,
			"comment_type": "Info",
			"content": ["like", '%"knock_id"%'],
		},
		fields=["content"],
		order_by="creation desc",
		limit_page_length=5,
	):
		try:
			kid = json.loads(c.content).get("knock_id")
		except (TypeError, ValueError):
			continue
		if kid:
			return kid
	return None


def push_tier(lead, tier, who=None):
	"""POST the tier to Knock. Needs site_config `knock_api_token` (Knock's
	KNOCK_API_TOKEN); without it the tier still works inside the CRM."""
	import requests

	token = (frappe.conf.get("knock_api_token") or "").strip()
	if not token:
		frappe.log_error(f"{lead}: no knock_api_token in site_config", "agents: tier not sent to Knock")
		return {"ok": False, "reason": "no token"}
	kid = knock_id(lead)
	if not kid:
		frappe.log_error(f"{lead}: no Knock thread linked", "agents: tier not sent to Knock")
		return {"ok": False, "reason": "no knock thread"}
	teammate = ""
	if who:
		teammate = frappe.db.get_value("User", who, "first_name") or ""
	base = (frappe.conf.get("knock_base_url") or KNOCK_BASE).rstrip("/")
	url = f"{base}/api/leads/{requests.utils.quote(kid, safe='')}/agent-tier"

	def post(as_):
		return requests.post(
			url,
			params={"as": as_} if as_ else None,
			headers={"Authorization": f"Bearer {token}"},
			json={"tier": KNOCK_CODE[tier]},
			timeout=15,
		)

	r = post(teammate)
	if r.status_code == 400 and teammate:
		r = post("")  # not on Knock's roster: Knock's default teammate
	if r.status_code >= 300:
		frappe.log_error(f"{lead} → {kid}: {r.status_code} {r.text[:500]}", "agents: Knock refused the tier")
		return {"ok": False, "status": r.status_code}
	return {"ok": True}
