"""
modules/location_iq.py — MFC PROPERTY
Module C: Location IQ — transit, amenities and noise/flood/construction risk.

Transit and amenities come from Google when GOOGLE_PLACES_API_KEY is set,
and from OpenStreetMap (Overpass) when it isn't. Addresses are geocoded by
Mapy.com (MAPY_API_KEY; first for Czech addresses), Google, then OpenStreetMap
(Nominatim) — see providers(). The risk
flags always come from open data via modules/risk_data — never invented.

Each listing is located in its own market's country (listings.market): a
Czech address is geocoded in Czechia and its flood answer comes from the
Czech map.
"""

import logging
import time, math
from datetime import datetime, timezone

import requests

import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from config import (
    GOOGLE_API_KEY,
    TRANSIT_WALK_METERS, AMENITY_RADIUS_METERS,
    POINTS_TRANSIT, POINTS_AMENITIES, POINTS_CONSTRUCTION,
    POINTS_NOISE, POINTS_ENERGY,
    PRIME_THRESHOLD, SOLID_THRESHOLD,
    INDUSTRIAL_ZONES, SCRAPE_DELAY_SEC,
)
from database import (
    get_unscored_location, upsert_location, init_db,
    get_location_rows_missing_risk, update_location_risk, mark_location_tried,
    mark_risk_tried, forget_unanswered_places, get_geocodes_to_recheck,
    mark_geocode_checked, has_house_number,
)
from modules import risk_data

log = logging.getLogger(__name__)

GEOCODE_URL = "https://maps.googleapis.com/maps/api/geocode/json"
# Places API (New): the legacy Nearby Search (maps/api/place/nearbysearch)
# can't be enabled for new Google Cloud projects any more. Enable "Places API
# (New)" for the key; while it refuses (not enabled, no billing), transit and
# amenities come from OpenStreetMap as they do without a key.
PLACES_URL  = "https://places.googleapis.com/v1/places:searchNearby"
PLACES_FIELDS = "places.location"
# Each count's place types in Places API (New) (Table A).
AMENITY_TYPES = {
    "grocery_count":  ("grocery_store", "supermarket"),
    "pharmacy_count": ("pharmacy",),
    "school_count":   ("school", "primary_school", "secondary_school"),
}

PLACE_COUNTS = tuple(AMENITY_TYPES)


class PlacesUnavailable(Exception):
    """Google gave no answer: it refused the request (the API not enabled, no
    billing, a bad key), or it is out of quota, failing or unreachable."""


# A Google API that refuses this key refuses every flat alike: it is said once
# and not asked again for this long (or until the next run of a step). So is
# Places after PLACES_FAILS_MAX requests in a row without an answer.
GOOGLE_REFUSED_S = 6 * 60 * 60
PLACES_FAILS_MAX = 3
_google_off_until: dict[str, float] = {}
_places_fails = 0


def _google_off(api: str) -> bool:
    return time.monotonic() < _google_off_until.get(api, 0.0)


def _start_run() -> None:
    """Forget the refusals and pauses of the run before."""
    global _places_fails
    _places_fails = 0
    _google_off_until.clear()
    risk_data.reset_osm_pause()


def _places_failed(why: str, refused: bool) -> PlacesUnavailable:
    global _places_fails
    _places_fails += 1
    if refused or _places_fails >= PLACES_FAILS_MAX:
        _google_off_until["places"] = time.monotonic() + GOOGLE_REFUSED_S
        log.warning(f"    Google Places (New) {'refused' if refused else 'keeps failing'} "
                    f"({why}) — OpenStreetMap instead for the rest of this run")
    else:
        log.warning(f"    Google Places (New): no answer ({why}) — OpenStreetMap instead")
    return PlacesUnavailable(why)


