"""The pure half of address_resolve: geometry, and the address verdict.

`classify_address` is the one piece a human sees the consequences of — it
decides whether a rep gets interrupted — so the cases below are the real prod
strings, not invented ones. The three "different" address cases are exactly the
leads Redfin could not match on 2026-09-19; the "cosmetic" ones are what Google
did to the other 13, which must stay silent.
"""

import inspect
import json
import os
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from crm.tests.frappe_shim import install

install()

from crm.api import address_resolve as ar  # noqa: E402


class Geometry(unittest.TestCase):
	def test_bearing_cardinals(self):
		# Due north, east, south, west from one point.
		self.assertAlmostEqual(ar.bearing(40.0, -80.0, 40.01, -80.0), 0.0, places=1)
		self.assertAlmostEqual(ar.bearing(40.0, -80.0, 40.0, -79.99), 90.0, places=1)
		self.assertAlmostEqual(ar.bearing(40.0, -80.0, 39.99, -80.0), 180.0, places=1)
		self.assertAlmostEqual(ar.bearing(40.0, -80.0, 40.0, -80.01), 270.0, places=1)

	def test_bearing_is_always_in_range(self):
		for dlat, dlng in ((0.01, 0.01), (-0.01, 0.01), (-0.01, -0.01), (0.01, -0.01)):
			h = ar.bearing(33.46, -81.95, 33.46 + dlat, -81.95 + dlng)
			self.assertGreaterEqual(h, 0.0)
			self.assertLess(h, 360.0)

	def test_the_augusta_case(self):
		"""The measured example: the pano is WEST of 824 Forsythe St.

		Standing at the panorama Google picks for the rooftop and turning to the
		house gives ~270 degrees — and 270 is the heading that visibly showed the
		house in the live check, where the hardcoded 0 showed the road.
		"""
		cam = (33.459755, -81.955800)
		house = (33.459755, -81.955570)
		self.assertAlmostEqual(ar.bearing(*cam, *house), 90.0, places=0)
		# ...and from the other side, the reciprocal.
		self.assertAlmostEqual(ar.bearing(*house, *cam), 270.0, places=0)

	def test_metres_matches_the_measured_census_error(self):
		# Lead 00042: census point vs Zillow rooftop, measured at 53m.
		d = ar.metres(33.46023011, -81.95558682, 33.459755, -81.95557)
		self.assertGreater(d, 45)
		self.assertLess(d, 60)


class Ladder(unittest.TestCase):
	"""Who wins, and who never gets asked.

	The ordering is the cost control AND the reason a rep is or is not
	interrupted, so it is pinned here rather than left to the call site.
	"""

	ROOFTOP = {
		"lat": 1.0, "lng": 2.0, "location_type": "ROOFTOP",
		"exact": True, "partial_match": False,
	}

	def test_redfin_wins_outright(self):
		self.assertEqual(
			ar.pick_point(redfin=(33.1, -81.1), zillow=(33.2, -81.2), google=self.ROOFTOP),
			(33.1, -81.1, "redfin"),
		)

	def test_zillow_covers_a_redfin_miss(self):
		self.assertEqual(
			ar.pick_point(redfin=None, zillow=(33.2, -81.2), google=self.ROOFTOP),
			(33.2, -81.2, "zillow"),
		)

	def test_google_only_when_both_miss(self):
		self.assertEqual(
			ar.pick_point(redfin=None, zillow=None, google=self.ROOFTOP),
			(1.0, 2.0, "google"),
		)

	def test_nothing_resolves_to_nothing(self):
		self.assertEqual(ar.pick_point(), (None, None, ""))

	def test_an_interpolated_geocode_is_diagnostic_not_a_parcel(self):
		"""RANGE_INTERPOLATED is the Census bug by another name -- reject it."""
		self.assertEqual(
			ar.pick_point(google={
				"lat": 1.0, "lng": 2.0, "location_type": "RANGE_INTERPOLATED",
				"exact": False, "partial_match": False,
			}),
			(None, None, ""),
		)

	def test_approximate_is_diagnostic_not_a_parcel(self):
		self.assertEqual(
			ar.pick_point(google={
				"lat": 1.0, "lng": 2.0, "location_type": "APPROXIMATE",
				"exact": False, "partial_match": False,
			}),
			(None, None, ""),
		)

	def test_partial_rooftop_is_not_exact(self):
		self.assertEqual(
			ar.pick_point(google={
				"lat": 1.0, "lng": 2.0, "location_type": "ROOFTOP",
				"exact": True, "partial_match": True,
			}),
			(None, None, ""),
		)

	def test_only_explicit_nonpartial_rooftop_wins(self):
		self.assertEqual(
			ar.pick_point(google={
				"lat": 1.0, "lng": 2.0, "location_type": "ROOFTOP",
				"exact": True, "partial_match": False,
			}),
			(1.0, 2.0, "google"),
		)

	def test_a_google_answer_with_no_coordinate_is_no_answer(self):
		self.assertEqual(ar.pick_point(google={"lat": None, "lng": None}), (None, None, ""))


