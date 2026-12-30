"""Ask AI: the property pricer (comping skill) as a chat bubble on every CRM page.

The pricer runs on agentbox with Lance's pi setup, not here: OVH cannot reach
agentbox, so agentbox pulls. A request pushes a job onto a Redis list in this
site's redis-cache; `comping/crm_worker.py` (repo groundworkpro/comping-computers)
pops it over ssh, prices the house (~45 s) or answers a follow-up, and writes the
result to `crm:ai_pricer:job:<id>`. The bubble polls `get_job`.

Keys are unprefixed ("shared" in Frappe's terms) so the worker needs no site name:
  crm:ai_pricer:queue        job list (worker BLPOPs)
  crm:ai_pricer:job:<id>     {"status": queued|running|done|error, ...}
  crm:ai_pricer:worker_seen  heartbeat; missing = worker down, say so up front

Who sees it: site_config `ai_pricer_users` (list of logins). Default "*", every
logged-in user (Lance opened it to everyone 2026-10-26).

Transcript (Lance, 2026-10-27: "store both sides of the chat"): every rep message
and every AI reply is a row in **CRM AI Chat Message** (doctype made by the deploy
repo's `scripts/setup_ai_chat_log.py`), grouped by the bubble's `chat` id. The rep's
side is written in `ask`; the AI's side when `get_job` first sees the job finish
(`crm:ai_pricer:log:<id>` carries who/what until then, and deleting it is the
once-only claim). Until the doctype exists nothing is written, and a failed write
never breaks the chat.

Corrections (Exe, 2026-10-29): when the worker flags a follow-up as the rep
correcting the AI (`correction` in the result), the reply is also filed as a
suggested pricer fix in CRM AI Suggestion (crm/api/ai_suggestions.py).
"""

from __future__ import annotations

import html
import json
import re
import uuid

import frappe
from frappe import _

QUEUE = "crm:ai_pricer:queue"
JOB = "crm:ai_pricer:job:"
SEEN = "crm:ai_pricer:worker_seen"
LOG = "crm:ai_pricer:log:"
CHAT_DOCTYPE = "CRM AI Chat Message"
TTL = 86400
DEFAULT_USERS = ("*",)
MAX_QUESTION = 2000
MAX_NOTES = 6
MAX_PAGE = 4000
SETUP_KEY = "comp_steps_setup"     # team-wide: how each of the 13 steps runs (tool, note, setting)
TOOL_STEPS = tuple(range(1, 14))  # every step takes a tool (Exe, 2026-11-02); 6, 9, 12 default to Jev, the rest to code
JEV_STEPS = (6, 9, 12)
COMMENT_TITLE = "AI comping tool analysis"
MODE_TITLES = {"lead": "Ask AI: lead summary", "write": "Ask AI: draft message", "call": "Ask AI: call prep"}
RUN_SETUP_KEY = "ai_step_override:"  # + lead + ":" + user: a team member's step changes, used only on their runs of that lead
FACTS_KEY = "ai_subject_facts:"    # + lead: house facts a rep typed in when the steps flagged them (low confidence)
EXCLUDE_KEY = "ai_comp_exclude:"  # + lead: comps the team took out of this lead's 13-step runs [{address, why, by}]
MAX_EXCLUDE = 30
FACT_FIELDS = ("type", "sqft", "beds", "baths", "year_built", "lot_sqft")
HOME_TYPES = ("single_family", "townhouse", "condo", "multi_family", "manufactured", "land")
# Modes beyond pricing (Lance, 2026-12-08): the worker answers these from the lead's record (_lead_brief), no comps.
#   lead: where it stands and the next step · write: a text or email to the seller · call: prep for the next call
MODES = ("lead", "write", "call")
MAX_TEXTS = 15
LEAD_FIELDS = (
	"lead_name", "status", "source", "lead_owner", "property_address", "property_type", "bedrooms", "bathrooms",
	"square_footage", "year_built", "property_condition", "property_occupied_by", "asking_price", "arv", "acq_price",
	"reason_for_sell", "duration_to_sell", "listed_with_realtor", "first_call_motivated", "first_call_on_price",
	"best_call_time", "snooze_until", "lost_reason", "lost_notes", "lead_summary",
)


def _allowed(user=None) -> bool:
	user = user or frappe.session.user
	users = frappe.conf.get("ai_pricer_users") or DEFAULT_USERS
	if isinstance(users, str):
		users = [u.strip() for u in users.split(",")]
	return "*" in users or user in users


def _guard():
	if not _allowed():
		frappe.throw(_("Ask AI is not turned on for you yet."), frappe.PermissionError)


def _redis():
	"""Frappe's RedisWrapper prefixes keys in rpush/lpush; the worker reads raw keys."""
	import redis

	return frappe.cache(), redis.Redis


def _push(job: dict):
	r, base = _redis()
	base.set(r, JOB + job["id"], json.dumps({"status": "queued", "kind": job["kind"]}), ex=TTL)
	base.rpush(r, QUEUE, json.dumps(job))


def _read(job_id: str) -> dict | None:
	r, base = _redis()
	raw = base.get(r, JOB + job_id)
	return json.loads(raw) if raw else None


def _log_supported() -> bool:
	return bool(frappe.db.exists("DocType", CHAT_DOCTYPE))