def _places_nearby(lat: float, lng: float, radius: float, types) -> list[tuple[float, float]]:
    """The points of the 20 nearest places of `types` within `radius` metres
    (Places API (New) searchNearby). Raises PlacesUnavailable for anything but
    an answer: an error taken for an empty list would say "no shops here"."""
    global _places_fails
    if _google_off("places"):
        raise PlacesUnavailable("not asked again in this run")
    try:
        # Without rankPreference the 20 are the most popular ones, and a city
        # has more stops than that within 2 km: the one at the door was missed.
        r = requests.post(PLACES_URL, json={
            "includedTypes": list(types), "maxResultCount": 20, "rankPreference": "DISTANCE",
            "locationRestriction": {"circle": {"center": {"latitude": lat, "longitude": lng},
                                               "radius": float(radius)}},
        }, headers={"X-Goog-Api-Key": GOOGLE_API_KEY, "X-Goog-FieldMask": PLACES_FIELDS},
            timeout=10)
        status = getattr(r, "status_code", 200)
        try:
            body = r.json() or {}
        except ValueError:
            if status == 200:
                raise
            body = {}
    except Exception as e:
        raise _places_failed(type(e).__name__, refused=False) from None
    if status != 200:
        msg = str((body.get("error") or {}).get("message", "")) if isinstance(body, dict) else ""
        raise _places_failed(f"HTTP {status} {msg[:120]}".strip(), refused=status in (400, 401, 403))
    _places_fails = 0
    out = []
    for p in body.get("places", []) or []:
        try:
            loc = p["location"]
            out.append((float(loc["latitude"]), float(loc["longitude"])))
        except (KeyError, TypeError, ValueError):
            continue        # a place without a usable location
    return out


# (lat, lng, facts or None) of the point run_location_scoring has just asked
# OpenStreetMap about, so that one flat is one query — and one miss.
_osm_known: tuple | None = None


def _osm_counts(lat: float, lng: float) -> dict | None:
    """OpenStreetMap's transit and shops at a point; None when it didn't answer."""
    if _osm_known and _osm_known[:2] == (lat, lng):
        return _osm_known[2]
    elements = risk_data.fetch_osm(lat, lng)
    return None if elements is None else risk_data.classify_osm(elements, lat, lng)


# ── Geocoding ─────────────────────────────────────────────────────────────────
# What Google answers for an address it can't place in the country: the country
# (or a whole region) itself, whose centre is no flat's location.
_TOO_WIDE = {"country", "administrative_area_level_1"}


def _geocode_google(address: str, market: str) -> tuple[float | None, float | None, str]:
    import markets
    from modules.redact import redact
    from scraper.geo import as_pin
    if _google_off("geocoding"):
        return None, None, ""
    country = markets.get(market)
    try:
        r = requests.get(GEOCODE_URL, params={
            "address": address + ", " + country.name,
            "key": GOOGLE_API_KEY,
            "components": f"country:{country.country_code.upper()}",
            **({} if market == "sk" else {"region": country.country_code}),
        }, timeout=10)
        data = r.json()
        status = data.get("status") or "OK"
        if status in ("REQUEST_DENIED", "OVER_DAILY_LIMIT"):
            _google_off_until["geocoding"] = time.monotonic() + GOOGLE_REFUSED_S
            log.warning(f"    Google geocoding refused ({status} "
                        f"{redact(str(data.get('error_message') or ''))[:160]}) — "
                        "the other geocoders only for the rest of this run")
        elif status not in ("OK", "ZERO_RESULTS"):
            log.warning(f"    Google geocoding: {status}")
            if status in ("OVER_QUERY_LIMIT", "UNKNOWN_ERROR"):
                risk_data.note_geocoder_silent()
        for top in data.get("results") or []:
            loc = top["geometry"]["location"]
            if (not _TOO_WIDE & set(top.get("types") or [])
                    and as_pin(loc["lat"], loc["lng"], market)):
                return loc["lat"], loc["lng"], risk_data.google_precision(top)
    except Exception as e:
        # The request's URL carries the key; requests puts it in the error.
        log.warning(f"    Geocode error: {redact(e)}")
        risk_data.note_geocoder_silent()
    return None, None, ""


