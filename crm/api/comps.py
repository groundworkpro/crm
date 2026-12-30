# Copyright (c) 2026, Groundwork and contributors
# For license information, please see license.txt

"""Comparable sales around a lead's property — the "View comps" map.

Ported from the LeadMarket (istl-buyer) comps view, with one deliberate change:
LeadMarket can only ever draw an ESTIMATED subject location, because iSpeedToLead
gates the real address until you buy the lead, so it plots the centroid of the comp
cloud. We own these leads, so we know the actual parcel — the map centers on the
subject's real geocoded address and the comps arrange themselves around it.

Where the data comes from
-------------------------
The comps themselves are iSpeedToLead's (RentCast-derived) last *asks*, imported
from the LeadMarket inventory by `import_comps_file`. ISTL uses RentCast internally;
we never call the RentCast API. They carry a full street address but no
coordinates, so the importer ships them pre-geocoded.

On every map open we then ask Zillow whether anything is more recent: a ZIP-level
RecentlySold + ForSale search (A), and `/property` on the nearest ISTL pins (B).
See `crm.api.zillow_comps`. Ingested ISTL pins also pick up photos and current
MLS status from the Redfin neighbourhood store (`crm.api.redfin.apply_istl_comps`)
that `geo.warm_lead` already queued at purchase. BatchData remains the last
resort when the pooled index is empty even after that. A ForRent circle is a
separate inventory (`inventory=rentals`) and never mixed into the sale map.

Two layers, because exact-per-lead coverage is thin:
  * a lead we BOUGHT and whose marketplace record we still hold has its own comps
  * everything else is served from the pooled AREA inventory — every comp we have
    anywhere near the subject, which covers ~92% of our leads

The pooled layer is what makes this useful today: matching a CRM lead back to its
marketplace record only works for the ~9% we scraped while they were still for
sale (see `crm.api.comps.LINKAGE_NOTE`).

Recency is a first-class signal, not decoration: a sale from last month says more
about today's value than one from last year, so the UI fades a comp by staleness.
The raw dates are returned untouched and the fade is computed client-side, so the
map and any future report can't disagree about what "recent" means.

Filters, and why they arrive PRE-SET
------------------------------------
An unfiltered radius dump is not a comp set — it is every roof within two miles,
and on a dense ZIP that is 200 pins of condos and mansions around a 900 sqft
bungalow. So the map opens with the filters already set AROUND THIS PROPERTY:
recent, and similar in beds / baths / size / age / type.

The hard part is that a tight, honest filter often matches nothing — our comp
inventory is a pooled area index, not a curated per-lead set. Silently showing an
empty map would be the worst outcome, and silently showing everything would be a
lie about fit. So `_preset_tiers` is a LADDER: the tightest tier that still yields
a usable set wins, and the response says which tier was used and whether it had to
loosen, so the UI can tell the user plainly rather than pretending.
"""

import datetime
import hashlib
import json
import math
import re
import threading
import time
import urllib.parse
import urllib.request

import frappe
from crm.api.comp_provenance import is_adc, shape_pool_row, qualified_address
from frappe import _

DOCTYPE = "CRM Comp"
SALES_ROLES = ("System Manager", "Sales Manager", "Sales User")

#: Fallback when a caller sends no radius. The comps PAGE starts at 0.5 mi and
#: walks out (0.5 → 1 → 2 → 5) until it has a usable set; this 2-mile default is
#: only for older callers that omit the argument entirely.
DEFAULT_RADIUS_MI = 2.0
#: How many comps get a BILLED Zillow sale-history lookup per board load. The
#: board itself is NOT capped (Lance, 2026-09-28): it used to show only the 50
#: nearest, and a dense cluster of sales (2027 Willow Cir, Centerville MN: 421
#: comps in 1/2 mile) pushed every for-sale and pending listing off the map.
#: Now every matched comp is drawn; this number only bounds the spend.
#:
#: 50 is a SPEND decision, measured. Sale history is one billed RapidAPI call per
#: comp on a key shared with istl-buyer's ZIP job. At 25 leads/day against the
#: 57,000/cycle plan, ~53 comps/lead is what the budget affords once istl-buyer's
#: ~10,500 is reserved. Raising it is a one-line dial, but it is a bill.
#:
#: WHO gets the budget is `_history_order`: live listings first (for sale,
#: pending, auction -- the asks the rep is looking for), then picked comps, then
#: the nearest sales. Every other comp still gets its history if the 30-day pin
#: cache holds it (free); otherwise it is marked `sale_history_unchecked`.
SALE_HISTORY_BUDGET = 50
LIVE_STATES = ("for_sale", "pending", "auction")

#: How many matches make a tier "usable". Below this you are not comping, you are
#: reading anecdotes, so the ladder loosens instead of presenting 2 pins as an
#: answer. Five is the smallest set a reviewer can see a middle in.
MIN_USABLE_COMPS = 5

#: Default recency window for OFF-MARKET comps. A sale older than a year is a
#: different market, so the preset never reaches further back than this until the
#: ladder is forced to. Active listings are deliberately exempt — see `_matches`.
DEFAULT_WITHIN_DAYS = 365

#: Clicking a comp can spend two shared RapidAPI requests (property + photos), so
#: keep the normalized result rather than paying again every time another setter
#: opens the same house. A failed/partial lookup gets a short retry window.
DETAIL_CACHE_SECONDS = 30 * 24 * 60 * 60
DETAIL_RETRY_SECONDS = 60 * 60
DETAIL_CACHE_VERSION = 5  # v5 drops galleries Zillow resolved to another town
#: The two BILLED calls behind a gallery (`/property` + `/photos`) are cached on
#: their own, for the full month, the moment Zillow ANSWERS -- even when the
#: answer is one leftover frame. The thin-gallery retry above exists so the
#: Realtor/Redfin rungs get another go; it used to re-bill Zillow every hour
#: too, for a house Zillow had already said has one photo. Off-market solds are
#: mostly one-photo houses, so that was most galleries, every hour, forever.
#: Only a FAILED call (no body at all) gets the short window. Shares the
#: `crm:comp-detail` prefix so `persistent_cache_keys` already keeps it.
DETAIL_ZILLOW_CACHE_VERSION = 2  # v2: street+city+state lookups (v1 sent the street only)
#: Older gallery generations that can be served as the current one without a
#: refetch. {from_version: fn(cached) -> cached | None}; None refuses. A gallery
#: already at 10 photos answered the new ladder; a shorter one was frozen before
#: the next provider was asked, so it refetches once.
DETAIL_MIGRATIONS = {
	2: lambda c: c if len((c or {}).get("photos") or []) > 1 else None,
	3: lambda c: c if len((c or {}).get("photos") or []) >= 10 else None,
	# v4 looked Redfin/Realtor pins up on Zillow by STREET ONLY, so some cached
	# galleries are a same-numbered house in another state. Keep the rest.
	4: lambda c: None if _locality_mismatch((c or {}).get("comp"), (c or {}).get("details")) else c,
}

#: Ask the next photo provider while the gallery is still shorter than this.
#: Redfin, then Zillow, then Realtor. Ten is the bar, not one.
GALLERY_ASK_BELOW = 10

#: Per-lead, TEAM-WIDE record of which comps a human hid or picked. Not per-user:
#: a junk comp is junk for everyone, and "the comps we used" is a deal artifact
#: the next person to open the lead needs to see.
HIDDEN_FIELD = "comps_hidden"
SELECTED_FIELD = "comps_selected"

#: A rep-entered subject square footage. Zillow is sometimes simply wrong about
#: the house being priced ("the square footage is off from what it actually is"),
#: and every downstream number — the preset ladder, the tray deltas, the repair
#: $/sf totals — keys off the subject's sqft. Team-wide like the comp picks: a
#: corrected measurement is correct for everyone.
SQFT_FIELD = "sqft_override"

#: The home types a rep can set on the subject, keyed the way Ask AI stores them
#: (`ai_pricer.HOME_TYPES`, saved under `ai_subject_facts:<lead>`), labelled the way
#: the comps Type filter and the pin glyphs read them. One store for both, so a
#: type fixed on the map is the type Ask AI prices and vice versa.
HOME_TYPE_LABELS = {
	"single_family": "Single Family",
	"townhouse": "Townhouse",
	"condo": "Condo",
	"multi_family": "Multi-Family",
	"manufactured": "Manufactured",
	"land": "Land",
}
_LAND_RX = re.compile(r"\b(land|lot)\b|vacant", re.I)

#: Per-lead, TEAM-WIDE square footage a rep typed in for a COMP (comp docname ->
#: int sqft). Every source sometimes has no living area for a house (Dennis,
#: 2026-10-01: a sold comp with "Living area —" cannot feed the $/sf average), and
#: the rep can usually find it on the listing or the assessor's site.
COMP_SQFT_FIELD = "comps_sqft"

#: Per-lead, TEAM-WIDE condition tag on a picked comp (comp docname -> label).
#: Optional on purpose — picking stays one click; the tag is what a rep adds when
#: the photos told them something the numbers do not carry.
TYPES_FIELD = "comps_types"
COMP_CONDITION_TYPES = (
	"New Build",
	"Fix and Flip",
	"Move-in Ready",
	"Remodel",
	"Full Gut",
	"Teardown",
)

#: The first cut shipped a different vocabulary for a few hours (gw433-gw437);
#: anything stored under it reads back as its nearest current label.
LEGACY_CONDITION_TYPES = {
	"Move-in ready": "Move-in Ready",
	"Fixed up": "Fix and Flip",
	"New build": "New Build",
	"Full rehab / as-is": "Remodel",
	"Full gut": "Full Gut",
}

CENSUS_URL = "https://geocoding.geo.census.gov/geocoder/locations/onelineaddress"
UA = {"User-Agent": "groundwork-crm/1.0 (+groundworkpro.com; comps map)"}

LINKAGE_NOTE = (
	"CRM Lead.vendor_lead_id holds the iSpeedToLead ORDER id, not the lead id. "
	"The lead id lives at order.lead._id in GET /orders/all."
)


def _guard():
	if not any(role in SALES_ROLES for role in frappe.get_roles()):
		frappe.throw(_("Not permitted."), frappe.PermissionError)


def _available() -> bool:
	"""False until the ops setup script has run. Everything degrades to 'no comps'."""
	return bool(frappe.db.exists("DocType", DOCTYPE))


# ---------------------------------------------------------------------------------
# Subject dispatch: a CRM Lead, or a scratch CRM Property (comps without a lead)
# ---------------------------------------------------------------------------------
#: A scratch property is a house someone wants to comp and price WITHOUT making it
#: a lead — a deal being scouted, a neighbour's house, a buyer's ask. It carries
#: the same property/cache/comps columns a CRM Lead does (see ops
#: `setup_properties.py`), so every read and write in this module runs unchanged
#: against it. Dispatch is on the NAME prefix rather than a DB lookup, because
#: these functions sit on the hot path of every map open and a `frappe.db.exists`
#: per call would be a query for a fact the name already states.
SCRATCH_DOCTYPE = "CRM Property"
SCRATCH_PREFIX = "PROP-"


def subject_doctype(name) -> str:
	"""`CRM Property` for a scratch-property name, else `CRM Lead`."""
	return SCRATCH_DOCTYPE if str(name or "").startswith(SCRATCH_PREFIX) else "CRM Lead"


def _load_subject(name):
	"""The subject doc for a lead or scratch-property name; throws if absent.

	An `ADDR-` name is an in-memory subject registered for this request by
	`address_comps.get_address_comps` — comps for a house with no CRM record.
	"""
	from crm.api import address_comps

	if address_comps.is_address_subject(name):
		doc = address_comps.transient_subject(name)
		if doc is None:
			frappe.throw(_("Address subject {0} is not open.").format(name), frappe.DoesNotExistError)
		return doc
	dt = subject_doctype(name)
	if not frappe.db.exists(dt, name):
		frappe.throw(_("{0} {1} does not exist.").format(dt, name), frappe.DoesNotExistError)
	return frappe.get_doc(dt, name)


def address_key(address: str) -> str:
	"""Deterministic, collision-free docname for one property address.

	Deterministic so a re-import updates the same row instead of duplicating it;
	the md5 tail is what keeps two addresses that slugify identically (or that get
	truncated to the same 100 chars) from colliding on a `unique` field.
	"""
	norm = re.sub(r"\s+", " ", (address or "").strip().lower())
	slug = re.sub(r"[^a-z0-9]+", "-", norm).strip("-")[:100]
	return f"{slug}-{hashlib.md5(norm.encode()).hexdigest()[:8]}"


def _haversine_mi(lat1, lng1, lat2, lng2):
	r = 3958.7613
	p1, p2 = math.radians(lat1), math.radians(lat2)
	dp = math.radians(lat2 - lat1)
	dl = math.radians(lng2 - lng1)
	a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
	return 2 * r * math.asin(math.sqrt(a))


# ---------------------------------------------------------------------------------
# Subject property geocoding
# ---------------------------------------------------------------------------------
def _full_address(doc) -> str:
	"""Street + city + state + zip, skipping anything already inside the street line.

	Webhook leads arrive with the whole address in `property_address`; hand-entered
	ones are street-only with the rest in separate fields. Same rule the agreement
	builder uses, and for the same reason: a bare "123 Main St" geocodes to the
	wrong state.
	"""
	parts = [(doc.get("property_address") or "").strip()]
	for key in ("property_city", "property_state", "property_zip"):
		val = (doc.get(key) or "").strip()
		if val and val.lower() not in parts[0].lower():
			parts.append(val)
	return ", ".join(p for p in parts if p)


def _self_merge_keys(doc) -> set:
	"""Address keys that mean "this is the subject itself", for a merge to skip.

	A house is not a comparable for itself. The subject usually sits inside its
	own search radius, so every provider returns it; without this it lands on the
	board at distance 0 as a pill under the subject dot, inflating the count and
	comping the house against itself.

	Both forms are needed because a webhook lead carries the whole address in
	`property_address` while a hand-entered one is street-only — the two produce
	different keys, and a provider may echo either.
	"""
	from crm.api.zillow_comps import merge_key

	keys = {merge_key(doc.get("property_address") or ""), merge_key(_full_address(doc))}
	keys.discard(merge_key(""))
	keys.discard("")
	return keys


def _census_geocode(address: str):
	"""One address -> (lat, lng), or None. Free, US-only, no API key."""
	qs = urllib.parse.urlencode(
		{"address": address, "benchmark": "Public_AR_Current", "format": "json"}
	)
	req = urllib.request.Request(f"{CENSUS_URL}?{qs}", headers=UA)
	try:
		with urllib.request.urlopen(req, timeout=20) as resp:
			body = json.loads(resp.read().decode("utf-8", "replace"))
		matches = (body.get("result") or {}).get("addressMatches") or []
		if not matches:
			return None
		coords = matches[0].get("coordinates") or {}
		return float(coords["y"]), float(coords["x"])
	except Exception:
		# A geocoder outage must not take the lead page with it.
		frappe.log_error(frappe.get_traceback(), "Comps: subject geocode failed")
		return None


def _subject_point(doc):
	"""The lead's real position, geocoded once and cached on the lead.

	Cached because the Census geocoder is free but slow (~1s), and this runs every
	time someone opens the modal. `update_modified=False` so caching a coordinate
	never looks like somebody edited the lead.
	"""
	has_cache = frappe.db.has_column(doc.doctype, "property_lat")
	if has_cache and doc.get("property_lat") and doc.get("property_lng"):
		return float(doc.property_lat), float(doc.property_lng), True

	address = _full_address(doc)
	if not address:
		return None, None, False
	point = _census_geocode(address)
	if not point:
		return None, None, False
	if has_cache:
		try:
			frappe.db.set_value(
				doc.doctype, doc.name,
				{"property_lat": point[0], "property_lng": point[1]},
				update_modified=False,
			)
		except Exception:
			frappe.log_error(frappe.get_traceback(), "Comps: caching subject point failed")
	return point[0], point[1], False


# ---------------------------------------------------------------------------------
# Subject property facts
# ---------------------------------------------------------------------------------
#: iSpeedToLead ships the subject's details as pick-list LABELS, not numbers.
#: Measured across all 764 prod leads, the entire vocabulary is:
#:   bedrooms   "3 Bedroom", "More than 5"
#:   bathrooms  "1.5 Bathroom", "More than 3", "None"
#:   square_footage "1000 - 2000", "5000+", "0 - 500"
#:   year_built "1900-1950", "2010-2022"
_RE_RANGE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(?:-|\u2013|to)\s*(\d+(?:\.\d+)?)\s*$", re.I)
_RE_PLUS = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*\+\s*$")
_RE_MORE = re.compile(r"more\s*than\s*(\d+(?:\.\d+)?)", re.I)
_RE_NUM = re.compile(r"(\d+(?:\.\d+)?)")


def _parse_band(value):
	"""One pick-list label -> (lo, hi, exact) in real numbers, or None.

	Returns the INTERVAL the source actually named, not a midpoint. "1000 - 2000"
	is a 2x band; collapsing it to 1500 would invent precision the data does not
	have and would then be widened again by a tolerance, compounding the fiction.
	`exact` says the source named a single value, which is what lets the preset be
	tight when we really know and loose when we are guessing.
	"""
	if value is None:
		return None
	text = str(value).strip()
	if not text or text.lower() in ("none", "n/a", "na", "not provided", "unknown", "0"):
		return None

	m = _RE_RANGE.match(text)
	if m:
		lo, hi = float(m.group(1)), float(m.group(2))
		return (min(lo, hi), max(lo, hi), False)
	# "5000+" / "More than 5" are open-ended: no upper bound, and NOT exact.
	m = _RE_PLUS.match(text) or _RE_MORE.search(text)
	if m:
		return (float(m.group(1)), None, False)
	m = _RE_NUM.search(text)
	if m:
		n = float(m.group(1))
		return (n, n, True)
	return None


def _band_mid(band):
	"""A single number to DISPLAY for a band (never used to filter)."""
	if not band:
		return None
	lo, hi = band[0], band[1]
	return lo if hi is None else (lo + hi) / 2.0


def _band_label(band, unit="", group=False):
	"""A band as the source named it. `group` adds thousand separators.

	Grouping is opt-in rather than automatic because the same helper labels a YEAR:
	"1,910" is not a year, it is a bug that looks like a price. Only sqft asks for
	it — a bare "1155 sqft" beside comps that all read "1,155 sqft" was the one
	number on the subject card written in a different language from its neighbours.
	"""
	if not band:
		return None
	lo, hi = band[0], band[1]

	def n(v):
		if float(v).is_integer():
			return f"{int(v):,}" if group else str(int(v))
		return f"{v:,g}" if group else f"{v:g}"

	if hi is None:
		return f"{n(lo)}+{unit}"
	if lo == hi:
		return f"{n(lo)}{unit}"
	return f"{n(lo)}–{n(hi)}{unit}"


def _self_listing(doc):
	"""The subject's OWN row in the comp inventory, if we happen to hold one.

	Present for ~5% of leads (13 of a 250-lead prod sample): a lead we bought was
	often scraped while it was itself on the market. When it exists it is the best
	thing we have about the property — real numbers instead of pick-list bands,
	plus what it last listed for and when it left the market.

	NOTE it is looked up by the same deterministic address_key the importer names
	rows with, so this is an exact-address match, never a fuzzy one.
	"""
	if not _available():
		return None
	candidates = []
	street = (doc.get("property_address") or "").strip()
	if street:
		candidates.append(street)
	full = _full_address(doc)
	if full and full != street:
		candidates.append(full)
	for addr in candidates:
		row = frappe.db.get_value(
			DOCTYPE, address_key(addr),
			["name", "address", "price", "status", "listed_date", "removed_date",
			 "days_on_market", "bedrooms", "bathrooms", "square_footage",
			 "year_built", "property_type"],
			as_dict=True,
		)
		if row:
			for key in ("listed_date", "removed_date"):
				if row.get(key):
					row[key] = str(row[key])
			return row
	return None


