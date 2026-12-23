"""
modules/risk_data.py — real location-risk data in place of the old stubs.

The construction and noise checks in modules/location_iq used to return
False for every flat ("no data source = no flag"), and flood_zone was written
as 0. This module answers all three from open data, with no API keys:

  construction  OpenStreetMap: landuse=construction / building=construction
                within CONSTRUCTION_RADIUS_M.
  noise         OpenStreetMap, as a proxy for the EU strategic noise maps: a
                motorway/trunk, primary road, main-line railway or airport
                close enough that ≥NOISE_LIMIT_DB Lden is the norm (distances
                in config.NOISE_*). It is a proxy — a quiet courtyard flat
                30 m from a primary road gets flagged too.
  flood         SVP's flood-hazard map service: is the point inside the
                mapped Q100 (100-year) flood extent? Only rivers SVP has
                mapped are covered, so "no" means "outside the mapped area".

Each answer is True / False / None. None means the source could not be asked
(network error) or the coordinates are too vague to ask about — a district
centroid is not a flat. location_iq stores None as "unknown", never as a flag.

One Overpass query per flat also returns the nearest public-transport stop
and nearby groceries/pharmacies/schools, which location_iq uses when there is
no Google key. Nominatim geocodes in that case too.

Markets: geocoding is limited to the listing's country (countrycodes=sk /
cz), OpenStreetMap answers construction and noise the same way in both, and
the flood answer comes from each country's own map — SVP's for Slovakia,
the Czech one in modules/risk_data_cz.
"""

from __future__ import annotations

import html
import logging
import math
import os
import re
import time

import requests

import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from config import (
    OVERPASS_URL, NOMINATIM_URL, NOMINATIM_EMAIL,
    FLOOD_IDENTIFY_URL, FLOOD_LAYER_IDS,
    CONSTRUCTION_RADIUS_M, AMENITY_RADIUS_METERS,
    NOISE_MAJOR_ROAD_M, NOISE_PRIMARY_M, NOISE_RAIL_M, NOISE_AIRPORT_M,
)

log = logging.getLogger(__name__)

USER_AGENT = "MFCProperty/1.0 (private Slovak property research tool)"
TRANSIT_SEARCH_M = 2000

# Geocode precision. Only "address" / "street" are precise enough to judge
# what is next to the flat; "area" is a district or town centroid.
PRECISE = ("address", "street")


def _haversine(lat1, lng1, lat2, lng2) -> float:
    R = 6_371_000
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = math.radians(lat2 - lat1), math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return R * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


# ── Geocoding (Nominatim) ────────────────────────────────────────────────────
_NOMINATIM_ADDRESS = {"house", "building", "house_number"}
# Not "quarter" or "neighbourhood": those can be kilometres across, and their
# middle says nothing about the noise or flood risk at the flat.
_NOMINATIM_STREET = {"road", "street", "pedestrian", "residential", "square"}


def nominatim_precision(result: dict) -> str:
    kind = (result.get("addresstype") or result.get("type") or "").lower()
    # A bare address point (an addr:* node, imported as place=house) can be
    # labelled with its class, "place"; its type then says it is an address.
    if kind == "place" and (result.get("type") or "").lower() in _NOMINATIM_ADDRESS:
        return "address"
    if kind in _NOMINATIM_ADDRESS:
        return "address"
    if kind == "residential" and (result.get("category") or result.get("class")) == "landuse":
        return "area"           # a housing estate's outline, not a residential street
    if kind in _NOMINATIM_STREET:
        return "street"
    return "area"


# Requests a geocoder didn't answer (no network, overloaded, out of quota).
# The geocoders return (None, None, "") for that as for an address they don't
# know; a caller that needs the difference compares this before and after.
geocode_silent = 0


def note_geocoder_silent() -> None:
    global geocode_silent
    geocode_silent += 1


_last_nominatim = 0.0