def _clean_chat(chat) -> str:
	chat = str(chat or "")
	return chat if 8 <= len(chat) <= 40 and chat.replace("-", "").isalnum() else uuid.uuid4().hex


def _summary(answer: dict) -> str:
	"""One readable line for a price card; the full card is kept as JSON beside it."""
	money = lambda n: f"${round(n):,}" if isinstance(n, (int, float)) else "?"  # noqa: E731
	if "steps" in answer:
		comps = "; ".join(f"{c.get('address')} ({c.get('role')}) {money(c.get('adjusted'))}" for c in answer.get("comps_used") or [])
		return (
			f"Ran the 13 steps: ARV {money(answer.get('arv'))} ({money(answer.get('arv_low'))}-{money(answer.get('arv_high'))}), "
			f"{answer.get('confidence')} confidence, repairs ${(answer.get('repairs') or {}).get('per_sf')}/sf. Comps: {comps}"
		)
	offers = answer.get("offers") or {}
	comps = "; ".join(f"{c.get('address')} {money(c.get('price'))}" for c in answer.get("comps_used") or [])
	return (
		f"ARV {money(answer.get('arv'))} ({money(answer.get('arv_low'))}-{money(answer.get('arv_high'))}), "
		f"{answer.get('confidence')} confidence, repair tier {answer.get('repair_tier')}, "
		f"repairs {money(offers.get('repairs'))}, offer {money(offers.get('offer'))}. Comps: {comps}"
	)


def _write_log(row: dict):
	"""Insert one transcript row. Never raises: logging must not break the chat."""
	try:
		if not _log_supported():
			return
		doc = frappe.get_doc({"doctype": CHAT_DOCTYPE, **row})
		# `lead` is a Link to CRM Lead; an additional property's PROP- name is stored in it as-is.
		if _is_property(row.get("lead")):
			doc.flags.ignore_links = True
		doc.insert(ignore_permissions=True)
		frappe.db.commit()
	except Exception:
		frappe.log_error(title="Ask AI: chat log write failed")


def _log_reply(job_id: str, result: dict):
	"""Write the AI's side once, the first time a poll sees the job finished."""
	r, base = _redis()
	raw = base.get(r, LOG + job_id)
	if not raw or not base.delete(r, LOG + job_id):
		return
	meta = json.loads(raw)
	question = meta.pop("question", "")
	answer = result.get("answer") or result.get("decide")
	if result.get("answer") and result.get("decide"):
		# A price card from the 13 steps: keep the step cards too, or the comps page steps rail
		# has nothing to show for it (Exe, 2026-11-04).
		answer = {**result["answer"], "decide": result["decide"]}
	error = result.get("status") == "error"
	_write_log(
		{
			**meta,
			"role": "ai",
			"error": 1 if error else 0,
			"text": (result.get("error") if error else _summary(answer) if answer else result.get("text")) or "",
			"answer": json.dumps(answer) if answer else None,
		}
	)
	if not error and result.get("correction") and question:
		_file_correction(meta, question, str(result["correction"]), result.get("text") or "")


def _file_correction(meta: dict, question: str, lesson: str, reply: str):
	from crm.api import ai_suggestions

	address = ""
	try:
		address = _address(_doc(meta.get("lead")))
	except Exception:
		pass
	if ai_suggestions.record(
		"Chat", meta.get("user"), question, lead=meta.get("lead"), address=address, lesson=lesson,
		context=reply, chat=meta.get("chat"), job=meta.get("job"),
	):
		frappe.db.commit()


def _worker_up() -> bool:
	r, base = _redis()
	return bool(base.get(r, SEEN))


def _address(doc) -> str:
	from crm.api.comps import _full_address

	return _full_address(doc)


# ---- Subjects: a lead, or an additional property (CRM Property, PROP-) ----
# Dennis, 2026-11-05: "make it so the AI comp tool will work for second properties / additional
# properties in the lead". The worker prices by address, so a property is priced exactly like a
# lead; only the CRM side (permission, notes, comment) needs to know which it is.

def _is_property(name) -> bool:
	from crm.api.comps import SCRATCH_PREFIX

	return str(name or "").startswith(SCRATCH_PREFIX)


def _check(name: str, ptype: str = "read"):
	"""Lead: the lead's own permission. Property: the same sales-role check the properties pages use."""
	if not _is_property(name):
		frappe.has_permission("CRM Lead", ptype, name, throw=True)
		return
	from crm.api import comps

	comps._guard()
	if not frappe.db.exists(comps.SCRATCH_DOCTYPE, name):
		frappe.throw(_("Property {0} does not exist.").format(name), frappe.DoesNotExistError)


def _doc(name: str):
	from crm.api.comps import subject_doctype

	return frappe.get_doc(subject_doctype(name), name)


def _parent_lead(name: str) -> str:
	"""The lead a property belongs to ("" when unlinked); a lead is its own."""
	if not _is_property(name):
		return name
	from crm.api import properties

	return properties.linked_lead_and_street(name)[0]