class AddressVerdict(unittest.TestCase):
	def test_identical_is_same(self):
		self.assertEqual(
			ar.classify_address("824 Forsythe St, Augusta, GA 30901",
			                    "824 Forsythe St, Augusta, GA 30901"),
			"same",
		)

	def test_country_suffix_is_not_a_correction(self):
		"""Google appends ', USA' to everything. Prompting on that is noise."""
		self.assertEqual(
			ar.classify_address("602 Baker St, Morristown, TN 37813",
			                    "602 Baker St, Morristown, TN 37813, USA"),
			"same",
		)

	def test_abbreviation_and_punctuation_are_cosmetic(self):
		# The real prod pair: "Heard Av." -> "Heard Ave".
		self.assertIn(
			ar.classify_address("1506 Heard Av., Augusta, GA 30904",
			                    "1506 Heard Ave, Augusta, GA 30904, USA"),
			("same", "cosmetic"),
		)

	def test_vendor_junk_tail_is_cosmetic_not_a_correction(self):
		"""The vendor duplicates part of the street into a fake unit.

		Google strips it. Every word Google kept we already had, in order, so it
		is a cleanup — worth recording, not worth a prompt.
		"""
		for ours, theirs in (
			("124 Stephen Ave Ste Phen, Oviedo, FL 32765",
			 "124 Stephen Ave, Oviedo, FL 32765, USA"),
			("5401 N Flint Ave Fl Int, Tucson, AZ 85704, Arizona",
			 "5401 N Flint Ave, Tucson, AZ 85704, USA"),
		):
			self.assertEqual(ar.classify_address(ours, theirs), "cosmetic", ours)

	def test_missing_city_is_cosmetic(self):
		"""A hand-entered lead is street-only; Google fills the rest in."""
		self.assertEqual(
			ar.classify_address("824 Forsythe St",
			                    "824 Forsythe St, Augusta, GA 30901, USA"),
			"cosmetic",
		)

	def test_a_different_house_number_always_prompts(self):
		self.assertEqual(
			ar.classify_address("824 Forsythe St, Augusta, GA 30901",
			                    "819 Forsythe St, Augusta, GA 30901, USA"),
			"different",
		)

	def test_a_different_street_prompts(self):
		self.assertEqual(
			ar.classify_address("824 Forsythe St, Augusta, GA 30901",
			                    "824 Fenwick St, Augusta, GA 30901, USA"),
			"different",
		)

	def test_a_different_zip_prompts(self):
		self.assertEqual(
			ar.classify_address("824 Forsythe St, Augusta, GA 30901",
			                    "824 Forsythe St, Augusta, GA 30904, USA"),
			"different",
		)

	def test_directionals_are_collapsed_not_dropped(self):
		"""'N' and 'North' are the same road; 'N' and 'S' are not."""
		self.assertIn(
			ar.classify_address("1115 North Holly Ave, Oklahoma City, OK 73127",
			                    "1115 N Holly Ave, Oklahoma City, OK 73127, USA"),
			("same", "cosmetic"),
		)
		self.assertEqual(
			ar.classify_address("1115 N Holly Ave, Oklahoma City, OK 73127",
			                    "1115 S Holly Ave, Oklahoma City, OK 73127, USA"),
			"different",
		)

	def test_no_google_answer_never_prompts(self):
		"""An empty rewrite is not a disagreement — it is silence."""
		self.assertEqual(ar.classify_address("824 Forsythe St, Augusta, GA", ""), "same")
		self.assertEqual(ar.classify_address("824 Forsythe St, Augusta, GA", None), "same")

	def test_a_missing_house_number_is_substantive(self):
		"""Losing the house number means Google geocoded the street, not the house."""
		self.assertEqual(
			ar.classify_address("824 Forsythe St, Augusta, GA 30901",
			                    "Forsythe St, Augusta, GA 30901, USA"),
			"different",
		)