def geocode_nominatim(address: str, market: str = "sk") -> tuple[float | None, float | None, str]:
    """(lat, lng, precision) for an address in the market's country (Slovakia
    by default), or (None, None, "") when Nominatim finds nothing. Throttled
    to Nominatim's 1 request/second."""
    global _last_nominatim
    if not (address or "").strip():
        return None, None, ""
    wait = 1.1 - (time.monotonic() - _last_nominatim)
    if wait > 0:
        time.sleep(wait)
    import markets
    params = {"q": address, "format": "jsonv2",
              "countrycodes": markets.get(market).country_code, "limit": 1}
    if NOMINATIM_EMAIL:
        params["email"] = NOMINATIM_EMAIL
    try:
        r = requests.get(NOMINATIM_URL, params=params, timeout=15,
                         headers={"User-Agent": USER_AGENT})
        _last_nominatim = time.monotonic()
        if r.status_code != 200:
            log.warning(f"    Nominatim: HTTP {r.status_code}")
            note_geocoder_silent()
            return None, None, ""
        results = r.json()
    except Exception as e:
        log.warning(f"    Nominatim error: {type(e).__name__}")
        note_geocoder_silent()
        return None, None, ""
    if not results:
        return None, None, ""
    top = results[0]
    return float(top["lat"]), float(top["lon"]), nominatim_precision(top)


MAPY_GEOCODE_URL = "https://api.mapy.com/v1/geocode"
# Only places an address can be: not shops or other points of interest, which
# a listing's text can happen to name.
MAPY_TYPES = ("regional.address", "regional.street",
              "regional.municipality_part", "regional.municipality")


def mapy_precision(item: dict) -> str:
    """Precision of a Mapy.com geocoder item, by what it matched."""
    kind = item.get("type") or ""
    if kind == "regional.address":
        return "address"
    if kind == "regional.street":
        return "street"
    return "area"


def geocode_mapy(address: str, market: str = "sk", api_key: str | None = None,
                 get=None) -> tuple[float | None, float | None, str]:
    """(lat, lng, precision) from the Mapy.com geocoder, restricted to the
    market's country, or (None, None, "") without a key, an answer or a
    result in that country. The key travels in a header, never the URL, so no
    error text can carry it."""
    import markets
    key = api_key if api_key is not None else os.getenv("MAPY_API_KEY", "")
    query = (address or "").strip()[:150]            # the API's limit
    if not key or not query:
        return None, None, ""
    cc = markets.get(market).country_code
    try:
        r = (get or requests.get)(
            MAPY_GEOCODE_URL, timeout=10, headers={"X-Mapy-Api-Key": key},
            params={"query": query, "lang": "cs" if market == "cz" else "sk",
                    "limit": 3, "type": list(MAPY_TYPES), "locality": cc.lower()})
        if r.status_code != 200:
            log.warning(f"    Mapy.com geocoder: HTTP {r.status_code}")
            if r.status_code == 429 or r.status_code >= 500:
                note_geocoder_silent()
            return None, None, ""
        items = r.json().get("items") or []
    except Exception as e:
        log.warning(f"    Mapy.com geocoder error: {type(e).__name__}")
        note_geocoder_silent()
        return None, None, ""
    for it in items:
        country = next((x.get("isoCode") for x in it.get("regionalStructure") or []
                        if x.get("type") == "regional.country"), None)
        pos = it.get("position") or {}
        if country and country.lower() != cc.lower():
            continue
        if pos.get("lat") is None or pos.get("lon") is None:
            continue
        return float(pos["lat"]), float(pos["lon"]), mapy_precision(it)
    return None, None, ""


def google_precision(result: dict) -> str:
    """Precision of a Google Geocoding result."""
    loc_type = (result.get("geometry") or {}).get("location_type", "")
    types = set(result.get("types") or [])
    if loc_type in ("ROOFTOP", "RANGE_INTERPOLATED") or types & {"street_address", "premise"}:
        return "address"
    if "route" in types:
        return "street"
    return "area"


# ── OpenStreetMap (Overpass) ─────────────────────────────────────────────────
def overpass_query(lat: float, lng: float) -> str:
    c = f"{lat:.6f},{lng:.6f}"
    return f"""[out:json][timeout:40];
(
  nwr(around:{CONSTRUCTION_RADIUS_M},{c})["landuse"="construction"];
  nwr(around:{CONSTRUCTION_RADIUS_M},{c})["building"="construction"];
  way(around:{NOISE_MAJOR_ROAD_M},{c})["highway"~"^(motorway|trunk|motorway_link|trunk_link)$"];
  way(around:{NOISE_PRIMARY_M},{c})["highway"="primary"];
  way(around:{NOISE_RAIL_M},{c})["railway"="rail"][!"service"];
  nwr(around:{NOISE_AIRPORT_M},{c})["aeroway"="aerodrome"]["iata"];
  nwr(around:{AMENITY_RADIUS_METERS},{c})["shop"~"^(supermarket|convenience|greengrocer)$"];
  nwr(around:{AMENITY_RADIUS_METERS},{c})["amenity"~"^(pharmacy|school|kindergarten)$"];
  node(around:{TRANSIT_SEARCH_M},{c})["highway"="bus_stop"];
  node(around:{TRANSIT_SEARCH_M},{c})["railway"~"^(tram_stop|station|halt)$"];
  node(around:{TRANSIT_SEARCH_M},{c})["public_transport"="platform"];
);
out tags center qt;"""


