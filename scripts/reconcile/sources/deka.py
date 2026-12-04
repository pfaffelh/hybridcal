"""DEKA / Spartan source plugin.

Wraps the public Spartan API at api2.spartan.com (discovered by sniffing
XHRs on deka.fit/en/race/find-race) and returns one SourceRecord per
upcoming race. source_id = the Spartan race id (numeric, string-encoded).

The two-stage manual-review importer in scripts/add_deka_2026.py still
exists for ad-hoc bulk imports. The reconciler uses this plugin instead
because it needs structured records, not a candidates file.
"""
from __future__ import annotations

import json
import re
import urllib.parse
import urllib.request
from datetime import date

from .. import SourceRecord, slugify

API_BASE = "https://api2.spartan.com/api/races/upcoming_past_planned"
IDENTIFIERS = ["dekafit", "dekafitultra", "dekastrong", "dekamile", "dekaroadshow"]
FORMAT_ID = "deka"
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 hybridcal-reconciler"

# Spartan API returns free-text country names. Map to ISO-3166-1 alpha-2.
COUNTRY_TO_ISO = {
    "USA": "US", "United States": "US", "United States of America": "US",
    "Canada": "CA", "Mexico": "MX",
    "UK": "GB", "United Kingdom": "GB",
    "Ireland": "IE",
    "Germany": "DE", "France": "FR", "Spain": "ES", "Italy": "IT",
    "Portugal": "PT", "Belgium": "BE", "Netherlands": "NL",
    "Switzerland": "CH", "Austria": "AT", "Czechia": "CZ",
    "Czech Republic": "CZ", "Poland": "PL", "Hungary": "HU",
    "Greece": "GR", "Sweden": "SE", "Norway": "NO", "Denmark": "DK",
    "Finland": "FI", "Iceland": "IS",
    "Australia": "AU", "New Zealand": "NZ",
    "Japan": "JP", "South Korea": "KR", "Korea": "KR",
    "China": "CN", "Hong Kong": "HK", "Taiwan": "TW",
    "Singapore": "SG", "Malaysia": "MY", "Thailand": "TH",
    "Philippines": "PH", "Indonesia": "ID", "Vietnam": "VN",
    "India": "IN",
    "UAE": "AE", "United Arab Emirates": "AE",
    "Saudi Arabia": "SA", "Israel": "IL",
    "Brazil": "BR", "Argentina": "AR", "Chile": "CL", "Colombia": "CO",
    "South Africa": "ZA",
}

# The Spartan API mixes canonical IANA zones with deprecated aliases.
# They resolve to the same offsets, but our data should carry one
# spelling — the canonical one everything else in the repo uses.
_TZ_ALIAS = {
    "US/Eastern": "America/New_York",
    "US/Central": "America/Chicago",
    "US/Mountain": "America/Denver",
    "US/Pacific": "America/Los_Angeles",
    "US/Alaska": "America/Anchorage",
    "US/Hawaii": "Pacific/Honolulu",
    "US/Arizona": "America/Phoenix",
    "Canada/Eastern": "America/Toronto",
    "Canada/Central": "America/Winnipeg",
    "Canada/Mountain": "America/Edmonton",
    "Canada/Pacific": "America/Vancouver",
    "Canada/Atlantic": "America/Halifax",
    "Hongkong": "Asia/Hong_Kong",
    "GB-Eire": "Europe/Dublin",
    "Eire": "Europe/Dublin",
}

# The API also emits fixed-offset zones for races on the meridian. Those
# are not merely unidiomatic, they're wrong for anything but midwinter:
# GMT has no BST, so a July race in Farnborough would render an hour off.
# Only the country can tell us the real zone.
_FIXED_OFFSET_TZ = {"GMT", "UTC", "Etc/GMT", "Etc/UTC", "Etc/Greenwich"}
_MERIDIAN_COUNTRY_TZ = {
    "GB": "Europe/London",
    "IE": "Europe/Dublin",
    "PT": "Europe/Lisbon",
    "IS": "Atlantic/Reykjavik",
}


def _canonical_tz(tz: str, country: str) -> str:
    """Canonical IANA zone for what the Spartan API reports, or '' if we
    can't tell (the reconciler then leaves the field alone)."""
    if not tz:
        return ""
    if tz in _TZ_ALIAS:
        return _TZ_ALIAS[tz]
    if tz in _FIXED_OFFSET_TZ:
        return _MERIDIAN_COUNTRY_TZ.get(country, "")
    # Other fixed-offset / abbreviation zones are just as wrong: "CET" has
    # no city rules, and "Etc/GMT-7" (= UTC+7, POSIX sign!) came back for
    # Mexico City. Fall back to the country's zone, else leave it empty.
    if tz.startswith("Etc/") or tz in _ABBREV_TZ:
        return _COUNTRY_TZ_FALLBACK.get(country, "")
    return tz


