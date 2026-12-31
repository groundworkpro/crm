"""One-way, idempotent Knock text mirror. This endpoint never sends a text.

POST crm.api.knock.sync(payload). Knock (knock.groundworkpro.com) texts sellers
from its own numbers; this files every one of those texts on the CRM lead as a
**Quo Message**, the doctype the lead's Text Messages tab, the kanban contact
counts and the Today board's "last contact" already read. Knock rows are told
apart by `knock_url` (the link back to the Knock conversation) and `id`
("knock-text-…", never a Quo id).

* One row per Knock text, named deterministically, so a retry adds nothing.
* Sender: a teammate's text is `activity_source` Manual + `sent_by` them; the
  AI's is Sequence (automated, so team activity counts only human texts).
* The CRM owner follows Knock only when Knock sends one (a person has the
  thread). Nothing else on the lead changes: no status, notes or `_assign`.
* An AI handoff (`handoff`: at, call_at, why) puts the seller on the new
  owner's Today board: a parked import lead is unhidden and one CRM Task
  "Call <first>" is booked for the owner, due when the seller asked to be
  called (else now). `handoff_at` on the anchor keeps it to one per handoff.
  A lead closed out as Lost/Won (e.g. "Dead Lead") goes back to Follow Up:
  the board never shows closed leads, so the call would be invisible.
* A CRM lead is created only when Knock says `create` (an explicit "Send to
  CRM"). Otherwise the thread must already be a CRM lead, or it's refused.
* Serialized per Knock thread; Knock's global revision rejects older snapshots.
  A private Info Comment anchors the thread to its lead.
"""
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import json
import re
from zoneinfo import ZoneInfo

import frappe

from crm.api import agents
from crm.api.agents import TIERS

MESSAGE = "Quo Message"


@dataclass(frozen=True)
class Text:
	id: str
	body: str
	speaker: str
	received: bool
	unix: int
	at: str
	failed: bool = False
	sender_email: str = ""
	automated: bool = False


@dataclass(frozen=True)
class Handoff:
	"""Knock's AI handed the thread to a person. `at` (unix) names this
	handoff, so a retry or a later snapshot never books a second call;
	`call_at` (unix, 0 = none) is the time the seller asked to be called."""
	at: int
	call_at: int = 0
	why: str = ""


@dataclass(frozen=True)
class Thread:
	id: str
	revision: int
	phone: str
	owner: str
	crm_id: str
	first: str
	last: str
	address: str
	city: str
	state: str
	zip: str
	texts: tuple[Text, ...]
	create: bool = False
	knock_url: str = ""
	line: str = ""
	handoff: Handoff | None = None
	# A real-estate agent (Knock's agent outreach) and their tier label, one of
	# crm.api.agents.TIERS or "" (none yet). See crm/api/agents.py.
	is_agent: bool = False
	agent_tier: str = ""


def stable_name(kind, thread, message=""):
	return "knock-" + kind + "-" + sha256((thread + "\0" + message).encode()).hexdigest()[:40]


def phone_digits(value):
	digits = re.sub(r"\D", "", str(value or ""))
	return digits[-10:] if len(digits) == 10 or (len(digits) == 11 and digits.startswith("1")) else ""