# The public Overpass servers are often at capacity: they answer 429, 502,
# 503 or 504 ("retry using exponential backoff"), or drop the connection
# mid-handshake (SSLError). Such an answer is tried again after a pause that
# grows (OSM_BACKOFF_S), on the next server of OVERPASS_URL in turn.
OSM_RETRY_STATUS = (429, 502, 503, 504)
OSM_BACKOFF_S = (3, 10, 30)
# A server that refuses outright (406, 403, 400) refuses every point alike:
# it is said once and not asked again for OSM_REFUSED_S (or until the next
# run of a step, reset_osm_pause).
OSM_REFUSED_S = 6 * 60 * 60
# After OSM_PAUSE_AFTER points in a row with no answer from any server, the
# servers are left alone for OSM_PAUSE_S: a run doesn't spend an hour
# waiting on an outage. The points asked meanwhile get no answer, are not
# marked as checked, and are tried again by the next run.
OSM_PAUSE_AFTER = 3
OSM_PAUSE_S = 15 * 60
_osm_fails_in_row = 0
_osm_paused_until = 0.0
_osm_refused_until: dict[str, float] = {}


def overpass_urls() -> list[str]:
    return [u.strip() for u in (OVERPASS_URL or "").split(",") if u.strip()]


def reset_osm_pause() -> None:
    """Forget the failures in a row and the refusals, and the flood maps'
    (tests; each run of a step does too)."""
    global _osm_fails_in_row, _osm_paused_until
    _osm_fails_in_row, _osm_paused_until = 0, 0.0
    _osm_refused_until.clear()
    _flood_fails.clear()
    _flood_paused_until.clear()


def _osm_error(body: str) -> str:
    """What an Overpass error page says went wrong. Overpass answers 200 with
    an HTML page when its database isn't running or the query fails: the
    reason stands after a bold "Error"."""
    m = re.search(r"Error\s*</strong>\s*:\s*(.+?)\s*</p>", body or "", re.S)
    if not m:
        return "not JSON"
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", "", m.group(1))))[:120]


def _one_post(url: str, q: str) -> tuple[str, list[dict] | None, str]:
    """("ok", elements, "") | ("retry", None, why) | ("refused", None, why)."""
    try:
        r = requests.post(url, data={"data": q}, timeout=(15, 60),
                          headers={"User-Agent": USER_AGENT})
    except (requests.exceptions.SSLError, requests.exceptions.ConnectionError,
            requests.exceptions.Timeout) as e:
        return "retry", None, type(e).__name__
    except Exception as e:
        return "refused", None, type(e).__name__
    if r.status_code == 200:
        try:
            payload = r.json()
        except ValueError:
            return "retry", None, _osm_error(getattr(r, "text", ""))
        # A query that hit its timeout or memory cap still answers 200,
        # with partial (often empty) elements and a "remark". Empty would
        # read as "nothing nearby", so it counts as no answer.
        if "error" in str(payload.get("remark", "")).lower():
            return "retry", None, "query did not complete"
        return "ok", payload.get("elements", []), ""
    if r.status_code in OSM_RETRY_STATUS:
        return "retry", None, f"HTTP {r.status_code}"
    return "refused", None, f"HTTP {r.status_code}"