def providers(market: str = "sk") -> list[str]:
    """The geocoders to try, in order, for a market. A Czech address goes to
    Mapy.com first (it knows every house number from the register of
    addresses, RUIAN, and is free), then Google; a Slovak one to Google first,
    then Mapy.com. Nominatim, which needs no key, is always last."""
    from config import MAPY_API_KEY
    mapy = ["mapy"] if (MAPY_API_KEY or os.getenv("MAPY_API_KEY")) else []
    google = ["google"] if GOOGLE_API_KEY else []
    return (mapy + google if market == "cz" else google + mapy) + ["nominatim"]


def geocode_precise(address: str, market: str = "sk") -> tuple[float | None, float | None, str]:
    """(lat, lng, precision) — precision is "address", "street" or "area"
    (see modules/risk_data). The first of providers(market) that finds the
    address, in the market's country (Slovakia by default); (None, None, "")
    when none does, or there is no address to look up."""
    if not (address or "").strip():
        return None, None, ""
    for name in providers(market):
        if name == "mapy":
            got = risk_data.geocode_mapy(address, market)
        elif name == "google":
            got = _geocode_google(address, market)
        elif market == "sk":
            got = risk_data.geocode_nominatim(address)
        else:
            got = risk_data.geocode_nominatim(address, market=market)
        if got[0] is not None:
            return got
    return None, None, ""


# ── Places Queries ────────────────────────────────────────────────────────────
def nearest_transit(lat: float, lng: float) -> float | None:
    """Metres to the nearest transit stop, 9999.0 when there is none, None
    when neither Google nor OpenStreetMap answered.

    The nearest is the shortest distance over all results, whatever order
    they come in."""
    def from_osm():
        osm = _osm_counts(lat, lng)
        if osm is None:
            return None
        t = osm["nearest_transit_m"]
        return 9999.0 if t is None else t
    if not GOOGLE_API_KEY:
        return from_osm()
    try:
        dists = [_haversine(lat, lng, plat, plng)
                 for plat, plng in _places_nearby(lat, lng, 2000, ("transit_station",))]
        return min(dists) if dists else 9999.0
    except PlacesUnavailable:
        return from_osm()


def count_amenities(lat: float, lng: float) -> dict | None:
    """Groceries, pharmacies and schools nearby; None when neither Google nor
    OpenStreetMap answered."""
    counts = {"grocery_count": 0, "pharmacy_count": 0, "school_count": 0}

    def from_osm():
        osm = _osm_counts(lat, lng)
        return None if osm is None else {k: osm[k] or 0 for k in counts}
    if not GOOGLE_API_KEY:
        return from_osm()

    for key, ptypes in AMENITY_TYPES.items():
        try:
            counts[key] = len(_places_nearby(lat, lng, AMENITY_RADIUS_METERS, ptypes))
            time.sleep(0.3)
        except PlacesUnavailable:
            return from_osm()

    return counts


def _haversine(lat1, lng1, lat2, lng2) -> float:
    R = 6_371_000
    φ1, φ2 = math.radians(lat1), math.radians(lat2)
    dφ = math.radians(lat2 - lat1)
    dλ = math.radians(lng2 - lng1)
    a  = math.sin(dφ/2)**2 + math.cos(φ1)*math.cos(φ2)*math.sin(dλ/2)**2
    return R * 2 * math.atan2(math.sqrt(a), math.sqrt(1-a))


def is_industrial(district: str, market: str = "sk") -> tuple[bool, str]:
    key = (district or "").lower().strip()
    if market == "sk":
        zones = INDUSTRIAL_ZONES
    else:
        import markets
        zones = markets.get(market).industrial_zones
    for z in zones:
        if z in key:
            return True, z
    return False, ""


def _geocode(address: str, market: str):
    """geocode_precise, called for a Slovak listing exactly as it always was."""
    return geocode_precise(address) if market == "sk" else geocode_precise(address, market=market)


def _assess(lat, lng, precision, market: str):
    """risk_data.assess, called for a Slovak listing exactly as it always was."""
    if market == "sk":
        return risk_data.assess(lat, lng, precision)
    return risk_data.assess(lat, lng, precision, market=market)


# ── Score Computation ─────────────────────────────────────────────────────────
def _risk_points(flag, points: int) -> int:
    """All the points when the risk is known to be absent, none when present,
    half when unknown (None: OpenStreetMap didn't answer, or the geocode is
    too vague to judge). Unknown used to earn all of them, so a flat nobody
    could check outscored one with a real road checked next to it."""
    if flag is None:
        return points // 2
    return 0 if flag else points