class ServiceContracts(unittest.TestCase):
	def test_exact_endpoint_keeps_cache_and_billing_metadata(self):
		body = {
			"ok": True, "matched": True, "exact": True,
			"lat": 39.1, "lng": -75.2, "normalized": "1 Main St, Town, PA 19000",
			"source": "google", "location_type": "ROOFTOP", "partial_match": False,
			"cache": "hit", "billed": 0, "reason": None,
		}
		with patch.object(ar, "_json_request", return_value=(body, None)) as req:
			out = ar._google_exact("1 Main Street")
		self.assertEqual(out["status"], "exact")
		self.assertEqual(out["cache"], "hit")
		self.assertEqual(out["billed"], 0)
		self.assertEqual(req.call_args.args[:3], ("POST", ar._propwarehouse_base(), "/address/exact"))

	def test_hard_exact_failure_is_retryable_not_no_match(self):
		with patch.object(ar, "_json_request", return_value=(None, "unavailable")):
			self.assertEqual(ar._google_exact("1 Main St"), {
				"status": "transient", "reason": "unavailable",
			})

	def test_honest_no_match_is_authoritative(self):
		body = {"ok": True, "matched": False, "exact": False, "reason": "no_match"}
		with patch.object(ar, "_json_request", return_value=(body, None)):
			out = ar._google_exact("not a house")
		self.assertEqual(out["status"], "no_match")

	def test_old_redfin_server_cannot_guess_point_exactness(self):
		body = {"ok": True, "matched": True, "lat": 1.0, "lng": 2.0,
		        "point_source": "redfin"}
		with patch.object(ar, "_json_request", return_value=(body, None)):
			out = ar._redfin_facts("1 Main St", 1, 2, normalize=True)
		self.assertIsNone(out["point"])

	def test_redfin_point_requires_both_exact_flag_and_source(self):
		body = {"ok": True, "matched": True, "lat": 1.0, "lng": 2.0,
		        "point_exact": True, "point_source": "redfin"}
		with patch.object(ar, "_json_request", return_value=(body, None)):
			out = ar._redfin_facts("1 Main St", 1, 2, normalize=False)
		self.assertEqual(out["point"], (1.0, 2.0))

	def test_seed_point_is_never_promoted_even_if_exact_flag_is_malformed(self):
		body = {"ok": True, "matched": True, "lat": 1.0, "lng": 2.0,
		        "point_exact": True, "point_source": "seed"}
		with patch.object(ar, "_json_request", return_value=(body, None)):
			out = ar._redfin_facts("1 Main St", 1, 2, normalize=True)
		self.assertIsNone(out["point"])

	def test_cached_zillow_opts_out_of_redfin_paid_normalization(self):
		body = {"ok": True, "matched": False}
		with patch.object(ar, "_json_request", return_value=(body, None)) as req:
			ar._redfin_facts("1 Main St", 1, 2, normalize=False)
		params = req.call_args.kwargs["params"]
		self.assertEqual(params["normalize"], 0)

	def test_propwarehouse_url_is_strict_not_redfin_fallback(self):
		with patch.dict(os.environ, {}, clear=True), patch.object(ar.frappe, "conf", {}):
			self.assertEqual(ar._propwarehouse_base(), "")

	def test_no_google_endpoint_or_key_remains_in_crm_module(self):
		source = Path(ar.__file__).read_text()
		self.assertNotIn("maps.googleapis.com", source)
		self.assertNotIn("google_maps_key", source)
		self.assertNotIn("CRM Geocode", source)


class SuggestionKeys(unittest.TestCase):
	class Doc:
		doctype = "CRM Lead"
		name = "LEAD-1"

		def __init__(self, **values):
			self.values = values

		def get(self, key, default=None):
			return self.values.get(key, default)

	def test_dismissal_suppresses_only_the_same_pair(self):
		doc = self.Doc(
			parcel_address_key=ar._address_key("10 Main St"),
			address_suggestion_key=ar._suggestion_key("10 Main St", "12 Main St"),
			address_suggestion_state="dismissed",
		)
		self.assertEqual(ar._suggestion_fields(doc, "10 Main St", "12 Main St"), {})
		new = ar._suggestion_fields(doc, "10 Main St", "14 Main St")
		self.assertEqual(new["address_suggestion_state"], "pending")
		self.assertEqual(new["address_suggested"], "14 Main St")

	def test_address_change_clears_an_unrelated_old_decision(self):
		doc = self.Doc(
			parcel_address_key=ar._address_key("10 Main St"),
			address_suggestion_key="old", address_suggestion_state="dismissed",
		)
		self.assertEqual(
			ar._suggestion_fields(doc, "20 Oak St", ""),
			{"address_suggested": "", "address_suggestion_key": "",
			 "address_suggestion_state": ""},
		)