def _houses(lead: str) -> list:
	"""The seller's lead first, then every property linked to it: what the bubble lets the rep switch between."""
	from crm.api import properties

	out = []
	if lead and frappe.db.exists("CRM Lead", lead):
		out.append({"name": lead, "address": _address(frappe.get_doc("CRM Lead", lead)), "kind": "lead"})
	if lead and properties._available() and properties._lead_supported():
		for n in frappe.get_all(properties.SCRATCH_DOCTYPE, filters={"lead": lead}, pluck="name", order_by="creation asc", limit=20):
			out.append({"name": n, "address": _address(frappe.get_doc(properties.SCRATCH_DOCTYPE, n)), "kind": "property"})
	return out


def _notes(lead: str) -> str:
	"""Recent notes on the lead, newest first, as plain text for the model. For a property, its seller's lead
	notes (that is where the reps write about the deal) after the property's own note."""
	pre = ""
	if _is_property(lead):
		doc = _doc(lead)
		pre = f"- This is an additional property of the seller ({_address(doc)}); notes below are the seller's lead notes.\n"
		if (doc.get("notes") or "").strip():
			pre += f"- Property note: {doc.notes.strip()[:600]}\n"
		lead = _parent_lead(lead)
		if not lead:
			return pre.strip()
	rows = frappe.get_all(
		"FCRM Note",
		filters={"reference_doctype": "CRM Lead", "reference_docname": lead},
		fields=["title", "content", "creation"],
		order_by="creation desc",
		limit=MAX_NOTES,
	)
	out = []
	for n in rows:
		text = frappe.utils.strip_html(n.get("content") or "").strip()
		if text:
			out.append(f"- {str(n.get('creation'))[:10]} {n.get('title') or ''}: {text[:600]}")
	return (pre + "\n".join(out)).strip()


def _lead_brief(lead: str) -> str:
	"""The lead's record as text for the non-pricing modes: its fields, notes, comments, open tasks, call summaries,
	recent texts and the last AI price. For a property, its seller's lead. Each part is best-effort."""
	name = _parent_lead(lead) if _is_property(lead) else lead
	parts = [f"Today: {frappe.utils.nowdate()}. Rep asking: {frappe.utils.get_fullname(frappe.session.user)}."]
	if name:
		doc = frappe.get_doc("CRM Lead", name)
		parts.append("\n".join(f"{f}: {str(doc.get(f)).strip()[:600]}" for f in LEAD_FIELDS if doc.get(f) not in (None, "", 0)))
		try:  # status, source, first-call answers, open tasks, comments, prior call summaries
			from crm.api.call_review_ai import _lead_context

			parts.append(_lead_context("CRM Lead", name))
		except Exception:
			pass
		try:
			texts = frappe.get_all("Quo Message", filters={"reference_doctype": "CRM Lead", "reference_docname": name},
			                       fields=["direction", "content", "message_date", "creation"], order_by="creation desc", limit=MAX_TEXTS)
			if texts:
				parts.append("Texts, oldest first:\n" + "\n".join(
					f"- {str(t.get('message_date') or t.get('creation'))[:16]} {'SELLER' if t.get('direction') == 'Incoming' else 'US'}: "
					f"{(t.get('content') or '').strip()[:400]}" for t in reversed(texts)))
		except Exception:
			pass
	try:
		if _log_supported():
			p = frappe.get_all(CHAT_DOCTYPE, filters={"lead": lead, "role": "ai", "kind": "price", "error": 0},
			                   fields=["text", "creation"], order_by="creation desc", limit=1)
			if p:
				parts.append(f"Last AI price ({str(p[0].creation)[:10]}): {p[0].text}")
	except Exception:
		pass
	notes = _notes(lead)
	if notes:
		parts.append("Notes, newest first:\n" + notes)
	return "\n\n".join(p for p in parts if p)


def clean_facts(facts) -> dict:
	"""The subject facts a rep may set: a known home type, or a positive number. Blank or junk is dropped."""
	if isinstance(facts, str):
		try:
			facts = json.loads(facts or "{}")
		except ValueError:
			facts = {}
	out = {}
	for k, v in (facts if isinstance(facts, dict) else {}).items():
		if k not in FACT_FIELDS or v in (None, ""):
			continue
		if k == "type":
			if v in HOME_TYPES:
				out[k] = v
			continue
		try:
			n = float(str(v).replace(",", ""))
		except ValueError:
			continue
		if 0 < n < 10_000_000:
			out[k] = n if k == "baths" else int(round(n))
	return out


def subject_facts(lead: str) -> dict:
	try:
		return clean_facts(frappe.db.get_default(FACTS_KEY + lead) or "{}")
	except Exception:
		return {}


def store_facts(lead: str, facts: dict) -> None:
	"""Write a lead's saved facts and drop the cached defaults again AFTER commit.

	Frappe clears the `defaults` cache inside the transaction, so on a busy site
	another request re-caches the old value before this commit lands and every
	read keeps the stale facts (a beds/baths edit that "saved" but never showed,
	CRM-LEAD-2026-02465, 2026-12-30)."""
	frappe.db.set_default(FACTS_KEY + lead, json.dumps(facts))
	after = getattr(frappe.db, "after_commit", None)
	if after is not None:
		after.add(lambda: frappe.cache.hdel("defaults", "__default"))