def compute_score(transit_m, amenity_counts, construction, noise, energy) -> tuple[int, str]:
    """construction / noise: True, False or None (unknown). Transit (None) and
    amenities nobody could look up earn nothing until they are answered."""
    score = 0
    total_amenities = sum(v or 0 for v in (amenity_counts or {}).values())

    if transit_m is not None and transit_m <= TRANSIT_WALK_METERS:       score += POINTS_TRANSIT
    if total_amenities >= 3:                   score += POINTS_AMENITIES
    score += _risk_points(construction, POINTS_CONSTRUCTION)
    score += _risk_points(noise, POINTS_NOISE)
    if (energy or "").upper() in ("A0","A1","A"): score += POINTS_ENERGY

    if noise:              tier = "POOR"
    elif score >= PRIME_THRESHOLD: tier = "PRIME"
    elif score >= SOLID_THRESHOLD: tier = "SOLID"
    else:                          tier = "STANDARD"

    return score, tier


# ── Main Runner ───────────────────────────────────────────────────────────────
def _flag(v) -> int | None:
    return None if v is None else int(bool(v))


def _known(v) -> bool | None:
    """A stored 0/1/NULL flag as True/False/None."""
    return None if v is None else bool(v)


class OsmUnreachable(RuntimeError):
    """Most points of a step got no answer from OpenStreetMap: the step's
    rows are written, but it reports a failure instead of "✅ N scored"."""


def _risks_final(risk: dict, precision: str) -> bool:
    """Whether a point's risk answers are final, so it needn't be asked
    again: a vague geocode never gets any; a precise one needs
    OpenStreetMap's construction and noise answers, and the flood map's.
    (Transit and shops nobody answered keep a row due on their own:
    get_location_rows_missing_risk.)"""
    if precision not in risk_data.PRECISE:
        return True
    if risk_data.flood_unanswered(risk.get("flood"), risk.get("flood_detail")):
        return False
    return risk.get("construction") is not None and risk.get("noise") is not None


def _check_osm(step: str, asked: int, unanswered: int, done_text: str) -> None:
    """Raise OsmUnreachable when OpenStreetMap left most of `asked` points
    without an answer (at least 3 asked)."""
    if asked >= 3 and unanswered * 2 > asked:
        raise OsmUnreachable(
            f"{done_text}, but OpenStreetMap (Overpass) didn't answer for {unanswered} of "
            f"{asked}: their noise and construction are unknown (half points) and are asked "
            f"again on the next run. Check: python -m modules.risk_data probe")


class GeocodersUnreachable(RuntimeError):
    """Most addresses of a step got no answer from any geocoder: no network,
    or all of them down. Not the same as addresses nobody knows."""


def _check_geocoders(asked: int, unanswered: int, done_text: str) -> None:
    if asked >= 3 and unanswered * 2 > asked:
        raise GeocodersUnreachable(
            f"{done_text}, but the geocoders (Mapy.com, Google, OpenStreetMap) didn't answer "
            f"for {unanswered} of {asked} addresses: they are looked up again on the next run. "
            f"Check that this computer is online")