class CachedZillowOwnership(unittest.TestCase):
	class Doc:
		def get(self, key, default=None):
			return default

	def test_matching_queried_address_is_usable(self):
		facts = {"lat": 1, "lng": 2, "_queried_address": "10 Main St, Town, PA"}
		with patch("crm.api.zillow._cached", return_value=facts), \
		     patch.object(ar, "_full_address", return_value="10 Main St, Town, PA"):
			self.assertEqual(ar._cached_zillow_point(self.Doc()), (1.0, 2.0))

	def test_address_edit_rejects_the_old_house_rooftop(self):
		facts = {"lat": 1, "lng": 2, "_queried_address": "10 Main St, Town, PA"}
		with patch("crm.api.zillow._cached", return_value=facts), \
		     patch.object(ar, "_full_address", return_value="20 Oak St, Town, PA"):
			self.assertIsNone(ar._cached_zillow_point(self.Doc()))

	def test_legacy_cache_without_queried_address_is_untrusted(self):
		with patch("crm.api.zillow._cached", return_value={"lat": 1, "lng": 2}), \
		     patch.object(ar, "_full_address", return_value="10 Main St"):
			self.assertIsNone(ar._cached_zillow_point(self.Doc()))


class ResolutionOrdering(unittest.TestCase):
	class Doc:
		doctype = "CRM Lead"
		name = "LEAD-1"

		def __init__(self):
			self.values = {"address_suggested": ""}

		def get(self, key, default=None):
			return self.values.get(key, default)

	def _patches(self, doc, zillow, redfin, google):
		return (
			patch.object(ar, "_load_subject", return_value=doc),
			patch.object(ar, "_supported", return_value=True),
			patch.object(ar, "_full_address", return_value="10 Main St, Town, PA"),
			patch("crm.api.comps._subject_point", return_value=(1.1, 2.1, True)),
			patch.object(ar, "_cached_zillow_point", return_value=zillow),
			patch.object(ar, "_redfin_facts", return_value=redfin),
			patch.object(ar, "_google_exact", return_value=google),
			patch.object(ar, "_suggestion_fields", return_value={}),
			patch.object(ar, "_persist", return_value=True),
		)

	def test_redfin_exact_beats_matching_cached_zillow_without_google(self):
		doc = self.Doc()
		redfin = {"transient": False, "point": (3.0, 4.0), "normalized": ""}
		google = {"status": "exact", "exact": True, "lat": 5, "lng": 6,
		          "location_type": "ROOFTOP", "partial_match": False}
		patches = self._patches(doc, (1.0, 2.0), redfin, google)
		with patches[0], patches[1], patches[2], patches[3], patches[4], \
		     patches[5] as rf, patches[6] as gx, patches[7], patches[8]:
			out = ar._resolve("LEAD-1")
		self.assertEqual((out["lat"], out["lng"], out["source"]), (3.0, 4.0, "redfin"))
		self.assertEqual(rf.call_args.kwargs["normalize"], False)
		gx.assert_not_called()

	def test_matching_cached_zillow_wins_a_redfin_miss_without_google(self):
		doc = self.Doc()
		redfin = {"transient": False, "point": None, "normalized": ""}
		google = {"status": "exact", "exact": True, "lat": 5, "lng": 6,
		          "location_type": "ROOFTOP", "partial_match": False}
		patches = self._patches(doc, (1.0, 2.0), redfin, google)
		with patches[0], patches[1], patches[2], patches[3], patches[4], \
		     patches[5] as rf, patches[6] as gx, patches[7], patches[8]:
			out = ar._resolve("LEAD-1")
		self.assertEqual((out["lat"], out["lng"], out["source"]), (1.0, 2.0, "zillow"))
		self.assertEqual(rf.call_args.kwargs["normalize"], False)
		gx.assert_not_called()


