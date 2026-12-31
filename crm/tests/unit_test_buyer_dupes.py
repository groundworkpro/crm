"""crm.api.buyer_dupes.is_empty: saving a buyer deletes only an empty seller
lead Knock made for that number (Ruben, CRM-LEAD-2026-02470 / BUY-02678)."""

import unittest

from crm.tests.frappe_shim import install

install()

from crm.api import buyer_dupes  # noqa: E402

RUBEN = {"source": "Knock", "property_address": "Unknown property", "converted": 0, "status": "New"}
NONE = {"notes": 0, "tasks": 0, "calls": 0, "texts": 0, "deals": 0}


class IsEmpty(unittest.TestCase):
	def test_ruben_is_empty(self):
		self.assertTrue(buyer_dupes.is_empty(RUBEN, "Open", NONE))
		self.assertTrue(buyer_dupes.is_empty({**RUBEN, "property_address": ""}, "Lost", NONE))

	def test_not_from_knock(self):
		self.assertFalse(buyer_dupes.is_empty({**RUBEN, "source": "iSpeedToLead"}, "Open", NONE))

	def test_has_a_property(self):
		self.assertFalse(buyer_dupes.is_empty({**RUBEN, "property_address": "12 Oak St"}, "Open", NONE))

	def test_won_or_converted(self):
		self.assertFalse(buyer_dupes.is_empty(RUBEN, "Won", NONE))
		self.assertFalse(buyer_dupes.is_empty({**RUBEN, "converted": 1}, "Open", NONE))

	def test_person_worked_it(self):
		for k in NONE:
			self.assertFalse(buyer_dupes.is_empty(RUBEN, "Open", {**NONE, k: 1}), k)


if __name__ == "__main__":
	unittest.main()
