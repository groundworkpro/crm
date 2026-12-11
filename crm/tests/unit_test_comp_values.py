"""ARV vs as-is from the comps (Dennis, 2026-12-11): each picked comp feeds the
ARV, the as-is value or both — its condition tag decides, a rep can override —
and "Save values" stores the two numbers without the offer calc."""

import json
import unittest
from unittest import mock

from crm.tests.frappe_shim import install

shim = install()
if not hasattr(shim.utils, "flt"):
	shim.utils.flt = lambda v, precision=None: float(v or 0)

from crm.api import comp_values, comps


class Doc(dict):
	doctype = "CRM Lead"


class LoadRoles(unittest.TestCase):
	def setUp(self):
		shim.db.columns = {"CRM Lead": {comps.ROLES_FIELD}}

	def test_reads_valid_roles_only(self):
		doc = Doc({comps.ROLES_FIELD: json.dumps({"a": "arv", "b": "asis", "c": "both", "d": "nope"})})
		self.assertEqual(comps._load_roles(doc), {"a": "arv", "b": "asis", "c": "both"})

	def test_missing_column_or_bad_json(self):
		self.assertEqual(comps._load_roles(Doc({comps.ROLES_FIELD: "{x"})), {})
		shim.db.columns = {}
		self.assertEqual(comps._load_roles(Doc({comps.ROLES_FIELD: '{"a":"arv"}'})), {})

	def test_tag_map_covers_every_tag(self):
		self.assertEqual(set(comps.COMP_ROLE_BY_TYPE), set(comps.COMP_CONDITION_TYPES))


class SetRole(unittest.TestCase):
	def setUp(self):
		shim.db.columns = {"CRM Lead": {comps.ROLES_FIELD}}
		shim.db.values = {("CRM Lead", "L1"): 1}
		shim.db.set_value.reset_mock()
		self.doc = Doc({comps.ROLES_FIELD: json.dumps({"old": "asis"})})

	def _call(self, comp, role):
		with mock.patch.object(comps, "_load_subject", return_value=self.doc):
			return comps.set_comp_role("L1", comp, role)

	def test_sets_and_keeps_others(self):
		self.assertEqual(self._call("new", "ARV")["comp_role"], "arv")
		args = shim.db.set_value.call_args[0]
		self.assertEqual(json.loads(args[3]), {"old": "asis", "new": "arv"})

	def test_blank_clears(self):
		self._call("old", "")
		self.assertEqual(json.loads(shim.db.set_value.call_args[0][3]), {})

	def test_rejects_unknown(self):
		with self.assertRaises(shim.ValidationError):
			self._call("x", "maybe")

	def test_no_column_degrades(self):
		shim.db.columns = {}
		self.assertFalse(self._call("x", "arv")["ok"])


class SaveValues(unittest.TestCase):
	def setUp(self):
		shim.db.values = {("CRM Lead", "L1"): 1}
		shim.db.columns = {"CRM Lead": {"arv", comp_values.AS_IS_FIELD}}
		shim.db.set_value.reset_mock()
		self.posted = []
		self.patches = [
			mock.patch.object(comp_values, "get_url", lambda p="": "https://crm.test" + p),
			mock.patch("crm.api.cash_offer._post_on_lead", lambda lead, html: self.posted.append((lead, html))),
		]
		for p in self.patches:
			p.start()

	def tearDown(self):
		for p in self.patches:
			p.stop()

	COMPS = [
		{"address": "1 Flip St, X", "price": 300000, "square_footage": 1500, "role": "arv"},
		{"address": "2 Gut Ave, X", "price": 150000, "square_footage": 1500, "role": "asis"},
		{"address": "3 Plain Rd, X", "price": 225000, "square_footage": 1500},
	]

	def test_saves_both_fields_and_one_comment(self):
		out = comp_values.save_values("L1", arv=280000, as_is="160000", comps=json.dumps(self.COMPS))
		self.assertEqual(out["stored"], {"arv": 280000, "as_is_value": 160000})
		self.assertEqual(len(self.posted), 1)
		html = self.posted[0][1]
		self.assertIn("ARV <b>$280,000</b>", html)
		self.assertIn("As-is <b>$160,000</b>", html)
		# ARV lists the flip and the untagged comp, not the gut job.
		arv_part, asis_part = html.split("As-is comps")
		self.assertIn("1 Flip St", arv_part)
		self.assertIn("3 Plain Rd", arv_part)
		self.assertNotIn("2 Gut Ave", arv_part)
		self.assertIn("2 Gut Ave", asis_part)
		self.assertNotIn("1 Flip St", asis_part)

	def test_arv_only_leaves_as_is_alone(self):
		out = comp_values.save_values("L1", arv=250000, comps=[])
		self.assertEqual(out["stored"], {"arv": 250000})
		self.assertNotIn("As-is", self.posted[0][1])

	def test_needs_a_value(self):
		with self.assertRaises(shim.ValidationError):
			comp_values.save_values("L1", arv=None, as_is=0)

	def test_missing_as_is_column_still_comments(self):
		shim.db.columns = {"CRM Lead": {"arv"}}
		out = comp_values.save_values("L1", arv=1, as_is=2)
		self.assertEqual(out["stored"], {"arv": 1})
		self.assertIn("As-is <b>$2</b>", self.posted[0][1])


if __name__ == "__main__":
	unittest.main()
