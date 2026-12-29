"""The Realtor estimate (and its realtor.com link) follows the lead's address.

German, 2026-12: after fixing a lead's property address, the Realtor link on
the comps subject still opened the old house -- the lookup was cached for 30
days under the lead name alone.
"""

import unittest
from unittest import mock

from crm.tests.frappe_shim import install

install()

import frappe  # noqa: E402

from crm.api import apivex  # noqa: E402


class CacheKey(unittest.TestCase):
	def test_new_address_new_key(self):
		a = apivex._estimate_cache_key("CRM-LEAD-1", "12 Oak St, Dayton, OH 45402")
		b = apivex._estimate_cache_key("CRM-LEAD-1", "14 Elm St, Dayton, OH 45402")
		self.assertNotEqual(a, b)

	def test_formatting_is_not_a_change(self):
		a = apivex._estimate_cache_key("CRM-LEAD-1", "12 Oak St, Dayton, OH 45402")
		b = apivex._estimate_cache_key("CRM-LEAD-1", "  12 oak st dayton oh 45402 ")
		self.assertEqual(a, b)

	def test_still_per_lead(self):
		a = apivex._estimate_cache_key("CRM-LEAD-1", "12 Oak St")
		b = apivex._estimate_cache_key("CRM-LEAD-2", "12 Oak St")
		self.assertNotEqual(a, b)


class StartEstimate(unittest.TestCase):
	def test_old_address_cache_is_not_served(self):
		old = apivex._estimate_cache_key("L1", "12 Oak St, Dayton, OH")
		store = {old: {"rec": {"matched": True, "href": "https://www.realtor.com/old"}}}
		cache = mock.Mock()
		cache.get_value.side_effect = lambda k: store.get(k)
		doc = {"name": "L1", "property_address": "14 Elm St, Dayton, OH"}
		doc_obj = mock.Mock(name="doc")
		doc_obj.name = "L1"
		doc_obj.get.side_effect = doc.get
		with mock.patch.object(frappe, "cache", return_value=cache, create=True), \
			mock.patch.object(apivex, "_api_key", return_value="k"), \
			mock.patch.object(apivex, "_fetch_estimate", lambda *a: None):
			job = apivex.start_realtor_estimate(doc_obj)
			job["thread"].join(1)
		self.assertNotIn("cached_rec", job)
		self.assertEqual(job["key"], apivex._estimate_cache_key("L1", "14 Elm St, Dayton, OH"))

		doc["property_address"] = "12 Oak St, Dayton, OH"
		with mock.patch.object(frappe, "cache", return_value=cache, create=True), \
			mock.patch.object(apivex, "_api_key", return_value="k"):
			job = apivex.start_realtor_estimate(doc_obj)
		self.assertEqual(job["cached_rec"]["href"], "https://www.realtor.com/old")


if __name__ == "__main__":
	unittest.main()