def redfin_first_cutover():
	"""THE ONLY KNOB: the moment from which leads read Redfin before Zillow.

	Returns a `datetime`, or None meaning OFF for everybody.

	    unset / empty   -> None. Nobody gets Redfin-first. THE DEFAULT, which is
	                       what makes shipping the code a no-op until somebody
	                       decides otherwise.
	    a datetime      -> leads created at or after it are Redfin-first; leads
	                       created before it stay Zillow-first. Both forever.

	    "redfin_first_cutover": "2026-09-19 00:00:00"

	Setting a PAST date opts in everything created since then; setting today opts
	in new work only; removing the key is a full instant rollback with no
	migration, because nothing is written anywhere as a result of this decision.

	WHY A DATE AND NOT A BOOLEAN. The subject's numbers are not display-only —
	beds/baths/sqft/year become `*_band`, `_preset_tiers` turns bands into filter
	windows, and `_matches` drops comps outside them — so which provider answers
	decides WHICH COMPS EXIST on a rep's board. A boolean moves every lead at
	once, including ones a rep has already worked. `creation` is immutable, so
	this instead splits the estate permanently at one instant: a given lead
	answers the same way on every request for the rest of its life, whatever the
	cache is doing and whoever has touched it since.

	FAIL SAFE, LOUDLY. An unparseable value means OFF plus an error log, never an
	exception and never "on": a desk that cannot price a lead because somebody
	fat-fingered site_config is a worse outcome than the cascade staying off.
	The log is written on every call rather than once, deliberately — a typo that
	silently disables an improvement is how it stays broken for a month.

	What this does NOT gate is as important as what it does — see the callers in
	`_subject_facts` and the ladder note in `_shape_detail`.
	"""
	raw = frappe.conf.get("redfin_first_cutover")
	# Emptiness is checked BEFORE parsing because `frappe.utils.get_datetime(None)`
	# returns NOW. Handing it a missing key would read as "the cutover is this
	# instant", i.e. silently ON for all new work — the exact failure the default
	# is supposed to prevent.
	if raw is None or (isinstance(raw, str) and not raw.strip()):
		return None
	try:
		parsed = frappe.utils.get_datetime(raw)
	except Exception:
		parsed = None
	# Not just the exception path: some frappe versions RETURN None for a value
	# they cannot parse rather than raising, and a non-datetime would blow up at
	# the comparison in `_redfin_first_for` instead of here.
	if not isinstance(parsed, datetime.datetime):
		frappe.log_error(
			f"redfin_first_cutover={raw!r} is not a datetime; "
			"Redfin-first subject facts are OFF for every lead until it is fixed.",
			"Comps: bad redfin_first_cutover",
		)
		return None
	return parsed


def _redfin_first_for(doc) -> bool:
	"""The whole rule, in one place: may THIS subject read Redfin first?

	    no cutover configured      -> no, for anybody
	    doc.creation >= cutover    -> yes, forever
	    doc.creation <  cutover    -> no, forever

	The boundary is INCLUSIVE at the cutover instant: a lead created exactly then
	is post-cutover.

	DETERMINISM, which is the whole point of keying on `creation`. The only
	inputs are a site_config constant and an immutable field written once at
	insert. Nothing here consults the cached Redfin record (a pure cache read, so
	a gate touching it would answer differently on a lead's first and second open
	with nobody touching anything), nothing consults rep activity (a gate keyed
	on picks or a saved price would flip a lead's bands AFTER the rep had already
	chosen comps against the old ones), and nothing consults deploy order.

	`creation` arrives as a string from the database and as a datetime from a doc
	in memory, so both are normalised. A doc with NO creation has never been
	inserted, which makes it newer than any configured cutover — treat it as now.
	"""
	cutover = redfin_first_cutover()
	if cutover is None:
		return False
	created = doc.get("creation")
	if not created:
		return True
	try:
		created = frappe.utils.get_datetime(created)
	except Exception:
		created = None
	if not isinstance(created, datetime.datetime):
		# Practically unreachable — `creation` is written by the framework — so this
		# is a bad row rather than bad config, and the safe read of a bad row is the
		# behaviour that shipped before the cascade existed.
		frappe.log_error(
			f"{doc.doctype} {doc.name} has an unreadable `creation`; "
			"treating it as pre-cutover (Zillow-first).",
			"Comps: bad lead creation",
		)
		return False
	return created >= cutover


#: How far Zillow's rooftop may sit from our own point for the house before its
#: answer is read as a DIFFERENT house. Zillow's `/property?address=` resolves
#: loosely: "112 Highland Ave 13203" (Syracuse) came back as 112 Highland Ave,
#: North Syracuse 13212, 5.7 mi away, and the subject card printed that house's
#: 2 bd / 1 ba / 1955 (PROP-00023, 2026-11-05). Measured on prod the same day:
#: 1,141 of 1,154 cached hits sit within 0.25 mi of our point; the tail past
#: 0.5 mi is ten subjects, most of them the wrong-house kind.
ZILLOW_MAX_OFFSET_MI = 0.5

#: `parcel_source` values that are an independent, exact fix on the house.
#: "zillow" is excluded on purpose: a parcel copied from Zillow's own rooftop
#: cannot vouch for Zillow.
_EXACT_PARCEL_SOURCES = ("redfin", "google")

_RE_TRAILING_ZIP = re.compile(r"(?:^|[\s,])(\d{5})(?:-\d{4})?\s*$")


def _zip_of(doc) -> str:
	"""The subject's 5-digit ZIP: the field, else a trailing ZIP on the street
	line. Never "the first 5-digit run" — that is the house number on
	"18067 N Villa Rita Dr"."""
	z = re.sub(r"\D", "", str(doc.get("property_zip") or ""))[:5]
	if len(z) == 5:
		return z
	m = _RE_TRAILING_ZIP.search(str(doc.get("property_address") or "").strip())
	return m.group(1) if m else ""


def _zillow_reference_point(doc, redfin_rec=None):
	"""(lat, lng, kind) to check Zillow's rooftop against, or None.

	Best first: Redfin's own exact point for the matched record, then an exact
	parcel (Redfin/Google), then the comp-circle centre (usually a Census
	geocode: street-interpolated, and occasionally plain wrong — the Dolton IL
	lead's sits 238 mi off while Zillow is right). Only the first two are exact;
	see `_zillow_wrong_house` for why that matters.
	"""
	rec = redfin_rec if (redfin_rec or {}).get("matched") else None
	if rec and rec.get("point_exact") is True:
		lat, lng = _num(rec.get("lat")), _num(rec.get("lng"))
		if lat is not None and lng is not None:
			return lat, lng, "redfin"
	if str(doc.get("parcel_source") or "") in _EXACT_PARCEL_SOURCES:
		lat, lng = _num(doc.get("parcel_lat")), _num(doc.get("parcel_lng"))
		if lat and lng:
			return lat, lng, "parcel"
	lat, lng = _num(doc.get("property_lat")), _num(doc.get("property_lng"))
	if lat and lng:
		return lat, lng, "geocode"
	return None


def _zillow_address_disagrees(doc, zillow) -> bool:
	"""Zillow's own address names another house: other ZIP, number or street."""
	z_zip = re.sub(r"\D", "", str(zillow.get("zip") or ""))[:5]
	ours_zip = _zip_of(doc)
	if len(z_zip) == 5 and ours_zip and z_zip != ours_zip:
		return True
	theirs = str(zillow.get("address") or "").strip()
	if not theirs:
		return False
	from crm.api.address_resolve import classify_address

	return classify_address(_full_address(doc), theirs) == "different"


def _zillow_wrong_house(doc, zillow, redfin_rec=None):
	"""None when Zillow's hit is plausibly this house, else why it is not.

	Rejected only when Zillow's rooftop is more than ZILLOW_MAX_OFFSET_MI from
	our point AND either that point is an exact fix (Redfin / an exact parcel) or
	Zillow's own address disagrees with ours. Distance alone against a Census
	geocode is not enough: that geocode is the wrong one often enough
	(CRM-LEAD-2026-00939) that it must not overrule a same-address hit.

	Read-side only: the cached blob stays as Zillow sent it, so the verdict is
	recomputed each request — the Redfin record arriving later can turn it.
	"""
	if not zillow or not zillow.get("zpid"):
		return None
	zlat, zlng = _num(zillow.get("lat")), _num(zillow.get("lng"))
	ref = _zillow_reference_point(doc, redfin_rec)
	if zlat is None or zlng is None or not ref:
		return None
	dist = _haversine_mi(ref[0], ref[1], zlat, zlng)
	if dist <= ZILLOW_MAX_OFFSET_MI:
		return None
	if ref[2] == "geocode" and not _zillow_address_disagrees(doc, zillow):
		return None
	state_zip = " ".join(str(x).strip() for x in (zillow.get("state"), zillow.get("zip")) if x)
	where = ", ".join(
		str(p).strip() for p in (zillow.get("address"), zillow.get("city"), state_zip)
		if p and str(p).strip()
	)
	return {
		"zpid": str(zillow.get("zpid") or ""),
		"address": where,
		"distance_mi": round(dist, 1),
		"checked_against": ref[2],
	}


def subject_zillow(doc, redfin_rec=None):
	"""(Zillow facts or None, rejection or None) for the subject.

	A rejected hit comes back as a remembered MISS (`{}` plus the queried
	address), so every consumer treats it exactly like "Zillow does not know
	this house": no beds, no Zestimate, no photo, no Street View aim taken from
	the wrong house.
	"""
	from crm.api import zillow as zillow_api

	zillow = zillow_api.facts_for_lead(doc)
	rejected = _zillow_wrong_house(doc, zillow, redfin_rec)
	if rejected:
		zillow = {"_queried_address": (zillow or {}).get("_queried_address") or ""}
	return zillow, rejected


def _fill_from_redfin(subject, rec) -> None:
	"""Cold-load top-up: Zillow has no house and Redfin's record only just
	arrived (nothing was cached when `_subject_facts` ran). Fills the facts the
	seller's pick-list bands or nothing were standing in for, so the card is
	right on the FIRST open; the next open derives them in `_subject_facts`.
	A manual sqft override is never touched. Mutates `subject`."""
	src = subject.setdefault("source", {})
	for key, unit, group in (("beds", "", False), ("baths", "", False),
	                         ("sqft", "", True), ("year_built", "", False)):
		val = _num(rec.get(key))
		if not val or src.get(key) in ("manual", "redfin", "zillow", "listing"):
			continue
		band = (val, val, True)
		subject[f"{key}_band"] = [val, val]
		subject[f"{key}_exact"] = True
		subject[key] = val
		subject[f"{key}_label"] = _band_label(band, unit, group)
		src[key] = "redfin"
	if not subject.get("property_type") and rec.get("property_type"):
		ptype, how = _house_type(rec["property_type"], _built(subject), [])
		subject["property_type"] = ptype
		src["property_type"] = how or "redfin"
		if how:
			subject["property_type_records"] = rec["property_type"]
	subject["has_redfin"] = bool(rec.get("property_id")) or subject.get("has_redfin")


def _subject_facts(doc, redfin_rec=None):
	"""Everything we can honestly say about the subject, best source first.

	1. REDFIN (`redfin_rec`, the cached /facts record) — beds/baths/sqft/year/type,
	   ONLY when `_redfin_first_for(doc)` says so: leads created at or after
	   `redfin_first_cutover`, which is unset and therefore nobody until somebody
	   sets it. Skipped, this rung leaves exactly the Zillow-first cascade that
	   shipped before it, because reordering the subject moves the comp set.
	2. ZILLOW (`crm.api.zillow`) — the same numbers where Redfin has none, plus
	   everything Redfin structurally cannot answer (see below)
	3. its own listing in the comp inventory (real numbers, but a last ASK, and
	   present for only ~5% of leads)
	4. the iSpeedToLead pick-list fields on the lead (bands, not numbers)
	5. the BatchData tax pull (assessed value / annual tax), already on the lead

	Every fact carries the source it came from, because "3 bd" from Redfin, from
	Zillow, from a listing record, and typed into a web form by a motivated seller
	are not the same claim — and the preset filters widen according to which one
	it is.

	WHY REDFIN LEADS, and what the evidence actually is. The benchmark
	(`redfin-scraper-api/bench/README.md`) measures two DIFFERENT things and only
	one of them is an argument for this ordering:

	* ACCURACY, which is. Where all three providers carry a value and disagree,
	  Redfin is the odd one out least often — 12% on sold price against Zillow's
	  42%, and 9% on sqft against Zillow's 52%. So when both have a number, the
	  Redfin one is likelier to be right, and that is what `take` encodes.
	* COVERAGE, which is NOT, for the subject. Zillow reaches the subject more
	  often than Redfin does (67% vs 77% resolved), because the subject is
	  usually an off-market house. The "year built 93.8% vs 0%" figure people
	  quote is about Zillow's COMP SEARCH rows, which carry no year; the
	  subject's Zillow facts come from `/property`, which does. Do not reuse that
	  number here.

	Those two together are why this is a per-field fallthrough and not a
	provider switch: Redfin's value wins when it HAS one, Zillow still answers
	for every field Redfin missed, so the subject gets Redfin's accuracy without
	losing Zillow's reach.

	WHAT STAYS ZILLOW, and why each one is structural rather than a preference:

	* `assessed_value` / taxes — Redfin publishes none (0% vs 90%). Nothing we
	  scrape carries a tax record.
	* `zestimate` / `rent_zestimate` — a different AVM, not a better one. The
	  Redfin Estimate is surfaced separately as `subject.redfin_estimate`;
	  `CompSubjectCard.vue` prints them side by side on purpose.
	* `lot_size` — the service's /facts does NOT return it (only /listings rows
	  do). Taking it from Redfin would replace a populated display string with
	  None, so it stays Zillow's and this is the note saying that is deliberate.
	* `cover_photo` — the SUBJECT photo is the one place Zillow genuinely wins
	  (94% vs Redfin 27%), the opposite of the comp-photo rule in `_shape_detail`.
	* `zpid` / `zillow_lat` / `zillow_lng` / `zillow_queried_address` — identity
	  and the rooftop point the frontend aims Street View with.

	`redfin_rec` is a pure cache read supplied by the caller
	(`redfin.cached_subject_record`). None means "nothing cached yet", which on a
	cold lead is one Zillow-first request — see that function's docstring.
	"""
	listing = _self_listing(doc)
	zillow = None
	zillow_rejected = None
	try:
		zillow, zillow_rejected = subject_zillow(doc, redfin_rec)
	except Exception:
		# A third-party lookup must never take the comps map down with it.
		frappe.log_error(frappe.get_traceback(), "Comps: Zillow facts failed")
	# Only a MATCHED record may answer for the subject. An unmatched or errored
	# record is "Redfin does not know this house", not "the house has no beds".
	redfin_matched = redfin_rec if (redfin_rec or {}).get("matched") else None
	# THE GATE APPLIES HERE AND NOWHERE ELSE IN THIS FUNCTION. Nulling the record
	# at the single point every fact rung reads is what makes a gated-off subject
	# provably identical to the pre-cascade behaviour: `take`, `property_type` and
	# `last_sale` all consult `redfin_facts`, so one assignment closes all three
	# and no future rung can miss the gate by forgetting to check it.
	#
	# The one exception: when Zillow has no house (a miss, a rejected wrong
	# house, or no answer at all) Redfin's record answers for every subject,
	# cutover or not. There is no Zillow number to keep stable, and the
	# alternative is the seller's pick-list bands or nothing (112 Highland Ave,
	# 2026-11-05: Redfin had 4,116 sqft while the card showed blanks).
	zillow_hit = bool((zillow or {}).get("zpid"))
	redfin_facts = redfin_matched if (_redfin_first_for(doc) or not zillow_hit) else None
	facts = {"source": {}}

	def take(key, lead_field, listing_field=None, zillow_key=None, unit="", group=False,
	         redfin_key=None):
		r = (redfin_facts or {}).get(redfin_key or key)
		z = (zillow or {}).get(zillow_key or key)
		listing_val = (listing or {}).get(listing_field or lead_field)
		# Each fact falls through INDEPENDENTLY, so a provider that knows the beds
		# but not the year does not drag the year down with it.
		if r:
			band = (float(r), float(r), True)
			facts["source"][key] = "redfin"
		elif z:
			band = (float(z), float(z), True)
			facts["source"][key] = "zillow"
		elif listing_val:  # importer coerces missing numerics to 0, so 0 == unknown
			band = (float(listing_val), float(listing_val), True)
			facts["source"][key] = "listing"
		else:
			band = _parse_band(doc.get(lead_field))
			if band:
				facts["source"][key] = "lead"
		facts[f"{key}_band"] = list(band[:2]) if band else None
		facts[f"{key}_exact"] = bool(band[2]) if band else False
		facts[key] = _band_mid(band)
		facts[f"{key}_label"] = _band_label(band, unit, group)

	# Each fact falls through INDEPENDENTLY: Zillow returns null for a fact it lacks
	# (measured — a home with bathrooms but no bedrooms), so picking one source for
	# the whole set would throw away good data from the others.
	take("beds", "bedrooms")
	take("baths", "bathrooms")
	# Grouped: the only one of the four that routinely runs to four digits.
	take("sqft", "square_footage", zillow_key="sqft", group=True)
	take("year_built", "year_built")

	# A rep's manual sqft outranks every scraped source. Applied HERE, at the one
	# place subject facts are derived, so the ladder's tolerances, the tray's ±
	# deltas and the calc's repair totals all read the corrected number without any
	# of them knowing an override exists. 0 means "no override" (the column is NOT
	# NULL, so clearing writes 0 — same Int-coercion rule the importer documents).
	override = _sqft_override(doc)
	if override:
		facts["sqft_band"] = [override, override]
		facts["sqft_exact"] = True
		facts["sqft"] = override
		facts["sqft_label"] = _band_label((override, override, True), "", True)
		facts["source"]["sqft"] = "manual"
	facts["sqft_override"] = override or None
	facts["sqft_override_supported"] = _sqft_override_supported(doc.doctype)

	# A rep's beds / baths outrank every source too (the seller's form said 1 bd on
	# a 4 bd house, 5205 Marietta Dr S; Exe, 2026-12-30). Stored with Ask AI's facts
	# like the home type, so the ladder, the tray deltas and Ask AI's runs agree.
	for key, n in _rep_rooms(doc.name).items():
		facts[f"{key}_band"] = [n, n]
		facts[f"{key}_exact"] = True
		facts[key] = n
		facts[f"{key}_label"] = _band_label((n, n, True))
		facts["source"][key] = "manual"

	r_type = (redfin_facts or {}).get("property_type")
	z_type = (zillow or {}).get("property_type")
	l_type = (listing or {}).get("property_type")
	ptype = r_type or z_type or l_type or None
	facts["property_type"] = ptype
	if ptype:
		facts["source"]["property_type"] = (
			"redfin" if r_type else "zillow" if z_type else "listing"
		)
	# A record that says land under a house with living area, beds or a build year
	# is a county record from before the house went up (379 W Maple Ave, Mocksville:
	# Redfin "Vacant Land" with 2,058 sf, 4 bd, built 1966; Zillow single family —
	# the pin wore the land mark and the ladder filtered to land. Exe, 2026-12-18).
	# Same rule as Ask AI's step 1 (comping-computers `decide.fill_type`).
	fixed, how = _house_type(ptype, _built(facts), [("zillow", z_type), ("listing", l_type)])
	if how:
		facts["property_type_records"] = ptype
		facts["property_type"] = fixed
		facts["source"]["property_type"] = how
	# A rep's home type beats every source (set on the subject card or in Ask AI's
	# low-confidence box; both write the same store).
	rep = _rep_home_type(doc.name)
	facts["home_type"] = rep
	if rep:
		if ptype and not facts.get("property_type_records"):
			facts["property_type_records"] = ptype
		facts["property_type"] = HOME_TYPE_LABELS[rep]
		facts["source"]["property_type"] = "manual"

	# The headline: what it actually SOLD for, and when. A Public Record transaction
	# out of Zillow's priceHistory is a far stronger claim than the comp inventory's
	# last ask, so it is kept separate and labelled a sale rather than folded in.
	#
	# Redfin leads here on coverage (96.5% vs 81%) but ONLY WHEN IT CARRIES A
	# SOLD DATE. `price` on a /facts row is the last recorded sale for an
	# off-market house and the ASKING price for a live listing, and the two are
	# indistinguishable without `sold_date`. Taking it unguarded would print a
	# current ask under a "sold for" label — the precise confusion the comment
	# above exists to prevent.
	r_sale = None
	if redfin_facts and redfin_facts.get("sold_date") and _num(redfin_facts.get("price")):
		r_sale = {
			"price": _num(redfin_facts.get("price")),
			"date": str(redfin_facts.get("sold_date")),
		}
	facts["last_sale"] = r_sale or (zillow or {}).get("last_sale") or None
	if r_sale:
		facts["source"]["last_sale"] = "redfin"
	elif facts["last_sale"]:
		facts["source"]["last_sale"] = "zillow"
	# Zillow-only by construction — see the docstring. `lot_size` in particular is
	# NOT a preference: /facts does not return it, so Redfin has nothing to offer.
	facts["zestimate"] = (zillow or {}).get("zestimate") or None
	facts["rent_zestimate"] = (zillow or {}).get("rent_zestimate") or None
	facts["lot_size"] = (zillow or {}).get("lot_size") or None
	facts["zpid"] = (zillow or {}).get("zpid") or None
	# A cached miss is `{}` (plus `_queried_address`) and must not read as a hit.
	facts["has_zillow"] = bool(facts["zpid"])
	# Zillow answered for this subject at all: a hit, a miss or a rejected wrong
	# house. A presence flag for `redfin.subject_has_vendor_facts`. A Zillow MISS
	# is exactly when the Redfin record matters most, and without this flag a
	# cold miss (no zpid, no cached Redfin record yet) never fetched it at all.
	facts["zillow_answered"] = zillow is not None
	facts["zillow_rejected"] = zillow_rejected
	# Sibling flag for `redfin.subject_has_vendor_facts`, so a subject Redfin
	# resolved but Zillow did not still gets its record fetched — and with it the
	# Redfin Estimate and the listing URL, which ride the same fetch.
	#
	# DELIBERATELY UNGATED, and reads `redfin_matched` rather than the gated
	# `redfin_facts`. This is a PRESENCE flag, not a fact value: it says a record
	# exists, never what is in it. It reaches `subject_has_vendor_facts` (the
	# fetch gate widened in 3447bda04) and nothing else — no band, no filter
	# window, no displayed number — so it cannot move a comp. Gating it would
	# narrow that gate back down for no gain.
	facts["has_redfin"] = bool(redfin_matched and redfin_matched.get("property_id"))
	facts["zillow_queried_address"] = (zillow or {}).get("_queried_address") or ""
	# May be "" here: leads cached before `cover_photo` was carried have no key.
	# `get_lead_comps` fills the gap from the area search's self-match afterwards,
	# so neither path spends a request on a picture.
	facts["cover_photo"] = (zillow or {}).get("cover_photo") or ""
	# Rooftop, when Zillow has one. Census geocode is street-interpolated; the
	# pair is what lets Street View stand on the street and look at the house.
	zlat, zlng = _num((zillow or {}).get("lat")), _num((zillow or {}).get("lng"))
	facts["zillow_lat"] = zlat
	facts["zillow_lng"] = zlng

	# What it last asked, and when it left the market. Deliberately NOT called a
	# sale price: this inventory carries the last LIST price, and going off-market
	# is not a confirmed close. The UI repeats that caveat rather than burying it.
	if listing:
		facts["last_listing"] = {
			"price": listing.get("price") or None,
			"status": listing.get("status"),
			"listed_date": listing.get("listed_date"),
			"removed_date": listing.get("removed_date"),
			"days_on_market": listing.get("days_on_market") or None,
		}
		facts["self_comp_key"] = listing.get("name")
	else:
		facts["last_listing"] = None
		facts["self_comp_key"] = None

	# Straight off the lead — seller-stated or BatchData, both already displayed
	# elsewhere on the page, so the popup is not inventing a new source of truth.
	facts["condition"] = (doc.get("property_condition") or "").strip() or None
	for key in ("assessed_value", "annual_tax", "asking_price"):
		val = doc.get(key)
		if isinstance(val, str):
			val = val.strip()
			val = val if val and val.lower() not in ("not provided", "none", "n/a") else None
		facts[key] = val or None
	# BatchData's assessed value costs $0.22 a pull and is only fetched on demand;
	# Zillow ships one with the facts we already have, so it fills the gap for free.
	if not facts.get("assessed_value") and (zillow or {}).get("tax_assessed_value"):
		facts["assessed_value"] = zillow["tax_assessed_value"]
		facts["source"]["assessed_value"] = "zillow"
	return facts