def save_facts(lead: str, facts) -> dict:
	"""Merge what the rep typed into the lead's saved facts; every later price / 13-steps run on it uses them."""
	new = clean_facts(facts)
	if not new:
		return subject_facts(lead)
	merged = {**subject_facts(lead), **new}
	store_facts(lead, merged)
	return merged


def build_job(kind: str, lead: str, address: str, question: str = "", history=None, context: str = "", page: str = "",
              facts=None) -> dict:
	if kind not in ("price", "ask", "decide", *MODES):
		frappe.throw(_("Unknown request {0}.").format(kind))
	if not address and kind not in MODES:
		frappe.throw(_("This lead has no property address to price."))
	question = (question or "").strip()[:MAX_QUESTION]
	if kind in ("ask", *MODES) and not question:
		frappe.throw(_("Type a question first."))
	hist = [
		{"role": "ai" if m.get("role") == "ai" else "user", "text": str(m.get("text") or "")[:1500]}
		for m in (history or [])[-12:]
		if isinstance(m, dict)
	]
	return {
		"id": uuid.uuid4().hex,
		"kind": kind,
		"lead": lead,
		"address": address,
		"question": question,
		"history": hist,
		"context": context,
		"page": str(page or "")[:MAX_PAGE],
		# price too: Ask AI prices with the 13 steps. A team member's own step changes on this lead ride on top of
		# the team setup for their runs only (Exe, 2026-11-04: suggestions never change the model in general).
		"setup": effective_setup(lead),
		"subject_facts": clean_facts(facts),
		"exclude": excluded_comps(lead),
		"user": frappe.session.user,
	}


def excluded_comps(lead: str) -> list:
	"""Comps the team took out of this lead's 13-step runs (a rep: "across Brookline Blvd")."""
	try:
		rows = json.loads(frappe.db.get_default(EXCLUDE_KEY + lead) or "[]")
	except Exception:
		return []
	return [r for r in rows if isinstance(r, dict) and str(r.get("address") or "").strip()][:MAX_EXCLUDE]


def _street_key(address) -> tuple:
	"""Same match as the worker's street_key: house number + street name word."""
	w = re.sub(r"[^a-z0-9 ]", " ", str(address or "").split(",")[0].lower()).split()
	name = [x for x in w[1:] if x not in ("n", "s", "e", "w", "ne", "nw", "se", "sw", "north", "south", "east", "west")] or w[1:]
	return (w[0], name[0]) if w and name else tuple(w[:1])


@frappe.whitelist(methods=["POST"])
def exclude_comp(lead: str, address: str, why: str = "", include=0, chat=None):
	"""Take a comp out of this lead's 13-step runs (include=1 puts it back). For everyone on the lead: whether a
	comp is across a road that matters is a fact about the house, not a rep's taste. Logged like a step change
	(chat line + CRM AI Suggestion on step 4), so the barrier can be taught to the steps."""
	_guard()
	_check(lead, "write")
	address = str(address or "").strip()[:200]
	why = str(why or "").strip()[:300]
	key = _street_key(address)
	if not key:
		frappe.throw(_("Which comp?"))
	include = str(include).lower() in ("1", "true")
	rows = excluded_comps(lead)
	had = [r for r in rows if _street_key(r["address"]) == key]
	rows = [r for r in rows if _street_key(r["address"]) != key]
	if not include:
		rows.append({"address": address, "why": why, "by": frappe.session.user})
	if include and not had:
		return {"exclude": rows, "lines": []}
	frappe.db.set_default(EXCLUDE_KEY + lead, json.dumps(rows[-MAX_EXCLUDE:]))
	line = log_change(lead, why or (_("put back") if include else _("taken out")), f"Step 4 comp {address}",
	                  "taken out" if include else "in the steps", "in the steps" if include else "taken out",
	                  step=4, reason_type="Chat", chat=chat, scope="This house only")["text"]
	frappe.db.commit()
	return {"exclude": rows, "lines": [line]}


@frappe.whitelist()
def status():
	"""Whether to draw the bubble, and whether the pricer is up right now."""
	if not _allowed():
		return {"enabled": False}
	return {"enabled": True, "online": _worker_up()}


@frappe.whitelist()
def lead_info(lead: str):
	"""Address and name for the bubble's house chip. `lead` may be a lead or an additional property (PROP-);
	`houses` is the seller's lead and all its linked properties, so the rep can price any of them."""
	_guard()
	_check(lead)
	doc = _doc(lead)
	prop = _is_property(lead)
	parent = _parent_lead(lead)
	try:
		houses = _houses(parent) if parent else []
	except Exception:
		houses = []
	if not any(h["name"] == doc.name for h in houses):
		houses.append({"name": doc.name, "address": _address(doc), "kind": "property" if prop else "lead"})
	return {
		"name": doc.name,
		"address": _address(doc),
		"title": doc.name if prop else (doc.get("lead_name") or doc.name),
		"kind": "property" if prop else "lead",
		"lead": parent or None,
		"houses": houses if len(houses) > 1 else [],
	}


