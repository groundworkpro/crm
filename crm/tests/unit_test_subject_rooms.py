"""Beds/baths set by hand on the comps subject card (Exe, 2026-12-30): the seller's
web form said "1 Bedroom" for 5205 Marietta Dr S, a 4 bd / 2.5 ba house. Stored
with Ask AI's subject facts (like the home type) and outranking every source."""

import json
import unittest
from unittest.mock import patch

from crm.tests.frappe_shim import install

shim = install()

from crm.api import ai_pricer, comps


class Doc(dict):
	doctype = "CRM Property"
	name = "PROP-00031"


def facts(redfin=None, zillow=None, rep=None, lead=None):
	default = lambda key: json.dumps(rep or {}) if key.startswith(ai_pricer.FACTS_KEY) else None
	doc = Doc(lead or {})
	with patch.object(shim.db, "get_default", default), patch.object(comps, "subject_zillow", return_value=(zillow, None)), \
		patch.object(comps, "_self_listing", return_value=None), \
		patch.object(comps, "_redfin_first_for", return_value=True):
		return comps._subject_facts(doc, redfin)


RF = {"matched": True, "baths": "2", "sqft": "1485", "year_built": 1989, "property_type": "Single Family"}


class SubjectFacts(unittest.TestCase):
	def test_records_without_rep_numbers(self):
		f = facts(RF, lead={"bedrooms": "1 Bedroom"})
		self.assertEqual((f["beds"], f["source"]["beds"]), (1, "lead"))
		self.assertEqual((f["baths"], f["source"]["baths"]), (2, "redfin"))

	def test_rep_beds_and_baths_win(self):
		f = facts(RF, lead={"bedrooms": "1 Bedroom"}, rep={"beds": 4, "baths": 2.5})
		self.assertEqual((f["beds"], f["beds_band"], f["beds_label"], f["source"]["beds"]), (4, [4, 4], "4", "manual"))
		self.assertEqual((f["baths"], f["baths_label"], f["source"]["baths"]), (2.5, "2.5", "manual"))
		self.assertTrue(f["beds_exact"] and f["baths_exact"])

	def test_only_beds_set_keeps_record_baths(self):
		f = facts(RF, rep={"beds": 4})
		self.assertEqual(f["source"]["baths"], "redfin")


class SetSubjectRooms(unittest.TestCase):
	def setUp(self):
		self.saved = {}
		shim.db.values[("CRM Property", "PROP-00031")] = {"name": "PROP-00031"}
		self.patches = [
			patch.object(shim.db, "get_default", lambda key: self.saved.get(key)),
			patch.object(shim.db, "set_default", lambda key, val: self.saved.__setitem__(key, val), create=True),
			patch.object(comps, "_guard", lambda: None),
		]
		for p in self.patches:
			p.start()

	def tearDown(self):
		for p in self.patches:
			p.stop()
		shim.db.values.pop(("CRM Property", "PROP-00031"), None)

	def stored(self):
		return json.loads(self.saved[ai_pricer.FACTS_KEY + "PROP-00031"])

	def test_sets_both_and_keeps_other_facts(self):
		self.saved[ai_pricer.FACTS_KEY + "PROP-00031"] = json.dumps({"type": "condo"})
		r = comps.set_subject_rooms("PROP-00031", "4", "2.5")
		self.assertEqual((r["beds"], r["baths"]), (4, 2.5))
		self.assertEqual(self.stored(), {"type": "condo", "beds": 4, "baths": 2.5})

	def test_blank_clears(self):
		self.saved[ai_pricer.FACTS_KEY + "PROP-00031"] = json.dumps({"type": "condo", "beds": 4, "baths": 2.5})
		comps.set_subject_rooms("PROP-00031", "", "")
		self.assertEqual(self.stored(), {"type": "condo"})

	def test_bad_numbers_are_refused(self):
		for beds, baths in (("0", ""), ("3.5", ""), ("", "2.25"), ("x", ""), ("", "-1")):
			with self.assertRaises(Exception):
				comps.set_subject_rooms("PROP-00031", beds, baths)


if __name__ == "__main__":
	unittest.main()