def fetch_osm(lat: float, lng: float) -> list[dict] | None:
    """Overpass elements around the point, or None when no server answered
    (after the retries above, or at once during a pause)."""
    global _osm_fails_in_row, _osm_paused_until
    now = time.monotonic()
    if now < _osm_paused_until:
        return None
    q = overpass_query(lat, lng)
    servers = overpass_urls()
    whys = []
    for attempt in range(len(OSM_BACKOFF_S) + 1):
        live = [u for u in servers if _osm_refused_until.get(u, 0.0) <= now]
        if not live:
            break
        url = live[attempt % len(live)]
        outcome, elements, why = _one_post(url, q)
        if outcome == "ok":
            _osm_fails_in_row = 0
            return elements
        host = url.split("/")[2] if "//" in url else url
        whys.append(f"{host}: {why}")
        if outcome == "refused":
            _osm_refused_until[url] = now + OSM_REFUSED_S
            log.warning(f"    Overpass: {host} refuses this app ({why}) — not asked again in "
                        "this run. If it goes on, put another server in OVERPASS_URL")
            continue
        if attempt < len(OSM_BACKOFF_S):
            time.sleep(OSM_BACKOFF_S[attempt])
    _osm_fails_in_row += 1
    log.warning("    Overpass: no answer (" + ("; ".join(whys[-4:]) or "every server refuses")
                + ")")
    if _osm_fails_in_row >= OSM_PAUSE_AFTER:
        _osm_paused_until = time.monotonic() + OSM_PAUSE_S
        log.warning(f"    Overpass: {_osm_fails_in_row} points in a row without an answer — "
                    f"pausing it for {OSM_PAUSE_S // 60} min; those points are tried again "
                    "on the next run")
    return None


def probe_overpass() -> list[str]:
    """One tiny query to each server: a line each, for a check from a
    terminal (python -m modules.risk_data probe)."""
    q = '[out:json][timeout:10];node(around:50,48.1486,17.1077)["highway"="bus_stop"];out ids;'
    out = []
    for url in overpass_urls():
        outcome, elements, why = _one_post(url, q)
        out.append(f"{url}: " + ("OK" if outcome == "ok" else f"{outcome} ({why})"))
    return out


def _coords(el: dict) -> tuple[float, float] | None:
    if "lat" in el and "lon" in el:
        return el["lat"], el["lon"]
    c = el.get("center")
    if c and "lat" in c:
        return c["lat"], c["lon"]
    return None


def _name(tags: dict) -> str:
    return tags.get("name") or tags.get("ref") or ""


def classify_osm(elements: list[dict], lat: float, lng: float) -> dict:
    """Turn Overpass elements into the location facts.

    Every element is already within its own radius (the query asked
    `around:` per tag), so a road or railway being present is the finding —
    a way's centre can be far from where it passes the flat, so no distance is
    claimed for it.
    """
    construction, roads, primary, rail, airports = [], [], [], [], []
    groceries = pharmacies = schools = 0
    transit_m: float | None = None
    for el in elements or []:
        t = el.get("tags") or {}
        hw, rw = t.get("highway", ""), t.get("railway", "")
        if t.get("landuse") == "construction" or t.get("building") == "construction":
            construction.append(_name(t) or "construction site")
        elif hw in ("motorway", "trunk", "motorway_link", "trunk_link"):
            roads.append(_name(t) or hw)
        elif hw == "primary":
            primary.append(_name(t) or "primary road")
        elif rw == "rail" and el.get("type") == "way":
            rail.append(_name(t) or "railway")
        elif t.get("aeroway") == "aerodrome":
            airports.append(_name(t) or t.get("iata", "airport"))
        elif t.get("shop") in ("supermarket", "convenience", "greengrocer"):
            groceries += 1
        elif t.get("amenity") == "pharmacy":
            pharmacies += 1
        elif t.get("amenity") in ("school", "kindergarten"):
            schools += 1
        if (hw == "bus_stop" or rw in ("tram_stop", "station", "halt")
                or t.get("public_transport") == "platform") and el.get("type") == "node":
            xy = _coords(el)
            if xy:
                d = _haversine(lat, lng, *xy)
                transit_m = d if transit_m is None else min(transit_m, d)

    noise_parts = []
    if roads:
        noise_parts.append(f"motorway/trunk ≤{NOISE_MAJOR_ROAD_M} m ({_uniq(roads)})")
    if primary:
        noise_parts.append(f"primary road ≤{NOISE_PRIMARY_M} m ({_uniq(primary)})")
    if rail:
        noise_parts.append(f"railway ≤{NOISE_RAIL_M} m ({_uniq(rail)})")
    if airports:
        noise_parts.append(f"airport ≤{NOISE_AIRPORT_M} m ({_uniq(airports)})")
    return {
        "construction":        bool(construction),
        "construction_detail": (f"{len(construction)} within {CONSTRUCTION_RADIUS_M} m: "
                                f"{_uniq(construction)}" if construction else
                                f"none within {CONSTRUCTION_RADIUS_M} m (OSM)"),
        "noise":               bool(noise_parts),
        "noise_detail":        "; ".join(noise_parts) if noise_parts else "no major road/rail/airport nearby (OSM)",
        "nearest_transit_m":   round(transit_m, 1) if transit_m is not None else None,
        "grocery_count":       groceries,
        "pharmacy_count":      pharmacies,
        "school_count":        schools,
    }


