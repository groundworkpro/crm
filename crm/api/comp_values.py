"""ARV and as-is value from the comps, saved without the offer math.

Dennis (#bugs, 2026-12-11): "separate out ARV and as-is value" and "save the
comps with just the ARV and not the comp tool calculation". The calculator now
averages the comps that feed each value apart (`comps.COMP_ROLE_BY_TYPE`, a rep's
override in `comps.comps_roles`), and "Save values" writes them here:

- `CRM Lead.arv` (existing, `setup_arv_field.py`) and `CRM Lead.as_is_value`
  (new) are set, each only when given and only when the column exists;
- a timeline comment lists both values and the comps behind each.

A CRM Property (a seller's second house) has neither field: the comment goes on
its linked lead, labelled with the street, and onto the property's own calc
history (`properties.record_offer`), as `cash_offer.save_cash_offer` does.

`ensure_fields` adds the two columns (bench execute, Administrator only). Before
it runs the app degrades: roles come from the tag only and as-is is not stored.
"""

import html as html_lib

import frappe
from frappe import _
from frappe.utils import escape_html, flt, get_url

from crm.api.comps import ROLES_FIELD, SCRATCH_DOCTYPE, _guard, subject_doctype

AS_IS_FIELD = "as_is_value"
ROLE_LABEL = {"arv": "ARV", "asis": "As-is"}

ROLE_FIELD_SPEC = {
	"fieldname": ROLES_FIELD,
	"label": "Comps Value Roles",
	"fieldtype": "Long Text",
	"read_only": 1,
	"no_copy": 1,
	"hidden": 1,
}
AS_IS_FIELD_SPEC = {
	"fieldname": AS_IS_FIELD,
	"label": "As-is Value",
	"fieldtype": "Currency",
	"insert_after": "arv",
}
SIDE_PANEL = "CRM Lead-Side Panel"


def ensure_fields():
	"""Add `comps_roles` (CRM Lead, CRM Property) and `as_is_value` (CRM Lead,
	shown in the side panel after ARV). Idempotent.

	bench --site crm.groundworkpro.com execute crm.api.comp_values.ensure_fields
	"""
	if frappe.session.user != "Administrator":
		frappe.throw(_("Run this with bench execute."), frappe.PermissionError)
	added = []
	for dt, spec in (
		("CRM Lead", ROLE_FIELD_SPEC),
		(SCRATCH_DOCTYPE, ROLE_FIELD_SPEC),
		("CRM Lead", AS_IS_FIELD_SPEC),
	):
		if not frappe.db.exists("DocType", dt):
			continue
		if frappe.db.exists("Custom Field", f"{dt}-{spec['fieldname']}"):
			continue
		frappe.get_doc({"doctype": "Custom Field", "dt": dt, **spec}).insert()
		added.append(f"{dt}.{spec['fieldname']}")
	return {"ok": True, "added": added, "side_panel": _show_in_side_panel()}


def _show_in_side_panel():
	import json

	if not frappe.db.exists("CRM Fields Layout", SIDE_PANEL):
		return "no layout"
	doc = frappe.get_doc("CRM Fields Layout", SIDE_PANEL)
	layout = json.loads(doc.layout) if isinstance(doc.layout, str) else doc.layout
	for sec in layout or []:
		for col in sec.get("columns") or []:
			fields = col.get("fields") or []
			if AS_IS_FIELD in fields:
				return "already there"
			if "arv" in fields:
				fields.insert(fields.index("arv") + 1, AS_IS_FIELD)
				doc.layout = json.dumps(layout)
				doc.save()
				return "added after arv"
	return "arv not in side panel"


def _num(v):
	return max(0.0, flt(v))


def _money(n):
	return "${:,.0f}".format(n or 0)


def _role(c):
	r = str((c or {}).get("role") or "both").lower()
	return r if r in ("arv", "asis", "both") else "both"


def _clean_comps(raw):
	out = []
	for c in raw or []:
		if not isinstance(c, dict):
			continue
		addr = (c.get("address") or "").strip()
		if not addr:
			continue
		out.append(
			{
				"address": addr,
				"price": _num(c.get("price")),
				"square_footage": _num(c.get("square_footage")),
				"status": str(c.get("status") or "")[:80],
				"role": _role(c),
			}
		)
	return out