def run_location_scoring(progress_callback=None, limit: int | None = 200,
                         market: str | None = None) -> int:
    """Score every PASS listing that has no location row yet.

    With a Google key: Google geocoding, transit and amenities. Without one:
    Nominatim + OpenStreetMap — real data either way (this used to refuse to
    run without a key rather than fabricate coordinates). Transit and shops
    nobody answered for are stored as NULL and asked again. Risk flags always
    come from modules/risk_data; a flag that can't be determined is stored as
    NULL, and an area-level geocode leaves every risk flag NULL.
    """
    listings = get_unscored_location()
    if market is not None:
        listings = [r for r in listings if (r.get("market") or "sk") == market]
    if not listings:
        log.info("✅ No listings to score for location.")
        return 0
    # Each listing is a few seconds of polite requests to free services, so a
    # first run over a full backlog is spread over several days.
    if limit:
        listings = listings[:limit]

    provider = {"mapy": "Mapy.com", "google": "Google", "nominatim": "OpenStreetMap"}[
        providers(market="sk")[0]]
    log.info(f"📍 Scoring {len(listings)} locations ({provider})...")
    global _osm_known
    _start_run()
    scored = 0
    asked = unanswered = 0
    geocoded = geo_silent = 0
    tier_emoji = {"PRIME":"⭐","SOLID":"✅","STANDARD":"🟡","POOR":"🔴"}

    for i, row in enumerate(listings):
        lid    = row["id"]
        addr   = row.get("address_raw") or row.get("district") or ""
        energy = row.get("energy_class","UNKNOWN")
        dist   = row.get("district","")
        mkt    = row.get("market") or "sk"

        if progress_callback:
            progress_callback(i + 1, len(listings), addr[:50])

        # The portal's own map pin beats geocoding an address that is often
        # just "Petržalka, Bratislava". Pins are street-level at best (some
        # agencies offset them), so that is the precision claimed for them.
        if row.get("coords_source") == "listing" and row.get("lat") is not None:
            lat, lng, precision = row["lat"], row["lng"], "street"
        elif not addr.strip():
            log.warning(f"  ⚠️ No address to locate: listing {lid}")
            mark_location_tried(lid)
            continue
        else:
            silent = risk_data.geocode_silent
            lat, lng, precision = _geocode(addr, mkt)
            geocoded += 1
            geo_silent += lat is None and risk_data.geocode_silent > silent
        if lat is None:
            log.warning(f"  ⚠️ No geocode: {addr[:50]} (listing {lid})")
            # To the back of the queue: listings that never geocode would
            # otherwise take the first `limit` places on every run.
            mark_location_tried(lid)
            continue

        risk = _assess(lat, lng, precision, mkt)
        asked += 1
        unanswered += risk.get("osm_ok") is False
        _osm_known = (lat, lng, None if risk.get("osm_ok") is False else risk)
        transit   = nearest_transit(lat, lng)
        amenities = count_amenities(lat, lng)
        _osm_known = None
        shops = dict.fromkeys(PLACE_COUNTS) if amenities is None else amenities
        ind, ind_name = is_industrial(dist) if mkt == "sk" else is_industrial(dist, mkt)
        score, tier  = compute_score(transit, amenities, risk["construction"],
                                     risk["noise"], energy)
        now = datetime.now(timezone.utc).isoformat()

        upsert_location({
            "listing_id":           lid,
            "lat":                  lat,
            "lng":                  lng,
            "nearest_transit_m":    None if transit is None else round(transit, 1),
            "amenity_count":        None if amenities is None else sum(amenities.values()),
            **{k: shops[k] for k in PLACE_COUNTS},
            "facts_checked_at":     None if transit is None or amenities is None else now,
            "construction_risk":    _flag(risk["construction"]),
            "construction_detail":  risk["construction_detail"],
            "noise_flag":           _flag(risk["noise"]),
            "noise_detail":         risk["noise_detail"],
            "flood_zone":           _flag(risk["flood"]),
            "flood_detail":         risk["flood_detail"],
            "geo_precision":        precision,
            "geo_checked_at":       now,
            # Only answers that are final: a point OpenStreetMap
            # or the flood map didn't answer stays due, and run_risk_backfill
            # asks it again.
            "risk_checked_at":      now if _risks_final(risk, precision) else None,
            "risk_tried_at":        now,
            "walkability_score":    score,
            "industrial_zone":      int(ind),
            "industrial_zone_name": ind_name,
            "location_score":       score,
            "location_tier":        tier,
            "scored_at":            now,
        })

        e = tier_emoji.get(tier, "")
        flags = " ".join(n for n, v in (("🏗", risk["construction"]),
                                        ("🔊", risk["noise"]),
                                        ("🌊", risk["flood"])) if v)
        log.info(f"  {e} {tier} {score}/100 | "
                 f"Transit: {'?' if transit is None else f'{transit:.0f}m'} | "
                 f"Amenities: {'?' if amenities is None else sum(amenities.values())} | "
                 f"{precision} {flags} | {addr[:40]}")
        scored += 1
        time.sleep(SCRAPE_DELAY_SEC)

    log.info(f"✅ Location scoring done. {scored} scored.")
    _check_geocoders(geocoded, geo_silent, f"{scored} scored")
    _check_osm("Location IQ", asked, unanswered, f"{scored} scored")
    return scored


