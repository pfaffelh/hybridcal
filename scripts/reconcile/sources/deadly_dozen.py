"""Deadly Dozen source plugin.

Fetches all live, non-cancelled future events from the Deadly Dozen
Supabase REST endpoint and groups Supabase rows into one SourceRecord per
(city, date_start) tuple — which is how we already model DD events
locally (one YAML per venue+date with multiple sub-categories).

Reads the anon key from env var HYBRIDCAL_DD_SUPABASE_ANON_KEY.
The key is a long JWT — see CLAUDE.md for how to harvest it from the
embed's XHR headers if it rotates.
"""
from __future__ import annotations

import json
import os
import re
import urllib.request
import urllib.parse
from collections import defaultdict
from datetime import date, datetime

from .. import SourceRecord, deaccent, slugify

SUPABASE_BASE = "https://xeltdycwgunxzjrzinxv.supabase.co/rest/v1/events"
ANON_KEY_ENV = "HYBRIDCAL_DD_SUPABASE_ANON_KEY"
FORMAT_ID = "deadly-dozen"
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 hybridcal-reconciler"

SELECT_COLUMNS = [
    "id", "event_type", "event_name", "race_type", "race_date",
    "venue_name", "venue_city", "country_code", "ticket_url",
    "is_live", "is_cancelled", "latitude", "longitude",
]