def parse_payload(payload):
	p = json.loads(payload) if isinstance(payload, str) else payload
	if not isinstance(p, dict):
		raise ValueError("Expected a Knock thread object")

	def string(key, default=""):
		v = p.get(key, default)
		if not isinstance(v, str):
			raise ValueError(f"{key} must be text")
		return v.strip()

	def flag(obj, key):
		v = obj.get(key, False)
		if not isinstance(v, bool):
			raise ValueError(f"{key} must be true or false")
		return v

	revision = p.get("revision")
	if isinstance(revision, bool) or not isinstance(revision, int) or revision < 1:
		raise ValueError("revision must be a positive integer")
	id, phone, owner = string("knock_id"), string("phone"), string("owner_email")
	if not id or len(id) > 200 or not re.fullmatch(r"\+1\d{10}", phone):
		raise ValueError("Need a stable Knock id and E.164 US seller number")
	if owner and not owner.endswith("@groundworkpro.com"):
		raise ValueError("Owner must be a Groundwork teammate")
	create = flag(p, "create")
	if create and not owner:
		raise ValueError("Creating a CRM lead needs an owner")
	knock_url = string("knock_url")
	if knock_url and not knock_url.startswith("https://"):
		raise ValueError("knock_url must be an https link")
	line = string("line")
	if line and not re.fullmatch(r"\+1\d{10}", line):
		raise ValueError("line must be an E.164 US number")
	rows = p.get("messages", [])
	if not isinstance(rows, list) or len(rows) > 10000:
		raise ValueError("messages must be an array of at most 10000 texts")
	texts, seen = [], set()
	for m in rows:
		if not isinstance(m, dict) or any(not isinstance(m.get(k), str) for k in ("id", "body", "speaker", "at")):
			raise ValueError("A text needs id, body, speaker and at strings")
		if not m["id"] or m["id"] in seen or len(m["body"]) > 64000:
			raise ValueError("Text ids must be unique and nonempty")
		seen.add(m["id"])
		stamp, received = m.get("unix", 0), m.get("received")
		if isinstance(stamp, bool) or not isinstance(stamp, int) or stamp < 0 or not isinstance(received, bool):
			raise ValueError("Invalid text timestamp or direction")
		sender = m.get("sender_email", "")
		if not isinstance(sender, str) or (sender and not sender.endswith("@groundworkpro.com")):
			raise ValueError("sender_email must be a Groundwork teammate or empty")
		texts.append(Text(m["id"], m["body"], m["speaker"], received, stamp, m["at"],
			flag(m, "failed"), sender, flag(m, "automated")))
	handoff = p.get("handoff")
	if handoff is not None:
		if not isinstance(handoff, dict):
			raise ValueError("handoff must be an object")
		at, call_at, why = handoff.get("at"), handoff.get("call_at", 0), handoff.get("why", "")
		if any(isinstance(v, bool) or not isinstance(v, int) for v in (at, call_at)) or at < 1 or call_at < 0:
			raise ValueError("handoff needs a unix at and a unix call_at (0 for none)")
		if not isinstance(why, str):
			raise ValueError("handoff why must be text")
		handoff = Handoff(at, call_at, why.strip()[:2000])
	is_agent, agent_tier = flag(p, "is_agent"), string("agent_tier")
	agent_tier = agents.OLD_LABELS.get(agent_tier, agent_tier)
	if agent_tier and (not is_agent or agent_tier not in TIERS):
		raise ValueError("agent_tier must be an agent's tier: " + ", ".join(TIERS))
	return Thread(id, revision, phone, owner, string("crm_id"), string("first_name"), string("last_name"),
		string("address"), string("city"), string("state"), string("zip"), tuple(texts),
		create, knock_url, line, handoff, is_agent, agent_tier)


def agent_changes(thread, doc, has_fields):
	"""{field: value} to write on the lead for Knock's agent facts. Pure.
	Knock only ever marks a lead an agent (never un-marks one), and a blank
	tier leaves the CRM's alone."""
	if not has_fields or not thread.is_agent:
		return {}
	out = {}
	if not doc.get("is_agent"):
		out["is_agent"] = 1
	if thread.agent_tier and doc.get("agent_tier") != thread.agent_tier:
		out["agent_tier"] = thread.agent_tier
	return out


def handoff_task(thread, lead, owner, tz, now):
	"""The CRM Task that puts a handed-off seller on the owner's Today board:
	due at the time the seller asked to be called, else now. Pure apart from `tz`."""
	h = thread.handoff
	due = now
	if h.call_at:
		due = datetime.fromtimestamp(h.call_at, timezone.utc).astimezone(tz).replace(tzinfo=None)
	who = thread.first or "the seller"
	return {
		"doctype": "CRM Task",
		"title": f"Call {who} · " + ("asked for this time" if h.call_at else "Knock handoff"),
		"description": h.why,
		"status": "Todo",
		"priority": "High",
		"assigned_to": owner,
		"due_date": due,
		"reference_doctype": "CRM Lead",
		"reference_docname": lead,
	}


REOPEN_STATUS = "Follow Up"