_ABBREV_TZ = {"CET", "MET", "EET", "WET", "EST", "MST", "HST",
              "EST5EDT", "CST6CDT", "MST7MDT", "PST8PDT"}

# Single-zone countries (plus MX's main zone) for the fallback above.
# Multi-zone countries are deliberately missing → '' → reported.
_COUNTRY_TZ_FALLBACK = {
    **_MERIDIAN_COUNTRY_TZ,
    "DE": "Europe/Berlin", "AT": "Europe/Vienna", "CH": "Europe/Zurich",
    "FR": "Europe/Paris", "IT": "Europe/Rome", "ES": "Europe/Madrid",
    "NL": "Europe/Amsterdam", "BE": "Europe/Brussels", "PL": "Europe/Warsaw",
    "CZ": "Europe/Prague", "HU": "Europe/Budapest", "GR": "Europe/Athens",
    "SE": "Europe/Stockholm", "NO": "Europe/Oslo", "DK": "Europe/Copenhagen",
    "FI": "Europe/Helsinki", "HK": "Asia/Hong_Kong", "SG": "Asia/Singapore",
    "MY": "Asia/Kuala_Lumpur", "TH": "Asia/Bangkok", "PH": "Asia/Manila",
    "JP": "Asia/Tokyo", "KR": "Asia/Seoul", "TW": "Asia/Taipei",
    "IN": "Asia/Kolkata", "AE": "Asia/Dubai", "SA": "Asia/Riyadh",
    "IL": "Asia/Jerusalem", "ZA": "Africa/Johannesburg", "NZ": "Pacific/Auckland",
    "MX": "America/Mexico_City",
}


CATEGORY_MAP = {
    "dekafit": ["deka-fit-singles", "deka-fit-pairs"],
    "dekafitultra": [],
    "dekastrong": ["deka-strong-singles"],
    "dekamile": ["deka-mile"],
    "dekaroadshow": [],
}


def _fetch_raw() -> list[dict]:
    qs = urllib.parse.urlencode(
        [
            ("new_api", "yes"),
            ("plimit", 0),
            ("ulimit", 500),
            ("prlimit", 0),
            ("units", "miles"),
            ("radius", 999999),
            ("country", ""),
        ]
        + [("identifiers[]", x) for x in IDENTIFIERS]
    )
    req = urllib.request.Request(f"{API_BASE}?{qs}", headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=30) as r:
        data = json.loads(r.read().decode())
    return data.get("upcoming", [])


def _parse_date(s) -> date | None:
    if not s:
        return None
    s = str(s)
    try:
        return date.fromisoformat(s[:10])
    except ValueError:
        return None


def _normalise(race: dict) -> SourceRecord | None:
    venue = race.get("venue") or {}
    sub_events = race.get("events") or []
    if not sub_events:
        return None

    country = COUNTRY_TO_ISO.get((venue.get("country") or "").strip(), "")
    city = (venue.get("city") or "").strip()
    timezone = _canonical_tz((sub_events[0].get("timezone") or "").strip(),
                             country)

    start = _parse_date(race.get("start_date"))
    end = _parse_date(race.get("end_date")) or start

    # Slug stem prefers city; fallback to first word of venue name.
    stem = slugify(city)
    if not stem and venue.get("name"):
        first = re.split(r"[\s,]+", venue["name"].strip())[0]
        stem = slugify(first)
    if not stem:
        stem = str(race.get("id"))

    year_month = start.strftime("%Y-%m") if start else ""
    slug = f"deka-{stem}-{year_month}" if year_month else f"deka-{stem}"

    cat_ids: list[str] = []
    for ev in sub_events:
        cat = (ev.get("category") or {}).get("category_identifier") or ""
        for hc in CATEGORY_MAP.get(cat, []):
            if hc not in cat_ids:
                cat_ids.append(hc)

    url = (sub_events[0].get("registration_url_1")
           or race.get("registration_url_3")
           or f"https://www.spartan.com/en/race/detail/{race['id']}/overview")

    try:
        lat = float(venue["latitude"]) if venue.get("latitude") else None
        lon = float(venue["longitude"]) if venue.get("longitude") else None
    except (TypeError, ValueError):
        lat = lon = None

    # The API tags Canary Islands races with Europe/Madrid — one hour off
    # (Tenerife 2027-11). Islands are clearly separated by coordinates.
    if country == "ES" and lat is not None and lon is not None \
            and lat < 30 and lon < -13:
        timezone = "Atlantic/Canary"

    return SourceRecord(
        source_id=str(race.get("id") or ""),
        format=FORMAT_ID,
        name=race.get("marketing_name") or race.get("name") or city,
        date_start=start,
        date_end=end,
        city=city,
        country=country,
        venue=(venue.get("name") or "").strip() or None,
        timezone=timezone,
        lat=lat,
        lon=lon,
        url=url,
        categories=cat_ids,
        suggested_slug=slug,
    )


def fetch() -> list[SourceRecord]:
    return [r for r in (_normalise(x) for x in _fetch_raw()) if r and r.source_id]