class IngestAuthorization(unittest.TestCase):
	class Doc:
		doctype = "CRM Lead"
		name = "LEAD-1"

		def __init__(self, creation="2026-09-19 12:00:00"):
			self.creation = creation

		def get(self, key, default=None):
			return getattr(self, key, default)

	def test_matching_after_insert_token_is_the_only_circle_moving_path(self):
		doc = self.Doc()
		with patch.object(ar, "_load_subject", return_value=doc), \
		     patch.object(ar, "_resolve", return_value={"ok": True}) as resolve:
			ar.resolve_at_ingest(doc.name, doc.creation)
		resolve.assert_called_once_with(doc.name, move_centre=True)

	def test_missing_or_stale_creation_token_cannot_move_a_circle(self):
		doc = self.Doc()
		for token in (None, "2026-09-18 12:00:00"):
			with self.subTest(token=token), \
			     patch.object(ar, "_load_subject", return_value=doc), \
			     patch.object(ar, "_resolve") as resolve:
				out = ar.resolve_at_ingest(doc.name, token)
				self.assertEqual(out["reason"], "not an after-insert resolution")
				resolve.assert_not_called()


class ConcurrentSuggestionEdits(unittest.TestCase):
	class Doc:
		doctype = "CRM Lead"
		name = "LEAD-1"

		def __init__(self):
			self.values = {
				"property_address": "10 Main St", "parcel_address_key": ar._address_key("10 Main St"),
				"address_suggested": "12 Main St",
				"address_suggestion_key": ar._suggestion_key("10 Main St", "12 Main St"),
				"address_suggestion_state": "pending",
			}
			self.saved = 0
			self.permissions = []

		def get(self, key, default=None):
			return self.values.get(key, getattr(self, key, default))

		def check_permission(self, permission):
			self.permissions.append(permission)

		def reload(self):
			# Simulate another tab correcting the address after the banner rendered.
			self.values["property_address"] = "20 Oak St"
			return self

		def save(self):
			self.saved += 1

	def _run(self, fn):
		doc = self.Doc()
		with patch.object(ar, "_guard"), \
		     patch.object(ar, "_load_subject", return_value=doc), \
		     patch.object(ar, "_supported", return_value=True), \
		     patch.object(ar, "_full_address", side_effect=lambda d: d.get("property_address")), \
		     patch.object(ar.frappe.db, "set_value") as set_value:
			out = fn(doc.name)
		return doc, out, set_value

	def test_accept_rejects_a_concurrent_address_edit_with_zero_mutation(self):
		doc, out, set_value = self._run(ar.accept_address_suggestion)
		self.assertEqual(out, {"ok": False, "reason": "stale suggestion"})
		self.assertEqual(doc.saved, 0)
		set_value.assert_not_called()
		self.assertIn("write", doc.permissions)

	def test_dismiss_rejects_a_concurrent_address_edit_with_zero_mutation(self):
		doc, out, set_value = self._run(ar.dismiss_address_suggestion)
		self.assertEqual(out, {"ok": False, "reason": "stale suggestion"})
		self.assertEqual(doc.saved, 0)
		set_value.assert_not_called()
		self.assertIn("write", doc.permissions)


class WarmBehavior(unittest.TestCase):
	def test_existing_lead_warm_uses_nonmoving_resolve(self):
		from crm.api import geo

		class Response:
			def raise_for_status(self): pass
			def json(self): return {"queued": True}

		with patch.object(ar, "resolve", return_value={"ok": True, "exact": True}) as normal, \
		     patch.object(ar, "resolve_at_ingest") as ingest, \
		     patch.object(geo, "_enabled", return_value=True), \
		     patch.object(geo, "_lead_point", return_value=(1.0, 2.0)), \
		     patch.object(geo.requests, "post", return_value=Response()):
			out = geo.warm_lead("LEAD-1")
		self.assertTrue(out["ok"])
		normal.assert_called_once_with("LEAD-1")
		ingest.assert_not_called()

	def test_after_insert_token_is_forwarded_to_ingest_resolver(self):
		from crm.api import geo

		class Response:
			def raise_for_status(self): pass
			def json(self): return {}

		with patch.object(ar, "resolve") as normal, \
		     patch.object(ar, "resolve_at_ingest", return_value={"ok": True, "exact": True}) as ingest, \
		     patch.object(geo, "_enabled", return_value=True), \
		     patch.object(geo, "_lead_point", return_value=(1.0, 2.0)), \
		     patch.object(geo.requests, "post", return_value=Response()):
			geo.warm_lead("LEAD-1", ingest_creation="stamp")
		ingest.assert_called_once_with("LEAD-1", "stamp")
		normal.assert_not_called()

	def test_failed_resolution_stops_before_warm_request(self):
		from crm.api import geo

		with patch.object(ar, "resolve", return_value={
			"ok": False, "exact": False, "reason": "not_exact", "retryable": False,
		}), patch.object(geo.requests, "post") as post:
			out = geo.warm_lead("LEAD-1")
		self.assertFalse(out["ok"])
		self.assertEqual(out["reason"], "not_exact")
		post.assert_not_called()

	def test_after_insert_hook_is_the_source_of_the_creation_token(self):
		from crm.api import geo

		class Doc:
			name = "LEAD-1"
			def get(self, key, default=None):
				return "2026-09-19 12:00:00" if key == "creation" else default

		with patch.object(geo, "_enabled", return_value=True), \
		     patch.object(geo.frappe, "enqueue") as enqueue:
			geo.on_lead_insert(Doc())
		self.assertEqual(enqueue.call_args.kwargs["ingest_creation"], "2026-09-19 12:00:00")