def _take_handoff(thread, doc, meta, tz):
	"""Unhide a parked lead, reopen a closed one and book the owner's call,
	once per handoff. A seller who texted back is live again whatever the
	lead said before (Exe, 2026-11-10: Laura was Dead Lead, so her handoff
	call never reached the Today board)."""
	h = thread.handoff
	if not h or not doc.lead_owner or int(meta.get("handoff_at", 0)) >= h.at:
		return False
	if frappe.db.has_column("CRM Lead", "import_hidden") and doc.get("import_hidden"):
		frappe.db.set_value("CRM Lead", doc.name, "import_hidden", 0, update_modified=False)
	if doc.get("status") and frappe.db.get_value("CRM Lead Status", doc.status, "type") in ("Lost", "Won"):
		doc.status = REOPEN_STATUS
		doc.save()
	now = datetime.now(tz).replace(tzinfo=None, microsecond=0)
	frappe.get_doc(handoff_task(thread, doc.name, doc.lead_owner, tz, now)).insert(ignore_permissions=True)
	return True


def message_row(thread, lead, t, has_link, tz):
	"""The Quo Message fields for one Knock text. Pure apart from the timezone."""
	incoming = t.received
	row = {
		"doctype": MESSAGE,
		"id": stable_name("text", thread.id, t.id),
		"direction": "Incoming" if incoming else "Outgoing",
		"from": thread.phone if incoming else thread.line,
		"to": thread.line if incoming else thread.phone,
		"content": t.body,
		"status": "received" if incoming else ("undelivered" if t.failed else "delivered"),
		"reference_doctype": "CRM Lead",
		"reference_docname": lead,
	}
	if not incoming:
		row["activity_source"] = "Sequence" if t.automated else "Manual"
		if t.sender_email:
			row["sent_by"] = t.sender_email
	if t.unix:
		row["message_date"] = datetime.fromtimestamp(t.unix, timezone.utc).astimezone(tz).replace(tzinfo=None)
	if has_link and thread.knock_url:
		row["knock_url"] = thread.knock_url
	return row


def _address(value):
	return re.sub(r"\s+", " ", str(value or "").split(",")[0]).strip().lower()


def buyer_duplicate_gone(thread, anchor):
	"""The lead Knock remembers was deleted because the number was saved as a
	buyer (crm.api.buyer_dupes): answer Knock's sync as a no-op instead of an
	error it would retry every minute. A Send to CRM (create) still goes on."""
	if anchor or thread.create or not thread.crm_id or frappe.db.exists("CRM Lead", thread.crm_id):
		return None
	from crm.api.buyer_dupes import is_buyer_number

	buyer = is_buyer_number(thread.phone)
	if not buyer:
		return None
	return {"id": thread.crm_id, "owner": thread.owner, "stale": True, "added": 0, "buyer": buyer}


def _lead(thread, anchor):
	if anchor:
		name = anchor.reference_name
		if not frappe.db.exists("CRM Lead", name):
			frappe.throw("The CRM lead linked to this Knock thread was deleted; relink it before syncing.")
		return frappe.get_doc("CRM Lead", name)
	if thread.crm_id:
		doc = frappe.get_doc("CRM Lead", thread.crm_id)
		if phone_digits(doc.get("phone")) != phone_digits(thread.phone) and phone_digits(doc.get("mobile_no")) != phone_digits(thread.phone):
			frappe.throw("The selected CRM lead has a different seller number.")
		return doc
	# Frappe filters can't normalize formatted phone strings. Use bound SQL.
	digits = phone_digits(thread.phone)
	matches = frappe.db.sql("""
		select name, property_address from `tabCRM Lead`
		where regexp_replace(coalesce(phone, ''), '[^0-9]', '') in (%s, %s)
		   or regexp_replace(coalesce(mobile_no, ''), '[^0-9]', '') in (%s, %s)
		limit 50
	""", (digits, "1" + digits, digits, "1" + digits), as_dict=True)
	if thread.address:
		exact = [r for r in matches if _address(r.property_address) == _address(thread.address)]
		if len(exact) == 1:
			return frappe.get_doc("CRM Lead", exact[0].name)
	if len(matches) == 1 and (not thread.address or not matches[0].property_address):
		return frappe.get_doc("CRM Lead", matches[0].name)
	if matches:
		frappe.throw("Seller number matches ambiguous or different CRM properties. Link the correct lead explicitly; no duplicate was created.")
	if not thread.create:
		frappe.throw("No CRM lead for this Knock thread; only Send to CRM creates one.")
	if not frappe.has_permission("CRM Lead", "create"):
		frappe.throw("Not permitted to create a CRM lead", frappe.PermissionError)
	return frappe.get_doc({
		"doctype": "CRM Lead", "first_name": thread.first or thread.phone,
		"last_name": thread.last, "phone": thread.phone, "mobile_no": thread.phone,
		"property_address": thread.address, "property_city": thread.city,
		"property_state": thread.state, "property_zip": thread.zip,
		"source": "Knock", "lead_owner": thread.owner,
	}).insert()