@frappe.whitelist(methods=["POST"])
def ask(lead: str, kind: str = "price", question: str = "", history=None, chat=None, page: str = "", facts=None):
	"""facts: house facts the rep fixed on a low-confidence card; saved on the lead and used from then on."""
	_guard()
	_check(lead)
	if isinstance(history, str):
		history = json.loads(history or "[]")
	if not _worker_up():
		frappe.throw(_("The pricer is offline right now (agentbox worker not running). Try again in a minute."))
	doc = _doc(lead)
	if facts:
		_check(lead, "write")
	saved = save_facts(lead, facts) if facts else subject_facts(lead)
	context = _notes(lead) if kind == "ask" else _lead_brief(lead) if kind in MODES else ""
	job = build_job(kind, lead, _address(doc), question, history, context, page, saved)
	_push(job)
	meta = {"chat": _clean_chat(chat), "lead": lead, "user": job["user"], "kind": kind, "job": job["id"]}
	if _log_supported():
		r, base = _redis()
		base.set(r, LOG + job["id"], json.dumps({**meta, "question": job["question"]}), ex=TTL)
		_write_log({**meta, "role": "user", "text": job["question"] or ("Run the 13 steps" if kind == "decide" else "Price this house")})
	return {"job": job["id"], "chat": meta["chat"]}


def _history_row(row) -> dict:
	"""A transcript row as the bubble draws it (price cards come back as their JSON)."""
	out = {"role": row.role, "text": row.text or "", "job": row.job, "kind": row.kind}
	if row.error:
		out["error"] = True
	elif row.role == "ai" and row.answer:
		try:
			a = json.loads(row.answer)
		except ValueError:
			return out
		if row.kind == "decide":
			out["decide"] = a
		else:
			if isinstance(a, dict) and isinstance(a.get("decide"), dict):
				out["steps_run"] = a.pop("decide")  # the price card's 13 steps, for the comps page rail
			out["result"] = a
	return out


@frappe.whitelist()
def chat_history(lead: str):
	"""The rep's latest Ask AI chat on this lead, so reopening the bubble picks it back up.

	Only the caller's own chats (Exe, 2026-10-27: "when we open the Ask AI chat, we can
	see the previous messages"). `pending` is the job of a question still waiting for
	its reply (asked, then the tab was reloaded), so the bubble can resume polling it.
	"""
	_guard()
	_check(lead)
	empty = {"chat": None, "messages": [], "pending": None}
	if not _log_supported():
		return empty
	user = frappe.session.user
	last = frappe.get_all(
		CHAT_DOCTYPE,
		filters={"lead": lead, "user": user, "chat": ["not like", "avmtrain%"]},  # AVM training runs live on their page
		fields=["chat"],
		order_by="creation desc",
		limit=1,
	)
	if not last:
		return empty
	chat = last[0].chat
	rows = frappe.get_all(
		CHAT_DOCTYPE,
		filters={"lead": lead, "user": user, "chat": chat},
		fields=["role", "kind", "job", "text", "answer", "error", "creation"],
		order_by="creation asc",
		limit=200,
	)
	replied = {r.job for r in rows if r.role == "ai"}
	pending = next((r.job for r in reversed(rows) if r.role == "user" and r.job and r.job not in replied), None)
	if pending and not _read(pending):
		pending = None
	return {"chat": chat, "messages": [_history_row(r) for r in rows], "pending": pending}


AI_COMP_KEYS = (
	"address", "price", "adjusted", "role", "why", "lat", "lng", "sqft", "date", "dist_mi", "condition",
	"beds", "baths", "year_built", "kind", "adjustments",
)


def _run_comps(answer: dict) -> dict:
	"""An Ask AI run (price card or 13-step run) as the comps page's "Ask AI's comps" list.

	A price card from the 13 steps carries the steps' own comps under `decide` (role, adjusted
	price, lat/lng, so the page can pin comps that are not on its board); an older one-shot card
	has only address, price and why."""
	d = answer.get("decide") if isinstance(answer.get("decide"), dict) else answer
	comps = d.get("comps_used") or answer.get("comps_used") or []
	why = {c.get("address"): c.get("why") for c in answer.get("comps_used") or [] if isinstance(c, dict)}
	# The steps' comps carry no lat/lng; their trace rows do (used comps sort first).
	point = {r.get("address"): r for r in d.get("rows") or [] if isinstance(r, dict) and r.get("lat") is not None}
	out = []
	for c in comps:
		if not isinstance(c, dict) or not c.get("address"):
			continue
		row = {k: c.get(k) for k in AI_COMP_KEYS if c.get(k) not in (None, "")}
		if not row.get("why") and why.get(c["address"]):
			row["why"] = why[c["address"]]
		# The trace row has the facts the comps list leaves out (beds, baths, year,
		# lat/lng), so a comp that is not on the rep's board can still be shown in full.
		for k, v in (point.get(c["address"]) or {}).items():
			if k in AI_COMP_KEYS and k not in ("why", "role") and row.get(k) in (None, "", []) and v not in (None, "", []):
				row[k] = v
		out.append(row)
	return {
		"arv": d.get("arv") or answer.get("arv"),
		"arv_low": d.get("arv_low") or answer.get("arv_low"),
		"arv_high": d.get("arv_high") or answer.get("arv_high"),
		"confidence": d.get("confidence") or answer.get("confidence"),
		"comps": out,
	}