# ---------------------------------------------------------------------------------
# Filters
# ---------------------------------------------------------------------------------
def _num(v):
	try:
		n = float(v)
	except (TypeError, ValueError):
		return None
	return n if math.isfinite(n) else None


def _is_active(status) -> bool:
	"""Exact match — a substring test would read "Inactive" as active."""
	return str(status or "").strip().lower() == "active"


def _recency_days(row, today):
	"""Days since this comp last said anything about the market.

	An off-market comp is dated by when it LEFT (the transaction); a live one by
	when it listed. Same rule the map's fade uses, so a comp that looks fresh can
	never be filtered out as stale, or vice versa.
	"""
	if _is_active(row.get("status")):
		if row.get("listed_date"):
			return max(0, frappe.utils.date_diff(today, row["listed_date"]))
		dom = _num(row.get("days_on_market"))
		return dom if dom is not None else None
	if row.get("removed_date"):
		return max(0, frappe.utils.date_diff(today, row["removed_date"]))
	age = _num(row.get("days_old"))
	if age is not None and age > 0:
		return age
	if row.get("listed_date"):
		return max(0, frappe.utils.date_diff(today, row["listed_date"]))
	return None


def _coerce_filters(filters):
	"""Accept a dict or a JSON string (frappe hands whitelisted args either way)."""
	if not filters:
		return None
	if isinstance(filters, str):
		try:
			filters = json.loads(filters)
		except Exception:
			return None
	return filters if isinstance(filters, dict) else None


def _matches(row, f, today):
	"""Does one comp pass the filter set? Unknown values never silently fail.

	The importer coerces a missing number to 0, so 0 means "not known", not "zero
	bedrooms". A comp with an unknown year built is not evidence that it fails a
	year filter — excluding it would quietly drop real sales for missing metadata,
	so an unknown passes and the pin carries no claim about that fact.
	"""
	status = f.get("status")
	if status == "sold" and _is_active(row.get("status")):
		return False
	if status == "active" and not _is_active(row.get("status")):
		return False

	# Recency gates OFF-MARKET comps ONLY. A sale from three years ago is a
	# different market, but a house that has sat on the market for 18 months is
	# live evidence about what is being asked TODAY — dropping it for being "old"
	# would hide exactly the stale listings that tell you the area is not moving.
	within = _num(f.get("within_days"))
	if within and not _is_active(row.get("status")):
		days = _recency_days(row, today)
		if days is not None and days > within:
			return False

	for key, field in (
		("beds", "bedrooms"), ("baths", "bathrooms"),
		("sqft", "square_footage"), ("year", "year_built"), ("price", "price"),
	):
		val = _num(row.get(field))
		if not val:  # 0 / None == unknown
			continue
		lo, hi = _num(f.get(f"{key}_min")), _num(f.get(f"{key}_max"))
		if lo is not None and val < lo:
			return False
		if hi is not None and val > hi:
			return False

	types = f.get("property_types")
	if types:
		if isinstance(types, str):
			types = [types]
		wanted = {str(t).strip().lower() for t in types if str(t).strip()}
		if wanted:
			actual = str(row.get("property_type") or "").strip().lower()
			if actual and actual not in wanted:
				return False
	return True


def _widen(band, pct=None, flat=None, floor=None):
	"""Grow an interval by a fraction of it and/or a flat amount.

	The band is the SOURCE's interval, so widening a wide band stays wide: a
	seller who said "1000 - 2000 sqft" gets a looser filter than a listing that
	said 1406, which is the correct amount of confidence in each.
	"""
	if not band:
		return None, None
	lo, hi = band[0], band[1]
	span = (hi - lo) if hi is not None else 0
	base = hi if hi is not None else lo
	pad = 0.0
	if pct:
		pad += base * pct
	if flat:
		pad += flat
	lo_out = max(floor, lo - pad) if floor is not None else lo - pad
	hi_out = None if hi is None else hi + pad
	return round(lo_out, 2), (None if hi_out is None else round(hi_out, 2))


def _preset_tiers(facts, radius):
	"""Filters pre-set around THIS property, tightest first.

	Each tier is a complete filter set, not a delta, so what the UI shows is
	exactly what ran. The ladder exists because a strict "recent and similar"
	filter genuinely matches nothing on plenty of leads — our comps are a pooled
	area index, not a curated per-lead set — and an empty map with no explanation
	is worse than a loose one that says so.
	"""
	beds, baths = facts.get("beds_band"), facts.get("baths_band")
	sqft, year = facts.get("sqft_band"), facts.get("year_built_band")
	ptype = facts.get("property_type")
	has_shape = any((beds, baths, sqft, year))

	tiers = []

	def tier(key, label, within, b_pad, ba_pad, sq_pct, yr_pad, use_type):
		f = {"status": "all", "within_days": within, "radius_mi": radius}
		if b_pad is not None:
			f["beds_min"], f["beds_max"] = _widen(beds, flat=b_pad, floor=0)
		if ba_pad is not None:
			f["baths_min"], f["baths_max"] = _widen(baths, flat=ba_pad, floor=0)
		if sq_pct is not None:
			f["sqft_min"], f["sqft_max"] = _widen(sqft, pct=sq_pct, floor=0)
		if yr_pad is not None:
			f["year_min"], f["year_max"] = _widen(year, flat=yr_pad)
		if use_type and ptype:
			f["property_types"] = [ptype]
		tiers.append({"key": key, "label": label, "filters": f})

	# The window opens at 12 months and STAYS there while the shape loosens: a
	# poorly-matching sale from this year beats a well-matching one from 2022, so
	# similarity is spent before recency is.
	if has_shape:
		tier("similar", _("Last 12 months · similar"), DEFAULT_WITHIN_DAYS, 1, 1, 0.25, 20, True)
		tier("wider", _("Last 12 months · wider"), DEFAULT_WITHIN_DAYS, 1, 1, 0.35, 30, True)
		tier("loose", _("Last 2 years · loosely similar"), 730, 2, None, 0.50, None, False)
	else:
		# Nothing is known about the subject, so "similar" has no meaning here and
		# pretending otherwise would filter on air. Recency is still real.
		tier("recent", _("Last 12 months"), DEFAULT_WITHIN_DAYS, None, None, None, None, False)
		tier("loose", _("Last 2 years"), 730, None, None, None, None, False)
	tiers.append({
		"key": "all",
		"label": _("Everything nearby"),
		"filters": {"status": "all", "radius_mi": radius},
	})
	return tiers


def _rental_preset_tiers(facts, radius):
	"""Rental ladder: similarity only. Recency is for sales; these are live asks."""
	beds, baths = facts.get("beds_band"), facts.get("baths_band")
	sqft, year = facts.get("sqft_band"), facts.get("year_built_band")
	ptype = facts.get("property_type")
	has_shape = any((beds, baths, sqft, year))

	tiers = []

	def tier(key, label, b_pad, ba_pad, sq_pct, yr_pad, use_type):
		f = {"status": "active", "radius_mi": radius}
		if b_pad is not None:
			f["beds_min"], f["beds_max"] = _widen(beds, flat=b_pad, floor=0)
		if ba_pad is not None:
			f["baths_min"], f["baths_max"] = _widen(baths, flat=ba_pad, floor=0)
		if sq_pct is not None:
			f["sqft_min"], f["sqft_max"] = _widen(sqft, pct=sq_pct, floor=0)
		if yr_pad is not None:
			f["year_min"], f["year_max"] = _widen(year, flat=yr_pad)
		if use_type and ptype:
			f["property_types"] = [ptype]
		tiers.append({"key": key, "label": label, "filters": f})

	if has_shape:
		tier("similar", _("Similar rentals"), 1, 1, 0.25, 20, True)
		tier("wider", _("Wider rentals"), 1, 1, 0.35, 30, True)
		tier("loose", _("Loosely similar rentals"), 2, None, 0.50, None, False)
	else:
		tier("nearby", _("Nearby rentals"), None, None, None, None, False)
	tiers.append({
		"key": "all",
		"label": _("Every rental nearby"),
		"filters": {"status": "active", "radius_mi": radius},
	})
	return tiers


# ---------------------------------------------------------------------------------
# Human judgement: hidden / selected comps
# ---------------------------------------------------------------------------------
def _state_supported(dt="CRM Lead") -> bool:
	"""False until the ops script adds the fields; everything degrades quietly.

	`dt` is the SUBJECT doctype — a scratch CRM Property carries the same
	columns from birth, so it must not be gated on whether the LEAD has them."""
	return frappe.db.has_column(dt, HIDDEN_FIELD) and frappe.db.has_column(dt, SELECTED_FIELD)


def _sqft_override_supported(dt="CRM Lead") -> bool:
	"""False until the ops script adds `sqft_override`; facts fall back to Zillow."""
	return frappe.db.has_column(dt, SQFT_FIELD)


def _sqft_override(doc):
	"""The rep-entered subject sqft, or None. 0/blank/garbage all mean none."""
	if not _sqft_override_supported(doc.doctype):
		return None
	val = _num(doc.get(SQFT_FIELD))
	return int(val) if val and val > 0 else None


@frappe.whitelist()
def set_subject_sqft(lead, sqft=None):
	"""Set (or clear) the subject's manual square footage. Team-wide, like picks.

	Blank/0 clears the override, reverting the facts to Zillow/listing/lead. The
	column is an Int and Frappe declares those NOT NULL, so "cleared" is stored as
	0 — which is falsy and never a real square footage, so nothing downstream can
	mistake it for a measurement.
	"""
	_guard()
	if not frappe.db.exists(subject_doctype(lead), lead):
		frappe.throw(_("Lead {0} does not exist.").format(lead), frappe.DoesNotExistError)
	if not _sqft_override_supported(subject_doctype(lead)):
		return {"ok": False, "error": "sqft_override field is missing"}

	val = 0
	if sqft not in (None, ""):
		n = _num(sqft)
		if n is None or n < 0 or n > 100000:
			frappe.throw(_("Square footage must be a positive number."))
		val = int(n)

	# db.set_value, not doc.save: same reasoning as set_comp_state — a fact
	# correction must not run SLA/assignment hooks or read as a lead edit.
	frappe.db.set_value(subject_doctype(lead), lead, SQFT_FIELD, val, update_modified=False)
	return {"ok": True, "sqft": val or None}


def _built(facts) -> bool:
	"""True when a real source (not the seller's pick-list bands) gives the subject
	living area, bedrooms or a year built, i.e. there is a house on the lot."""
	src = facts.get("source") or {}
	return any(
		_num(facts.get(k)) and src.get(k) in ("redfin", "zillow", "listing", "manual")
		for k in ("sqft", "beds", "year_built")
	)


def _house_type(ptype, built, others):
	"""(type, how) for a subject whose record says land while a house stands on it:
	the first non-land type from `others` [(source, type)], else Single Family
	(how = "default"). (ptype, None) when there is nothing to correct."""
	if not ptype or not built or not _LAND_RX.search(str(ptype)):
		return ptype, None
	for how, t in others:
		if t and not _LAND_RX.search(str(t)):
			return t, how
	return "Single Family", "default"


def _rep_home_type(name):
	"""The home type a rep set for this subject (an `ai_pricer.HOME_TYPES` key), or None."""
	try:
		from crm.api import ai_pricer

		t = ai_pricer.subject_facts(name).get("type")
	except Exception:
		return None
	return t if t in HOME_TYPE_LABELS else None


def _rep_rooms(name):
	"""{'beds': int, 'baths': float} a rep set for this subject (either may be absent)."""
	try:
		from crm.api import ai_pricer

		f = ai_pricer.subject_facts(name)
	except Exception:
		return {}
	return {k: f[k] for k in ("beds", "baths") if f.get(k)}


def _room_count(val, what, step):
	"""None for blank (clear), else a count in `step` increments, 0 < n <= 50."""
	if val in (None, ""):
		return None
	n = _num(val)
	if n is None or n <= 0 or n > 50 or (n / step) != int(n / step):
		frappe.throw(_("{0} must be a positive number.").format(what))
	return int(n) if float(n).is_integer() else float(n)


@frappe.whitelist()
def set_subject_rooms(lead, beds=None, baths=None):
	"""Set the subject's bedrooms and bathrooms. Team-wide, like the sqft and type.

	Blank clears that one back to the records. Stored with Ask AI's subject facts
	(`ai_subject_facts:<lead>`), so Ask AI's next run on the lead uses the same
	numbers. Baths take halves (2.5)."""
	_guard()
	dt = subject_doctype(lead)
	if not frappe.db.exists(dt, lead):
		frappe.throw(_("Lead {0} does not exist.").format(lead), frappe.DoesNotExistError)
	new = {"beds": _room_count(beds, _("Bedrooms"), 1), "baths": _room_count(baths, _("Bathrooms"), 0.5)}
	from crm.api import ai_pricer

	facts = ai_pricer.subject_facts(lead)
	for k, v in new.items():
		if v is None:
			facts.pop(k, None)
		else:
			facts[k] = v
	frappe.db.set_default(ai_pricer.FACTS_KEY + lead, json.dumps(facts))
	return {"ok": True, "beds": facts.get("beds"), "baths": facts.get("baths")}


@frappe.whitelist()
def set_subject_type(lead, home_type=None):
	"""Set (or clear, with blank) the subject's home type. Team-wide, like the sqft.

	Stored with the facts a rep types into Ask AI (`ai_subject_facts:<lead>`), so the
	map pin, the Type filter ladder and every later Ask AI run all use it. Takes an
	`ai_pricer.HOME_TYPES` key or its label ("Single Family")."""
	_guard()
	dt = subject_doctype(lead)
	if not frappe.db.exists(dt, lead):
		frappe.throw(_("Lead {0} does not exist.").format(lead), frappe.DoesNotExistError)
	key = None
	if home_type not in (None, ""):
		by_label = {v.lower(): k for k, v in HOME_TYPE_LABELS.items()}
		key = home_type if home_type in HOME_TYPE_LABELS else by_label.get(str(home_type).strip().lower())
		if not key:
			frappe.throw(_("Unknown home type {0}.").format(home_type))
	from crm.api import ai_pricer

	facts = ai_pricer.subject_facts(lead)
	if key:
		facts["type"] = key
	else:
		facts.pop("type", None)
	frappe.db.set_default(ai_pricer.FACTS_KEY + lead, json.dumps(facts))
	return {"ok": True, "home_type": key, "property_type": HOME_TYPE_LABELS.get(key)}