# A Nominatim answer this close to the stored point is the one it came from.
_SAME_POINT_M = 50


def _recheck_geocodes(limit: int, market: str | None) -> None:
    """Look once more at the rows geocoded under the older rules. "street":
    OpenStreetMap's middle of a whole quarter counted as one, and the noise
    and flood risk judged there said "clear" of a flat anywhere in it. Asked of
    Nominatim (free), only the rows that did come from it change. "area" with
    a street and house number in the address: the number came after the row,
    or nothing knew it then."""
    left = limit
    for row in get_geocodes_to_recheck(market):
        addr, mkt = row.get("address_raw") or row.get("district") or "", row.get("market") or "sk"
        vague = row["geo_precision"] == "area"
        if not addr.strip() or (vague and not has_house_number(addr)):
            mark_geocode_checked(row["listing_id"])
            continue
        if left <= 0:
            continue
        left -= 1
        silent = risk_data.geocode_silent
        if vague:
            lat, lng, precision = _geocode(addr, mkt)
        else:
            lat, lng, precision = risk_data.geocode_nominatim(addr, market=mkt)
        if risk_data.geocode_silent > silent and lat is None:
            return                          # nobody answers now: the next run asks
        moved = None
        if lat is not None:
            if vague and precision in risk_data.PRECISE:
                moved = (lat, lng, precision)
            elif not vague and precision == "area" and row["lat"] is not None and (
                    _haversine(row["lat"], row["lng"], lat, lng) <= _SAME_POINT_M):
                moved = (row["lat"], row["lng"], "area")
        mark_geocode_checked(row["listing_id"], moved)


# risk_data.assess's name for each answer, and its columns.
_RISK_COLUMNS = (("construction", "construction_risk", "construction_detail"),
                 ("noise", "noise_flag", "noise_detail"),
                 ("flood", "flood_zone", "flood_detail"))


def _facts_due(row: dict) -> bool:
    """Whether the stored transit or shops may be an outage's, not an answer."""
    transit, shops = row.get("nearest_transit_m"), row.get("amenity_count")
    return (transit is None or shops is None
            or (not row.get("facts_checked_at") and (transit >= 9999 or shops == 0)))


def _only_flood_due(row: dict) -> bool:
    """A located row that has everything but the flood map's answer."""
    return (row.get("geo_precision") in risk_data.PRECISE
            and row.get("construction_risk") is not None and row.get("noise_flag") is not None
            and row.get("flood_zone") is None and not _facts_due(row))


def _found_facts(row: dict, risk: dict) -> dict:
    """The transit and shop columns to write from OpenStreetMap's answer, where
    the row has none it can rely on ({}: it didn't answer)."""
    if risk.get("osm_ok") is False or "nearest_transit_m" not in risk:
        return {}
    out = {"facts_checked_at": datetime.now(timezone.utc).isoformat()}
    if _facts_due(row):
        if row.get("nearest_transit_m") is None or row["nearest_transit_m"] >= 9999:
            found = risk["nearest_transit_m"]
            out["nearest_transit_m"] = 9999.0 if found is None else round(found, 1)
        if not row.get("amenity_count"):
            out.update({k: risk.get(k) or 0 for k in PLACE_COUNTS})
            out["amenity_count"] = sum(out[k] for k in PLACE_COUNTS)
    return out