@frappe.whitelist()
def ai_comps(lead: str, job: str | None = None):
	"""Ask AI's comps for this lead, shown on the comps page apart from the rep's own picks.

	Exe, 2026-11-05: "I want Ask AI's comps to show up on the comp list where the reps comps are
	but have them separate ... so they can compare whether they have the same ones or different
	ones and they can actually find them on the map." `job` (the page opened from an Ask AI card,
	`?ai=<job>`) is read from Redis; otherwise the latest finished run on the lead by anyone
	(price card or "Run the 13 steps"; AVM training runs excluded). None when there is no run."""
	_guard()
	_check(lead)
	return latest_run(lead, job)


def latest_run(lead: str, job: str | None = None):
	"""`ai_comps` without the permission checks, for callers that already made them
	(the comps board pins these comps onto itself)."""
	if job:
		_check_job_id(job)
		r = _read(job) or {}
		answer = r.get("answer") or r.get("decide")
		if r.get("status") == "done" and isinstance(answer, dict):
			if r.get("answer") and isinstance(r.get("decide"), dict):
				answer = {**r["answer"], "decide": r["decide"]}
			if answer.get("arv"):
				return {**_run_comps(answer), "job": job, "user": None, "when": None, "kind": "price" if r.get("answer") else "decide"}
	if not _log_supported():
		return None
	rows = frappe.get_all(
		CHAT_DOCTYPE,
		filters={"lead": lead, "role": "ai", "error": 0, "kind": ["in", ["price", "decide"]],
		         "answer": ["is", "set"], "chat": ["not like", "avmtrain%"]},
		fields=["job", "kind", "user", "answer", "creation"],
		order_by="creation desc",
		limit=5,
	)
	for row in rows:
		try:
			answer = json.loads(row.answer)
		except (TypeError, ValueError):
			continue
		if isinstance(answer, dict) and answer.get("arv"):
			name = frappe.db.get_value("User", row.user, "full_name") if row.user else None
			return {**_run_comps(answer), "job": row.job, "user": name or row.user, "when": str(row.creation), "kind": row.kind}
	return None


def _check_job_id(job):
	if not job or len(job) != 32 or not job.isalnum():
		frappe.throw(_("Bad job id."))


def _money(n) -> str:
	return f"${round(n):,}" if isinstance(n, (int, float)) else "?"


def _para(text: str) -> str:
	return "<p>" + html.escape(str(text)).replace("\n", "<br>") + "</p>"


def comment_html(answer: dict | None, text: str = "", question: str = "", for_house: str = "", kind: str = "") -> str:
	"""The AI's reply as a timeline comment: a price card in full, or the reply text.

	Wrapped in `data-ai-comping` so the timeline can tag it "AI comping tool"
	(CommentArea.vue); the bold title says the same where the tag is not drawn.
	"""
	out = ['<div data-ai-comping="1">', f"<p><b>{MODE_TITLES.get(kind, COMMENT_TITLE)}</b></p>"]
	if for_house:
		out.append("<p><b>For " + html.escape(for_house[:200]) + "</b></p>")
	if question and question != "Price this house":
		out.append("<p><i>Asked: " + html.escape(question[:500]) + "</i></p>")
	if answer:
		conf = {"high": "high", "med": "medium", "low": "low"}.get(answer.get("confidence"), answer.get("confidence") or "?")
		out.append(
			f"<p><b>ARV {_money(answer.get('arv'))}</b> (range {_money(answer.get('arv_low'))}–"
			f"{_money(answer.get('arv_high'))}), {html.escape(str(conf))} confidence</p>"
		)
		if answer.get("subject_note"):
			out.append(_para(answer["subject_note"]))
		comps = answer.get("comps_used") or []
		if comps:
			items = "".join(
				f"<li>{html.escape(str(c.get('address') or ''))} {_money(c.get('price'))}"
				+ (f" — {html.escape(str(c.get('why')))}" if c.get("why") else "")
				+ "</li>"
				for c in comps
			)
			out.append(f"<p>Comps used:</p><ul>{items}</ul>")
		offers = answer.get("offers") or {}
		if offers:
			pick = {"classic": "Classic 70%", "two_x": "2× repairs"}.get(offers.get("recommend"))
			out.append(
				f"<p>Offers: Classic 70% {_money(offers.get('classic'))} · 2× repairs {_money(offers.get('two_x'))}"
				+ (f" · use {pick}" if pick else "")
				+ f"<br>Repairs {_money(offers.get('repairs'))} (tier {html.escape(str(answer.get('repair_tier') or '?'))}), "
				f"fee {_money(offers.get('fee'))}</p>"
			)
		why = [w.get("text") for w in answer.get("low_why") or [] if isinstance(w, dict) and w.get("text")]
		if why:
			out.append("<p>Why low confidence:</p><ul>" + "".join(f"<li>{html.escape(str(w))}</li>" for w in why) + "</ul>")
		elif answer.get("would_change_it"):
			out.append(_para("Would change it: " + str(answer["would_change_it"])))
	else:
		out.append(_para(text))
	out.append("</div>")
	return "".join(out)