def _comp_sqft_supported(dt="CRM Lead") -> bool:
	"""False until the ops script adds `comps_sqft`; comps keep their scraped sqft."""
	return frappe.db.has_column(dt, COMP_SQFT_FIELD)


def _load_comp_sqft(doc) -> dict:
	"""comp docname -> rep-entered sqft for this lead. Garbage entries are dropped."""
	if not _comp_sqft_supported(doc.doctype):
		return {}
	raw = doc.get(COMP_SQFT_FIELD)
	if not raw:
		return {}
	try:
		val = json.loads(raw)
	except Exception:
		return {}
	if not isinstance(val, dict):
		return {}
	out = {}
	for k, v in val.items():
		n = _num(v)
		if n and 0 < n <= 100000:
			out[str(k)] = int(n)
	return out


def _apply_comp_sqft(rows, overrides):
	"""Stamp the manual sqft over each matching row, keeping what the source said.

	Run twice in `get_lead_comps`: before the filters (so the sqft tiers and the
	fit read the corrected number) and again at the end, because the Zillow pin
	refresh and sale-history passes may write a scraped sqft back over the row.
	"""
	if not overrides:
		return
	for row in rows or []:
		val = overrides.get(row.get("name"))
		if not val:
			continue
		if row.get("sqft_source") != "manual":
			row["sqft_original"] = row.get("square_footage") or None
		row["square_footage"] = val
		row["sqft_source"] = "manual"


@frappe.whitelist()
def set_comp_sqft(lead, comp, sqft=None):
	"""Set (or clear, with blank/0) one comp's square footage for this lead.

	For the comp whose sources had no living area (or a wrong one). Team-wide like
	the picks and condition tags. Kept per lead rather than on the comp itself:
	most comps are not stored rows (Zillow/Redfin/BatchData pins are rebuilt on
	every load), and a rep's correction should not silently rewrite other deals.
	"""
	_guard()
	if not frappe.db.exists(subject_doctype(lead), lead):
		frappe.throw(_("Lead {0} does not exist.").format(lead), frappe.DoesNotExistError)
	if not _comp_sqft_supported(subject_doctype(lead)):
		return {"ok": False, "error": "comps_sqft field is missing"}
	comp = str(comp or "").strip()
	if not comp:
		frappe.throw(_("Which comp?"))

	val = 0
	if sqft not in (None, ""):
		n = _num(sqft)
		if n is None or n < 0 or n > 100000:
			frappe.throw(_("Square footage must be a positive number."))
		val = int(n)

	doc = _load_subject(lead)
	sizes = _load_comp_sqft(doc)
	if val:
		sizes[comp] = val
	else:
		sizes.pop(comp, None)
	frappe.db.set_value(
		subject_doctype(lead), lead, COMP_SQFT_FIELD, json.dumps(sizes, sort_keys=True),
		update_modified=False,
	)
	return {"ok": True, "comp": comp, "sqft": val or None}


def _types_supported(dt="CRM Lead") -> bool:
	"""False until the ops script adds `comps_types`; tags degrade quietly."""
	return frappe.db.has_column(dt, TYPES_FIELD)


def _load_types(doc) -> dict:
	"""comp docname -> condition label for this lead. Unknown labels are dropped
	on read, so a bad historical write can never render an off-vocabulary chip."""
	if not _types_supported(doc.doctype):
		return {}
	raw = doc.get(TYPES_FIELD)
	if not raw:
		return {}
	try:
		val = json.loads(raw)
	except Exception:
		return {}
	if not isinstance(val, dict):
		return {}
	out = {}
	for k, v in val.items():
		label = LEGACY_CONDITION_TYPES.get(str(v), str(v))
		if label in COMP_CONDITION_TYPES:
			out[str(k)] = label
	return out


@frappe.whitelist()
def set_comp_type(lead, comp, comp_type=None):
	"""Tag one picked comp's condition (New Build … Teardown), or clear it.

	Optional by design — picking a comp stays one click and this is a second,
	separate judgement. Team-wide for the same reason the picks are: "the comps we
	priced off, and what state they were in" is a deal artifact, not a view setting.
	"""
	_guard()
	if not frappe.db.exists(subject_doctype(lead), lead):
		frappe.throw(_("Lead {0} does not exist.").format(lead), frappe.DoesNotExistError)
	if not _types_supported(subject_doctype(lead)):
		return {"ok": False, "error": "comps_types field is missing"}

	ct = (comp_type or "").strip()
	if ct and ct not in COMP_CONDITION_TYPES:
		frappe.throw(_("Unknown comp condition {0}").format(ct))

	doc = _load_subject(lead)
	types = _load_types(doc)
	comp = str(comp)
	if ct:
		types[comp] = ct
	else:
		types.pop(comp, None)

	frappe.db.set_value(
		subject_doctype(lead), lead, TYPES_FIELD, json.dumps(types, sort_keys=True), update_modified=False
	)
	return {"ok": True, "comp": comp, "comp_type": ct or None}


#: Which value a picked comp feeds in the offer calculator: the after-repair
#: value (a flip, a new build), the as-is value (a gut job), or both. Dennis,
#: 2026-12-11: a flip and a full gut were averaged together. The condition tag
#: decides by default (COMP_ROLE_BY_TYPE, untagged = both, which is the old single
#: average); this field holds only a rep's override, team-wide like the tags.
ROLES_FIELD = "comps_roles"
COMP_ROLES = ("arv", "asis", "both")
COMP_ROLE_BY_TYPE = {
	"New Build": "arv",
	"Fix and Flip": "arv",
	"Move-in Ready": "arv",
	"Remodel": "asis",
	"Full Gut": "asis",
	"Teardown": "asis",
}


def _roles_supported(dt="CRM Lead") -> bool:
	"""False until `comp_values.ensure_fields` adds `comps_roles`; the tag decides alone."""
	return frappe.db.has_column(dt, ROLES_FIELD)


def _load_roles(doc) -> dict:
	"""comp docname -> 'arv' | 'asis' | 'both' (overrides only)."""
	if not _roles_supported(doc.doctype):
		return {}
	raw = doc.get(ROLES_FIELD)
	if not raw:
		return {}
	try:
		val = json.loads(raw)
	except Exception:
		return {}
	if not isinstance(val, dict):
		return {}
	return {str(k): str(v) for k, v in val.items() if str(v) in COMP_ROLES}


@frappe.whitelist()
def set_comp_role(lead, comp, role=None):
	"""Set which value a picked comp feeds (arv / asis / both), or clear the
	override so its condition tag decides again."""
	_guard()
	dt = subject_doctype(lead)
	if not frappe.db.exists(dt, lead):
		frappe.throw(_("Lead {0} does not exist.").format(lead), frappe.DoesNotExistError)
	if not _roles_supported(dt):
		return {"ok": False, "error": "comps_roles field is missing"}

	r = (role or "").strip().lower()
	if r and r not in COMP_ROLES:
		frappe.throw(_("Unknown comp role {0}").format(role))

	doc = _load_subject(lead)
	roles = _load_roles(doc)
	comp = str(comp)
	if r:
		roles[comp] = r
	else:
		roles.pop(comp, None)
	frappe.db.set_value(dt, lead, ROLES_FIELD, json.dumps(roles, sort_keys=True), update_modified=False)
	return {"ok": True, "comp": comp, "comp_role": r or None}


def _load_list(doc, field):
	raw = doc.get(field)
	if not raw:
		return []
	try:
		val = json.loads(raw)
		return [str(x) for x in val] if isinstance(val, list) else []
	except Exception:
		return []


def _comp_state(doc):
	"""(hidden, selected) as sets of comp docnames for this lead."""
	if not _state_supported(doc.doctype):
		return set(), set()
	return set(_load_list(doc, HIDDEN_FIELD)), set(_load_list(doc, SELECTED_FIELD))


def _parse_state_override(state):
	"""Optional hidden/selected override. None = use the lead's own lists.

	Practice passes a dict (even empty) so a trainee starts from a virgin map
	and their picks never touch the real lead. A missing/blank argument keeps
	every existing caller on the team-wide lists.
	"""
	if state in (None, ""):
		return None
	if isinstance(state, str):
		try:
			state = json.loads(state)
		except Exception:
			frappe.throw(_("Invalid comp state."))
	if not isinstance(state, dict):
		frappe.throw(_("Invalid comp state."))
	hidden = {str(x) for x in (state.get("hidden") or [])}
	selected = {str(x) for x in (state.get("selected") or [])}
	return hidden, selected


@frappe.whitelist()
def set_comp_state(lead, comp, state):
	"""Mark one comp as `selected`, `hidden`, or `none` for this lead.

	Deliberately TEAM-WIDE rather than per-user: a comp that is obviously not
	comparable is wrong for everyone, and the set someone actually priced the deal
	on is a deal artifact the next person needs to see, not a private view setting.

	The two states are mutually exclusive — picking a comp you hid un-hides it,
	which is the only sane reading of the two clicks.
	"""
	_guard()
	if state not in ("selected", "hidden", "none"):
		frappe.throw(_("Unknown comp state {0}").format(state))
	if not frappe.db.exists(subject_doctype(lead), lead):
		frappe.throw(_("Lead {0} does not exist.").format(lead), frappe.DoesNotExistError)
	if not _state_supported(subject_doctype(lead)):
		return {"ok": False, "error": "comps_hidden/comps_selected fields are missing"}

	doc = _load_subject(lead)
	hidden, selected = _comp_state(doc)
	comp = str(comp)
	hidden.discard(comp)
	selected.discard(comp)
	if state == "hidden":
		hidden.add(comp)
	elif state == "selected":
		selected.add(comp)

	# db.set_value, not doc.save: this is a view judgement on a lead, and running
	# the whole CRM Lead save path (SLA, hooks, assignment) for it would be absurd.
	frappe.db.set_value(
		subject_doctype(lead), lead,
		{
			HIDDEN_FIELD: json.dumps(sorted(hidden)),
			SELECTED_FIELD: json.dumps(sorted(selected)),
		},
		update_modified=False,
	)
	return {"ok": True, "hidden": len(hidden), "selected": len(selected), "state": state}


@frappe.whitelist()
def add_comp(lead, text):
	"""Add a house as a selected comparable for this subject (lead or PROP-).

	`text` is a street address or a Zillow / Redfin / Realtor / Auction.com
	listing URL. We geocode it (Census, free), create a CRM Comp if this
	address is not already in the pool, and mark it selected. Price/beds are
	left blank unless we already had the row — never invented.
	"""
	from crm.api.listing_url import looks_like_url, parse_listing_url

	_guard()
	if not frappe.db.exists(subject_doctype(lead), lead):
		frappe.throw(_("Lead {0} does not exist.").format(lead), frappe.DoesNotExistError)
	if not _state_supported(subject_doctype(lead)):
		return {"ok": False, "error": "comps_hidden/comps_selected fields are missing"}
	text = " ".join(str(text or "").split())
	if not text:
		frappe.throw(_("Paste an address or a listing URL first."))

	city = state = zip_code = ""
	if looks_like_url(text):
		parsed = parse_listing_url(text)
		if not parsed:
			frappe.throw(
				_(
					"Could not read an address from that link. Paste a Zillow, Redfin, "
					"Realtor or Auction.com property page, or type the street address."
				)
			)
		address = parsed["address"]
		city = parsed.get("city") or ""
		state = (parsed.get("state") or "").upper()[:2]
		zip_code = parsed.get("zip") or ""
	else:
		address = text

	line = ", ".join(p for p in (address, city, state, zip_code) if p)
	point = _census_geocode(line)
	if not point:
		frappe.throw(_("Could not find that address on the map. Check the street, city and ZIP."))
	key = address_key(line)
	existing = frappe.db.get_value(DOCTYPE, {"address_key": key}, "name")
	if existing:
		name = existing
		created = False
	else:
		doc = frappe.get_doc(
			{
				"doctype": DOCTYPE,
				"address_key": key,
				"address": address,
				"city": city,
				"state": state,
				"zip": zip_code,
				"lat": point[0],
				"lng": point[1],
				"status": "Inactive",
				"source_lead": f"manual:{lead}",
			}
		)
		doc.insert(ignore_permissions=True)
		name = doc.name
		created = True
	mark = set_comp_state(lead, name, "selected")
	if mark.get("ok") is False:
		return mark
	return {"ok": True, "name": name, "created": created, "address": address}


# ---------------------------------------------------------------------------------
# Read API
# ---------------------------------------------------------------------------------
def _detail_cache_key(comp, version=None):
	return f"crm:comp-detail:v{version or DETAIL_CACHE_VERSION}:{comp}"


def _detail_cached(comp):
	"""The current-version gallery, or an older generation carried forward.

	Same idea as `zillow_comps._cache_get_migrated`: a version bump should not
	re-bill every gallery anyone has opened when the old blob still answers. A
	migrated entry is re-written under the current key for the retry window only,
	not the full month, because Redis owns these TTLs and the old one is unknown.
	"""
	cache = frappe.cache()
	cached = cache.get_value(_detail_cache_key(comp))
	if isinstance(cached, dict):
		return cached
	steps, v = [], DETAIL_CACHE_VERSION
	while (v - 1) in DETAIL_MIGRATIONS:
		v -= 1
		steps.append(DETAIL_MIGRATIONS[v])
		old = cache.get_value(_detail_cache_key(comp, v))
		if not isinstance(old, dict):
			continue
		for step in reversed(steps):
			old = step(old)
			if old is None:
				return None
		try:
			cache.set_value(_detail_cache_key(comp), old, expires_in_sec=DETAIL_RETRY_SECONDS)
		except Exception:
			pass
		return old
	return None


def _zillow_detail(row, zpid):
	"""`(details, zillow_photos)` for one house -- the billed half of a gallery.

	Cached for the month as soon as Zillow answers; a failed CALL (no body) is
	remembered for the retry window only, so a timeout does not lock the house
	out for 30 days. Keyed on the comp name plus zpid so the subject (whose zpid
	comes from its cached facts) and a `zillow::` pin cannot collide.

	Billed calls go through PropWarehouse when the facts API is up; RapidAPI is
	the fallback for an old scraper image or a missing key on that box.
	"""
	from crm.api import vendor_facts
	from crm.api import zillow as zillow_api

	name = str(row.get("name") or "")
	key = f"crm:comp-detail:zillow:v{DETAIL_ZILLOW_CACHE_VERSION}:{name}|{zpid or ''}"
	cached = frappe.cache().get_value(key)
	if isinstance(cached, dict) and "details" in cached:
		return cached.get("details"), list(cached.get("photos") or [])

	raw = photo_raw = None
	answered = False
	# Street + city/state/zip. Redfin/Realtor pins carry the street alone in
	# `address`; sent bare, Zillow picked a same-numbered house anywhere in the
	# country (Exe, 2026-09-30: 1635 Oregon Ave S, St Louis Park MN opened as
	# 1635 Oregon Ave, Steubenville OH, with its price and photos).
	lookup = _zillow_lookup_address(row)
	owned, env = vendor_facts.payload_or_fallback(
		vendor_facts.zillow_property(address=lookup, zpid=zpid, photos=True)
	)
	if owned:
		raw = (env or {}).get("payload")
		photo_raw = (env or {}).get("photos")
		# Warehouse already remembers a miss for 7d. Don't pin an empty gallery
		# in Redis for a month on top of that.
	elif zpid:
		raw = zillow_api._request("/property", {"zpid": zpid}, "Zillow: zpid lookup failed")
		answered = raw is not None
	else:
		raw = zillow_api.property_details(lookup)
		answered = raw is not None
	details = zillow_api.normalize_detail(raw) if raw else None
	# Zillow's /property returns an EMPTY SHELL (every field null, even zpid) for
	# some listings its own /search happily returned — observed on a pending Philly
	# row, by zpid AND by address. When the zpid path came back hollow and we know
	# the address, one address retry is worth the spend before giving up on Zillow.
	if not owned and not details and zpid and lookup:
		raw = zillow_api.property_details(lookup)
		answered = answered or raw is not None
		details = zillow_api.normalize_detail(raw) if raw else None
	# Belt and braces: an address Zillow still resolved to another town is not
	# this house. Treat it as a miss rather than show someone else's price.
	if details and _locality_mismatch(row, details):
		details, raw, photo_raw = None, None, None
	if not owned:
		photo_raw = zillow_api.property_photos(details.get("zpid")) if details else None
	photos = zillow_api.photo_urls(photo_raw)
	if details and details.get("cover_photo") and not photos:
		photos = [details["cover_photo"]]
	if owned:
		answered = bool(details)
	try:
		frappe.cache().set_value(
			key,
			{"details": details, "photos": photos},
			expires_in_sec=DETAIL_CACHE_SECONDS if answered else DETAIL_RETRY_SECONDS,
		)
	except Exception:
		pass
	return details, photos


def _zillow_lookup_address(row):
	"""`street, city, ST zip` for a Zillow address lookup.

	CRM Comp rows already store the full line; provider pins (redfin::,
	realtor::, batchdata::) keep locality in separate fields.
	"""
	street = str((row or {}).get("address") or "").strip()
	if not street or "," in street:
		return street
	city = str(row.get("city") or "").strip()
	tail = " ".join(p for p in (str(row.get("state") or "").strip(), str(row.get("zip") or "").strip()) if p)
	return ", ".join(p for p in (street, city, tail) if p)


def _locality_mismatch(row, details):
	"""True when Zillow's house is plainly in a different place than the comp.

	State differs -> different house. Same state, zip AND city both differ ->
	different house too (a zip or a city spelling alone can legitimately drift).
	Missing fields on either side never count as a mismatch.
	"""
	if not row or not details:
		return False

	def norm(v):
		return re.sub(r"[^a-z0-9]", "", str(v or "").lower())

	rs, ds = norm(row.get("state")), norm(details.get("state"))
	if rs and ds and rs != ds:
		return True
	rz, dz = norm(row.get("zip"))[:5], norm(details.get("zip"))[:5]
	rc, dc = norm(row.get("city")), norm(details.get("city"))
	return bool(rz and dz and rz != dz and rc and dc and rc != dc)


def _detail_address(row, details=None):
	"""Street + city/state/zip the Realtor photos lookup can resolve."""
	parts = []
	if details:
		parts = [
			details.get("address"),
			details.get("city"),
			details.get("state"),
			details.get("zip"),
		]
	if not any(parts):
		parts = [
			row.get("address"),
			row.get("city"),
			row.get("state"),
			row.get("zip"),
		]
	return " ".join(str(p).strip() for p in parts if p and str(p).strip())


