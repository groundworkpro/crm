"""Create Agreement prefills seller names from the tax record (Dennis, 2026-12-08)."""

import json
import unittest
from unittest import mock

from crm.tests.frappe_shim import install

shim = install()

from crm.api import agreement as ag  # noqa: E402
from crm.tests.unit_test_agreement_property import LEAD, TEMPLATES, _doc, _resp  # noqa: E402


class OwnerNameTests(unittest.TestCase):
	def test_reapi_two_owners(self):
		raw = json.dumps({"ownerInfo": {"owner1FullName": "Kenneth Reuss", "owner2FullName": "Jean  Reuss"}})
		self.assertEqual(ag._pull_owner_names(raw), ["Kenneth Reuss", "Jean Reuss"])

	def test_reapi_company(self):
		raw = {"ownerInfo": {"companyName": "Curt Allan Realty Llc"}}
		self.assertEqual(ag._pull_owner_names(raw), ["Curt Allan Realty Llc"])

	def test_batchdata_names_and_fullname(self):
		bd = {"owner": {"names": [{"full": "Amy Lee"}, {"first": "Bo", "last": "Lee"}]}}
		self.assertEqual(ag._pull_owner_names(bd), ["Amy Lee", "Bo Lee"])
		self.assertEqual(ag._pull_owner_names({"owner": {"fullName": "Amy Lee"}}), ["Amy Lee"])

	def test_falls_back_to_flat_owner_name(self):
		self.assertEqual(ag._pull_owner_names("not json", "Minnie Wheat & Ophelia Wheat"),
		                 ["Minnie Wheat", "Ophelia Wheat"])
		self.assertEqual(ag._pull_owner_names({}, ""), [])

	def test_dedupes(self):
		raw = {"ownerInfo": {"owner1FullName": "Ann Poe", "owner2FullName": "ANN POE"}}
		self.assertEqual(ag._pull_owner_names(raw), ["Ann Poe"])


class GetSellersTests(unittest.TestCase):
	def _call(self, pulls, **kw):
		leaddoc = _doc(LEAD, "CRM-LEAD-1")
		seen = []

		def get_all(doctype, **k):
			seen.append(k.get("filters"))
			return pulls

		with mock.patch.object(ag.frappe.db, "exists", return_value=True), \
			mock.patch.object(ag.frappe, "has_permission", return_value=True, create=True), \
			mock.patch.object(ag.frappe, "get_doc", create=True, return_value=leaddoc), \
			mock.patch.object(ag.frappe, "get_all", create=True, side_effect=get_all):
			return ag.get_agreement_sellers("CRM-LEAD-1", **kw), seen

	def test_tax_names(self):
		raw = json.dumps({"ownerInfo": {"owner1FullName": "Carlos Bucio", "owner2FullName": "Maria Bucio"}})
		out, seen = self._call([{"owner_name": "x", "raw_response": raw}])
		self.assertEqual(out, {"names": ["Carlos Bucio", "Maria Bucio"], "source": "tax"})
		self.assertEqual(seen[0]["lead"], "CRM-LEAD-1")
		self.assertEqual(seen[0]["property"], ["is", "not set"])

	def test_no_pull_uses_lead(self):
		out, _ = self._call([])
		self.assertEqual(out, {"names": ["Mark Onofri"], "source": "lead"})


class CreateUsesNamesTests(unittest.TestCase):
	def setUp(self):
		shim.conf["docuseal_api_token"] = "t"

	def _create(self, template="standard", **kw):
		leaddoc = _doc(LEAD, "CRM-LEAD-1")
		user = mock.MagicMock(full_name="Dennis Szafran", email="dennis@groundworkpro.com")
		posted = {}

		def get_doc(*a, **k):
			if a and a[0] == "User":
				return user
			if a and a[0] == "CRM Lead":
				return leaddoc
			return mock.MagicMock(name="AGR-1")

		def fake_post(url, json=None, **k):
			posted.update(payload=json)
			return _resp([{"submission_id": 5, "role": "Buyer", "slug": "b"},
			              {"submission_id": 5, "role": "Seller 1", "slug": "s"}])

		with mock.patch.object(ag.frappe.db, "exists", return_value=True), \
			mock.patch.object(ag.frappe.db, "has_column", return_value=True), \
			mock.patch.object(ag.frappe, "has_permission", return_value=True, create=True), \
			mock.patch.object(ag.frappe, "get_doc", create=True, side_effect=get_doc), \
			mock.patch.object(ag.frappe, "get_all", create=True, return_value=[]), \
			mock.patch.object(ag, "_attach_second_seller_contact"), \
			mock.patch.object(ag.requests, "get", return_value=_resp({"data": TEMPLATES + [
				{"id": 12, "name": "Termination", "folder_name": ag.TEMPLATE_FOLDER}]})), \
			mock.patch.object(ag.requests, "post", side_effect=fake_post):
			ag.create_docuseal_agreement("CRM-LEAD-1", template=template, **kw)
		return posted["payload"]

	def test_edited_names_go_on_the_agreement(self):
		p = self._create(two_sellers="2", seller1_name=" Carlos  Bucio ", seller2_name="Maria Bucio")
		buyer = p["submitters"][0]["values"]
		self.assertEqual(buyer["Seller Name(s)"], "Carlos Bucio and Maria Bucio")
		self.assertEqual(p["submitters"][1]["name"], "Carlos Bucio")

	def test_blank_name_falls_back_to_lead(self):
		p = self._create(seller1_name="  ")
		self.assertEqual(p["submitters"][0]["values"]["Seller Name(s)"], "Mark Onofri")


if __name__ == "__main__":
	unittest.main()