def _reply_for(lead: str, job: str):
	"""(answer, text, question) for a finished job: transcript first, Redis as fallback."""
	question = ""
	if _log_supported():
		rows = frappe.get_all(
			CHAT_DOCTYPE,
			filters={"lead": lead, "job": job},
			fields=["role", "kind", "text", "answer", "error"],
			order_by="creation asc",
			limit=4,
		)
		question = next((r.text or "" for r in rows if r.role == "user"), "")
		ai = next((r for r in rows if r.role == "ai" and not r.error), None)
		if ai:
			try:
				return (json.loads(ai.answer) if ai.answer else None), ai.text or "", question, ai.kind or ""
			except ValueError:
				return None, ai.text or "", question, ai.kind or ""
	result = _read(job) or {}
	if result.get("status") == "done" and (result.get("answer") or result.get("text")):
		return result.get("answer"), result.get("text") or "", question, result.get("kind") or ""
	frappe.throw(_("That AI reply is not available any more. Ask again, then save it."))


@frappe.whitelist(methods=["POST"])
def save_comment(lead: str, job: str):
	"""Post one AI reply on the lead's timeline as a Comment (Dennis, 2026-10-27:
	"a button that saves the AI analysis as a comment in the CRM").

	The content is rebuilt here from the stored reply, not taken from the browser,
	so the comment is exactly what the AI said.
	"""
	_guard()
	_check_job_id(job)
	_check(lead)
	answer, text, question, kind = _reply_for(lead, job)
	for_house = ""
	# An additional property's analysis goes on its seller's lead (where the reps work the deal, like a
	# property's saved calc does), saying which house it is for; an unlinked property keeps it itself.
	ref_dt, ref = "CRM Lead", lead
	if _is_property(lead):
		from crm.api import properties

		parent, street = properties.linked_lead_and_street(lead)
		ref_dt, ref = ("CRM Lead", parent) if parent else (properties.SCRATCH_DOCTYPE, lead)
		for_house = f"{street or lead} ({lead})"
	doc = frappe.get_doc(
		{
			"doctype": "Comment",
			"comment_type": "Comment",
			"reference_doctype": ref_dt,
			"reference_name": ref,
			"content": comment_html(answer, text, question, for_house, kind),
			"comment_email": frappe.session.user,
			"comment_by": frappe.session.user,
		}
	)
	doc.insert(ignore_permissions=True)
	return {"comment": getattr(doc, "name", None), "on": ref if ref_dt == "CRM Lead" else None}


def step_setup_dict() -> dict:
	try:
		d = json.loads(frappe.db.get_default(SETUP_KEY) or "{}")
	except ValueError:
		d = {}
	return d if isinstance(d, dict) else {}


def _run_key(lead: str, user: str | None = None) -> str:
	return f"{RUN_SETUP_KEY}{lead}:{user or frappe.session.user}"


def run_setup(lead: str | None, user: str | None = None) -> dict:
	"""This user's step changes for this lead only (never the team's)."""
	if not lead:
		return {}
	try:
		d = json.loads(frappe.db.get_default(_run_key(lead, user)) or "{}")
	except ValueError:
		d = {}
	return d if isinstance(d, dict) else {}


def effective_setup(lead: str | None, user: str | None = None) -> dict:
	"""The team setup with this user's own changes for this lead on top: what their runs of it use."""
	team, mine = step_setup_dict(), run_setup(lead, user)
	return {**team, **{k: {**(team.get(k) or {}), **v} for k, v in mine.items() if isinstance(v, dict)}}


@frappe.whitelist()
def step_setup(lead: str | None = None, detail=0):
	"""How each step runs now, for the rail's step cards: {"12": {"tool": "jev", "note": "..."}, "5": {...}}.

	With `lead` it is what this user's runs of that lead use. With `detail`, {setup, team, mine, team_wide}:
	`mine` are the steps this user changed for this lead only, `team_wide` whether their changes reach the team."""
	from crm.api import ai_suggestions

	_guard()
	if lead:
		_check(lead)
	setup = effective_setup(lead)
	if not int(detail or 0):
		return setup
	return {"setup": setup, "team": step_setup_dict(), "mine": sorted(run_setup(lead), key=int),
	        "team_wide": ai_suggestions.is_reviewer()}


@frappe.whitelist(methods=["POST"])
def clear_run_setup(lead: str):
	"""Drop this user's own step changes on this lead: their next run uses the team setup again."""
	_guard()
	_check(lead)
	frappe.db.set_default(_run_key(lead), "{}")
	frappe.db.commit()
	return step_setup(lead, detail=1)


def _tool_ok(t: str) -> bool:
	return t in ("jev", "code") or (t.startswith("model:") and 6 < len(t) <= 120 and " " not in t)


def default_tool(n: int) -> str:
	return "jev" if n in JEV_STEPS else "code"


def _describe(n: int, key: str, v) -> str:
	if key == "tool":
		return {"jev": "Jev", "code": "Rule (code)"}.get(v or default_tool(n), str(v).split(":", 1)[-1])
	if key == "size_band":
		return f"+-{float(v or 0.30):.0%}"
	if key == "max_mi":
		return f"{float(v or 2):g} mi"
	return v or ""


