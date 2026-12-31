"""crm.api.knock.url_from_anchor: the "Open in Knock" link on the Today card and
lead page comes from the lead's anchor comment, so call-only leads (no
mirrored texts) still get one."""

import json
import unittest

from crm.tests.frappe_shim import install

install()

from crm.api import knock  # noqa: E402


class UrlFromAnchor(unittest.TestCase):
	def test_stored_link_wins(self):
		url = "https://knock.groundworkpro.com/?lead=tel%2B12052376185"
		self.assertEqual(knock.url_from_anchor(json.dumps({"revision": 1, "knock_id": "tel+12052376185", "knock_url": url})), url)

	def test_built_from_id_when_link_missing(self):
		self.assertEqual(
			knock.url_from_anchor(json.dumps({"revision": 1, "knock_id": "tel+14236774322", "knock_url": ""})),
			"https://knock.groundworkpro.com/?lead=tel%2B14236774322",
		)

	def test_non_https_link_is_not_trusted(self):
		self.assertEqual(
			knock.url_from_anchor(json.dumps({"knock_id": "CRM-LEAD-2026-00001", "knock_url": "javascript:alert(1)"})),
			"https://knock.groundworkpro.com/?lead=CRM-LEAD-2026-00001",
		)

	def test_junk_gives_none(self):
		for content in (None, "", "not json", "[]", json.dumps({"revision": 3})):
			self.assertIsNone(knock.url_from_anchor(content))


if __name__ == "__main__":
	unittest.main()