class SafetyShape(unittest.TestCase):
	def test_manual_api_has_no_circle_moving_argument(self):
		self.assertEqual(list(inspect.signature(ar.resolve_now).parameters), ["subject"])

	def test_warm_lead_gates_on_exact_resolution_before_posting(self):
		root = Path(__file__).resolve().parents[2]
		source = (root / "crm" / "api" / "geo.py").read_text()
		resolve_at = source.index("resolved = (")
		gate = source.index('if not resolved.get("ok") or not resolved.get("exact")')
		post = source.index('requests.post(')
		self.assertLess(resolve_at, gate)
		self.assertLess(gate, post)

	def test_setup_schema_contains_only_fields_the_orchestrator_uses(self):
		root = Path(__file__).resolve().parents[2]
		setup_path = root.parent / "frappe-crm-deploy" / "scripts" / "setup_geocode.py"
		if not setup_path.exists():
			# The deploy gate runs the suite inside the container, where the
			# sibling ops repo does not exist.
			self.skipTest("frappe-crm-deploy checkout not present")
		setup = setup_path.read_text()
		for field in ar.REQUIRED_FIELDS:
			self.assertIn(f'"fieldname": "{field}"', setup)
		self.assertNotIn('DOCTYPE_NAME = "CRM Geocode"', setup)
		self.assertNotIn('"fieldname": "sv_pano_id"', setup)
		self.assertNotIn('"fieldname": "sv_heading"', setup)


if __name__ == "__main__":
	unittest.main()


