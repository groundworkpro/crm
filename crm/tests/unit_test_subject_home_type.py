"""The subject's home type on the comps map (Exe, 2026-12-18): 379 W Maple Ave,
Mocksville (PROP-00031) wore the land mark because Redfin's county record says
"Vacant Land" for a 2,058 sf, 4 bd, 1966 house that Zillow calls single family.
A land record under a house is read as a house, and a rep can set the type by
hand (stored with Ask AI's facts, so both use it)."""

import json
import unittest
from unittest.mock import patch

from crm.tests.frappe_shim import install

shim = install()

from crm.api import ai_pricer, comps


class Doc(dict):
	doctype = "CRM Property"
	name = "PROP-00031"


def facts(redfin=None, zillow=None, listing=None, rep=None):
	default = lambda key: json.dumps(rep or {}) if key.startswith(ai_pricer.FACTS_KEY) else None
	doc = Doc()
	with patch.object(shim.db, "get_default", default), patch.object(comps, "subject_zillow", return_value=(zillow, None)), \
		patch.object(comps, "_self_listing", return_value=listing), \
		patch.object(comps, "_redfin_first_for", return_value=True):
		return comps._subject_facts(doc, redfin)


MAPLE_RF = {"matched": True, "beds": "4", "baths": "2.5", "sqft": "2058", "year_built": 1966, "property_type": "Land"}
MAPLE_Z = {"zpid": 68708625, "beds": 4, "sqft": 2058, "year_built": 1966, "property_type": "Single Family"}


class HouseType(unittest.TestCase):
	def test_land_with_a_house_takes_zillow(self):
		self.assertEqual(comps._house_type("Land", True, [("zillow", "Single Family")]),
		                 ("Single Family", "zillow"))

	def test_vacant_land_with_a_house_and_no_other_type_is_single_family(self):
		self.assertEqual(comps._house_type("Vacant Land", True, [("zillow", "Land"), ("listing", None)]),
		                 ("Single Family", "default"))

	def test_real_land_stays_land(self):
		self.assertEqual(comps._house_type("Land", False, [("zillow", "Single Family")]), ("Land", None))

	def test_a_house_type_is_left_alone(self):
		self.assertEqual(comps._house_type("Condo", True, [("zillow", "Single Family")]), ("Condo", None))

	def test_seller_bands_are_not_a_house(self):
		self.assertFalse(comps._built({"beds": 3, "source": {"beds": "lead"}}))
		self.assertTrue(comps._built({"sqft": 2058, "source": {"sqft": "redfin"}}))


class SubjectFacts(unittest.TestCase):
	def test_maple_ave_reads_as_single_family(self):
		f = facts(MAPLE_RF, MAPLE_Z)
		self.assertEqual(f["property_type"], "Single Family")
		self.assertEqual(f["property_type_records"], "Land")
		self.assertEqual(f["source"]["property_type"], "zillow")
		self.assertIsNone(f["home_type"])

	def test_rep_type_wins(self):
		f = facts(MAPLE_RF, MAPLE_Z, rep={"type": "townhouse"})
		self.assertEqual(f["property_type"], "Townhouse")
		self.assertEqual(f["source"]["property_type"], "manual")
		self.assertEqual(f["home_type"], "townhouse")
		self.assertEqual(f["property_type_records"], "Land")

	def test_plain_house_is_untouched(self):
		f = facts(dict(MAPLE_RF, property_type="Single Family"), MAPLE_Z)
		self.assertEqual(f["property_type"], "Single Family")
		self.assertNotIn("property_type_records", f)


class SetSubjectType(unittest.TestCase):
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

	def test_sets_by_key_or_label_and_keeps_other_facts(self):
		self.saved[ai_pricer.FACTS_KEY + "PROP-00031"] = json.dumps({"sqft": 2058})
		r = comps.set_subject_type("PROP-00031", "Single Family")
		self.assertEqual(r["home_type"], "single_family")
		self.assertEqual(self.stored(), {"sqft": 2058, "type": "single_family"})
		comps.set_subject_type("PROP-00031", "condo")
		self.assertEqual(self.stored()["type"], "condo")

	def test_blank_clears_only_the_type(self):
		self.saved[ai_pricer.FACTS_KEY + "PROP-00031"] = json.dumps({"sqft": 2058, "type": "land"})
		comps.set_subject_type("PROP-00031", "")
		self.assertEqual(self.stored(), {"sqft": 2058})

	def test_unknown_type_is_refused(self):
		with self.assertRaises(Exception):
			comps.set_subject_type("PROP-00031", "castle")


if __name__ == "__main__":
	unittest.main()