@frappe.whitelist(methods=["POST"])
def save_step(n, reason: str, tool=None, note=None, size_band=None, max_mi=None, reason_type="", lead=None, chat=None):
	"""Change how one of the 13 steps runs. Needs a reason; each change is logged on the lead (chat + Changes tab)
	and filed as a suggestion for the pricer's owner.

	Only the owner (ai_suggestions.is_reviewer) changes the team setup. Anyone else's change is a suggestion: it
	applies to their own runs of this lead only (Exe, 2026-11-04: "they will not change how the model operates in
	general ... it's okay for the model to follow the suggestion for that particular case")."""
	from crm.api import ai_suggestions

	_guard()
	n = int(n)
	reason = (reason or "").strip()[:MAX_QUESTION]
	if not reason:
		frappe.throw(_("Say why you changed the step."))
	team_wide = ai_suggestions.is_reviewer()
	if not team_wide:
		if not lead:
			frappe.throw(_("Step changes are made on a lead's comps page."))
		_check(lead)
	setup = step_setup_dict() if team_wide else effective_setup(lead)
	cur = dict(setup.get(str(n)) or {})
	new = {}
	if tool is not None:
		if n not in TOOL_STEPS or not _tool_ok(tool):
			frappe.throw(_("Step {0} cannot use {1}.").format(n, tool))
		new["tool"] = tool
	if note is not None:
		if n not in TOOL_STEPS:
			frappe.throw(_("Steps are 1 to 13."))
		new["note"] = str(note).strip()[:500]
	if size_band is not None:
		if n != 5 or not 0.05 <= float(size_band) <= 1:
			frappe.throw(_("Size band is step 5, between 5% and 100%."))
		new["size_band"] = round(float(size_band), 2)
	if max_mi is not None:
		if n != 7 or not 0.25 <= float(max_mi) <= 5:
			frappe.throw(_("Radius is step 7, between 0.25 and 5 miles."))
		new["max_mi"] = round(float(max_mi), 2)
	default = {"tool": default_tool(n), "note": "", "size_band": 0.3, "max_mi": 2.0}
	changed = {k: v for k, v in new.items() if cur.get(k, default[k]) != v}
	if not changed:
		return {"setup": setup, "lines": [], "team_wide": team_wide}
	if team_wide:
		setup[str(n)] = {**cur, **changed}
		frappe.db.set_default(SETUP_KEY, json.dumps(setup))
	else:
		mine = run_setup(lead)
		mine[str(n)] = {**(mine.get(str(n)) or {}), **changed}
		frappe.db.set_default(_run_key(lead), json.dumps(mine))
		setup = effective_setup(lead)
	lines = []
	label = {"tool": "tool", "note": "team rule" if team_wide else "rule", "size_band": "size band", "max_mi": "radius"}
	for k, v in changed.items():
		what = f"Step {n} {label[k]}"
		if lead:
			lines.append(log_change(lead, reason, what, _describe(n, k, cur.get(k)), _describe(n, k, v), step=n,
			                        reason_type=reason_type, chat=chat,
			                        scope="Teach the agent" if team_wide else "This house only")["text"])
	frappe.db.commit()
	return {"setup": setup, "lines": lines, "team_wide": team_wide}


CHANGE_KEYS = ("step", "changed", "old_value", "new_value", "reason_type", "scope")


@frappe.whitelist(methods=["POST"])
def log_change(lead: str, reason: str, changed: str, old_value="", new_value="", step=None, reason_type="",
               scope="Teach the agent", chat=None, job=None):
	"""A rep overrode a value the 13 steps filled on the comps page. The reason is required; the change goes in the
	lead's chat (so the agent and the team see it) and in CRM AI Suggestion (so it can be reviewed and taught)."""
	from crm.api import ai_suggestions

	_guard()
	_check(lead)
	reason = (reason or "").strip()[:MAX_QUESTION]
	if not reason:
		frappe.throw(_("Say why you changed it."))
	change = {"step": step, "changed": changed, "old_value": old_value, "new_value": new_value,
	          "reason_type": reason_type, "scope": scope}
	line = f"Changed {changed}: {old_value or '(empty)'} -> {new_value or '(empty)'}. Why: {reason_type + ': ' if reason_type else ''}{reason}"
	user = frappe.session.user
	_write_log({"chat": _clean_chat(chat), "lead": lead, "user": user, "kind": "change", "job": job, "role": "user", "text": line})
	name = ai_suggestions.record(
		"Comps page", user, reason, lead=lead, address=_address(_doc(lead)),
		lesson=f"Step {step}: {line}" if step else line, chat=chat, job=job, change=change,
	)
	if name:
		frappe.db.commit()
	return {"ok": bool(name), "name": name if isinstance(name, str) else None, "text": line}


@frappe.whitelist()
def changes(lead: str):
	"""Every comps page change on this lead, newest first: who, what, from, to, why."""
	from crm.api import ai_suggestions

	_guard()
	_check(lead)
	if not ai_suggestions.supported():
		return []
	return frappe.get_all(
		ai_suggestions.DOCTYPE,
		filters={"lead": lead, "source": "Comps page"},
		fields=["name", "creation", "user", "status", "correction", *CHANGE_KEYS],
		order_by="creation desc",
		limit=100,
		ignore_permissions=True,
	)


@frappe.whitelist()
def get_job(job: str):
	_guard()
	_check_job_id(job)
	result = _read(job) or {"status": "error", "error": "This request expired. Ask again."}
	if result.get("status") in ("done", "error"):
		_log_reply(job, result)
	return result