def _uniq(names: list[str], limit: int = 3) -> str:
    seen = []
    for n in names:
        if n not in seen:
            seen.append(n)
    more = f" +{len(seen) - limit}" if len(seen) > limit else ""
    return ", ".join(seen[:limit]) + more


# ── Flood (SVP flood hazard maps) ────────────────────────────────────────────
def flood_identify_params(lat: float, lng: float) -> dict:
    d = 0.002
    return {
        "geometry": f"{lng},{lat}",
        "geometryType": "esriGeometryPoint",
        "sr": 4326,
        "layers": f"all:{FLOOD_LAYER_IDS}",
        "tolerance": 0,
        "mapExtent": f"{lng - d},{lat - d},{lng + d},{lat + d}",
        "imageDisplay": "400,400,96",
        "returnGeometry": "false",
        "f": "json",
    }


def classify_flood(payload: dict) -> tuple[bool | None, str]:
    """Read an ArcGIS identify answer. Any feature at the point means it lies
    in the mapped Q100 extent; a raster layer reports NoData outside it."""
    if not isinstance(payload, dict) or "error" in payload:
        return None, "flood service error"
    hits = []
    for res in payload.get("results") or []:
        attrs = res.get("attributes") or {}
        pixel = str(attrs.get("Pixel Value", attrs.get("Pixel value", ""))).lower()
        if pixel in ("nodata", "no data"):
            continue
        hits.append(res.get("layerName") or "flood area")
    if hits:
        return True, f"inside {', '.join(dict.fromkeys(hits))} (SVP flood hazard map)"
    return False, "outside the mapped Q100 flood area (SVP)"


_flood_layers_checked: tuple[bool, str] | None = None


def layer_page(r) -> dict:
    """A map layer's description from its page's response. Raises when the
    server didn't really answer — an HTTP error, or an ArcGIS error of its own
    (5xx, 429) inside a 200 — so that isn't taken for a missing layer."""
    if r.status_code != 200:
        raise FloodServiceError(f"flood service HTTP {r.status_code}")
    meta = r.json()
    if not isinstance(meta, dict):
        return {}
    code = (meta.get("error") or {}).get("code") if isinstance(meta.get("error"), dict) else None
    if isinstance(code, int) and (code >= 500 or code == 429):
        raise FloodServiceError(f"flood service error {code}")
    return meta


class FloodServiceError(RuntimeError):
    """The flood map answered with an error that may pass."""


def flood_layers_usable() -> tuple[bool, str]:
    """Check once per process that FLOOD_LAYER_IDS name area layers (again
    each time until the map service has answered).

    identify with zero tolerance only ever hits a point inside a polygon or on
    a raster cell. Pointed at a line layer (a flood *line*) or a layer id that
    doesn't exist, it would answer "outside" for every flat — so that is
    detected here and the flood answer becomes unknown instead.
    """
    global _flood_layers_checked
    if _flood_layers_checked is not None:
        return _flood_layers_checked
    base = FLOOD_IDENTIFY_URL.rsplit("/identify", 1)[0]
    verdict = (True, "")
    for layer_id in [x.strip() for x in FLOOD_LAYER_IDS.split(",") if x.strip()]:
        try:
            r = requests.get(f"{base}/{layer_id}", params={"f": "json"}, timeout=20,
                             headers={"User-Agent": USER_AGENT})
            meta = layer_page(r)
        except FloodServiceError as e:
            return False, str(e)
        except Exception as e:
            # Unreachable now — say so for this call, but try again next time.
            return False, f"flood service unreachable ({type(e).__name__})"
        if not meta.get("name") or "error" in meta:
            verdict = (False, f"flood layer {layer_id} isn't on the map service — "
                              f"check FLOOD_LAYER_IDS")
            break
        geom = meta.get("geometryType") or ""
        if geom and geom != "esriGeometryPolygon":
            verdict = (False, f"flood layer {layer_id} is {geom}, not areas — "
                              f"check FLOOD_LAYER_IDS")
            break
    _flood_layers_checked = verdict
    return verdict