class AcceptRecentresAndWarms(unittest.TestCase):
	"""FIX 1: accepting a corrected address is the one sanctioned circle move.

	A human comparing two addresses and choosing the correction is a stronger
	signal than any heuristic. The accept must therefore move the circle to the
	corrected house AND re-warm it -- but only when an exact point actually
	resolves, and never on a dismissal.
	"""

	class Doc:
		doctype = "CRM Lead"
		name = "LEAD-1"

		def __init__(self):
			self.values = {
				"property_address": "10 Main St",
				"parcel_address_key": ar._address_key("10 Main St"),
				"address_suggested": "12 Main St",
				"address_suggestion_key": ar._suggestion_key("10 Main St", "12 Main St"),
				"address_suggestion_state": "pending",
			}
			self.saved = 0
			self.flags = types.SimpleNamespace()

		def get(self, key, default=None):
			return self.values.get(key, getattr(self, key, default))

		def check_permission(self, permission):
			pass

		def reload(self):
			return self

		def save(self):
			self.saved += 1

	def setUp(self):
		ar.frappe.db.columns["CRM Lead"] = set(ar.REQUIRED_FIELDS) | {
			"property_lat", "property_lng",
		}

	def _run_accept(self, resolved):
		doc = self.Doc()
		with patch.object(ar, "_guard"), \
		     patch.object(ar, "_load_subject", return_value=doc), \
		     patch.object(ar, "_supported", return_value=True), \
		     patch.object(ar, "_full_address", side_effect=lambda d: d.get("property_address")), \
		     patch.object(ar, "_resolve", return_value=resolved) as resolve, \
		     patch.object(ar.frappe, "enqueue") as enqueue:
			out = ar.accept_address_suggestion(doc.name)
		return doc, out, resolve, enqueue

	def test_accept_recentres_then_enqueues_the_warm(self):
		resolved = {"ok": True, "exact": True, "centre_moved": True}
		doc, out, resolve, enqueue = self._run_accept(resolved)
		resolve.assert_called_once_with(doc.name, move_centre=True)
		enqueue.assert_called_once()
		kwargs = enqueue.call_args.kwargs
		self.assertEqual(enqueue.call_args.args[0], "crm.api.geo.warm_lead")
		self.assertEqual(kwargs["lead"], doc.name)
		self.assertTrue(kwargs["enqueue_after_commit"])
		self.assertEqual(doc.saved, 1)
		# address_change.on_update must not enqueue a second relocate for it.
		self.assertTrue(doc.flags.address_change_handled)
		self.assertTrue(out["ok"])
		self.assertTrue(out["circle_recentred"])
		self.assertTrue(out["warm_enqueued"])
		self.assertEqual(out["resolved"], resolved)

	def test_accept_without_an_exact_point_moves_and_warms_nothing(self):
		resolved = {"ok": False, "exact": False, "reason": "no exact point"}
		doc, out, resolve, enqueue = self._run_accept(resolved)
		enqueue.assert_not_called()
		self.assertTrue(out["ok"])  # the accept itself stands
		self.assertFalse(out["circle_recentred"])
		self.assertFalse(out["warm_enqueued"])
		self.assertEqual(out["resolved"]["reason"], "no exact point")

	def test_accept_reports_an_unenqueued_warm_when_enqueue_fails(self):
		resolved = {"ok": True, "exact": True, "centre_moved": True}
		doc, out, resolve, enqueue = self._run_accept(resolved)
		# The exception path is exercised separately below; here assert the shape.
		self.assertTrue(out["ok"])
		doc2 = self.Doc()
		with patch.object(ar, "_guard"), \
		     patch.object(ar, "_load_subject", return_value=doc2), \
		     patch.object(ar, "_supported", return_value=True), \
		     patch.object(ar, "_full_address", side_effect=lambda d: d.get("property_address")), \
		     patch.object(ar, "_resolve", return_value=resolved), \
		     patch.object(ar.frappe, "enqueue", side_effect=RuntimeError("redis down")):
			out2 = ar.accept_address_suggestion(doc2.name)
		self.assertTrue(out2["ok"])
		self.assertTrue(out2["circle_recentred"])
		self.assertFalse(out2["warm_enqueued"])

	def test_dismiss_never_recentres_and_never_warms(self):
		doc = self.Doc()
		with patch.object(ar, "_guard"), \
		     patch.object(ar, "_load_subject", return_value=doc), \
		     patch.object(ar, "_supported", return_value=True), \
		     patch.object(ar, "_full_address", side_effect=lambda d: d.get("property_address")), \
		     patch.object(ar, "_resolve") as resolve, \
		     patch.object(ar, "_clear_resolution") as clear, \
		     patch.object(ar.frappe, "enqueue") as enqueue:
			out = ar.dismiss_address_suggestion(doc.name)
		self.assertTrue(out["ok"])
		resolve.assert_not_called()
		enqueue.assert_not_called()
		clear.assert_not_called()

	def test_only_the_accept_resolve_may_move_a_centre(self):
		"""The sanctioned move is a NAMED path, not a new public knob."""
		with patch.object(ar, "_resolve", return_value={"ok": True}) as resolve:
			ar.resolve_after_address_correction("LEAD-1")
		resolve.assert_called_once_with("LEAD-1", move_centre=True)
		# And the manual API still has no way to ask for it.
		self.assertEqual(list(inspect.signature(ar.resolve_now).parameters), ["subject"])


class GeoErrorsRedactInternalUrls(unittest.TestCase):
	"""FIX 2: whitelisted geo endpoints never leak the internal service URL.

	requests embeds the full URL in exception text; the operator keeps the
	traceback in Error Log, the API response gets a stable reason.
	"""

	INTERNAL = "Connection refused: http://172.22.0.1:8110/properties"

	def _assert_redacted(self, out):
		self.assertFalse(out["ok"])
		self.assertNotIn("172.22.0.1", str(out))
		self.assertNotIn("8110", str(out))

	def test_get_parcels(self):
		from crm.api import geo

		with patch.object(geo, "_enabled", return_value=True), \
		     patch.object(geo.requests, "get", side_effect=ConnectionError(self.INTERNAL)):
			out = geo.get_parcels("LEAD-1", bbox="-90,30,-80,40")
		self._assert_redacted(out)
		self.assertEqual(out["reason"], "parcels request failed")

	def test_get_neighborhood(self):
		from crm.api import geo

		with patch.object(geo, "_enabled", return_value=True), \
		     patch.object(geo, "_lead_point", return_value=(1.0, 2.0)), \
		     patch.object(geo.requests, "get", side_effect=ConnectionError(self.INTERNAL)):
			out = geo.get_neighborhood("LEAD-1")
		self._assert_redacted(out)
		self.assertEqual(out["reason"], "properties request failed")

	def test_warm_lead(self):
		from crm.api import geo

		with patch.object(ar, "resolve", return_value={"ok": True, "exact": True}), \
		     patch.object(geo, "_enabled", return_value=True), \
		     patch.object(geo, "_lead_point", return_value=(1.0, 2.0)), \
		     patch.object(geo.requests, "post", side_effect=ConnectionError(self.INTERNAL)):
			out = geo.warm_lead("LEAD-1")
		self._assert_redacted(out)
		self.assertEqual(out["reason"], "warm request failed")

	def test_no_exception_text_reaches_any_geo_response(self):
		from pathlib import Path

		source = (Path(ar.__file__).parent / "geo.py").read_text()
		self.assertNotIn("str(e)", source)