@frappe.whitelist(methods=["POST"])
def sync(payload):
	if frappe.session.user == "Guest":
		frappe.throw("Sign in required", frappe.PermissionError)
	try:
		thread = parse_payload(payload)
	except (ValueError, TypeError, json.JSONDecodeError) as e:
		frappe.throw(str(e), frappe.ValidationError)
	if thread.owner and not frappe.db.get_value("User", thread.owner, "enabled"):
		frappe.throw("The assigned CRM teammate is not enabled")
	if not frappe.db.exists("DocType", MESSAGE):
		frappe.throw("This site has no Quo Message doctype to file texts in")
	has_link = frappe.get_meta(MESSAGE).has_field("knock_url")
	tz = ZoneInfo(frappe.utils.get_system_timezone())
	anchor_name = stable_name("thread", thread.id)
	# Commit inside the lock: releasing before Frappe's end-of-request commit
	# would let another worker create the same lead against an invisible anchor.
	with frappe.cache().lock("knock-sync:" + anchor_name, timeout=120, blocking_timeout=15):
		try:
			anchor = frappe.get_doc("Comment", anchor_name) if frappe.db.exists("Comment", anchor_name) else None
			meta = json.loads(anchor.content) if anchor else {}
			gone = buyer_duplicate_gone(thread, anchor)
			if gone:
				return gone
			doc = _lead(thread, anchor)
			doc.check_permission("write")
			if anchor and int(meta.get("revision", 0)) >= thread.revision:
				return {"id": doc.name, "owner": doc.lead_owner, "stale": True, "added": 0}
			if thread.owner and doc.lead_owner != thread.owner:
				doc.lead_owner = thread.owner
				doc.save()  # never _assign, statuses, unrelated notes or property facts
			agent = agent_changes(thread, doc, agents.has_fields())
			if agent:
				# db_set: no save hooks, so it isn't echoed back to Knock
				# (agents.on_lead_update) and nothing else on the lead moves.
				for field, value in agent.items():
					doc.db_set(field, value, update_modified=False)
				if "is_agent" in agent:
					from crm.api.sequence_status import AGENT_REASON, pause_all

					pause_all(doc.name, AGENT_REASON)
				if agent.get("agent_tier") and not agents.is_tier_1(agent["agent_tier"]):
					agents.close_handoff_tasks(doc.name)
			senders = {t.sender_email for t in thread.texts if t.sender_email}
			enabled = {u for u in senders if frappe.db.get_value("User", u, "enabled")}
			booked = _take_handoff(thread, doc, meta, tz)
			added = dated = 0
			for t in thread.texts:
				row = message_row(thread, doc.name, t, has_link, tz)
				if row.get("sent_by") not in (None, *enabled):
					row.pop("sent_by")
				if frappe.db.exists(MESSAGE, row["id"]):
					existing = frappe.get_doc(MESSAGE, row["id"])
					if existing.reference_doctype != "CRM Lead" or existing.reference_docname != doc.name:
						frappe.throw("A mirrored text belongs to another CRM lead")
					# A date recovered later fills a gap; nothing else is rewritten.
					if not existing.get("message_date") and row.get("message_date"):
						existing.db_set("message_date", row["message_date"], update_modified=False)
						dated += 1
					continue
				frappe.get_doc(row).insert(ignore_permissions=True)
				added += 1
			handoff_at = max(int(meta.get("handoff_at", 0)), thread.handoff.at if booked else 0)
			meta = {"revision": thread.revision, "knock_id": thread.id, "knock_url": thread.knock_url}
			if handoff_at:
				meta["handoff_at"] = handoff_at
			meta = json.dumps(meta)
			if anchor:
				anchor.content = meta
				anchor.save(ignore_permissions=True)
			else:
				frappe.get_doc({"doctype": "Comment", "comment_type": "Info", "reference_doctype": "CRM Lead", "reference_name": doc.name, "content": meta}).insert(ignore_permissions=True, set_name=anchor_name)
			frappe.db.commit()
			if booked or agent:
				# A task insert doesn't refresh the Today board by itself; this adds
				# the card now instead of at the next five-minute pass.
				from crm.api.today_board import enqueue_today_sync

				enqueue_today_sync()
			return {"id": doc.name, "owner": doc.lead_owner, "stale": False, "added": added, "dated": dated, "booked": booked}
		except Exception:
			frappe.db.rollback()
			raise