def _avg_psf(comps):
	ok = [c for c in comps if c["price"] > 0 and c["square_footage"] > 0]
	if not ok:
		return 0
	return round(sum(c["price"] / c["square_footage"] for c in ok) / len(ok))


def _comp_line(c):
	street = c["address"].split(",")[0].strip()
	bits = [_money(c["price"])]
	if c["square_footage"]:
		bits.append(f"{int(c['square_footage']):,} sf")
		if c["price"]:
			bits.append(_money(round(c["price"] / c["square_footage"])) + "/sf")
	if c["status"]:
		bits.append(c["status"])
	return "<li>{} · {}</li>".format(escape_html(street), escape_html(" · ".join(bits)))


def values_html(subject, arv, as_is, comps, notes="", label=""):
	"""The timeline comment. Each value lists the comps that fed it."""
	page = get_url(
		f"/crm/properties/{subject}"
		if subject_doctype(subject) == SCRATCH_DOCTYPE
		else f"/crm/leads/{subject}/comps"
	)
	head = []
	if arv:
		head.append("ARV <b>{}</b>".format(_money(arv)))
	if as_is:
		head.append("As-is <b>{}</b>".format(_money(as_is)))
	parts = [
		'<div class="comp-values">',
		"<div><b>{}</b></div>".format(escape_html(_("Comp values"))),
	]
	if label:
		parts.append("<div>{}</div>".format(escape_html(_("For {0}").format(label))))
	parts.append("<div>{}</div>".format(" · ".join(head)))
	for key, value in (("arv", arv), ("asis", as_is)):
		if not value:
			continue
		used = [c for c in comps if c["role"] in (key, "both")]
		if not used:
			continue
		psf = _avg_psf(used)
		parts.append(
			"<div>{} {}{}:</div>".format(
				escape_html(ROLE_LABEL[key]),
				escape_html(_("comps")),
				" (avg {}/sf)".format(_money(psf)) if psf else "",
			)
		)
		parts.append("<ul>{}</ul>".format("".join(_comp_line(c) for c in used)))
	if (notes or "").strip():
		parts.append("<div>{}</div>".format(escape_html(notes.strip())))
	parts.append('<div><a href="{}">{}</a></div>'.format(html_lib.escape(page, quote=True), escape_html(_("Open comps"))))
	parts.append("</div>")
	return "".join(parts)


@frappe.whitelist()
def save_values(lead, arv=None, as_is=None, comps=None, notes=None):
	"""Save the ARV and/or as-is value off the comps, with no offer calc."""
	import json

	_guard()
	dt = subject_doctype(lead)
	if not frappe.db.exists(dt, lead):
		frappe.throw(_("Lead {0} does not exist.").format(lead), frappe.DoesNotExistError)
	if not frappe.has_permission(dt, "write", lead):
		frappe.throw(_("Not permitted"), frappe.PermissionError)

	arv, as_is = round(_num(arv)), round(_num(as_is))
	if not arv and not as_is:
		frappe.throw(_("Type an ARV or an as-is value first."))
	if isinstance(comps, str):
		comps = json.loads(comps or "[]")
	used = _clean_comps(comps)

	stored = {}
	for field, value in (("arv", arv), (AS_IS_FIELD, as_is)):
		if value and frappe.db.has_column(dt, field):
			frappe.db.set_value(dt, lead, field, value)
			stored[field] = value

	from crm.api.cash_offer import _post_on_lead

	if dt == SCRATCH_DOCTYPE:
		from crm.api.properties import linked_lead_and_street, record_offer

		parent, street = linked_lead_and_street(lead)
		label = (street or lead) if parent else ""
		content = values_html(lead, arv, as_is, used, notes or "", label)
		record_offer(
			lead,
			{"kind": "values", "arv": arv, "as_is": as_is, "comps": used, "notes": (notes or "").strip()},
			content,
		)
		if parent:
			_post_on_lead(parent, content)
		return {"ok": True, "stored": stored, "lead": parent}

	_post_on_lead(lead, values_html(lead, arv, as_is, used, notes or ""))
	return {"ok": True, "stored": stored}
