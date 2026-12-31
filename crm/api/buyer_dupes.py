"""Saving a buyer removes the empty seller lead Knock made for the same number.

Exe, 2026-12-31: Ruben (205) 237-6185 tapped the seller number by mistake.
Knock pushed a seller lead after the call (CRM-LEAD-2026-02470), then Exe
saved him as buyer BUY-02678, and the blank seller card stayed on his Today
board. Now saving a CRM Buyer deletes any lead that is only that: made by
Knock, same number, no property, and nothing a person did on it (no notes,
tasks, call logs, Deals or texts other than Knock's own mirrored ones). A lead
with any of those is a real seller conversation and is left alone.

The delete runs after the buyer is committed (background job), so a problem
here never stops the buyer from being saved. Knock keeps its thread; its next
sync for the deleted lead is answered as a no-op (crm.api.knock.sync).
"""

import frappe

from crm.api.knock import phone_digits

UNKNOWN = ("", "unknown property")


def is_empty(lead, status_type, counts):
	"""Pure: may this Knock lead be deleted as a buyer's duplicate?
	`counts` maps "notes", "tasks", "calls", "texts", "deals" to how many
	person-made records point at the lead."""
	if (lead.get("source") or "") != "Knock":
		return False
	if (lead.get("property_address") or "").strip().lower() not in UNKNOWN:
		return False
	if lead.get("converted"):
		return False
	if status_type == "Won":
		return False  # a closed deal, never touch it
	return not any(counts.get(k) for k in ("notes", "tasks", "calls", "texts", "deals"))


def matching_leads(digits):
	if not digits:
		return []
	both = (digits, "1" + digits)
	return frappe.db.sql("""
		select name, lead_name, source, property_address, converted, status
		from `tabCRM Lead`
		where source = 'Knock'
		  and (regexp_replace(coalesce(mobile_no, ''), '[^0-9]', '') in %(both)s
		    or regexp_replace(coalesce(phone, ''), '[^0-9]', '') in %(both)s)
	""", {"both": both}, as_dict=True)


def _counts(name):
	ref = {"reference_doctype": "CRM Lead", "reference_docname": name}
	return {
		"notes": frappe.db.count("FCRM Note", ref),
		"tasks": frappe.db.count("CRM Task", ref),
		"calls": frappe.db.count("CRM Call Log", ref),
		# Knock's mirrored texts are named knock-text-…; Knock still has them.
		"texts": frappe.db.count("Quo Message", {**ref, "name": ["not like", "knock-text-%"]}),
		"deals": frappe.db.count("CRM Deal", {"lead": name}),
	}


def empty_duplicates(phone):
	out = []
	for lead in matching_leads(phone_digits(phone)):
		status_type = frappe.db.get_value("CRM Lead Status", lead.status, "type") if lead.status else ""
		if is_empty(lead, status_type, _counts(lead.name)):
			out.append(lead.name)
	return out


def delete_lead(name, buyer):
	"""Delete one empty Knock lead and its Today board rows (they link to it,
	so they have to go first), Knock's mirrored texts (Knock keeps them) and
its notifications. Frappe keeps a restorable copy in Deleted Document.
Leaves a note on the buyer."""
	label = frappe.db.get_value("CRM Lead", name, "lead_name") or name
	for row in frappe.get_all("CRM Today Item", filters={"lead": name}, pluck="name"):
		frappe.delete_doc("CRM Today Item", row, ignore_permissions=True, force=True)
	ref = {"reference_doctype": "CRM Lead", "reference_docname": name}
	for row in frappe.get_all("Quo Message", filters={**ref, "name": ["like", "knock-text-%"]}, pluck="name"):
		frappe.delete_doc("Quo Message", row, ignore_permissions=True, force=True)
	if frappe.db.exists("DocType", "CRM Notification"):
		frappe.db.delete("CRM Notification", {"notification_type_doctype": "CRM Lead", "notification_type_doc": name})
		frappe.db.delete("CRM Notification", {"reference_doctype": "CRM Lead", "reference_name": name})
	frappe.delete_doc("CRM Lead", name, ignore_permissions=True, force=True)
	if buyer and frappe.db.exists("CRM Buyer", buyer):
		frappe.get_doc({
			"doctype": "Comment", "comment_type": "Info",
			"reference_doctype": "CRM Buyer", "reference_name": buyer,
			"content": f"Deleted duplicate seller lead {name} ({label}) that Knock made for this number.",
		}).insert(ignore_permissions=True)


def remove_for_buyer(buyer):
	doc = frappe.get_doc("CRM Buyer", buyer)
	removed = []
	for name in empty_duplicates(doc.get("phone")):
		try:
			delete_lead(name, buyer)
			frappe.db.commit()
			removed.append(name)
		except Exception:
			frappe.db.rollback()
			frappe.log_error(title=f"Buyer {buyer}: couldn't delete duplicate lead {name}")
	if removed:
		from crm.api.today_board import enqueue_today_sync

		enqueue_today_sync()
	return removed


def on_buyer_saved(doc, method=None):
	"""CRM Buyer after_insert / on_update (only when the phone changed)."""
	if method == "on_update" and not doc.has_value_changed("phone"):
		return
	if not phone_digits(doc.get("phone")):
		return
	frappe.enqueue(
		"crm.api.buyer_dupes.remove_for_buyer", buyer=doc.name,
		queue="short", enqueue_after_commit=True,
		job_id=f"buyer-dupes:{doc.name}", deduplicate=True,
	)


def is_buyer_number(phone):
	"""The CRM Buyer with this number, or None."""
	d = phone_digits(phone)
	if not d:
		return None
	rows = frappe.db.sql("""
		select name from `tabCRM Buyer`
		where regexp_replace(coalesce(phone, ''), '[^0-9]', '') in %(both)s
		limit 1
	""", {"both": (d, "1" + d)})
	return rows[0][0] if rows else None