class IngestRetry(unittest.TestCase):
	"""FIX 3: a transient ingest failure retries, bounded, carrying the token."""

	def _warm(self, resolved, **kwargs):
		from crm.api import geo

		with patch.object(ar, "resolve", return_value=resolved) as normal, \
		     patch.object(ar, "resolve_at_ingest", return_value=resolved), \
		     patch.object(geo.frappe, "enqueue") as enqueue:
			out = geo.warm_lead("LEAD-1", **kwargs)
		return out, enqueue, normal

	def test_transient_failure_retries_with_delay_and_the_token(self):
		from crm.api import geo

		resolved = {"ok": False, "exact": False, "reason": "exception", "retryable": True}
		out, enqueue, _ = self._warm(resolved, ingest_creation="stamp")
		self.assertFalse(out["ok"])
		self.assertTrue(out["retry_enqueued"])
		enqueue.assert_called_once()
		kwargs = enqueue.call_args.kwargs
		self.assertEqual(enqueue.call_args.args[0], "crm.api.geo.warm_lead")
		self.assertEqual(kwargs["ingest_creation"], "stamp")
		self.assertEqual(kwargs["ingest_attempt"], 2)
		self.assertEqual(kwargs["delay"], geo.INGEST_RETRY_DELAY_S)

	def test_the_cap_stops_a_forever_retry(self):
		from crm.api import geo

		resolved = {"ok": False, "exact": False, "reason": "exception", "retryable": True}
		out, enqueue, _ = self._warm(
			resolved, ingest_creation="stamp", ingest_attempt=geo.INGEST_MAX_ATTEMPTS)
		self.assertFalse(out["retry_enqueued"])
		enqueue.assert_not_called()

	def test_a_non_retryable_failure_never_retries(self):
		resolved = {"ok": False, "exact": False, "reason": "unresolvable", "retryable": False}
		out, enqueue, _ = self._warm(resolved, ingest_creation="stamp")
		self.assertFalse(out["retry_enqueued"])
		enqueue.assert_not_called()

	def test_a_tokenless_failure_never_retries(self):
		"""Manual warm/backfill carry no creation token: no retry can be minted."""
		resolved = {"ok": False, "exact": False, "reason": "exception", "retryable": True}
		out, enqueue, normal = self._warm(resolved)
		self.assertFalse(out["retry_enqueued"])
		enqueue.assert_not_called()
		normal.assert_called_once_with("LEAD-1")


class AddressIncomplete(unittest.TestCase):
	"""A street with no city and no ZIP is held for the seller to confirm."""

	def check(self, street, city="", zipcode="", state=""):
		return ar.address_incomplete({"property_address": street, "property_city": city,
		                              "property_zip": zipcode, "property_state": state})

	def test_facebook_street_only_is_incomplete(self):
		# CRM-LEAD-2026-02349: the seller typed "1204 3rd st"; state came from the ad market.
		self.assertTrue(self.check("1204 3rd st", state="NC"))

	def test_city_or_zip_field_is_enough(self):
		self.assertFalse(self.check("1204 3rd st", city="Winston-Salem"))
		self.assertFalse(self.check("1204 3rd st", zipcode="27101"))

	def test_full_address_in_the_street_field(self):
		self.assertFalse(self.check("148 Chapel St, Lockport, NY 14094"))
		self.assertFalse(self.check("109 old dingo way thurmond nc 28683"))

	def test_placeholders_and_blanks_are_not_flagged(self):
		self.assertFalse(self.check("Unknown property"))
		self.assertFalse(self.check(""))