def run_risk_backfill(limit: int = 100, progress_callback=None,
                      market: str | None = None) -> int:
    """Give location rows their noise, flood and construction answers: rows
    from before the real risk data existed (a stored False for each, no
    record of the geocode's precision), and rows OpenStreetMap or the flood map
    didn't answer for. A row that knows its point and precision is asked about
    that point again; an older one uses the portal's map pin when the listing
    has one, as in run_location_scoring, or geocodes the address again to learn
    the precision before anything is judged. Transit and shops the row never
    got (an outage was once stored as 9999 m and none) come from the same
    OpenStreetMap answer, and the location score and tier are recomputed.

    First, every row with an unknown flag is re-scored from what it stores
    (half points for unknown, compute_score), so the rows nobody can check
    follow the same rule as the new ones."""
    from database import rescore_unknown_risk_locations
    _start_run()
    forget_unanswered_places()
    _recheck_geocodes(limit, market)
    rescored = rescore_unknown_risk_locations(compute_score)
    if rescored:
        log.info(f"   {rescored} location score(s) redone: unknown noise or construction "
                 "now earns half its points")
    rows = get_location_rows_missing_risk(limit, market=market)
    done = asked = unanswered = 0
    geocoded = geo_silent = 0
    for i, row in enumerate(rows):
        if progress_callback:
            progress_callback(i + 1, len(rows), (row.get("address_raw") or "")[:50])
        addr = row.get("address_raw") or row.get("district") or ""
        mkt = row.get("market") or "sk"
        if row.get("coords_source") == "listing" and row.get("listing_lat") is not None:
            lat, lng, precision = row["listing_lat"], row["listing_lng"], "street"
        elif row.get("geo_precision") and row.get("lat") is not None:
            # Located by this version already: the same point, no new
            # (possibly paid) geocode.
            lat, lng, precision = row["lat"], row["lng"], row["geo_precision"]
        else:
            silent = risk_data.geocode_silent
            lat, lng, precision = _geocode(addr, mkt)
            geocoded += 1
            if lat is None and risk_data.geocode_silent > silent:
                # Nobody answered: that says nothing about the address.
                geo_silent += 1
                mark_risk_tried(row["listing_id"])
                continue
            if lat is None:
                lat, lng, precision = row.get("lat"), row.get("lng"), "area"
        if lat is None:
            mark_risk_tried(row["listing_id"])
            continue
        if _only_flood_due(row):
            if risk_data.flood_paused(mkt):
                mark_risk_tried(row["listing_id"])
                continue
            flood, detail = risk_data.ask_flood(lat, lng, mkt)
            update_location_risk(row["listing_id"], {
                **{c: row[c] for _, *cols in _RISK_COLUMNS for c in cols},
                "geo_precision": precision, "flood_zone": _flag(flood), "flood_detail": detail,
            }, checked=not risk_data.flood_unanswered(flood, detail))
            done += flood is not None
            time.sleep(1.0)
            continue
        risk = _assess(lat, lng, precision, mkt)
        asked += 1
        unanswered += risk.get("osm_ok") is False
        # A source that is down now doesn't undo what it answered before (a
        # row without a precision holds the old stubs' answers, not real ones).
        if precision in risk_data.PRECISE and row.get("geo_precision"):
            for name, flag, detail in _RISK_COLUMNS:
                if risk[name] is None and row.get(flag) is not None:
                    risk = {**risk, name: bool(row[flag]), f"{name}_detail": row[detail]}
        facts = _found_facts(row, risk)
        now_has = {**row, **facts}
        score, tier = compute_score(
            now_has.get("nearest_transit_m"), {"amenities": now_has.get("amenity_count")},
            risk["construction"], risk["noise"], row.get("energy_class"))
        update_location_risk(row["listing_id"], {
            "construction_risk":   _flag(risk["construction"]),
            "construction_detail": risk["construction_detail"],
            "noise_flag":          _flag(risk["noise"]),
            "noise_detail":        risk["noise_detail"],
            "flood_zone":          _flag(risk["flood"]),
            "flood_detail":        risk["flood_detail"],
            "geo_precision":       precision,
            "lat":                 lat,
            "lng":                 lng,
            "location_score":      score,
            "location_tier":       tier,
            "walkability_score":   score,
            **facts,
        }, checked=_risks_final(risk, precision))
        done += 1
        time.sleep(1.0)
    _check_geocoders(geocoded, geo_silent, f"{done} listings")
    _check_osm("Risk backfill", asked, unanswered, f"{done} listings")
    return done


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    init_db()
    run_location_scoring()