def _shape_detail(row, zpid=None, zillow=True, fallback_details=None):
	"""Fetch and normalize one property only after a person explicitly opens it.

	`zillow=False` skips the Zillow facts/photos call and uses `fallback_details`
	instead: the subject whose Zillow answer was a miss or a different house
	(re-asking by address returns that same wrong house's price, beds and
	description — 112 Highland Ave, 2026-11-05).

	`zpid` short-circuits address resolution when the caller already holds one (the
	subject does, from its cached facts). A zpid is an exact identifier where an
	address string is a guess Zillow has to re-resolve, so it is both cheaper and
	more reliable when available.
	"""
	row = shape_pool_row(row)
	if is_adc(row) and not qualified_address(row):
		return {"available": False, "comp": row, "details": None, "photos": [],
			"photos_available": False, "photo_source": "", "redfin_url": None,
			"message": _("ADC comp lacks a full locality-qualified address; lookup skipped.")}
	name = str(row.get("name") or "")
	if not zpid and name.startswith("zillow::"):
		zpid = name.split("::", 1)[1]
	# The Redfin LINK is the slowest thing in a gallery open and the least
	# important thing in it. Measured on prod (819 Rosehill, 2026-09-10): Zillow
	# facts + photos 0.39s, then `/url` on redfin-scraper-api 6.3s -- the KNN
	# ordering that service documents -- run SERIALLY after them, so a rep waited
	# ~7s for photos that were ready in under half a second, to get a link. Start
	# it FIRST on a thread and wait only REDFIN_URL_BUDGET past Zillow; a late
	# answer is written into the cached entry by a background job, so the second
	# open has the link and the first one has its photos.
	url_job = _start_redfin_url(_detail_address(row), row.get("lat"), row.get("lng"))
	# Redfin's /photos gets the same treatment (2026-09-30, Dennis: "pretty
	# slow"). Run SERIALLY after Zillow it cost 3-15s on every cold open — 489
	# 15s ReadTimeouts in the week before — and won the gallery on 1 of ~730
	# cached comps. Started here, joined with REDFIN_GALLERY_BUDGET past Zillow.
	gallery_job = _start_redfin_gallery(_detail_address(row), row.get("lat"), row.get("lng"))
	# The FACTS blob stays Zillow-first and is fetched unconditionally: Redfin's
	# /facts carries `listing_remarks` but no HOA, parking, heating, cooling or
	# price history, and `CompDetailModal.vue` reads all of those. Photos and
	# facts therefore cascade INDEPENDENTLY — this call is the facts half, and
	# its photos are merely the last rung of the ladder below.
	if zillow:
		details, zillow_photos = _zillow_detail(row, zpid)
	else:
		details, zillow_photos = (fallback_details or None), []
	after_zillow = time.monotonic()
	# Dedupe BEFORE the thin-gallery check: a photo-less home whose "gallery" is
	# two sizes of the same synthesized Street View frame is really ONE photo, and
	# counting it as two suppressed the fallbacks that could do better.
	zillow_photos = _dedupe_streetview(zillow_photos)
	from crm.api import redfin

	# Coordinates come from the row (CRM Comp / BatchData / client-passed for
	# zillow:: pins), falling back to the fresh Zillow detail's own point.
	addr = _detail_address(row, details)
	lat = row.get("lat") or (details or {}).get("lat")
	lng = row.get("lng") or (details or {}).get("lng")

	# PHOTO LADDER: Redfin -> Zillow -> Realtor. The next rung is asked while the
	# gallery still has fewer than GALLERY_ASK_BELOW photos, and it only replaces
	# the set when it has more. On an explicit open, never for the tray. The winner
	# rides the 30-day detail cache. Absent its key, a rung no-ops.
	#
	# Zillow's photos are already in hand: `_zillow_detail` asks for them with the
	# facts, which the panel needs either way. The bar decides whether those photos
	# are used and whether Realtor is called. Splitting the Zillow photo request
	# off the facts call is still not done; they share one cache entry.
	#
	# NOT GATED by `_redfin_first_for` (nor by `redfin_first_cutover`), on purpose:
	# this ladder changes which PICTURES appear on a comp, never which comps exist.
	# Only the subject cascade feeds the bands that `_preset_tiers` and `_matches`
	# select on, so only that is gated — and in particular a PRE-CUTOVER lead still
	# gets the better gallery, because a photo cannot invalidate a saved
	# determination or move a comp off the board. Do not "consistently" gate this
	# too; it would withhold a strictly better gallery for no safety gain.
	rf = _finish_redfin_gallery(gallery_job, addr, lat, lng)
	photos = rf.get("photos") or []
	# /photos carries the matched row's observed listing path, so on the happy
	# path the link arrives with the gallery and the /url thread is never joined.
	redfin_url, url_pending = rf.get("url"), False
	photo_source = "redfin" if photos else ""

	if len(photos) < GALLERY_ASK_BELOW and len(zillow_photos) > len(photos):
		photos = zillow_photos
		photo_source = "zillow"
	if len(photos) < GALLERY_ASK_BELOW:
		from crm.api import apivex

		realtor = apivex.realtor_photo_urls(addr)
		if len(realtor) > len(photos):
			photos = realtor
			photo_source = "realtor"

	# Only wait on the /url thread when Redfin's gallery did not already answer
	# with the link — an unmatched house has no observed path to carry.
	if not redfin_url:
		# Both threads started before Zillow, so the link's budget counts from
		# there too rather than stacking on top of the gallery's wait.
		left = REDFIN_URL_BUDGET - (time.monotonic() - after_zillow)
		redfin_url, url_pending = _finish_redfin_url(url_job, addr, lat, lng, budget=left)

	comp = dict(row)
	if is_adc(comp) and details:
		from crm.api.zillow_comps import _state_from_facts
		state = _state_from_facts(details)
		if not state:
			state = {"SOLD": "sold", "RECENTLY_SOLD": "sold", "OFF_MARKET": "off_market"}.get(
				str(details.get("home_status") or "").upper())
		if state:
			comp["listing_state"] = state
			comp["current_status_source"] = "zillow"
	for key in ("listed_date", "removed_date"):
		if comp.get(key):
			comp[key] = str(comp[key])
	return {
		"available": bool(details),
		"comp": comp,
		"details": details,
		"photos": photos,
		"photos_available": len(photos) > 0,
		"photo_source": photo_source,
		"redfin_url": redfin_url,
		"redfin_url_pending": url_pending,
		"redfin_url_point": [addr, lat, lng] if url_pending else None,
		"message": "" if details else _("Zillow details are unavailable for this property."),
	}


#: How long past the Zillow calls a gallery open waits for the Redfin link. The
#: link is a courtesy; the photos are the click. Same shape as the subject's
#: `finish_subject_record` budget.
REDFIN_URL_BUDGET = 1.0

#: How long past the Zillow calls a gallery open waits for Redfin's /photos.
#: The service answers a warm address in ~0.4s and a cold one in 3-15s; a late
#: answer is dropped (Zillow/Realtor already have the pictures) rather than
#: holding the rep's click hostage.
REDFIN_GALLERY_BUDGET = 1.5


def _start_redfin_gallery(address, lat, lng):
	"""Start Redfin /photos on a thread, or None (no point / no service).
	Same thread rules as `_start_redfin_url`: config read here, pure requests
	in the thread, every exception swallowed."""
	from crm.api import redfin

	base = redfin._base_url()
	point = redfin._point(address, lat, lng)
	if not base or not point:
		return None
	addr, plat, plng = point
	holder = {}

	def _run():
		try:
			holder["gallery"] = redfin._fetch_gallery(base, addr, plat, plng, 60)
		except Exception as e:  # noqa: BLE001 -- thread must never raise
			holder["error"] = str(e)

	thread = threading.Thread(target=_run, daemon=True)
	thread.start()
	return {"thread": thread, "holder": holder}


def _finish_redfin_gallery(job, addr, lat, lng, budget=None):
	"""-> {"photos", "url"}. A row with no point of its own starts the lookup
	now with the Zillow-derived point, under the same budget."""
	empty = {"photos": [], "url": None}
	if job is None:
		job = _start_redfin_gallery(addr, lat, lng)
		if job is None:
			return empty
	job["thread"].join(timeout=max(0.05, float(REDFIN_GALLERY_BUDGET if budget is None else budget)))
	if job["thread"].is_alive():
		return empty
	return job["holder"].get("gallery") or empty


def _start_redfin_url(address, lat, lng):
	"""Kick off the Redfin listing-URL lookup on a thread, or None when the row
	cannot be looked up (no point, no service). The thread is pure `requests`:
	`frappe.local` is thread-local, so nothing frappe may run in there -- the
	wrapper swallows everything, including the `frappe.log_error` the inline
	path would have written, because a slow link service is not an Error Log
	row per gallery open."""
	from crm.api import redfin

	# Config is read HERE, on the request thread; the thread gets plain values.
	base = redfin._base_url()
	point = redfin._point(address, lat, lng)
	if not base or not point:
		return None
	addr, plat, plng = point
	holder = {}

	def _run():
		try:
			holder["url"] = redfin._fetch_listing_url(base, addr, plat, plng)
		except Exception as e:  # noqa: BLE001 -- thread must never raise
			holder["error"] = str(e)

	thread = threading.Thread(target=_run, daemon=True)
	thread.start()
	return {"thread": thread, "holder": holder}


def _finish_redfin_url(job, addr, lat, lng, budget=None):
	"""-> (url, pending). Waits `budget` for the started thread; a job that
	could not start (row had no point) falls back to the old inline lookup so
	nothing that resolved before stops resolving."""
	from crm.api import redfin

	if job is None:
		return redfin.redfin_listing_url(addr, lat, lng), False
	job["thread"].join(timeout=max(0.05, float(REDFIN_URL_BUDGET if budget is None else budget)))
	if job["thread"].is_alive():
		return None, True
	return job["holder"].get("url"), False


def _enqueue_redfin_url_fill(result, key, ttl):
	"""After a cache write: if the Redfin link was still in flight, have a worker
	finish it and patch the cached entry. Never raises -- the gallery is already
	on its way to the browser."""
	if not result.get("redfin_url_pending"):
		return
	point = result.get("redfin_url_point") or [None, None, None]
	try:
		frappe.enqueue(
			"crm.api.comps.fill_detail_redfin_url",
			queue="short",
			job_name=f"redfin-url-{key}",
			key=key,
			address=point[0],
			lat=point[1],
			lng=point[2],
			ttl=ttl,
		)
	except Exception:
		pass


def fill_detail_redfin_url(key, address, lat, lng, ttl):
	"""Background half of `_finish_redfin_url`'s timeout path: the same lookup
	with the full service timeout, written into the entry the request cached.
	The entry keeps its remaining TTL, so a link does not extend a gallery's
	month."""
	from crm.api import redfin

	cache = frappe.cache()
	cached = cache.get_value(key)
	if not isinstance(cached, dict) or not cached.get("redfin_url_pending"):
		return
	url = redfin.redfin_listing_url(address, lat, lng)
	cached = {**cached, "redfin_url": url, "redfin_url_pending": False, "redfin_url_point": None}
	try:
		# `ttl` is raw redis, so it needs the site-prefixed key get/set_value use.
		remaining = int(cache.ttl(cache.make_key(key)) or 0)
	except Exception:
		remaining = 0
	cache.set_value(key, cached, expires_in_sec=remaining if remaining > 0 else ttl)


def _dedupe_streetview(photos):
	"""Collapse provider-synthesized Street View frames of the same spot.

	The RapidAPI Zillow provider fabricates `maps.googleapis.com/…/streetview`
	URLs for photo-less homes — signed with ITS OWN shared, quota-limited Google
	key — and serves the SAME shot at several sizes, so a subject gallery read
	"2 / 2" with both frames identical. Keep the largest per location; the rest
	add nothing but extra rolls of the quota dice.
	"""
	from urllib.parse import parse_qs, urlparse

	best = {}
	keyed = []
	for i, url in enumerate(photos or []):
		loc = None
		try:
			p = urlparse(url)
			if p.netloc == "maps.googleapis.com" and "/streetview" in p.path:
				q = parse_qs(p.query)
				loc = (q.get("location") or [""])[0] or None
				size = (q.get("size") or ["0x0"])[0]
				try:
					w, h = size.lower().split("x")
					area = int(w) * int(h)
				except Exception:
					area = 0
		except Exception:
			loc = None
		keyed.append(loc)
		if loc is not None and (loc not in best or area > best[loc][0]):
			best[loc] = (area, i)
	return [
		url
		for i, url in enumerate(photos or [])
		if keyed[i] is None or best[keyed[i]][1] == i
	]


def _batchdata_row(lead, comp):
	"""Resolve a `batchdata::` comp back to its shaped row.

	BatchData fallback comps are not CRM Comp docs — they live in the lead's
	`batchdata_comps` cache blob. Looking the name up in CRM Comp therefore threw
	DoesNotExistError, which broke BOTH photo surfaces for every BatchData comp:
	the tray's hover prefetch and the detail modal ("Comparable property
	batchdata::… does not exist"). `fetch_for_lead` reads the cached blob for free;
	on a cache miss it re-runs the paid search, which is the documented no-cache
	contract ("works but re-bills") and cannot normally happen right after the map
	just rendered the comp.
	"""
	from crm.api import batchdata_comps

	try:
		doc = _load_subject(lead)
		rows = batchdata_comps.fetch_for_lead(doc)
	except Exception:
		frappe.log_error(frappe.get_traceback(), "BatchData comp detail lookup failed")
		return None
	for r in rows or []:
		if r.get("name") == comp:
			return frappe._dict(r)
	return None


#: Provider-minted pins. None of these are CRM Comp docnames. Looking one up
#: there throws "Comparable property realtor::… does not exist" and the gallery
#: never reaches the photo ladder — Dennis, 2026-09-22, every Realtor pin.
# `ai::` = an Ask AI comp the rep's board does not show (comps page, AI section).
DETAIL_PIN_PREFIXES = ("zillow::", "zillow-rent::", "redfin::", "realtor::", "ai::")

def _caller_pin_row(comp, address=None, lat=None, lng=None, city=None, state=None, zip_code=None):
	"""The board already rendered this pin. Its address is the lookup, not a doc."""
	return frappe._dict({
		"name": comp,
		"address": str(address or "").strip(),
		"city": str(city or "").strip(),
		"state": str(state or "").strip(),
		"zip": str(zip_code or "").strip(),
		"lat": lat,
		"lng": lng,
	})

@frappe.whitelist()
def get_comp_details(lead, comp, address=None, lat=None, lng=None, city=None, state=None, zip=None):
	"""On-demand Zillow facts + scrollable photos for one comp.

	The compact Today view already has the comparison facts from `CRM Comp`; this
	endpoint is deliberately lazy so merely opening a lead never spends one or two
	third-party calls PER HOUSE. Results are cached by the immutable comp name for
	30 days. Access remains sales-role gated and the lead anchor must be real.
	"""
	_guard()
	# An `ADDR-` subject (comps by address, no record) has no row to check; the
	# caller always sends the pin's address, which is all the detail ladder needs.
	address_subject = str(lead or "").startswith("ADDR-")
	if not address_subject and not frappe.db.exists(subject_doctype(lead), lead):
		frappe.throw(_("Lead {0} does not exist.").format(lead), frappe.DoesNotExistError)
	if not _available():
		return {"available": False, "comp": None, "details": None, "photos": []}

	if str(comp).startswith(DETAIL_PIN_PREFIXES) or (address_subject and str(comp).startswith("batchdata::")):
		# Area-search / Redfin / Realtor pins are not CRM Comp rows. Zillow pins
		# are looked up by zpid inside _shape_detail; the others have no zpid, so
		# the caller's address is the only route — a hollow zpid shell, a Redfin
		# sweep, and the Realtor photo fallback all no-op on an empty string.
		# City/state/zip keep a street-only Realtor line from resolving the wrong
		# house. Coordinates feed the Redfin rung's neighbourhood sweep.
		row = _caller_pin_row(comp, address, lat, lng, city, state, zip)
	elif str(comp).startswith("batchdata::"):
		# BatchData fallback pins are not CRM Comp rows either — resolve from the
		# lead's cached blob; _shape_detail then looks Zillow up by address.
		row = _batchdata_row(lead, comp)
	else:
		row = frappe.db.get_value(
			DOCTYPE,
			comp,
			[
				"name", "address", "city", "state", "zip", "price", "status",
				"listed_date", "removed_date", "days_on_market", "days_old",
				"bedrooms", "bathrooms", "square_footage", "year_built", "property_type",
				"lat", "lng", "source_lead",
			],
			as_dict=True,
		)
	if not row:
		frappe.throw(_("Comparable property {0} does not exist.").format(comp), frappe.DoesNotExistError)

	cache_comp = f"{comp}:adc-v1" if is_adc(row) else comp
	key = _detail_cache_key(cache_comp)
	cached = _detail_cached(cache_comp)
	if isinstance(cached, dict):
		# A remembered MISS written before the caller supplied an address is worth
		# one address-armed retry — otherwise Retry serves the same failure for the
		# whole TTL. `address_tried` stops a genuinely photo-less comp from being
		# re-billed on every hover: after one armed attempt the miss caches again.
		retry_with_address = (
			str(address or "").strip()
			and not (cached.get("photos") or [])
			and not cached.get("address_tried")
		)
		if not retry_with_address:
			# Dedupe on READ so entries cached before _dedupe_streetview existed
			# get the fix without a version bump (which would re-bill every gallery).
			return {**cached, "photos": _dedupe_streetview(cached.get("photos")), "cached": True}

	result = _shape_detail(row)
	result["cached"] = False
	result["address_tried"] = bool(str(address or "").strip() or row.get("address"))
	# A full gallery is stable. One leftover Zillow frame (or a failed Realtor
	# fallback) is not — retry soon rather than freezing a thin gallery for a month.
	# A Realtor gallery WITHOUT Zillow details (hollow-shell zpid) still counts:
	# the photos are what the click was for, and the facts panel has the comp row.
	full = len(result.get("photos") or []) > 1
	ttl = DETAIL_CACHE_SECONDS if full else DETAIL_RETRY_SECONDS
	frappe.cache().set_value(key, result, expires_in_sec=ttl)
	_enqueue_redfin_url_fill(result, key, ttl)
	# Do not read the cache again in this request: Frappe memoizes cache misses in
	# `frappe.local.cache`, and an expiring set does not replace that local miss.
	return result



#: The radius the client actually opens with (`CompsView`'s `radius` ref). Warming
#: any other circle would populate a cache key nobody reads.
WARM_RADIUS_MI = 0.5


def warm_lead_area(lead):
	"""Pull one lead's Zillow AREA search into cache before anybody asks for it.

	The AREA SEARCH ONLY, and that is the whole design. Measured on prod, a cold
	comps open is ~8.3 RapidAPI calls: roughly 3.3 of them are this circle and the
	rest are per-pin `/property` lookups. The circle is the half worth prewarming
	twice over --

	  * it is the SLOW half: it pages and price-splits SERIALLY, because each step
	    needs the previous one's `totalPages` before it can ask for anything;
	  * the pins are the EXPENSIVE half: more calls, on a key shared with
	    istl-buyer, and they are already fast (parallel: 21.3s -> 0.6s).

	So this buys most of the wait for about a third of the spend. A cold open goes
	from ~14s worst case to ~5s, and from ~5s typical to well under one.

	Returns what it did, so the sweep can report real numbers rather than claiming
	success for a lead it skipped.
	"""
	from crm.api import zillow_comps

	if not _available():
		return {"warmed": False, "reason": "no_comps_doctype"}
	doc = _load_subject(lead)
	# Geocoding is Census, not RapidAPI — free, and cached on the lead — so a lead
	# that has never been located gets that out of the way here too.
	lat, lng, _cached_point = _subject_point(doc)
	if lat is None:
		return {"warmed": False, "reason": "no_location"}
	if zillow_comps.area_is_cached(lat, lng, WARM_RADIUS_MI):
		return {"warmed": False, "reason": "already_warm"}
	# Redfin first, here too: no point buying a Zillow circle the comps page
	# will not ask for. This also warms the Redfin answer the page will read.
	try:
		from crm.api import redfin_listings

		homes, lmeta = redfin_listings.finish(redfin_listings.start(lat, lng, WARM_RADIUS_MI))
		verdict = redfin_listings.decide(homes, lmeta, lat, lng, WARM_RADIUS_MI)
		if not verdict["fill_in"]:
			return {"warmed": False, "reason": "redfin_enough",
					"listings": verdict["listings"], "recent_sales": verdict["recent_sales"]}
	except Exception:
		frappe.log_error(frappe.get_traceback(), "Comps prewarm: Redfin listings failed")

	area = zillow_comps.area_comps(lat, lng, WARM_RADIUS_MI)
	return {
		"warmed": True,
		"sold": len(area.get("sold") or []),
		"for_sale": len(area.get("for_sale") or []),
		# False means the circle came back partial, so it is cached for a day rather
		# than a week and a later sweep will retry it.
		"complete": bool(area.get("cached")),
	}


