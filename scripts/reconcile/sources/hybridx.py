"""HybridX source plugin.

hybridx.fit ist seit 2026-12 eine SvelteKit-App (vorher Next.js mit
<article>-Karten und /purchase/<uuid>-Links — die sind seitdem 404).
Quelle ist jetzt das **schema.org-JSON-LD**, das die Startseite pro
kommendem Rennen einbettet (`<script type="application/ld+json">`,
`@type: SportsEvent`): name, startDate, location.name (Venue),
addressLocality (Stadt), addressCountry (ISO-2) und offers.url =
`/en/checkout?event=event%3A<uuid>`. Standardformat → übersteht
Redesigns besser als Markup-Parsing.

Stabile source_id = die Event-UUID aus offers.url; die Checkout-URL ist
auch die event-spezifische `url:` (liefert 200, auch vor Verkaufsstart).
offers.availability `InStock`/`SoldOut` → confirmed, sonst (`PreOrder` =
"Notify me") → tentative. Venue "TBD" = noch nicht bekannt.
Vergangene Rennen stehen nicht im JSON-LD.
"""
from __future__ import annotations

import html as _html
import json
import re
import time
import urllib.parse
import urllib.request
from datetime import datetime

from .. import SourceRecord, slugify

URL = "https://hybridx.fit/en"
SITE = "https://hybridx.fit"
FORMAT_ID = "hybridx"
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

DEFAULT_CATEGORIES = [
    "singles-open-men", "singles-open-women", "singles-pro-men", "singles-pro-women",
    "doubles-open-men", "doubles-open-women", "doubles-open-mixed",
    "doubles-pro-men", "doubles-pro-women",
]

_TBD_RE = re.compile(r"^(tbd|tba|tbc|to be (announced|confirmed))$", re.I)
_LD_RE = re.compile(r'<script[^>]*type="application/ld\+json"[^>]*>(.*?)</script>', re.S)
_EVENT_ID_RE = re.compile(r"[?&]event=event(?::|%3A)([0-9a-f-]{36})", re.I)

_GEO_URL = "https://nominatim.openstreetmap.org/search"
_GEO_UA = "hybridcal-reconciler (https://hybridcal.com)"
_GEO_DELAY = 1.1
_GEO_RETRIES = 3
_geo_cache: dict[str, tuple[float, float] | None] = {}


def _http_get(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "text/html"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read().decode("utf-8", errors="replace")


def _geocode(query: str, country: str) -> tuple[float, float] | None:
    """Nominatim → (lat, lon), auf das Land des Rennens beschränkt.
    Ein transienter Fehler wird NICHT als 'gibt es nicht' gecacht."""
    if not query:
        return None
    key = f"{country}|{query}"
    if key in _geo_cache:
        return _geo_cache[key]
    params = urllib.parse.urlencode({
        "q": query, "format": "json", "limit": "1",
        "countrycodes": country.lower(),
    })
    req = urllib.request.Request(f"{_GEO_URL}?{params}",
                                 headers={"User-Agent": _GEO_UA})
    for attempt in range(_GEO_RETRIES):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                hits = json.loads(r.read().decode("utf-8", errors="replace"))
            break
        except Exception:
            if attempt == _GEO_RETRIES - 1:
                return None  # nicht cachen
            time.sleep(2.0 * (attempt + 1))
    time.sleep(_GEO_DELAY)
    res = None
    for h in hits:
        try:
            res = (round(float(h["lat"]), 4), round(float(h["lon"]), 4))
        except (KeyError, TypeError, ValueError):
            continue
        break
    _geo_cache[key] = res
    return res


def _ld_events(body: str) -> list[dict]:
    """Alle schema.org-SportsEvent-Objekte aus den JSON-LD-Blöcken."""
    out: list[dict] = []
    for raw in _LD_RE.findall(body):
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        items = data if isinstance(data, list) else data.get("@graph", [data])
        out += [it for it in items
                if isinstance(it, dict) and it.get("@type") == "SportsEvent"]
    return out


def parse_cards(body: str) -> list[dict]:
    """Rohdaten je Rennen (ohne Geocoding), dedupliziert per Event-UUID."""
    seen: dict[str, dict] = {}
    for ev in _ld_events(body):
        offer = ev.get("offers") or {}
        if isinstance(offer, list):
            offer = offer[0] if offer else {}
        url = urllib.parse.urljoin(SITE, offer.get("url") or "")
        m = _EVENT_ID_RE.search(url)
        if not m or m.group(1) in seen:
            continue
        loc = ev.get("location") or {}
        addr = loc.get("address") or {}
        start = ev.get("startDate") or ""
        try:
            # UTC-Zeitstempel des Starts (z.B. 06:00Z); Rennen starten
            # morgens, das UTC-Datum ist also der Renntag.
            d = datetime.fromisoformat(start.replace("Z", "+00:00")).date()
        except ValueError:
            d = None
        seen[m.group(1)] = {
            "uuid": m.group(1),
            "url": url,
            "city": _html.unescape(addr.get("addressLocality") or "").strip(),
            "country": (addr.get("addressCountry") or "").strip().upper(),
            "venue": _html.unescape(loc.get("name") or "").strip(),
            "date": d,
            "ticketed": (offer.get("availability") or "").endswith(("InStock", "SoldOut")),
        }
    if not seen:
        raise SystemExit("hybridx: keine SportsEvent-JSON-LD-Blöcke gefunden — Layout geändert?")
    return list(seen.values())


def _record(card: dict) -> SourceRecord:
    city, country = card["city"], card["country"]
    venue = None if (not card["venue"] or _TBD_RE.match(card["venue"])) else card["venue"]
    d = card["date"]

    # Nur mit bekannter Venue geocoden — Stadtmitte-Koordinaten würden
    # eine Venue vortäuschen.
    hit = _geocode(f"{venue}, {city}", country) if venue and country else None
    lat, lon = hit if hit else (None, None)

    skip = ""
    if not d:
        skip = f"hybridx `{card['uuid']}` ({city or '?'}): kein Datum parsebar — nicht angelegt."
    elif not city or not country:
        skip = (f"hybridx `{card['uuid']}` ({d}): Stadt/Land fehlt im JSON-LD "
                f"(\"{city}\", \"{country}\") — nicht angelegt.")

    return SourceRecord(
        source_id=card["uuid"],
        format=FORMAT_ID,
        name=f"HybridX {city}" if city else "HybridX",
        date_start=d,
        date_end=d,  # HybridX-Rennen sind eintägig
        city=city,
        country=country,
        venue=venue,
        lat=lat,
        lon=lon,
        url=card["url"],
        categories=DEFAULT_CATEGORIES.copy(),
        suggested_slug=f"hybridx-{slugify(city) or 'tba'}-{d.strftime('%Y-%m') if d else 'tba'}",
        is_main_brand=not skip,
        skip_note=skip,
        status="confirmed" if card["ticketed"] else "tentative",
    )


def fetch() -> list[SourceRecord]:
    return [_record(c) for c in parse_cards(_http_get(URL))]
