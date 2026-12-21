"""A fresh, never-contacted lead tops the Today board for NEW_LEAD_HOURS."""

import unittest
from datetime import datetime, timedelta

from crm.tests.frappe_shim import install

install()

from crm.api import daily_standup as ds  # noqa: E402

NOW = datetime(2026, 12, 21, 10, 0)


class NewLeadTests(unittest.TestCase):
	def test_fresh_and_untouched_is_new(self):
		self.assertTrue(ds.is_new_lead(NOW - timedelta(hours=12), False, NOW))

	def test_contacted_is_not_new(self):
		self.assertFalse(ds.is_new_lead(NOW - timedelta(hours=12), True, NOW))

	def test_old_lead_is_not_new(self):
		self.assertFalse(ds.is_new_lead(NOW - timedelta(hours=ds.NEW_LEAD_HOURS + 1), False, NOW))

	def test_missing_creation_is_not_new(self):
		self.assertFalse(ds.is_new_lead(None, False, NOW))


if __name__ == "__main__":
	unittest.main()