@frappe.whitelist()
def warm_lead_comps(lead):
	"""Manual/whitelisted wrapper, for testing a single lead by hand."""
	_guard()
	if not frappe.db.exists(subject_doctype(lead), lead):
		frappe.throw(_("Lead {0} does not exist.").format(lead), frappe.DoesNotExistError)
	return warm_lead_area(lead)


@frappe.whitelist()
def get_subject_details(lead):
	"""The SUBJECT's own photos and Zillow facts, in the comp detail shape.

	The subject pin only ever offered a popup of numbers, so the one house a rep is
	actually being asked to price was the one house on the board they could not
	look at. Every comp opens a gallery; this makes the subject open the same one.

	Deliberately the SAME lazy contract as `get_comp_details` — two billed calls,
	on an explicit click, cached 30 days — rather than folding photos into
	`get_lead_comps`, which every comps open pays for whether anyone looks or not.

	It reuses `_shape_detail`, so the panel that renders a comp renders this too and
	the two cannot drift apart. The zpid comes from the lead's already-cached facts,
	which skips re-resolving an address Zillow has resolved before.
	"""
	_guard()
	doc = _load_subject(lead)

	try:
		from crm.api import redfin as redfin_api

		redfin_rec = redfin_api.cached_subject_record(doc.name)
	except Exception:
		redfin_rec = None
	# Free past the first open: cached on the lead for 30 days. A wrong-house
	# hit reads as a miss here too, or the gallery would show that house.
	facts, rejected = subject_zillow(doc, redfin_rec)
	# Zillow has already answered "no house" (or a different house): asking it
	# again by address in the gallery returns that same wrong house.
	zillow_missed = bool(rejected) or (isinstance(facts, dict) and not facts.get("zpid"))
	facts = facts or {}
	zpid = str(facts.get("zpid") or "")
	# Zillow has no house: Redfin's record fills the numbers the panel shows.
	rf = redfin_rec if not zpid and (redfin_rec or {}).get("matched") else {}
	for key in ("beds", "baths", "sqft", "year_built", "property_type"):
		if not facts.get(key) and rf.get(key):
			facts[key] = rf[key] if key == "property_type" else _num(rf[key])
	address = _full_address(doc)
	if not zpid and not address:
		return {
			"available": False,
			"comp": None,
			"details": None,
			"photos": [],
			"message": _("This lead has no property address yet."),
		}

	# Keyed on the zpid where we have one so two leads on the same house share the
	# lookup, and on the lead otherwise — never on the raw address, which changes
	# whenever somebody tidies up the punctuation on a lead.
	# No zpid: a separate key, so a gallery cached before Zillow's answer was
	# rejected (holding that house's details) is not served again.
	ckey = f"subject::{zpid}" if zpid else f"subject::nz::{lead}"
	key = _detail_cache_key(ckey)
	cached = _detail_cached(ckey)
	if isinstance(cached, dict):
		# Same read-side dedupe as get_comp_details — pre-fix cached subjects hold
		# the same Street View shot twice.
		return {**cached, "photos": _dedupe_streetview(cached.get("photos")), "cached": True}

	row = frappe._dict(
		{
			"name": f"subject::{lead}",
			"address": address,
			"city": doc.get("property_city") or "",
			"state": doc.get("property_state") or "",
			"zip": doc.get("property_zip") or "",
			# For the Redfin photo rung. Cached coords only — 0.0 means ungeocoded
			# (truthiness, the _subject_point rule), and geocoding here would spend
			# a Census call on a gallery open.
			"lat": doc.get("property_lat") or None,
			"lng": doc.get("property_lng") or None,
			# The subject is not for sale and has no comp price; the panel reads its
			# money off `details` (Zestimate, last sale) exactly as it does for a comp
			# whose own price is unknown.
			"price": None,
			"status": "",
			"bedrooms": facts.get("beds"),
			"bathrooms": facts.get("baths"),
			"square_footage": facts.get("sqft"),
			"year_built": facts.get("year_built"),
			"property_type": facts.get("property_type"),
			"is_subject": True,
		}
	)
	fallback = None
	if zillow_missed:
		fallback = {k: facts.get(k) for k in ("beds", "baths", "sqft", "year_built", "property_type")
		            if facts.get(k)}
		if rf.get("listing_remarks"):
			fallback["description"] = rf["listing_remarks"]
		fallback = fallback or None
	result = _shape_detail(row, zpid=zpid or None, zillow=not zillow_missed,
	                       fallback_details=fallback)
	if zillow_missed and not fallback:
		result["message"] = _("Not on Zillow, and Redfin has no details for this house.")
	cover = facts.get("cover_photo") or ""
	photos = list(result.get("photos") or [])
	if cover and cover not in photos:
		# The cover is often the 400px variant of a Street View frame the gallery
		# already holds at 1152px — dedupe after prepending, not just string-compare.
		photos = _dedupe_streetview([cover] + photos)
		result["photos"] = photos
		result["photos_available"] = bool(photos)
	result["cached"] = False
	full = result.get("available") and len(result.get("photos") or []) > 1
	ttl = DETAIL_CACHE_SECONDS if full else DETAIL_RETRY_SECONDS
	frappe.cache().set_value(key, result, expires_in_sec=ttl)
	_enqueue_redfin_url_fill(result, key, ttl)
	return result


def _zillow_match(doc, subject=None):
	"""Did Zillow resolve this lead's address? The UI uses this to ask the rep.

	`tried` is True once we have asked (a fetch stamp, or a zpid). A Census hit
	with no Zillow zpid is the 310 Asbury case: the street exists, the house does
	not, and the setter needs to hear that out loud.
	"""
	rejected = (subject or {}).get("zillow_rejected") or None
	# A rejected wrong-house hit still has its zpid stamped on the row; it must
	# read as the miss it is, not fall back to that stamp.
	zpid = "" if rejected else str((subject or {}).get("zpid") or doc.get("zillow_zpid") or "")
	queried = (subject or {}).get("zillow_queried_address") or ""
	if not queried and doc.get("zillow_facts"):
		try:
			blob = json.loads(doc.get("zillow_facts") or "")
		except Exception:
			blob = {}
		if isinstance(blob, dict):
			queried = blob.get("_queried_address") or ""
	tried = bool(zpid) or bool(doc.get("zillow_fetched_at"))
	# Zillow gave no answer in THIS request (subscription lapsed, quota floor,
	# outage hold). Not a verdict on the address, and the UI must not read it as
	# one: `tried` stays False because nothing was stamped on the lead.
	from crm.api import zillow as zillow_api

	unavailable = None if zpid else zillow_api.unavailable_reason()
	return {
		"matched": bool(zpid),
		"tried": tried or bool(rejected),
		"zpid": zpid,
		"queried_address": queried,
		"unavailable": unavailable,
		# Zillow matched ANOTHER house (see `_zillow_wrong_house`): its address
		# and distance, so the banner can say what was ignored and why.
		"rejected": rejected,
		# Redfin knows this house, so a Zillow miss is not a reason to ask the
		# seller to re-confirm the address (Exe, 2026-11-05). `parcel_source`
		# covers the cold first load, before the Redfin record is cached.
		"redfin_matched": bool((subject or {}).get("has_redfin"))
		or str(doc.get("parcel_source") or "") == "redfin",
	}


def _is_rentals(inventory):
	return str(inventory or "sale").strip().lower() in (
		"rent", "rental", "rentals", "for_rent",
	)


POOL_FIELDS = [
	"name", "address", "city", "state", "zip", "lat", "lng", "price", "status",
	"listed_date", "removed_date", "days_on_market", "days_old",
	"bedrooms", "bathrooms", "square_footage", "year_built", "property_type", "source_lead",
]


def _board_pool_row(row, dist, selected, hidden, today):
	"""One CRM Comp pool row, shaped for the board."""
	row = shape_pool_row(row)
	row["distance_mi"] = round(dist, 2)
	row["source"] = row.get("source") or "istl"
	# The pooled index holds no imagery. The key exists from the start so the
	# client never has to special-case its absence; the Zillow merge fills it in
	# for any pin it can match, and the rest render a placeholder.
	row.setdefault("photo", "")
	# Whether a house is merely listed or already under contract is something
	# only Zillow tells us; the pooled index carries a last ASK and no more. The
	# key is always present so the client renders one grammar, and the honest
	# value for an unrefreshed ISTL pin is the coarse one it actually has.
	#
	# "off_market", NOT "sold": this inventory is the last LIST price, and a
	# listing disappearing is not a confirmed close. Only a Zillow-recorded
	# transaction earns the word sold, which is the same line the pin popup has
	# always drawn -- now drawn once, on the server, instead of re-derived by
	# each surface that shows a comp.
	if not is_adc(row):
		row["listing_state"] = "for_sale" if _is_active(row.get("status")) else "off_market"
	row["selected"] = row["name"] in selected
	row["hidden"] = row["name"] in hidden
	# Computed while the dates are still dates, and returned so the client can
	# show "3 mo ago" without re-deriving "recent" a second, divergent way.
	row["recency_days"] = _recency_days(row, today)
	# Dates are returned raw; the client derives the recency fade so the map and
	# any future report can't disagree about what "recent" means.
	for key in ("listed_date", "removed_date"):
		if row.get(key):
			row[key] = str(row[key])
	return row


def _picked_outside_radius(selected, have, lat, lng, self_key, hidden, today):
	"""Picked CRM Comp rows the radius cut left off the board.

	Only pool rows (plain docnames) can be read back; a picked `zillow::` /
	`redfin::` / `realtor::` pin exists only while its source returns it.
	"""
	missing = sorted(
		n for n in (selected or ())
		if n and n not in have and "::" not in n and n != self_key
	)
	if not missing:
		return []
	rows = frappe.get_all(
		DOCTYPE,
		filters=[[DOCTYPE, "name", "in", missing]],
		fields=POOL_FIELDS,
		limit_page_length=len(missing),
	)
	out = []
	for row in rows:
		if row.get("lat") is None or row.get("lng") is None:
			continue
		dist = _haversine_mi(lat, lng, row.get("lat"), row.get("lng"))
		shaped = _board_pool_row(row, dist, selected, hidden, today)
		shaped["outside_radius"] = True
		out.append(shaped)
	return out


def _ai_run_comps(doc, ai_job=None):
	"""Ask AI's comps on this lead's latest run (or `ai_job`), for the board to carry.

	Empty for practice and scratch subjects, for users without Ask AI, and when the
	lead has no run. Best-effort: a missing or bad run never costs the board."""
	if doc.doctype not in ("CRM Lead", SCRATCH_DOCTYPE):
		return []
	try:
		from crm.api import ai_pricer

		if not ai_pricer._allowed():
			return []
		run = ai_pricer.latest_run(doc.name, ai_job or None)
	except Exception:
		frappe.log_error(frappe.get_traceback(), "Comps: Ask AI comps read failed")
		return []
	return [
		c for c in (run or {}).get("comps") or []
		if isinstance(c, dict) and c.get("address") and c.get("lat") is not None and c.get("lng") is not None
	]


def _ai_locality(doc):
	"""(city, state) of the subject, which an Ask AI comp's street-only address lacks."""
	city = (doc.get("property_city") or doc.get("city") or "").strip()
	state = (doc.get("property_state") or doc.get("state") or "").strip().upper()[:2]
	if not (city and state):
		m = re.search(r",\s*([^,]+?),\s*([A-Za-z]{2})\b", _full_address(doc) or "")
		if m:
			city, state = city or m.group(1).strip(), state or m.group(2).upper()
	return city, state


def _ai_pool_row(ai, doc, lat, lng, selected, hidden, today):
	"""The CRM Comp row for one Ask AI comp, created from the run's facts if the pool lacks it.

	Exe, 2026-11-05: AI comps should "get through the filter and be treated as a normal comp
	so the crm can update the information and reps can add it as a comp". A pool row is what
	the Zillow/Redfin refreshes correct and what a pick can name. Looked up near the comp's own
	point (not by the subject's radius) and matched on the street key, so a pool row named in
	another format still wins over a new one. A new row records the AI's sale: price, sale date,
	beds/baths/sqft/year -- the Redfin sold record the run read, nothing invented."""
	from crm.api.zillow_comps import merge_key

	key = merge_key(ai["address"])
	alat, alng = float(ai["lat"]), float(ai["lng"])
	d = 0.002
	near = frappe.get_all(
		DOCTYPE,
		filters=[
			[DOCTYPE, "lat", ">=", alat - d], [DOCTYPE, "lat", "<=", alat + d],
			[DOCTYPE, "lng", ">=", alng - d], [DOCTYPE, "lng", "<=", alng + d],
		],
		fields=POOL_FIELDS,
		limit_page_length=200,
	)
	row = next((r for r in near if merge_key(r.get("address") or "") == key), None)
	created = False
	if row is None:
		city, state = _ai_locality(doc)
		line = ", ".join(p for p in (ai["address"], city, state) if p)
		name = address_key(line)
		if not frappe.db.exists(DOCTYPE, name):
			fields = {
				"doctype": DOCTYPE, "address_key": name, "address": line, "city": city,
				"state": state, "lat": alat, "lng": alng, "status": "Inactive",
				"source_lead": f"ai:{doc.name}",
			}
			for src, dst in (("price", "price"), ("beds", "bedrooms"), ("baths", "bathrooms"),
			                 ("sqft", "square_footage"), ("year_built", "year_built")):
				if ai.get(src):
					fields[dst] = ai[src]
			if ai.get("date"):
				fields["removed_date"] = str(ai["date"])[:10]
			frappe.get_doc(fields).insert(ignore_permissions=True)
			created = True
		row = frappe.db.get_value(DOCTYPE, name, POOL_FIELDS, as_dict=True)
		if not row:
			return None
	shaped = _board_pool_row(row, _haversine_mi(lat, lng, row["lat"], row["lng"]), selected, hidden, today)
	if created:
		# The run read this close from Redfin's sold records; say so the way a
		# provider-stamped sale does, so the board and BatchData gate count it.
		shaped["listing_state"] = "sold"
		shaped["sale_source"] = "ask_ai"
	shaped["ai_comp"] = True
	return shaped


def _ai_missing(ai_list, rows, far_only=None, radius=None, lat=None, lng=None):
	"""Ask AI comps with no board row yet (by street key)."""
	from crm.api.zillow_comps import merge_key

	have = {merge_key(r.get("address") or "") for r in rows}
	out = []
	for ai in ai_list:
		if merge_key(ai["address"]) in have:
			continue
		if far_only is not None:
			far = _haversine_mi(lat, lng, float(ai["lat"]), float(ai["lng"])) > radius
			if far != far_only:
				continue
		out.append(ai)
	return out


def _ai_board_rows(ai_list, doc, rows, lat, lng, selected, hidden, today, **which):
	"""Board rows for the Ask AI comps `rows` lacks. Soft: a failure adds nothing."""
	added = []
	for ai in _ai_missing(ai_list, rows, lat=lat, lng=lng, **which):
		try:
			row = _ai_pool_row(ai, doc, lat, lng, selected, hidden, today)
		except Exception:
			frappe.log_error(frappe.get_traceback(), "Comps: Ask AI comp row failed")
			continue
		if row and row["name"] not in {r["name"] for r in rows + added}:
			added.append(row)
	return added