# BEING WORKED ---------------------------------------------------------------
#
# POST crm.api.knock.worked(payload). Read-only. Knock asks before it imports a
# CRM seller and before every automated text (sequence step, AI follow-up):
# is a teammate already working this number? Dennis, 2026-12-09: Shirley
# Mesecher (CRM-LEAD-2026-00158) got Knock AI texts while he was calling and
# texting her himself. "Being worked" is either
#   * an open CRM Task on the lead (not Done / Canceled), or
#   * a person texted or called the number in the last WORKED_DAYS days:
#     an outgoing Quo Message that is not a Sequence text (CRM sequences file
#     as Sequence) and not Knock's own (knock-text-…: Knock knows its own
#     thread), an outgoing call, or a call from them that was picked up.
# Knock holds the text when this call fails: it never sends blind.

WORKED_DAYS = 45
WORKED_MAX = 1000
CLOSED_TASKS = ("Done", "Canceled")


@dataclass(frozen=True)
class Ask:
	key: str
	digits: str
	crm_id: str = ""


def parse_worked(payload):
	p = json.loads(payload) if isinstance(payload, str) else payload
	if not isinstance(p, dict) or not isinstance(p.get("numbers"), list):
		raise ValueError("want {numbers: [{key, phone, crm_id?}], days?}")
	if len(p["numbers"]) > WORKED_MAX:
		raise ValueError(f"at most {WORKED_MAX} numbers per call")
	days = p.get("days", WORKED_DAYS)
	if not isinstance(days, int) or isinstance(days, bool) or not 1 <= days <= 365:
		raise ValueError("days must be a whole number from 1 to 365")
	asks = []
	for n in p["numbers"]:
		if not isinstance(n, dict):
			raise ValueError("each number must be an object")
		key, phone, crm_id = (str(n.get(k) or "").strip() for k in ("key", "phone", "crm_id"))
		if not key:
			raise ValueError("each number needs a key")
		asks.append(Ask(key, phone_digits(phone), crm_id if crm_id.startswith("CRM-LEAD-") else ""))
	return asks, days


def _short(value):
	if not value:
		return ""
	if isinstance(value, str):
		value = datetime.fromisoformat(value[:19])
	return value.strftime("%b ") + str(value.day)


def _who(user, names):
	return names.get(user or "") or "A teammate"