def _fetch_raw() -> list[dict]:
    key = os.environ.get(ANON_KEY_ENV)
    if not key:
        raise SystemExit(
            f"missing env var {ANON_KEY_ENV} — see CLAUDE.md "
            "(harvest the anon/publishable key from the embed's XHR headers)"
        )
    today_iso = date.today().isoformat()
    q = urllib.parse.urlencode({
        # Explicit columns: since 2026-10 the anon role only has column-level
        # SELECT grants (same list the embed uses); select=* → 401 / 42501.
        "select": ",".join(SELECT_COLUMNS),
        "is_live": "eq.true",
        "is_cancelled": "eq.false",
        "race_date": f"gte.{today_iso}",
        "order": "race_date.asc",
    })
    req = urllib.request.Request(
        f"{SUPABASE_BASE}?{q}",
        headers={
            "apikey": key,
            "Authorization": f"Bearer {key}",
            "User-Agent": UA,
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode())


def _parse_date(s) -> date | None:
    if not s:
        return None
    s = str(s)
    # Supabase returns ISO date or full timestamp
    try:
        return date.fromisoformat(s[:10])
    except ValueError:
        return None


# Source-city → our canonical city. Used both for output and for matching.
# Lee Valley and Crystal Palace are London venues; the rest are spelling
# variants Supabase uses (NURNBURG, GQERBERHA with an extra r, etc.).
CITY_ALIAS = {
    "lee valley":     "London",
    "crystal palace": "London",
    "nurnburg":       "Nuremberg",
    "gqerberha":      "Gqeberha",
    # MX row names the stadium instead of the city (ticket slug: nuevo-laredo)
    "estadio univdad deportiva benito juárez": "Nuevo Laredo",
}


# Gym rows sometimes carry a region instead of a city. Keyed by venue, because
# the region itself is ambiguous (Alberta = Edmonton or Calgary).
VENUE_CITY = {
    "competitive fit": "Edmonton",
}

# Partner-gym formats we list despite the affiliate filter. Only the full
# Deadly Erg (row + 6 labours + ski + 6 labours + bike); ERG 2/3, the
# single-machine ergs, DFT, Strong, Barbell ... stay filtered.
GYM_RACE_TYPES = {"ERG"}

ERG_NOTES = """\
Deadly Erg — Indoor-Variante von Deadly Dozen in einem Partnerstudio, **ohne
Laufen**: 1,6 km Rudern, sechs Kraftstationen („Labours“), 1,6 km SkiErg,
sechs weitere Labours, 1,6 km BikeErg."""
ERG_NOTES_EN = """\
Deadly Erg — indoor version of Deadly Dozen at a partner gym, **no running**:
1.6 km row, six strength stations ("Labours"), 1.6 km SkiErg, six more
Labours, 1.6 km BikeErg."""

_MONTHS = ["january", "february", "march", "april", "may", "june", "july",
           "august", "september", "october", "november", "december"]


def _is_listed_gym_race(row: dict) -> bool:
    return (row.get("event_type") == "gym"
            and (row.get("race_type") or "").strip().upper() in GYM_RACE_TYPES)


def _url_date_conflict(url: str, d: date) -> bool:
    """True if the ticket slug ('...---19-june-27') names another day than the
    row — then either the date or the link is wrong upstream."""
    m = re.search(r"-(\d{1,2})-(" + "|".join(_MONTHS) + r")\b", url.lower())
    return bool(m) and (int(m[1]), _MONTHS.index(m[2]) + 1) != (d.day, d.month)


def _row_city(row: dict) -> str:
    """Title-case the city, applying our alias table. Supabase stores
    'STRASBOURG' / 'NURNBURG' / 'LEE VALLEY'."""
    by_venue = VENUE_CITY.get((row.get("venue_name") or "").strip().lower())
    if by_venue:
        return by_venue
    raw = (row.get("venue_city") or "").strip()
    if not raw:
        return ""
    alias = CITY_ALIAS.get(raw.lower())
    if alias:
        return alias
    # Title-case each whitespace-separated chunk, preserving hyphens.
    return " ".join(part.title() for part in raw.split())


# Supabase uses some non-ISO country codes. Translate to ISO-3166-1 alpha-2.
# 'AU' collides with Australia, so disambiguate by latitude: Austria > 0,
# Australia < 0. The map is intentionally narrow — only entries observed
# in the live data are listed.
#
# Since ~2026-11 Supabase also mixes in ISO alpha-3 codes (GER, AUS, AUT,
# USA, ESP). Those must be mapped explicitly — the old `cc[:2]` fallback
# turned GER into GE (= Georgia → German events silently
# skipped) and AUT into AU (Klagenfurt landed in Australia/Sydney).
_DD_COUNTRY_TO_ISO = {
    "GE": "DE",  # Germany
    "UK": "GB",  # United Kingdom
    "IR": "IE",  # Ireland
    "SA": "ZA",  # South Africa
    "SP": "ES",  # Spain
    # alpha-3
    "GER": "DE", "DEU": "DE", "AUT": "AT", "AUS": "AU", "USA": "US",
    "ESP": "ES", "GBR": "GB", "IRL": "IE", "ZAF": "ZA", "FRA": "FR",
    "ITA": "IT", "NLD": "NL", "NED": "NL", "BEL": "BE", "CHE": "CH",
    "SUI": "CH", "SWE": "SE", "DNK": "DK", "DEN": "DK", "POL": "PL",
    "PRT": "PT", "POR": "PT", "MLT": "MT", "NZL": "NZ", "CAN": "CA",
    "MEX": "MX", "IND": "IN", "ARE": "AE", "UAE": "AE",
}


def _row_country(row: dict) -> str:
    cc = (row.get("country_code") or "").strip().upper()
    if not cc:
        return ""
    if cc in _DD_COUNTRY_TO_ISO:
        return _DD_COUNTRY_TO_ISO[cc]
    if cc == "AU":
        try:
            lat = float(row.get("latitude") or 0)
        except (TypeError, ValueError):
            lat = 0.0
        return "AT" if lat > 0 else "AU"
    # Unknown code: pass it through unchanged rather than truncating — the
    # reconciler's ISO check then reports it in the PR body with the raw code.
    return cc


def _row_url(row: dict) -> str:
    return (row.get("ticket_url") or "").strip()


def _row_id(row: dict) -> str:
    return str(row.get("id") or row.get("uuid") or "")


def _is_main_brand(url: str) -> bool:
    """Heuristic: canonical Deadly Dozen events have URLs containing
    'deadly-dozen-' (e.g. .../deadly-dozen-strasbourg, .../deadly-dozen-
    lee-valley) or the World Championship landing page. Affiliate-gym
    micro-events use slugs like 'deadly-strong-<gym>', 'deadly-erg-<gym>',
    'deadly-barbell-<gym>', 'dft-<gym>' etc. — those are surfaced as
    candidates for manual review, not auto-PR'd."""
    if not url:
        return False
    u = url.lower()
    if "deadly-dozen-" in u:
        return True
    if "deadly-dozen-world-championship" in u:
        return True
    return False


def _coords(row: dict) -> tuple[float | None, float | None]:
    try:
        return float(row["latitude"]), float(row["longitude"])
    except (KeyError, TypeError, ValueError):
        return None, None


def _gym_record(row: dict, d: date, city: str, country: str) -> SourceRecord:
    url = _row_url(row)
    venue = (row.get("venue_name") or "").strip() or None
    lat, lon = _coords(row)
    skip_note = ""
    if not url:
        skip_note = f"Deadly Erg {city} ({venue}, {d}): keine Ticket-URL → nicht angelegt"
    elif _url_date_conflict(url, d):
        skip_note = (f"Deadly Erg {city} ({venue}, {d}): Ticket-Link nennt ein "
                     f"anderes Datum → nicht angelegt, bitte prüfen: {url}")
    return SourceRecord(
        source_id=_row_id(row),
        format=FORMAT_ID,
        name=f"Deadly Erg {country}: {city}",
        date_start=d,
        date_end=d,
        city=city,
        country=country,
        venue=venue,
        lat=lat,
        lon=lon,
        url=url,
        suggested_slug=f"deadly-erg-{slugify(city)}-{d.strftime('%Y-%m')}",
        is_main_brand=not skip_note,
        skip_note=skip_note,
        notes=ERG_NOTES,
        notes_en=ERG_NOTES_EN,
    )


def fetch() -> list[SourceRecord]:
    """Return one SourceRecord per (city, date) group of Supabase rows.
    Deadly Erg gym races are kept apart and yield one record each."""
    rows = _fetch_raw()
    groups: dict[tuple, list[dict]] = defaultdict(list)
    gym_records: list[SourceRecord] = []
    for row in rows:
        d = _parse_date(row.get("race_date"))
        if d is None:
            continue
        city = _row_city(row)
        country = _row_country(row)
        if not city or not country:
            continue
        if _is_listed_gym_race(row):
            gym_records.append(_gym_record(row, d, city, country))
            continue
        key = (deaccent(city).lower(), d, country)
        groups[key].append(row)

    records: list[SourceRecord] = []
    for (_city_norm, d, country), rs in sorted(groups.items()):
        # canonical row: prefer race_type=TRACK; else first by id
        rs_sorted = sorted(rs, key=lambda r: (r.get("race_type") != "TRACK", _row_id(r)))
        canon = rs_sorted[0]
        city = _row_city(canon)
        lat = canon.get("latitude")
        lon = canon.get("longitude")
        try:
            lat = float(lat) if lat is not None else None
            lon = float(lon) if lon is not None else None
        except (TypeError, ValueError):
            lat = lon = None
        url = _row_url(canon) or next((_row_url(r) for r in rs_sorted if _row_url(r)), "")
        records.append(SourceRecord(
            source_id=_row_id(canon),
            format=FORMAT_ID,
            name=f"Deadly Dozen {country}: {city}",
            date_start=d,
            date_end=d,
            city=city,
            country=country,
            venue=None,  # Supabase doesn't always carry a clean venue string
            lat=lat,
            lon=lon,
            url=url,
            categories=[],  # filled in PR review; we don't auto-edit categories
            suggested_slug=f"deadly-dozen-{slugify(city)}-{d.strftime('%Y-%m')}",
            is_main_brand=_is_main_brand(url),
        ))
    return records + gym_records