@frappe.whitelist()
def get_lead_comps(
	lead, radius_mi=None, limit=None, filters=None, auto=0, include_hidden=0, state=None,
	inventory=None, settle=0, ai_job=None,
):
	"""Comps near a lead, nearest first, with the subject's real position.

	The bounding box is a cheap indexed pre-filter; haversine then trims the
	corners of that box to a true circle. Doing it the other way round would mean
	a full-table distance computation over every comp we hold.

	`filters` is the explicit filter set (the user has touched the controls).
	With none, and `auto`, the filters are DERIVED from the subject and walked down
	`_preset_tiers` until a tier yields a usable set — the response reports which
	tier that was so the UI can say so out loud.

	`auto` defaults OFF so this stays byte-compatible for any caller that predates
	the filters: no argument means the old "everything in radius" answer. Presets
	are opt-in by a caller that knows how to show and explain them, which is what
	lets this deploy independently of the frontend.
	"""
	_guard()
	doc = _load_subject(lead)

	try:
		radius = max(0.25, min(10.0, float(radius_mi or DEFAULT_RADIUS_MI)))
	except (TypeError, ValueError):
		radius = DEFAULT_RADIUS_MI
	# No cap unless a caller asks for one (see SALE_HISTORY_BUDGET).
	try:
		cap = max(1, int(limit)) if limit else None
	except (TypeError, ValueError):
		cap = None

	lat, lng, cached = _subject_point(doc)
	subject = {"lat": lat, "lng": lng} if lat is not None else None
	if subject:
		# Redfin leads the subject's facts, so its record has to be in hand BEFORE
		# they are derived. `start_subject_check` cannot move earlier (it takes the
		# derived `subject` as an argument), so this is a pure Redis read of what a
		# previous load already fetched — no call, no thread. A cold lead reads None
		# and is Zillow-first for exactly one request; the fetch started below fills
		# the cache for the next one.
		try:
			from crm.api import redfin as redfin_api

			redfin_rec = redfin_api.cached_subject_record(doc.name)
		except Exception:
			redfin_rec = None
		# The facts the subject pin shows when clicked. Merged onto the same dict the
		# map already reads for lat/lng, so no caller has to learn a second shape.
		subject.update(_subject_facts(doc, redfin_rec))
	base = {
		"lead": lead,
		"address": _full_address(doc),
		"subject": subject,
		"radius_mi": radius,
		"cached_point": cached,
		"comps": [],
		# Comps a human discarded. Never merged into `comps` — see the pool filter
		# below. Present as [] so the client can render it without a guard.
		"discarded": [],
		"available": _available(),
		"zillow_match": _zillow_match(doc, subject),
	}
	if doc.doctype == SCRATCH_DOCTYPE:
		# Same contract practice uses: the latest saved calc rides on the comps
		# response and seeds the calculator, so a scratch property reopens on the
		# numbers that were saved rather than on a localStorage draft.
		from crm.api.properties import latest_offer

		base["offer"] = latest_offer(doc)
	rental = _is_rentals(inventory)
	base["inventory"] = "rentals" if rental else "sale"
	# Rentals are a Zillow ForRent circle. They do not need the ISTL pooled
	# index, so an unprovisioned CRM Comp doctype must not block the map.
	if not rental and not base["available"]:
		base["message"] = _("Comps have not been imported yet.")
		return base
	if lat is None:
		base["message"] = _("Could not locate this property's address on the map.")
		return base

	# 1 degree of latitude is ~69 miles; longitude shrinks with the cosine of it.
	dlat = radius / 69.0
	cos_lat = max(math.cos(math.radians(lat)), 0.01)
	dlng = radius / (69.0 * cos_lat)
	# Explicit >=/<= rather than `between`: Frappe's `between` operator routes
	# through get_between_date_filter and treats its bounds as DATES, which turns a
	# numeric bounding box into malformed SQL.
	rows = []
	if not rental:
		rows = frappe.get_all(
			DOCTYPE,
			filters=[
				[DOCTYPE, "lat", ">=", lat - dlat],
				[DOCTYPE, "lat", "<=", lat + dlat],
				[DOCTYPE, "lng", ">=", lng - dlng],
				[DOCTYPE, "lng", "<=", lng + dlng],
			],
			fields=POOL_FIELDS,
			limit_page_length=5000,
		)

	# Does Redfin agree with Zillow about this house? Started HERE so the fetch
	# rides the same wall-clock as the Zillow refresh below; collected after it
	# with a small join budget, so a slow or absent service costs the map nothing
	# (a miss lands in Redis via a background job for the next fetch instead).
	redfin_check_job = None
	redfin_istl_job = None
	redfin_listings_job = None
	realtor_job = None
	if subject is not None:
		try:
			from crm.api import redfin

			redfin_check_job = redfin.start_subject_check(doc, subject)
			if not rental:
				redfin_istl_job = redfin.start_istl_coverage(lat, lng, radius)
		except Exception:
			frappe.log_error(frappe.get_traceback(), "Comps: Redfin check start failed")
		# Redfin FIRST: its listings, pendings and recent sales decide whether
		# Zillow and Realtor are asked at all (see `redfin_listings`).
		if not rental:
			try:
				from crm.api import redfin_listings

				redfin_listings_job = redfin_listings.start(lat, lng, radius)
			except Exception:
				frappe.log_error(frappe.get_traceback(), "Comps: Redfin listings start failed")
		# Third AVM for the subject tile, same thread-beside-the-refresh shape.
		try:
			from crm.api import apivex

			realtor_job = apivex.start_realtor_estimate(doc)
		except Exception:
			frappe.log_error(frappe.get_traceback(), "Comps: Realtor estimate start failed")

	today = frappe.utils.today()
	self_key = (subject or {}).get("self_comp_key")
	override = _parse_state_override(state)
	hidden, selected = override if override is not None else _comp_state(doc)
	base["selected"] = sorted(selected)
	base["hidden"] = sorted(hidden)
	base["state_supported"] = _state_supported(doc.doctype)
	out = []
	for row in rows:
		if row.lat is None or row.lng is None:
			continue
		# The subject's own listing is not a comparable for itself. It sits at
		# distance 0 and used to render as a pill directly under the subject dot,
		# quietly inflating the count and comping the house against itself.
		if self_key and row.name == self_key:
			continue
		dist = _haversine_mi(lat, lng, row.lat, row.lng)
		if dist > radius:
			continue
		out.append(_board_pool_row(row, dist, selected, hidden, today))

	# A comp the rep PICKED stays on the board even when it sits outside the
	# circle (Dennis, 2026-10-29: "Add as comp" on two houses 0.52 and 0.77 mi out
	# saved them as picked, but the default 0.5 mi board dropped them, so neither
	# the map nor the offer calc showed them). The filter step below already pins
	# picks that fail the size/date filters; this is the same rule for distance.
	if not rental:
		out.extend(
			_picked_outside_radius(
				selected, {r["name"] for r in out}, lat, lng, self_key, hidden, today
			)
		)

	# Redfin first. Five listings and five recent sales from Redfin is a board;
	# fewer, or no answer, and Zillow and Realtor fill in. Collected BEFORE the
	# Zillow refresh because it decides whether that refresh searches the area.
	redfin_listing_features = []
	fill_in = True
	if not rental and subject is not None:
		try:
			from crm.api import redfin_listings

			homes, lmeta = redfin_listings.finish(redfin_listings_job)
			base["redfin_first"] = redfin_listings.decide(homes, lmeta, lat, lng, radius)
			fill_in = base["redfin_first"]["fill_in"]
			redfin_listing_features = redfin_listings.features(homes)
		except Exception:
			frappe.log_error(frappe.get_traceback(), "Comps: Redfin listings failed")
			base["redfin_first"] = {"fill_in": True, "reason": "error"}

	# ISTL asks go stale. Check Zillow for newer sales/listings around the
	# subject, and refresh the nearest ISTL pins' sale dates, before we count
	# or filter. Soft: an outage leaves `out` as the pooled index.
	# Rentals skip the sale circle entirely — ForRent is a different number.
	# When Redfin already had enough, Zillow is not asked at all: Redfin's merge
	# below corrects the ISTL pins it knows. When Redfin is thin, the ISTL pin
	# refresh skips the houses Redfin answered for.
	try:
		from crm.api import redfin, zillow_comps

		if rental:
			base["zillow"] = zillow_comps.apply_rentals(doc, out, lat, lng, radius)
		else:
			base["zillow"] = zillow_comps.apply(
				doc, out, lat, lng, radius, area=fill_in,
				redfin_keys=set(redfin.coverage_index(redfin_listing_features)),
			)
	except Exception:
		frappe.log_error(frappe.get_traceback(), "Comps: Zillow refresh failed")
		base["zillow"] = {"used": False, "reason": "error"}

	# Picks outside the circle get no area search and no Redfin merge (both stop
	# at the radius), so they would board on the pool's last ASK -- 95 Arcadia
	# showed a 2025 $167.5k list instead of its $375k sale. Same `/property`
	# refresh the nearest pins get, 30-day cached, a handful of rows at most.
	# Ask AI's comps board like picks do: the ones outside the circle join here, so
	# the same refresh below corrects their pool facts (7041 S Throop's pool row
	# was a June $190k delisting; the house sold for $205k on 7/2).
	ai_list = [] if rental or override is not None else _ai_run_comps(doc, ai_job)
	if ai_list:
		for row in _ai_board_rows(
			ai_list, doc, out, lat, lng, selected, hidden, today, far_only=True, radius=radius
		):
			row["outside_radius"] = True
			out.append(row)

	far_picks = [r for r in out if r.get("outside_radius") and r.get("source") != "zillow"]
	if far_picks:
		try:
			from crm.api import zillow as zillow_api
			from crm.api import zillow_comps

			if zillow_api._api_key():
				zillow_comps.refresh_pins(far_picks, cap=len(far_picks))
		except Exception:
			frappe.log_error(frappe.get_traceback(), "Comps: far pick refresh failed")

	# Redfin ingest overlay on ISTL pool pins. After Zillow so extra zillow::
	# solds stay Zillow's, but ingested CRM Comp rows take photos + MLS status
	# from the store that purchase already warmed.
	#
	# THEN THE MERGE. The overlay above stamps photo + status onto pins we
	# already had; `comp_merge.apply_redfin` is the different, bigger claim --
	# Redfin's FIELD VALUES win on any row it matches, and the Redfin houses
	# nobody else returned are added. Measured, those are 10% of the sold union
	# and used to be discarded entirely. Order matters: the overlay is allowed
	# to run first because authority overwrites whatever it set.
	# What the Sources card says about Redfin. Rentals never read the sale store.
	redfin_meta = None
	redfin_store_features = []
	if redfin_istl_job is not None:
		try:
			from crm.api import redfin

			features, meta = redfin.finish_istl_coverage(redfin_istl_job)
			redfin_store_features = list(features or [])
			redfin_meta = meta or {}
			base["redfin"] = redfin.apply_istl_comps(out, redfin_listing_features + redfin_store_features)
			redfin.maybe_rewarm(lead, meta, radius)
			if not rental:
				from crm.api import comp_merge

				# Listings first: `apply_redfin` keeps the first copy of an
				# address, and a house listed today beats its old sale record.
				base["redfin"]["merge"] = comp_merge.apply_redfin(
					out, redfin_listing_features + list(features or []), lat, lng, radius, today,
					self_keys=_self_merge_keys(doc),
				)
		except Exception:
			frappe.log_error(frappe.get_traceback(), "Comps: Redfin ISTL overlay failed")
			redfin_meta = {"error": "overlay"}
	elif redfin_listing_features:
		# No store read (no scraper URL for coverage) but listings answered.
		try:
			from crm.api import comp_merge

			base["redfin"] = {"merge": comp_merge.apply_redfin(
				out, redfin_listing_features, lat, lng, radius, today,
				self_keys=_self_merge_keys(doc),
			)}
		except Exception:
			frappe.log_error(frappe.get_traceback(), "Comps: Redfin listings merge failed")
	redfin_status = _redfin_status(redfin_meta, base.get("redfin"), rental, redfin_istl_job)

	# Realtor ADDS houses and nothing else. It is the single biggest contributor
	# to the union (21% sole source) and the worst measured field authority
	# (outlier on price 45% of the time) -- so we take its inventory and ignore
	# its opinion about anything already on the board. Rentals are excluded: this
	# is a recorded-sale and for-sale search, not a ForRent one.
	if not rental and subject is not None and not fill_in:
		base["realtor"] = {"used": False, "added": 0, "reason": "redfin_enough"}
	elif not rental and subject is not None:
		try:
			from crm.api import comp_merge

			base["realtor"] = comp_merge.fetch_and_apply_realtor(
				out, doc, lat, lng, radius, today,
				self_keys=_self_merge_keys(doc),
			)
		except Exception:
			frappe.log_error(frappe.get_traceback(), "Comps: Realtor merge failed")
			base["realtor"] = {"used": False, "reason": "error"}

	# Subject photo, cheapest source first: the facts we already cached, else the
	# self-match the area search threw away. Both are free; neither is worth a
	# billed lookup, so an unmatched subject simply shows no photo.
	if base.get("subject") is not None and not base["subject"].get("cover_photo"):
		base["subject"]["cover_photo"] = (base.get("zillow") or {}).get("subject_photo") or ""

	# Redfin cross-check, started above. None when it does not apply, was not
	# ready in time, or the two sources agree — the flag only exists to disagree.
	# The same record also carries the Redfin Estimate for the subject tile.
	if redfin_check_job is not None:
		try:
			from crm.api import redfin

			rec = redfin.finish_subject_record(redfin_check_job)
			base["subject"]["redfin_check"] = redfin.compare_subject_facts(base["subject"], rec)
			base["subject"]["redfin_estimate"] = redfin.subject_estimate(rec)
			base["subject"]["redfin_url"] = rec.get("url") if rec and rec.get("matched") else None
			# For the rent line: Redfin's Rental Estimate is per propertyId.
			base["subject"]["redfin_property_id"] = redfin.subject_property_id(rec)
			if rec and rec.get("matched") and not base["subject"].get("zpid"):
				_fill_from_redfin(base["subject"], rec)
				if base.get("zillow_match"):
					base["zillow_match"]["redfin_matched"] = True
		except Exception:
			frappe.log_error(frappe.get_traceback(), "Comps: Redfin check failed")
	if realtor_job is not None:
		try:
			from crm.api import apivex

			base["subject"]["realtor_estimate"] = apivex.subject_estimate(
				apivex.finish_realtor_estimate(realtor_job)
			)
		except Exception:
			frappe.log_error(frappe.get_traceback(), "Comps: Realtor estimate failed")

	# No unpriced pin boards, whatever the source (Lance, 2026-09-22): a comp
	# that cannot say a number is not pricing evidence. EXCEPT auctions (Lance,
	# same day) — a $0-ask auction is kept as a deal-flow signal. Search shaping
	# drops the rest at the source; this catches the paths that mutate rows
	# afterwards and anything an old cached circle carried forward. A picked
	# comp that goes unpriced leaves the board but keeps its name in
	# comps_selected — the calc only reads board rows.
	# Ask AI comps inside the circle that no source returned: the pool row (made
	# from the run's sale if need be). Then flag every board row the run used.
	if ai_list:
		out.extend(_ai_board_rows(ai_list, doc, out, lat, lng, selected, hidden, today, far_only=False, radius=radius))
		from crm.api.zillow_comps import merge_key

		ai_keys = {merge_key(a["address"]) for a in ai_list}
		for row in out:
			if merge_key(row.get("address") or "") in ai_keys:
				row["ai_comp"] = True

	out[:] = [r for r in out if r.get("price") or r.get("listing_state") == "auction"]

	for row in out:
		row["selected"] = row["name"] in selected
		row["hidden"] = row["name"] in hidden

	out.sort(key=lambda r: r["distance_mi"])

	# BatchData when the merged board produced no priced sales (Louisiana and the
	# other non-disclosure states). For-sale listings do not count — an ask is not
	# a sale. ISTL last-asks also do not count: they are last LISTs, labelled
	# off-market, and treating them as solds is how LA maps went yellow without a
	# single Sold pin.
	#
	# THIS GATE USED TO TEST `name.startswith("zillow::")` AND NOTHING ELSE, and
	# leaving it that way would have been the expensive half of this change: a
	# board carrying `redfin::` and `realtor::` solds reads as "nobody has a
	# price", so the PAID fallback fires on a full board and bills $0.15 for comps
	# already in hand. `has_recorded_sale` is now the one place that question is
	# answered, and it knows every prefix the merge can mint plus the
	# `sale_source` a provider stamps onto an existing pin.
	had_pins = bool(out)
	if rental:
		# BatchData is recorded sales. A rent is not a sale.
		base["fallback"] = {
			"source": "batchdata", "used": False,
			"reason": "rentals", "had_pins": had_pins,
		}
	else:
		from crm.api import comp_merge

		# Only a RECENT sale answers "do we have priced solds?" — the board's own
		# default window. A 2019 Redfin close used to switch the fallback off for a
		# Kansas lead whose only other solds were unpriced (2026-09-28).
		def _recent(r):
			days = r.get("recency_days")
			if days is None:
				days = _recency_days(r, today)
			return days is not None and days <= DEFAULT_WITHIN_DAYS

		priced_solds = [r for r in out if comp_merge.has_recorded_sale(r) and _recent(r)]
		if priced_solds:
			# No new purchase — but comps this lead ALREADY paid for still board.
			base["fallback"] = _batchdata_fallback(doc, base, merge_into=out, cache_only=True)
			base["fallback"].update(
				{"reason": "merged_has_prices", "priced_solds": len(priced_solds)}
			)
		elif redfin_status["state"] in REDFIN_STILL_COMING and not frappe.utils.cint(settle):
			# THE RACE, REMOVED. Redfin is still loading or its area is queued, and
			# it usually carries the priced solds that make a purchase pointless.
			# Wait for it (the page re-checks on its own) instead of deciding on a
			# board that is missing a source. Already-bought comps still board.
			base["fallback"] = _batchdata_fallback(doc, base, merge_into=out, cache_only=True)
			base["fallback"]["reason"] = "waiting_on_redfin"
		else:
			base["fallback"] = _batchdata_fallback(doc, base, merge_into=out)
		base["fallback"]["had_pins"] = had_pins
		# BatchData rows are minted unpicked; honour what the rep saved.
		for row in out:
			if row["name"].startswith("batchdata::"):
				row["selected"] = row["name"] in selected
				row["hidden"] = row["name"] in hidden
		out.sort(key=lambda r: r["distance_mi"])

	# Condition tags, stamped once over the final pool (ISTL + Zillow + BatchData
	# rows alike) so every surface — tray, gallery, discard drawer — reads the same
	# value. Practice runs pass a state override and get none: the tags are a
	# judgement about the REAL deal, not part of a training rerun.
	comp_types = {} if override is not None else _load_types(doc)
	base["types_supported"] = _types_supported(doc.doctype)
	for row in out:
		row["comp_type"] = comp_types.get(row["name"])
	comp_roles = {} if override is not None else _load_roles(doc)
	base["roles_supported"] = override is None and _roles_supported(doc.doctype)
	for row in out:
		row["comp_role"] = comp_roles.get(row["name"])
	# Manual comp sqft, same team-wide/practice rule as the tags. Before the
	# filters so the sqft tiers and the calc's $/sf both see it.
	comp_sqft = {} if override is not None else _load_comp_sqft(doc)
	base["comp_sqft_supported"] = override is None and _comp_sqft_supported(doc.doctype)
	_apply_comp_sqft(out, comp_sqft)

	base["total_in_radius"] = len(out)
	base["sources"] = _sources(base, redfin_status, rental)

	# A comp a human hid is gone from every count and every tier decision — leaving
	# it in the pool would let junk keep a tier "usable" and suppress the widening
	# that the rep actually needs.
	hidden_here = [r for r in out if r["hidden"]]
	base["hidden_count"] = len(hidden_here)
	# ALWAYS removed from the pool, whatever the caller asked for. `include_hidden`
	# used to merge them back in here, which quietly let discarded junk keep a tier
	# "usable" and suppress the widening the rep needed. Discards now travel in
	# their own list so the tray can gray them out and offer an undo without ever
	# touching the ladder, the counts, or what gets underwritten.
	out = [r for r in out if not r["hidden"]]
	if int(include_hidden or 0):
		base["discarded"] = sorted(hidden_here, key=lambda r: r["distance_mi"])

	explicit = _coerce_filters(filters)
	if explicit is not None:
		# The user drove the controls: run exactly what they asked for, even if it
		# matches nothing. Quietly widening someone's deliberate filter is how a
		# tool stops being trusted.
		matched = [r for r in out if _matches(r, explicit, today)]
		base["filters"] = explicit
		base["preset"] = None
		base["relaxed"] = False
	elif int(auto or 0):
		tiers = (
			_rental_preset_tiers(base["subject"] or {}, radius)
			if rental
			else _preset_tiers(base["subject"] or {}, radius)
		)
		matched, chosen = [], tiers[-1]
		for t in tiers:
			hits = [r for r in out if _matches(r, t["filters"], today)]
			# Take the first tier that clears the bar. A looser tier is a superset,
			# so this is the tightest usable set by construction.
			if len(hits) >= MIN_USABLE_COMPS:
				matched, chosen = hits, t
				break
			if t is tiers[-1]:
				matched, chosen = hits, t
		base["filters"] = chosen["filters"]
		base["preset"] = {"key": chosen["key"], "label": chosen["label"]}
		# "Relaxed" means we could NOT honour the recent-and-similar default, which
		# is the thing the user has to be told rather than left to infer from a map
		# full of comps that do not resemble the subject.
		base["relaxed"] = chosen["key"] != tiers[0]["key"]
		base["fell_through"] = chosen["key"] == "all"
	else:
		matched = out
		base["filters"] = {"status": "all", "radius_mi": radius}
		base["preset"] = None
		base["relaxed"] = False

	# An explicit human pick outranks any derived filter: a comp someone marked as
	# one they are pricing off must not vanish because the preset later tightened.
	# Same principle as the Today board — the machine decides what LANDS, the human
	# owns it afterwards.
	if selected:
		seen = {r["name"] for r in matched}
		pinned = [r for r in out if r["selected"] and r["name"] not in seen]
		if pinned:
			matched = sorted(matched + pinned, key=lambda r: r["distance_mi"])
	base["selected_count"] = sum(1 for r in matched if r["selected"])

	base["total_matched"] = len(matched)
	# Ask AI's comps ride past the filters too, so a rep can compare, refresh and
	# pick them like any comp. Counted apart: they are not what the filters found,
	# and the auto-widen reads `total_matched`.
	seen = {r["name"] for r in matched}
	ai_pinned = [r for r in out if r.get("ai_comp") and r["name"] not in seen]
	if ai_pinned:
		matched = sorted(matched + ai_pinned, key=lambda r: r["distance_mi"])
	base["ai_pinned"] = len(ai_pinned)
	base["comps"] = matched[:cap] if cap else matched

	# LAST, on the final board: the first point at which we know which comps a
	# person will actually see. Billed lookups go to `_history_order`'s first
	# SALE_HISTORY_BUDGET rows (listings first); the rest read the free cache.
	#
	# Best-effort by construction: `attach_sale_history` marks a row it could not
	# resolve rather than raising, because a comps map that renders without flip
	# warnings beats a lead page that 500s.
	if rental:
		# Sale history is billed `/property` per pin and answers a sale question.
		base["sale_history"] = {
			"checked": 0, "with_history": 0, "flips": 0, "missing": 0,
		}
	else:
		try:
			# Imported again rather than relying on the binding from the refresh block
			# above: that one lives inside a `try` whose `except` swallows an ImportError,
			# so the name is not guaranteed to exist down here.
			from crm.api import redfin, redfin_history
			from crm.api import zillow_comps as _zc

			# Redfin first (free): every house it knows, listings then nearest.
			ordered, _ = _history_order(base["comps"], len(base["comps"]))
			index = redfin.coverage_index(redfin_listing_features + redfin_store_features)
			base["sale_history"], lacking, unread = redfin_history.attach(ordered, today, index)
			# Zillow only for houses Redfin does not know, and only billed when
			# Redfin was too thin to carry the board; otherwise its free cache.
			# Houses Redfin knows but did not read this load: the free cache only.
			paid, free = _history_order(lacking, SALE_HISTORY_BUDGET if fill_in else 0)
			if unread:
				# Zillow's cache pass re-flags what it cannot find itself.
				base["sale_history"]["unchecked"] -= len(unread)
				for row in unread:
					row.pop("sale_history_unchecked", None)
			for part in (_zc.attach_sale_history(paid, today) if paid else {},
						 _zc.attach_sale_history(free, today, cache_only=True) if free else {},
						 _zc.attach_sale_history(unread, today, cache_only=True, history_only=True)
						 if unread else {}):
				for k, v in part.items():
					if k != "source":
						base["sale_history"][k] = base["sale_history"].get(k, 0) + v
		except Exception:
			frappe.log_error(frappe.get_traceback(), "Comps: sale history failed")
			base["sale_history"] = {"checked": 0, "with_history": 0, "flips": 0, "missing": len(base["comps"])}
			for row in base["comps"]:
				row.setdefault("sale_history", None)
				row.setdefault("sale_history_missing", True)
	# Redfin's map layer withholds living area in some markets (Memphis: "View
	# sq ft" on redfin.com, `sqFt` null on 495 of 556 board rows), so the table
	# read "Sq ft —". Fill blanks from caches here; the page fetches the rest.
	if not rental:
		try:
			base["sqft_fill"] = fill_missing_sqft(base["comps"], lead)
		except Exception:
			frappe.log_error(frappe.get_traceback(), "Comps: sqft fill failed")
	# Again, LAST: the pin refresh and sale-history passes above write Zillow's
	# sqft onto rows, and a rep's number has to outrank every scraped one.
	_apply_comp_sqft(base["comps"], comp_sqft)
	_apply_comp_sqft(base.get("discarded"), comp_sqft)
	return base