def worked_reasons(asks, leads, tasks, texts, calls, names, handed_back=frozenset()):
	"""Why each asked number is being worked, by ask key; absent = not worked.

	`leads`: (lead name, its seller digits) pairs. `tasks`: open tasks with
	reference_docname, title, assigned_to, due_date. `texts` / `calls`: rows
	already limited to human activity in the window, with `digits` (the
	seller's number) and reference_docname, user, at. `names`: email -> name.
	An open task wins; else the newest text or call says who and when.
	`handed_back`: agent leads Exe put in Tier 2 / 3 — giving the agent back
	to the AI's check-ins is the whole point, so his own recent call or text
	doesn't hold them (an open task still does).
	"""
	by_digits = {}
	for name, digits in leads:
		if digits:
			by_digits.setdefault(digits, set()).add(name)
	open_tasks = {}
	for t in sorted(tasks, key=lambda t: str(t.get("due_date") or "")):
		open_tasks.setdefault(t["reference_docname"], t)
	activity = sorted(
		[("texted", r) for r in texts] + [("called", r) for r in calls],
		key=lambda kr: str(kr[1].get("at") or ""), reverse=True,
	)
	out = {}
	for ask in asks:
		mine = set(by_digits.get(ask.digits, ())) | ({ask.crm_id} if ask.crm_id else set())
		task = next((open_tasks[n] for n in sorted(mine) if n in open_tasks), None)
		if task:
			due = _short(task.get("due_date"))
			out[ask.key] = (
				f"open task “{task.get('title') or 'Task'}” for {_who(task.get('assigned_to'), names)}"
				+ (f", due {due}" if due else "")
			)
			continue
		if mine and mine <= set(handed_back):
			continue
		for kind, r in activity:
			if (ask.digits and r.get("digits") == ask.digits) or r.get("reference_docname") in mine:
				out[ask.key] = f"{_who(r.get('user'), names)} {kind} them {_short(r.get('at'))}"
				break
	return out


@frappe.whitelist(methods=["POST"])
def worked(payload):
	if frappe.session.user == "Guest":
		frappe.throw("Sign in required", frappe.PermissionError)
	if not frappe.has_permission("CRM Lead", "read"):
		frappe.throw("Not permitted to read CRM leads", frappe.PermissionError)
	try:
		asks, days = parse_worked(payload)
	except (ValueError, TypeError, json.JSONDecodeError) as e:
		frappe.throw(str(e), frappe.ValidationError)
	digits = sorted({a.digits for a in asks if a.digits})
	ids = sorted({a.crm_id for a in asks if a.crm_id})
	if not digits and not ids:
		return {"worked": {}, "days": days}
	since = frappe.utils.add_to_date(frappe.utils.now_datetime(), days=-days)
	leads = _leads_by_digits(digits)
	lead_names = sorted({n for n, _ in leads} | set(ids))
	tasks = frappe.get_all(
		"CRM Task",
		filters={
			"reference_doctype": "CRM Lead", "reference_docname": ["in", lead_names],
			"status": ["not in", CLOSED_TASKS],
		},
		fields=["reference_docname", "title", "assigned_to", "due_date"],
		limit_page_length=0,
	)
	texts, calls = _human_activity(digits, lead_names, since)
	users = {r["user"] for r in texts + calls if r.get("user")}
	users |= {t.get("assigned_to") for t in tasks if t.get("assigned_to")}
	users.discard("Administrator")
	names = {
		u.name: (u.first_name or u.full_name or u.name)
		for u in frappe.get_all(
			"User", filters={"name": ["in", sorted(users) or [""]]},
			fields=["name", "first_name", "full_name"],
		)
	}
	handed = set()
	if agents.has_fields():
		handed = set(frappe.get_all(
			"CRM Lead",
			filters={"name": ["in", lead_names], "is_agent": 1, "agent_tier": ["in", [agents.TIER_2, agents.TIER_3]]},
			pluck="name",
		))
	return {"worked": worked_reasons(asks, leads, tasks, texts, calls, names, handed), "days": days}


def _leads_by_digits(digits):
	"""(lead name, asked digits) for every lead with one of these numbers.
	Lead phones are stored every which way ("(319) 572-9504", "+1319…")."""
	if not digits:
		return []
	asked = set(digits)
	both = digits + ["1" + d for d in digits]
	out = []
	for r in frappe.db.sql("""
		select name, phone, mobile_no from `tabCRM Lead`
		where regexp_replace(coalesce(mobile_no, ''), '[^0-9]', '') in %(both)s
		   or regexp_replace(coalesce(phone, ''), '[^0-9]', '') in %(both)s
	""", {"both": both}, as_dict=True):
		for d in {phone_digits(r.mobile_no), phone_digits(r.phone)} & asked:
			out.append((r.name, d))
	return out


