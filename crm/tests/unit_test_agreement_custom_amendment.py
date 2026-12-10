"""Custom Amendment (write your own wording): template resolution and prefill."""

import json
import unittest
from unittest import mock

from crm.tests.frappe_shim import install

shim = install()

from crm.api import agreement as ag  # noqa: E402

FOLDER = ag.TEMPLATE_FOLDER
TEMPLATES = [
	{"id": 10, "name": "Amendment - One Seller", "folder_name": FOLDER},
	{"id": 11, "name": "Amendment - Two Sellers", "folder_name": FOLDER},
	{"id": 50, "name": "Custom Amendment - One Seller", "folder_name": FOLDER},
	{"id": 51, "name": "Custom Amendment - Two Sellers", "folder_name": FOLDER},
	{"id": 52, "name": "Custom Amendment - One Seller", "folder_name": FOLDER, "archived_at": "x"},
	{"id": 99, "name": "Custom Amendment - One Seller", "folder_name": "Default"},
]


def _resp(payload, status=200):
	r = mock.MagicMock()
	r.status_code = status
	r.ok = status < 400
	r.json.return_value = payload
	r.text = json.dumps(payload)
	return r


class ResolveTests(unittest.TestCase):
	def setUp(self):
		shim.conf["docuseal_api_token"] = "t"

	def _resolve(self, **kw):
		with mock.patch.object(ag.requests, "get", return_value=_resp({"data": TEMPLATES})):
			return ag._resolve_template_ids(**kw)

	def test_custom_one_and_two_sellers(self):
		self.assertEqual(self._resolve(want_aif=False, want_two=False, want_custom_amendment=True),
		                 ([50], "Custom Amendment - One Seller"))
		self.assertEqual(self._resolve(want_aif=False, want_two=True, want_custom_amendment=True),
		                 ([51], "Custom Amendment - Two Sellers"))

	def test_plain_amendment_never_picks_custom(self):
		self.assertEqual(self._resolve(want_aif=False, want_two=False, want_amendment=True)[0], [10])
		self.assertEqual(self._resolve(want_aif=False, want_two=True, want_amendment=True)[0], [11])


class CreateTests(unittest.TestCase):
	def _create(self, **kw):
		shim.conf["docuseal_api_token"] = "t"
		lead = {"lead_name": "Priscilla Diaz", "email": "p@example.com", "acq_price": 150000,
		        "closing_date": "2026-11-30"}
		leaddoc = mock.MagicMock()
		leaddoc.get.side_effect = lambda k, d=None: lead.get(k, d)
		user = mock.MagicMock(full_name="Dennis Szafran", email="dennis@groundworkpro.com")
		posted = {}

		def fake_post(url, json=None, **k):
			posted.update(url=url, payload=json)
			return _resp([{"submission_id": 5, "role": r["role"], "name": r.get("name"), "slug": r["role"]}
			              for r in json["submitters"]])

		with mock.patch.object(ag.frappe.db, "exists", return_value=True), \
			mock.patch.object(ag.frappe, "has_permission", return_value=True, create=True), \
			mock.patch.object(ag.frappe, "get_doc", create=True,
			                  side_effect=lambda *a, **k: user if a[0] == "User" else (leaddoc if a[0] == "CRM Lead" else mock.MagicMock())), \
			mock.patch.object(ag, "_full_property_address", return_value="5429 S 18th Ave, Phoenix, AZ 85041"), \
			mock.patch.object(ag, "_binding_agreement_date", return_value="2026-06-30"), \
			mock.patch.object(ag.requests, "get", return_value=_resp({"data": TEMPLATES})), \
			mock.patch.object(ag.requests, "post", side_effect=fake_post):
			out = ag.create_docuseal_agreement("CRM-LEAD-1", template="amendment_custom", **kw)
		return out, posted["payload"]

	def test_wording_prefills_the_box_and_no_price_or_closing(self):
		out, p = self._create(two_sellers="1", amendment_text="  Closing moves to Jan 15, 2027.\nSeller leaves the fridge.  ")
		self.assertEqual(out["template"], "Custom Amendment - One Seller")
		self.assertEqual(p["template_id"], 50)
		self.assertEqual(p["submitters"][0]["values"], {
			"Seller Name(s)": "Priscilla Diaz",
			"Property Address": "5429 S 18th Ave, Phoenix, AZ 85041",
			"Signer Name": "Dennis Szafran",
			"Binding Agreement Date": "2026-06-30",
			"Amendment Terms": "Closing moves to Jan 15, 2027.\nSeller leaves the fridge.",
		})

	def test_blank_wording_is_left_for_the_signing_page(self):
		_, p = self._create(two_sellers="2", seller2_name="Sam Diaz")
		self.assertEqual(p["template_id"], 51)
		self.assertNotIn("Amendment Terms", p["submitters"][0]["values"])
		self.assertEqual([s["role"] for s in p["submitters"]], ["Buyer", "Seller 1", "Seller 2"])


if __name__ == "__main__":
	unittest.main()