def check_flood(lat: float, lng: float) -> tuple[bool | None, str]:
    ok, why = flood_layers_usable()
    if not ok:
        return None, why
    try:
        r = requests.get(FLOOD_IDENTIFY_URL, params=flood_identify_params(lat, lng),
                         timeout=20, headers={"User-Agent": USER_AGENT})
        if r.status_code != 200:
            return None, f"flood service HTTP {r.status_code}"
        return classify_flood(r.json())
    except Exception as e:
        return None, f"flood service unreachable ({type(e).__name__})"


# After this many points in a row the flood map didn't answer, it is left alone
# for OSM_PAUSE_S, as Overpass is: each try can wait 20 s.
FLOOD_PAUSE_AFTER = 3
_flood_fails: dict[str, int] = {}
_flood_paused_until: dict[str, float] = {}


def flood_unanswered(flood, detail: str | None) -> bool:
    """Whether an unknown flood answer is only the map service not answering
    (worth asking again), not a vague address or a wrong layer id."""
    return flood is None and (detail or "").startswith("flood service ")


def flood_paused(market: str = "sk") -> bool:
    return time.monotonic() < _flood_paused_until.get(market, 0.0)


def ask_flood(lat: float, lng: float, market: str = "sk") -> tuple[bool | None, str]:
    """The market's flood map at a point, with a pause after several points in
    a row without an answer."""
    if flood_paused(market):
        return None, "flood service unreachable (paused)"
    if market == "sk":
        flood, detail = check_flood(lat, lng)
    else:
        from modules import risk_data_cz
        flood, detail = risk_data_cz.check_flood(lat, lng)
    if not flood_unanswered(flood, detail):
        _flood_fails[market] = 0
        return flood, detail
    _flood_fails[market] = _flood_fails.get(market, 0) + 1
    if _flood_fails[market] >= FLOOD_PAUSE_AFTER:
        _flood_paused_until[market] = time.monotonic() + OSM_PAUSE_S
        log.warning(f"    Flood map ({market}): {_flood_fails[market]} points in a row without "
                    f"an answer ({detail}) — pausing it for {OSM_PAUSE_S // 60} min; those "
                    "points are tried again on the next run")
    return flood, detail


# ── All together ─────────────────────────────────────────────────────────────
def assess(lat: float, lng: float, precision: str = "address",
           osm_elements: list[dict] | None = None, market: str = "sk") -> dict:
    """Construction, noise and flood for one point.

    With an area-level geocode every risk answer is None ("too vague"), but
    the OSM transit/amenity facts are still returned for the area. Pass
    osm_elements to reuse a response already fetched. `market` picks the
    flood map (and, in Czechia, the noise map consulted beside OSM).
    """
    elements = osm_elements if osm_elements is not None else fetch_osm(lat, lng)
    osm = classify_osm(elements, lat, lng) if elements is not None else None
    out = {
        "osm_ok": osm is not None,
        "nearest_transit_m": osm["nearest_transit_m"] if osm else None,
        "grocery_count":     osm["grocery_count"] if osm else None,
        "pharmacy_count":    osm["pharmacy_count"] if osm else None,
        "school_count":      osm["school_count"] if osm else None,
    }
    if precision not in PRECISE:
        vague = "address too vague to judge (geocoded to an area, not a street)"
        out.update(construction=None, construction_detail=vague,
                   noise=None, noise_detail=vague,
                   flood=None, flood_detail=vague)
        return out
    if osm:
        out.update(construction=osm["construction"],
                   construction_detail=osm["construction_detail"],
                   noise=osm["noise"], noise_detail=osm["noise_detail"])
    else:
        out.update(construction=None, construction_detail="OSM unreachable",
                   noise=None, noise_detail="OSM unreachable")
    flood, flood_detail = ask_flood(lat, lng, market)
    if market != "sk":
        from modules import risk_data_cz
        out.update(risk_data_cz.refine_noise(lat, lng, out))
    out.update(flood=flood, flood_detail=flood_detail)
    return out


if __name__ == "__main__":
    if sys.argv[1:] == ["probe"]:
        print("\n".join(probe_overpass()))
    else:
        print("usage: python -m modules.risk_data probe")