#: Living area for rows with NO sqft. Redfin's map layer hides sqFt in some
#: markets (Memphis) but the house's own Redfin page (the scraper's `/history`)
#: still carries the public-record number, free, ~0.3s a house. The board never
#: waits for it: `get_lead_comps` fills blanks from caches only, and the page
#: then asks `fill_comp_sqft` for the nearest blanks in the background.
SQFT_FETCH_BUDGET = 30


def _redfin_pid(row):
	name = str(row.get("name") or "")
	return name.split("::", 1)[1] or None if name.startswith("redfin::") else None


def fill_missing_sqft(rows, lead=None):
	"""Give rows with no `square_footage` a cached living area. Mutates. -> info.

	Only BLANKS are filled; a number the board already has always stands.
	Cache-only, so it costs the request nothing: Redfin's page sqft (cached by
	`/history`, which sale history already reads for listings and the nearest
	houses), then the comp-detail cache (a rep opened the card), then Zillow's
	30-day pin cache. `pending` counts blanks Redfin may still answer; the page
	fetches those through `fill_comp_sqft`.
	"""
	from crm.api import redfin_history, zillow_comps

	info = {"blank": 0, "filled": 0, "pending": 0}
	blank = [r for r in (rows or []) if r.get("address") and not _num(r.get("square_footage"))]
	info["blank"] = len(blank)
	if not blank:
		return info

	def take(row, sqft, source):
		val = _num(sqft)
		if not val or val <= 0:
			return False
		row["square_footage"] = int(round(val))
		row["sqft_source"] = source
		info["filled"] += 1
		return True

	redfin_sqft = redfin_history.cached_sqft([_redfin_pid(r) for r in blank])
	rest = []
	for row in blank:
		pid = _redfin_pid(row)
		if take(row, redfin_sqft.get(pid), "redfin"):
			continue
		cached = _detail_cached(row.get("name")) if row.get("name") else None
		details = cached.get("details") if isinstance(cached, dict) else None
		if not (isinstance(details, dict) and take(row, details.get("sqft"), "zillow")):
			rest.append(row)
	if rest:
		facts = zillow_comps._pin_facts_many([zillow_comps_address(r) for r in rest], fetch=False)
		for row in rest:
			if take(row, (facts.get(zillow_comps_address(row)) or {}).get("sqft"), "zillow"):
				continue
			pid = _redfin_pid(row)
			if pid and pid not in redfin_sqft:
				info["pending"] += 1
	return info


@frappe.whitelist()
def fill_comp_sqft(lead, names=None):
	"""Background fill for the page: Redfin page sqft for up to
	`SQFT_FETCH_BUDGET` comp names (the caller sends the nearest blanks first).
	-> {name: sqft}. Free; each answer is cached 30 days for every lead."""
	from crm.api import redfin_history

	_guard()
	_load_subject(lead)
	if isinstance(names, str):
		try:
			names = json.loads(names)
		except ValueError:
			names = [names]
	pids = {}
	for name in (names or [])[:SQFT_FETCH_BUDGET]:
		pid = _redfin_pid({"name": name})
		if pid:
			pids[pid] = name
	if not pids:
		return {}
	got = redfin_history.sqft_many(list(pids), SQFT_FETCH_BUDGET)
	return {pids[pid]: sqft for pid, sqft in got.items() if sqft}


def zillow_comps_address(row):
	"""The pin-cache key for a row: the full `street, city, ST zip` line.

	Redfin rows keep the street alone in `address`; a bare street sent to
	Zillow resolves a same-numbered house anywhere in the country.
	"""
	return _zillow_lookup_address(row)


def _history_order(rows, budget):
	"""Split the board into (billed, cache-only) sale-history lookups.

	Billed, in order: live listings nearest-first, then picked comps, then the
	nearest sales -- until `budget` rows. Everything else is cache-only.
	`rows` is sorted by distance, so "nearest-first" is just list order."""
	live = [r for r in rows if r.get("listing_state") in LIVE_STATES]
	picked = [r for r in rows if r.get("selected")]
	order, seen = [], set()
	for r in live + picked + list(rows):
		if len(order) >= budget:
			break
		if id(r) not in seen:
			seen.add(id(r))
			order.append(r)
	return order, [r for r in rows if id(r) not in seen]


#: Redfin states in which a BatchData purchase is deferred and the page polls.
REDFIN_STILL_COMING = ("loading", "queued")


def _redfin_status(meta, overlay, rental, job):
	"""Redfin's line on the Sources card, from the coverage read's meta.

	loading  -- the store read missed its join budget (was: silently no Redfin)
	queued   -- the area is not (fully) collected yet; `queue` says where it is
	ready    -- served from PropWarehouse; `collected_at` is the stalest tile
	error    -- the service did not answer
	off      -- not configured, no subject point, or a rentals board
	"""
	if rental:
		return {"state": "off", "reason": "rentals"}
	if job is None:
		return {"state": "off", "reason": "not_configured"}
	meta = meta or {}
	if meta.get("timed_out"):
		return {"state": "loading"}
	if meta.get("error"):
		return {"state": "error"}
	merge = (overlay or {}).get("merge") or {}
	out = {
		"added": merge.get("added") or 0,
		"cells": meta.get("coverage_cells"),
		"ready_cells": meta.get("ready_cells"),
		"collected_at": meta.get("collected_at"),
	}
	cov = meta.get("coverage_state")
	if cov in (None, "ready"):
		return {"state": "ready", **out}
	if cov == "failed":
		# Some tiles could not be collected; what IS stored has boarded.
		return {"state": "partial", **out}
	return {"state": "queued", "queue": meta.get("queue"), **out}


def _epoch_iso(t):
	if not t:
		return None
	try:
		import datetime

		return datetime.datetime.fromtimestamp(float(t), datetime.timezone.utc).isoformat()
	except (TypeError, ValueError, OverflowError):
		return None


def _sources(base, redfin_status, rental):
	"""Per-source status for the Sources card. Pure: reads what the request did.

	The card exists because the board used to be decided in one request with a
	1-second wait for Redfin, and a slow source was indistinguishable from an
	empty one. Now every source says where its data came from, and `pending`
	tells the page to re-check while something is still on its way.
	"""
	z = base.get("zillow") or {}
	if z.get("reason") == "redfin_enough":
		zillow = {"state": "off", "reason": "redfin_enough",
				  "pins_checked": z.get("pins_checked") or 0}
	elif z.get("reason") in ("not_configured", "no_subject"):
		zillow = {"state": "off", "reason": z.get("reason")}
	elif z.get("reason") == "error":
		zillow = {"state": "error"}
	else:
		zillow = {
			"state": "ready",
			"added": z.get("added") or 0,
			"sold": z.get("sold") or 0,
			"for_sale": (z.get("for_sale") or 0) + (z.get("pending") or 0),
			"rentals": z.get("for_rent") or 0,
			"checked_at": _epoch_iso(z.get("checked_at")),
			"complete": bool(z.get("cached")),
		}

	r = base.get("realtor")
	if rental:
		realtor = {"state": "off", "reason": "rentals"}
	elif r is None:
		realtor = {"state": "off", "reason": "not_configured"}
	elif r.get("reason") in ("not_configured", "redfin_enough"):
		realtor = {"state": "off", "reason": r.get("reason")}
	elif r.get("reason") and r.get("reason") != "no_zip" and not r.get("added"):
		realtor = {"state": "error"}
	else:
		realtor = {
			"state": "ready",
			"added": r.get("added") or 0,
			"live": r.get("source") == "live",
			"fetched_at": r.get("fetched_at"),
			"no_zip": r.get("reason") == "no_zip",
		}

	f = base.get("fallback") or {}
	reason = f.get("reason")
	if rental:
		batch = {"state": "off", "reason": "rentals"}
	elif reason == "not_configured":
		batch = {"state": "off", "reason": "not_configured"}
	elif reason == "error":
		batch = {"state": "error"}
	elif f.get("used") and f.get("count"):
		batch = {
			"state": "bought" if f.get("bought_now") else "saved",
			"count": f["count"],
			"saved_at": _epoch_iso(f.get("saved_at")),
		}
	elif f.get("used"):
		batch = {"state": "none_found", "saved_at": _epoch_iso(f.get("saved_at"))}
	elif reason == "waiting_on_redfin":
		batch = {"state": "waiting"}
	elif reason == "merged_has_prices":
		batch = {"state": "skipped", "priced_solds": f.get("priced_solds") or 0}
	else:
		batch = {"state": "skipped"}

	rf = base.get("redfin_first")
	if rf and isinstance(redfin_status, dict):
		redfin_status = dict(redfin_status, listings=rf.get("listings"),
							 recent_sales=rf.get("recent_sales"))
	return {
		"zillow": zillow,
		"redfin": redfin_status,
		"realtor": realtor,
		"batchdata": batch,
		"pending": redfin_status["state"] in REDFIN_STILL_COMING,
	}


def _batchdata_fallback(doc, base, merge_into=None, cache_only=False):
	"""Fill an empty comps map from BatchData. Returns a small status dict.

	`cache_only` merges comps already bought for this lead and never calls the
	paid API — used when the board has its own recent priced solds.

	Split out so the paid path is one obvious, greppable place rather than an inline
	branch someone later widens by accident.
	"""
	from crm.api import batchdata_comps

	if not batchdata_comps.available():
		return {"source": "batchdata", "used": False, "reason": "not_configured"}

	# Before the fetch: a hit here means "saved on this lead", a miss that then
	# returns rows means "bought just now". The card says which.
	saved_at = batchdata_comps.cached_at(doc)
	try:
		if cache_only:
			comps = batchdata_comps.cached_comps(doc)
			if not comps:
				return {"source": "batchdata", "used": False}
		else:
			comps = batchdata_comps.fetch_for_lead(doc)
	except Exception:
		# A comps map that renders without the fallback beats a 500 on lead detail.
		frappe.log_error(frappe.get_traceback(), "BatchData comps fallback failed")
		return {"source": "batchdata", "used": False, "reason": "error"}

	if not comps:
		return {"source": "batchdata", "used": True, "count": 0,
			"saved_at": saved_at, "bought_now": saved_at is None}

	lat, lng = base["subject"]["lat"], base["subject"]["lng"]
	for c in comps:
		c["distance_mi"] = round(_haversine_mi(lat, lng, c["lat"], c["lng"]), 2)
		c["selected"] = False
		c["hidden"] = False
		# BatchData sells records, not imagery.
		c.setdefault("photo", "")
		c["recency_days"] = _recency_days(c, frappe.utils.today())

	# BatchData applies no radius and returns no similarity score, so both are ours
	# to impose. Drop first: a comp 2.8mi away is not a comp here, and padding the
	# list with one is worse than showing five.
	comps = [c for c in comps if c["distance_mi"] <= batchdata_comps.MAX_MILES]

	# Then rank on shape, not just proximity. Distance still dominates because it is
	# the one fact always present; sqft and beds are frequently missing, and a
	# missing fact must not score as a bad match or every sparse row sinks.
	subj = base.get("subject") or {}
	s_sqft, s_beds, s_year = subj.get("sqft"), subj.get("beds"), subj.get("year_built")

	def _fit(c):
		score = c["distance_mi"] * 2.0
		if s_sqft and c.get("square_footage"):
			score += abs(c["square_footage"] - s_sqft) / max(s_sqft, 1) * 1.5
		if s_beds and c.get("bedrooms"):
			score += abs(c["bedrooms"] - s_beds) * 0.3
		if s_year and c.get("year_built"):
			score += min(abs(c["year_built"] - s_year) / 50.0, 1.0) * 0.3
		return score

	comps.sort(key=_fit)
	comps = comps[: batchdata_comps.KEEP]
	comps.sort(key=lambda r: r["distance_mi"])

	if merge_into is not None:
		try:
			from crm.api.zillow_comps import merge_key
		except Exception:
			merge_key = lambda a: (a or "").strip().lower()
		seen = {merge_key(r.get("address") or "") for r in merge_into}
		for c in comps:
			k = merge_key(c.get("address") or "")
			if k in seen:
				continue
			seen.add(k)
			merge_into.append(c)
	else:
		# Pre-merge callers (none left) still get a standalone list.
		base["comps"] = comps
		base["total_matched"] = len(comps)
		base["total_in_radius"] = len(comps)
	return {
		"source": "batchdata",
		"used": True,
		"count": len(comps),
		"basis": batchdata_comps.WINDOW_LABEL,
		"saved_at": saved_at,
		"bought_now": saved_at is None and not cache_only,
	}


# ---------------------------------------------------------------------------------
# Import (bench-executable)
# ---------------------------------------------------------------------------------
@frappe.whitelist()
def import_comps_file(path, dry_run=1, chunk=2000):
	"""Bulk-load geocoded comps from a JSONL file produced by the build script.

	Raw SQL upsert rather than `doc.insert()`: this is ~37k rows of immutable
	reference data, and the ORM path costs minutes plus a Version row apiece for an
	audit trail nobody will read. `ON DUPLICATE KEY UPDATE` keyed on the
	deterministic address_key is what makes a re-import idempotent.

	    bench execute crm.api.comps.import_comps_file \\
	        --kwargs '{"path": "/tmp/comps_geocoded.jsonl", "dry_run": 0}'
	"""
	dry_run = int(dry_run)
	if not _available():
		return {"ok": False, "error": f"{DOCTYPE} doctype does not exist — run setup_comps.py"}

	cols = [
		"address", "city", "state", "zip", "lat", "lng", "price", "status",
		"listed_date", "removed_date", "days_on_market", "days_old",
		"bedrooms", "bathrooms", "square_footage", "year_built", "property_type",
		"correlation", "source_lead",
	]
	# Frappe declares Int/Float/Currency columns NOT NULL, but plenty of comps are
	# missing a year built or a lot size. Coerce to 0 rather than dropping the row:
	# a comp with an unknown year is still a valid sale at a known price and place,
	# and 0 is falsy so the popup simply omits the fact instead of printing "0".
	NUMERIC = {
		"lat", "lng", "price", "days_on_market", "days_old",
		"bedrooms", "bathrooms", "square_footage", "year_built", "correlation",
	}
	# Dates stay nullable (a live listing has no removal date); text stays "".
	NULLABLE = {"listed_date", "removed_date"}

	def cell(col, value):
		if value is None:
			return None if col in NULLABLE else (0 if col in NUMERIC else "")
		return value
	seen, rows, stats = set(), [], {"read": 0, "skipped": 0, "written": 0}

	def flush(batch):
		if not batch or dry_run:
			return
		placeholders = ", ".join(["(" + ", ".join(["%s"] * (len(cols) + 6)) + ")"] * len(batch))
		flat = []
		for r in batch:
			flat.extend(r)
		updates = ", ".join(f"`{c}`=VALUES(`{c}`)" for c in cols)
		frappe.db.sql(
			f"""INSERT INTO `tab{DOCTYPE}`
			    (`name`, `address_key`, `creation`, `modified`, `owner`, `modified_by`, {', '.join(f'`{c}`' for c in cols)})
			    VALUES {placeholders}
			    ON DUPLICATE KEY UPDATE {updates}, `modified`=VALUES(`modified`)""",
			flat,
		)
		frappe.db.commit()

	now = frappe.utils.now()
	user = frappe.session.user or "Administrator"
	with open(path) as fh:
		for line in fh:
			line = line.strip()
			if not line:
				continue
			stats["read"] += 1
			try:
				rec = json.loads(line)
			except Exception:
				stats["skipped"] += 1
				continue
			if rec.get("lat") is None or rec.get("lng") is None or not rec.get("address"):
				stats["skipped"] += 1
				continue
			key = address_key(rec["address"])
			if key in seen:          # same address twice in one file
				stats["skipped"] += 1
				continue
			seen.add(key)
			rows.append([key, key, now, now, user, user] + [cell(c, rec.get(c)) for c in cols])
			stats["written"] += 1
			if len(rows) >= int(chunk):
				flush(rows)
				rows = []
	flush(rows)
	stats["ok"] = True
	stats["dry_run"] = bool(dry_run)
	stats["total_in_db"] = frappe.db.count(DOCTYPE) if not dry_run else None
	return stats