def _human_activity(digits, lead_names, since):
	"""People's texts and calls with these numbers / leads since `since`, as
	{digits, reference_docname, user, at}. Quo and call logs store E.164.
	Who: the Quo line's owner first (Quo credits app texts to the workspace
	owner, see activity_progress._text_events), then sent_by / caller."""
	from crm.api import telephony

	plus = ["+1" + d for d in digits] or [""]
	leads = lead_names or [""]
	lines = telephony.line_owners()
	texts = []
	if frappe.db.exists("DocType", MESSAGE):
		meta = frappe.get_meta(MESSAGE)
		sender = "sent_by" if meta.has_field("sent_by") else "null"
		human = "and coalesce(activity_source, '') != 'Sequence'" if meta.has_field("activity_source") else ""
		texts = frappe.db.sql(f"""
			select `from`, `to`, reference_docname, {sender} as sent_by, owner, message_date as at
			from `tab{MESSAGE}`
			where direction = 'Outgoing' and message_date >= %(since)s {human}
			  and name not like 'knock-text-%%'
			  and (`to` in %(plus)s or (reference_doctype = 'CRM Lead' and reference_docname in %(leads)s))
		""", {"since": since, "plus": plus, "leads": leads}, as_dict=True)
	calls = frappe.db.sql("""
		select type, `from`, `to`, caller, receiver, reference_docname, start_time as at
		from `tabCRM Call Log`
		where start_time >= %(since)s and (type = 'Outgoing' or status = 'Completed')
		  and (`to` in %(plus)s or `from` in %(plus)s
		       or (reference_doctype = 'CRM Lead' and reference_docname in %(leads)s))
	""", {"since": since, "plus": plus, "leads": leads}, as_dict=True)
	text_rows = [
		{
			"digits": phone_digits(r.get("to")), "reference_docname": r.get("reference_docname"),
			"user": lines.get(phone_digits(r.get("from"))) or r.get("sent_by") or r.get("owner"),
			"at": r.get("at"),
		}
		for r in texts
	]
	call_rows = []
	for r in calls:
		out = r.get("type") == "Outgoing"
		call_rows.append({
			"digits": phone_digits(r.get("to") if out else r.get("from")),
			"reference_docname": r.get("reference_docname"),
			"user": r.get("caller") or r.get("receiver") or lines.get(phone_digits(r.get("from") if out else r.get("to"))),
			"at": r.get("at"),
		})
	return text_rows, call_rows


# ---- "Open in Knock" (Exe, 2026-12-30) ------------------------------------
# The "Knock ↗" link only rode on mirrored texts, so a lead Knock pushed after a
# call (no texts yet) had no way back to its Knock conversation. Every pushed
# lead has the anchor comment, so the link comes from there.
KNOCK_BASE = "https://knock.groundworkpro.com"


def url_from_anchor(content):
	"""The Knock conversation link in an anchor comment's JSON, or None.
	Older anchors may hold only the id; the link is built from it then."""
	try:
		meta = json.loads(content or "")
	except (TypeError, ValueError):
		return None
	if not isinstance(meta, dict):
		return None
	url = meta.get("knock_url")
	if isinstance(url, str) and url.startswith("https://"):
		return url
	kid = meta.get("knock_id")
	if isinstance(kid, str) and kid:
		from urllib.parse import quote

		return f"{KNOCK_BASE}/?lead={quote(kid, safe='')}"
	return None


def knock_urls(lead_names):
	"""{lead: Knock conversation link} for the leads Knock has pushed."""
	names = [n for n in (lead_names or []) if n]
	if not names:
		return {}
	out = {}
	for c in frappe.get_all(
		"Comment",
		filters={
			"reference_doctype": "CRM Lead",
			"reference_name": ["in", names],
			"comment_type": "Info",
			"content": ["like", '%"knock_id"%'],
		},
		fields=["reference_name", "content"],
		order_by="creation desc",
		limit_page_length=0,
	):
		if c.reference_name not in out:
			url = url_from_anchor(c.content)
			if url:
				out[c.reference_name] = url
	return out


@frappe.whitelist()
def lead_url(lead):
	"""The lead page's "Knock" button: its Knock conversation link, or None."""
	frappe.get_doc("CRM Lead", lead).check_permission("read")
	return knock_urls([lead]).get(lead)
