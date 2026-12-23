"""Location IQ, the risk data, the Claude reads and the travel times when a
service is down, refuses or answers vaguely: "no answer" must not be stored as
an answer, and a row that got none is asked again."""

import json
from datetime import datetime
from types import SimpleNamespace as NS

import pytest

import database as db
from modules import location_iq as liq
from modules import risk_data as rd
from modules import risk_data_cz as cz
from tests.conftest import make_listing
from tests.test_claude_batches import FakeClient, _asks, claude  # noqa: F401  (a fixture)

LAT, LNG = 48.15, 17.13


class Resp:
    def __init__(self, body=None, status=200):
        self._body, self.status_code, self.text = body, status, ""

    def json(self):
        return self._body

    def raise_for_status(self):
        pass


def _node(tags, dlat=0.001):
    return {"type": "node", "lat": LAT + dlat, "lon": LNG, "tags": tags}


# A stop 111 m away, two groceries, a pharmacy; no road, no building site.
GOOD_OSM = [_node({"highway": "bus_stop"}), _node({"shop": "supermarket"}),
            _node({"shop": "convenience"}), _node({"amenity": "pharmacy"})]


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    """No sleeping, and no request that a test didn't stub."""
    def refuse(*a, **k):
        raise ConnectionError("no network in tests")
    for name in ("get", "post"):
        monkeypatch.setattr(rd.requests, name, refuse)
    monkeypatch.setattr(liq.time, "sleep", lambda s: None)
    monkeypatch.setattr(liq, "SCRAPE_DELAY_SEC", 0)
    monkeypatch.setattr(liq, "GOOGLE_API_KEY", "")
    monkeypatch.setattr(liq, "providers", lambda market="sk": (
        (["google"] if liq.GOOGLE_API_KEY else []) + ["nominatim"]))
    monkeypatch.setattr(rd, "_flood_layers_checked", None)
    monkeypatch.setattr(cz, "_layers_checked", {})
    getattr(liq, "_start_run", rd.reset_osm_pause)()
    yield
    getattr(liq, "_start_run", rd.reset_osm_pause)()


@pytest.fixture
def world(full_db, monkeypatch):
    """The outside services, as one object to change between runs."""
    w = NS(osm=GOOD_OSM, flood=(False, "outside"), geo=(LAT, LNG, "address"),
           osm_asked=0, flood_asked=0)

    def fetch(lat, lng):
        w.osm_asked += 1
        return w.osm

    def flood(lat, lng):
        w.flood_asked += 1
        return w.flood
    monkeypatch.setattr(rd, "fetch_osm", fetch)
    monkeypatch.setattr(rd, "check_flood", flood)
    monkeypatch.setattr(rd, "geocode_nominatim", lambda a, market="sk": w.geo)

    def rows():
        c = full_db()
        try:
            return {r["listing_id"]: dict(r) for r in c.execute("SELECT * FROM location_scores")}
        finally:
            c.close()

    def sql(text, *params):
        c = full_db()
        c.execute(text, params)
        c.commit()
        c.close()
    w.rows, w.sql = rows, sql
    return w


def _add(lid, address="Miletičova 1, Bratislava", **over):
    db.upsert_listing(make_listing(lid, lv_status="UNVERIFIED", address_raw=address,
                                   energy_class="B", **over))


def _old_row(w, lid, **cols):
    """A location row as the version before wrote it."""
    cols = {"lat": LAT, "lng": LNG, "nearest_transit_m": 300, "amenity_count": 5,
            "construction_risk": 0, "noise_flag": 0, "flood_zone": 0,
            "construction_detail": "none", "noise_detail": "none", "flood_detail": "outside",
            "geo_precision": "address", "risk_checked_at": "2026-12-03", **cols}
    w.sql(f"INSERT INTO location_scores (listing_id, {', '.join(cols)}) "
          f"VALUES (?{', ?' * len(cols)})", lid, *cols.values())


# ── #1: an outage is not "9999 m to transit, no shops" ───────────────────────
def test_a_flat_scored_in_an_outage_is_unknown_then_healed(world):
    _add("a")
    world.osm = None
    assert liq.run_location_scoring() == 1
    row = world.rows()["a"]
    assert row["nearest_transit_m"] is None and row["amenity_count"] is None
    world.osm = GOOD_OSM
    assert liq.run_risk_backfill() == 1
    row = world.rows()["a"]
    assert row["nearest_transit_m"] == pytest.approx(111, abs=2) and row["amenity_count"] == 3
    assert (row["grocery_count"], row["pharmacy_count"]) == (2, 1)
    assert (row["location_score"], row["location_tier"]) == (90, "PRIME")
    assert db.get_location_rows_missing_risk() == []


@pytest.mark.parametrize("precision", ["address", "area"])
def test_rows_already_stored_as_9999_are_healed(world, precision):
    # Marked checked: nothing asked it again.
    _add("a", "Miletičova 1, Bratislava" if precision == "address" else "Ružinov, Bratislava")
    _old_row(world, "a", nearest_transit_m=9999.0, amenity_count=0, geo_precision=precision,
             location_score=40, location_tier="STANDARD")
    assert liq.run_risk_backfill() == 1
    row = world.rows()["a"]
    assert row["nearest_transit_m"] == pytest.approx(111, abs=2) and row["amenity_count"] == 3
    assert row["location_score"] == (90 if precision == "address" else 70)
    assert db.get_location_rows_missing_risk() == []


def test_an_outage_row_shows_unknown_while_the_outage_lasts(world):
    _add("a")
    _old_row(world, "a", nearest_transit_m=9999.0, amenity_count=0, construction_risk=None,
             noise_flag=None, construction_detail="OSM unreachable",
             noise_detail="OSM unreachable", risk_checked_at=None)
    world.osm = None
    liq.run_risk_backfill()
    row = world.rows()["a"]
    assert row["nearest_transit_m"] is None and row["amenity_count"] is None


def test_a_flat_that_really_has_nothing_nearby_is_asked_once(world):
    _add("a")
    _old_row(world, "a", nearest_transit_m=9999.0, amenity_count=0)
    world.osm = []
    assert liq.run_risk_backfill() == 1
    assert world.rows()["a"]["nearest_transit_m"] == 9999.0
    assert liq.run_risk_backfill() == 0 and world.osm_asked == 1


def test_a_source_that_is_down_does_not_undo_what_it_answered(world):
    _add("a")
    _old_row(world, "a", nearest_transit_m=9999.0, amenity_count=0, noise_flag=1,
             noise_detail="primary road", flood_zone=1, flood_detail="inside Q100")
    world.osm, world.flood = None, (None, "flood service HTTP 503")
    liq.run_risk_backfill()
    row = world.rows()["a"]
    assert (row["noise_flag"], row["noise_detail"]) == (1, "primary road")
    assert (row["flood_zone"], row["flood_detail"]) == (1, "inside Q100")


# ── #2: the flood map's bad moment is not a verdict ──────────────────────────
@pytest.mark.parametrize("bad", [Resp({}, 503), Resp({"error": {"code": 500, "message": "x"}})])
@pytest.mark.parametrize("market", ["sk", "cz"])
def test_one_error_from_the_layer_page_is_asked_again(monkeypatch, market, bad):
    answers = [bad]

    def get(url, **kw):
        if "identify" in url:
            return Resp({"results": []})
        return answers.pop() if answers else Resp({"name": "Q100",
                                                   "geometryType": "esriGeometryPolygon"})
    monkeypatch.setattr(rd.requests, "get", get)
    check = rd.check_flood if market == "sk" else cz.check_flood
    if market == "cz":
        monkeypatch.setattr(cz, "_profile", lambda: NS(flood={
            "url": "https://map.example/MapServer/identify", "layers": "82"}))
    flood, why = check(LAT, LNG)
    assert flood is None and why.startswith("flood service ")
    assert check(LAT, LNG)[0] is False


def test_a_flood_answer_that_never_came_is_asked_again_alone(world):
    _add("a")
    world.flood = (None, "flood service unreachable (ReadTimeout)")
    liq.run_location_scoring()
    assert world.rows()["a"]["risk_checked_at"] is None
    world.flood = (True, "inside Q100")
    asked = world.osm_asked
    assert liq.run_risk_backfill() == 1
    row = world.rows()["a"]
    assert row["flood_zone"] == 1 and row["risk_checked_at"] and row["noise_flag"] == 0
    assert row["location_score"] == 90
    assert world.osm_asked == asked                     # only the flood map


@pytest.mark.parametrize("stored", ["flood service HTTP 500",
                                    "flood layer 24 not found — check FLOOD_LAYER_IDS"])
def test_stored_rows_without_a_flood_answer_are_healed(world, stored):
    _add("a")
    _old_row(world, "a", flood_zone=None, flood_detail=stored)
    world.flood = (True, "inside Q100")
    assert liq.run_risk_backfill() == 1
    assert world.rows()["a"]["flood_zone"] == 1


def test_a_layer_that_really_is_missing_stays_final(monkeypatch):
    monkeypatch.setattr(rd.requests, "get", lambda *a, **k: Resp({"error": {"code": 400}}))
    flood, why = rd.check_flood(LAT, LNG)
    assert flood is None and "check FLOOD_LAYER_IDS" in why
    assert liq._risks_final({"construction": False, "noise": False, "flood": None,
                             "flood_detail": why}, "address")
    assert " not found" not in why                      # the wording that is asked again


def test_a_flood_map_that_stays_down_is_left_alone_after_three(world):
    for i in range(6):
        _add(f"f{i}", f"Miletičova {i + 1}, Bratislava")
        _old_row(world, f"f{i}", flood_zone=None, flood_detail="flood service HTTP 500")
    world.flood = (None, "flood service HTTP 500")
    assert liq.run_risk_backfill() == 0
    assert world.flood_asked == 3
    assert len(db.get_location_rows_missing_risk()) == 6


# ── #3, #6, #7: Google Places that refuses, fails, or ranks by popularity ────
def _google(monkeypatch, post=None, get=None):
    monkeypatch.setattr(liq, "GOOGLE_API_KEY", "test-key")
    monkeypatch.setattr(liq, "requests", NS(post=post, get=get))


def test_a_refused_places_key_costs_one_call_and_one_overpass_query_a_flat(
        world, monkeypatch, caplog):
    calls = []

    def post(url, **kw):
        calls.append(url)
        return Resp({"error": {"message": "Places API (New) has not been used"}}, 403)
    _google(monkeypatch, post=post, get=lambda *a, **k: Resp({"status": "ZERO_RESULTS"}))
    for i in range(4):
        _add(f"l{i}", f"Miletičova {i + 1}, Bratislava")
    assert liq.run_location_scoring() == 4
    assert len(calls) == 1 and world.osm_asked == 4
    assert caplog.text.count("Places (New) refused") == 1
    assert {r["nearest_transit_m"] for r in world.rows().values()} == {111.2}
    liq.run_location_scoring()
    _add("next", "Miletičova 9, Bratislava")
    liq.run_location_scoring()
    assert len(calls) == 2                              # the next run asks once more


@pytest.mark.parametrize("post", [lambda *a, **k: Resp({"error": {"code": 429}}, 429),
                                  lambda *a, **k: Resp({"error": {"code": 503}}, 503),
                                  lambda *a, **k: (_ for _ in ()).throw(TimeoutError())])
def test_places_out_of_quota_or_down_uses_openstreetmap(world, monkeypatch, post):
    _google(monkeypatch, post=post, get=lambda *a, **k: Resp({"status": "ZERO_RESULTS"}))
    _add("a")
    liq.run_location_scoring()
    row = world.rows()["a"]
    assert row["nearest_transit_m"] == 111.2 and row["amenity_count"] == 3


def test_openstreetmap_answering_nothing_nearby_is_an_answer(world):
    world.osm = []
    assert liq.nearest_transit(LAT, LNG) == 9999.0
    assert liq.count_amenities(LAT, LNG) == {"grocery_count": 0, "pharmacy_count": 0,
                                             "school_count": 0}
    world.osm = None
    assert liq.nearest_transit(LAT, LNG) is None and liq.count_amenities(LAT, LNG) is None


def test_google_is_asked_for_the_nearest_stops(monkeypatch):
    sent = []
    _google(monkeypatch, post=lambda url, json=None, **k: sent.append(json) or Resp({}))
    liq.nearest_transit(LAT, LNG)
    assert sent[0]["rankPreference"] == "DISTANCE"


# ── #4, #11, #13: the geocoders ──────────────────────────────────────────────
def _google_result(lat, lng, *types):
    return {"types": list(types), "geometry": {"location": {"lat": lat, "lng": lng},
                                               "location_type": "APPROXIMATE"}}


@pytest.mark.parametrize("market, result", [
    ("sk", _google_result(48.669, 19.699, "country", "political")),
    ("sk", _google_result(48.6, 19.1, "administrative_area_level_1", "political")),
    ("cz", _google_result(42.66, 27.73, "locality", "political"))])        # Nesebar
def test_google_answering_with_the_country_or_abroad_is_no_location(monkeypatch, market, result):
    sent = []
    _google(monkeypatch, get=lambda url, params=None, **k: sent.append(params) or Resp(
        {"status": "OK", "results": [result]}))
    monkeypatch.setattr(rd, "geocode_nominatim", lambda a, market="sk": (50.0, 14.4, "area"))
    assert liq.geocode_precise("Nesebar, Bulharsko", market) == (50.0, 14.4, "area")
    assert sent[0]["components"] == f"country:{market.upper()}"


def test_a_flat_without_an_address_is_not_looked_up(world, monkeypatch, caplog):
    asked = []
    _google(monkeypatch, get=lambda url, params=None, **k: asked.append(params) or Resp(
        {"status": "OK", "results": [_google_result(48.669, 19.699, "locality")]}))
    _add("noaddr", "", district="")
    assert liq.geocode_precise("  ") == (None, None, "")
    assert liq.run_location_scoring() == 0
    assert asked == [] and "listing noaddr" in caplog.text


def test_a_run_no_geocoder_answers_is_not_a_success(world, monkeypatch):
    monkeypatch.setattr(rd, "geocode_nominatim", REAL_NOMINATIM)
    for i in range(3):
        _add(f"l{i}", f"Miletičova {i + 1}, Bratislava")
    with pytest.raises(RuntimeError, match="didn't answer for 3 of 3 addresses"):
        liq.run_location_scoring()


def test_addresses_nobody_knows_are_no_outage(world):
    world.geo = (None, None, "")
    for i in range(3):
        _add(f"l{i}", f"Nikde {i + 1}")
    assert liq.run_location_scoring() == 0


def test_a_refused_geocoding_key_is_said_once_and_left_alone(world, monkeypatch, caplog):
    asked = []
    _google(monkeypatch, post=lambda *a, **k: Resp({}, 403),
            get=lambda *a, **k: asked.append(1) or Resp({
                "status": "REQUEST_DENIED", "error_message": "This API is not activated"}))
    for i in range(3):
        _add(f"l{i}", f"Miletičova {i + 1}, Bratislava")
    assert liq.run_location_scoring() == 3
    assert len(asked) == 1 and caplog.text.count("REQUEST_DENIED") == 1


# ── #5: the street address that arrives later ────────────────────────────────
def test_a_flat_is_located_again_when_its_street_arrives(world):
    _add("a", "Petržalka, Bratislava")
    world.geo = (48.11, 17.11, "area")
    liq.run_location_scoring()
    assert db.get_unscored_location() == []
    _add("a", "Petržalka,  Bratislava")                 # reworded: nothing to gain
    assert db.get_unscored_location() == []
    _add("a", "Nábrežná 12, Petržalka, Bratislava")
    world.geo, world.flood = (LAT, LNG, "address"), (True, "inside Q100")
    assert liq.run_location_scoring() == 1
    row = world.rows()["a"]
    assert (row["geo_precision"], row["flood_zone"]) == ("address", 1)
    _add("a", "Petržalka, Bratislava")                  # the list page's text again
    assert "a" in world.rows()


def test_a_corrected_street_is_located_again_but_a_longer_wording_is_not(world):
    _add("a", "Hlavná 1, Bratislava")
    liq.run_location_scoring()
    _add("a", "Hlavná 1, Staré Mesto, Bratislava")
    assert "a" in world.rows()
    _add("a", "Nábrežná 12, Bratislava")
    assert "a" not in world.rows()


def test_a_portals_pin_outranks_a_new_address(world):
    pin = {"lat": LAT, "lng": LNG}
    _add("a", "Hlavná 1, Bratislava", **pin)
    liq.run_location_scoring()
    world.sql("UPDATE listings SET lv_status='UNVERIFIED'")
    liq.run_location_scoring()
    _add("a", "Nábrežná 12, Bratislava", **pin)
    _add("a", "Dlhá 3, Bratislava")
    assert "a" in world.rows()


def test_an_old_vague_row_whose_address_has_a_street_now_is_located_once(world):
    _add("a", "Nábrežná 12, Petržalka, Bratislava")
    _add("b", "Bratislava 5")
    for lid in "ab":
        _old_row(world, lid, lat=48.11, lng=17.11, geo_precision="area",
                 construction_risk=None, noise_flag=None, flood_zone=None,
                 construction_detail="vague", noise_detail="vague", flood_detail="vague")
    world.flood = (True, "inside Q100")
    assert liq.run_risk_backfill() == 1
    rows = world.rows()
    assert (rows["a"]["lat"], rows["a"]["geo_precision"], rows["a"]["flood_zone"]) == (
        LAT, "address", 1)
    assert rows["b"]["geo_precision"] == "area"
    assert liq.run_risk_backfill() == 0


# ── #10: the middle of a quarter is not a street ─────────────────────────────
REAL_NOMINATIM = rd.geocode_nominatim


@pytest.mark.parametrize("result, precision", [
    ({"addresstype": "quarter"}, "area"), ({"addresstype": "neighbourhood"}, "area"),
    ({"addresstype": "residential", "category": "landuse"}, "area"),
    ({"addresstype": "residential", "category": "highway"}, "street"),
    ({"addresstype": "road"}, "street")])
def test_a_quarter_is_an_area(result, precision):
    assert rd.nominatim_precision(result) == precision


def test_a_stored_clear_judged_in_the_middle_of_a_quarter_is_taken_back(world):
    _add("quarter", "Dlhé diely, Bratislava")
    _add("street", "Miletičova, Bratislava")
    _old_row(world, "quarter", geo_precision="street")
    _old_row(world, "street", geo_precision="street", lat=48.16)
    world.geo = (LAT, LNG, "area")                      # "street" came from elsewhere
    liq.run_risk_backfill()
    rows = world.rows()
    assert rows["quarter"]["geo_precision"] == "area"
    assert (rows["quarter"]["flood_zone"], rows["quarter"]["noise_flag"]) == (None, None)
    assert rows["quarter"]["nearest_transit_m"] == 300
    assert rows["street"]["geo_precision"] == "street" and rows["street"]["flood_zone"] == 0


# ── #14, #15: the backfill's queue ───────────────────────────────────────────
def test_a_geocoder_outage_does_not_make_an_address_vague(world, monkeypatch):
    _add("a")
    _old_row(world, "a", geo_precision=None, risk_checked_at=None)
    with monkeypatch.context() as m:
        m.setattr(rd, "geocode_nominatim", REAL_NOMINATIM)       # offline
        liq.run_risk_backfill()
    row = world.rows()["a"]
    assert row["geo_precision"] is None and row["risk_checked_at"] is None and row["risk_tried_at"]
    assert liq.run_risk_backfill() == 1
    assert world.rows()["a"]["geo_precision"] == "address"


def test_the_backfills_limit_counts_only_its_market(world):
    for i in range(3):
        _add(f"s{i}", f"Miletičova {i + 1}, Bratislava")
        _old_row(world, f"s{i}", risk_checked_at=None)
    _add("c", "Vinohradská 1, Praha", market="cz", currency="CZK", source="bezrealitky",
         url="https://example.cz/c")
    _old_row(world, "c", lat=50.08, lng=14.45, risk_checked_at=None,
             risk_tried_at="2026-12-20")
    assert liq.run_risk_backfill(limit=2, market="cz") == 1


# ── #8, #9, #49: Claude ──────────────────────────────────────────────────────
class APIConnectionError(Exception):
    pass


class AuthenticationError(Exception):
    status_code = 401


def _failing(error, client):
    def fail(**kw):
        client.single.append(kw)
        raise error
    client.messages.create = fail
    client.messages.batches.create = fail
    return client


@pytest.mark.parametrize("error, tries", [
    (APIConnectionError(), 3), (AuthenticationError(), 1)])
def test_a_dead_connection_or_key_stops_the_reads(claude, error, tries):  # noqa: F811
    from modules import llm_enrichment as llm
    client = claude(_failing(error, FakeClient([])))
    assert llm.ask_json_many(_asks(50)) == [None] * 50
    assert len(client.single) == tries + 1              # and the batch itself


@pytest.mark.parametrize("step", ["description_enrichment", "address_enrichment"])
def test_a_daily_step_claude_never_answered_fails(claude, monkeypatch, step):  # noqa: F811
    import importlib
    mod = importlib.import_module(f"modules.{step}")
    rows = [{"id": str(i), "description": "byt", "address_raw": "Hlavná", "market": "sk"}
            for i in range(20)]
    getter, run = (("get_unparsed_descriptions", mod.run_description_enrichment)
                   if step == "description_enrichment"
                   else ("get_unnormalized_addresses", mod.run_address_enrichment))
    monkeypatch.setattr(mod, getter, lambda limit, **kw: rows)
    client = claude(_failing(AuthenticationError(), FakeClient([])))
    with pytest.raises(RuntimeError, match="none of 20 reads"):
        run(batch=True)
    # A button's run goes on to the scoring that follows it, after one call.
    client.single.clear()
    assert run() == 0 and len(client.single) == 1


@pytest.mark.parametrize("batch", [False, True])
def test_a_run_without_internet_gives_up_after_a_few_reads(claude, monkeypatch, batch):  # noqa: F811
    from modules import description_enrichment as de
    rows = [{"id": str(i), "description": "byt", "market": "sk"} for i in range(200)]
    monkeypatch.setattr(de, "get_unparsed_descriptions", lambda limit, **kw: rows)
    client = claude(_failing(APIConnectionError(), FakeClient([])))
    if batch:
        with pytest.raises(RuntimeError, match="no connection to Claude"):
            de.run_description_enrichment(batch=True)
    else:
        assert de.run_description_enrichment() == 0
    assert len(client.single) == 3 + batch              # and the batch itself


def test_a_failed_poll_does_not_pay_for_every_read_twice(claude):  # noqa: F811
    from modules import llm_enrichment as llm
    client = claude(FakeClient([("ok", {"n": 0}), ("ok", {"n": 1}), ("errored",)], ends_after=3))
    polls, real = [], client.messages.batches.retrieve

    def retrieve(batch_id):
        polls.append(1)
        if len(polls) == 1:
            raise APIConnectionError()
        return real(batch_id)
    client.messages.batches.retrieve = retrieve
    assert llm.ask_json_many(_asks(3)) == [{"n": 0}, {"n": 1}, {"one": "by one"}]
    assert len(client.single) == 1 and not client.cancelled


def test_a_download_that_breaks_off_is_read_again(claude):  # noqa: F811
    from modules import llm_enrichment as llm
    client = claude(FakeClient([("ok", {"n": 0}), ("ok", {"n": 1})]))
    tries, real = [], client.messages.batches.results

    def results(batch_id):
        tries.append(1)
        for i, item in enumerate(real(batch_id)):
            if i and len(tries) == 1:
                raise APIConnectionError()
            yield item
    client.messages.batches.results = results
    assert llm.ask_json_many(_asks(2)) == [{"n": 0}, {"n": 1}]
    assert not client.single


def test_a_batch_that_ended_while_the_computer_slept_is_read(claude):  # noqa: F811
    # Cancelling an ended batch is an error; its answers are there all the same.
    from modules import llm_enrichment as llm
    client = claude(FakeClient([("ok", {"n": 0}), ("ok", {"n": 1})], ends_after=61))

    def cancel(batch_id):
        raise ValueError("already ended")
    client.messages.batches.cancel = cancel
    assert llm.ask_json_many(_asks(2)) == [{"n": 0}, {"n": 1}]
    assert not client.single


# ── #12: the full ad after its card text ─────────────────────────────────────
def test_the_full_ad_is_parsed_after_its_card_text(full_db):
    def unparsed():
        return [r["id"] for r in db.get_unparsed_descriptions()]
    _add("a", description="Predám 2-izbový byt v centre.")
    db.update_description_features("a", {"has_parking": 0})
    assert unparsed() == []
    _add("a", description="Predám 2-izbový byt v centre!!")          # a small edit
    assert unparsed() == []
    _add("a", description="Predám 2-izbový byt v centre. K bytu patrí garáž a veľký balkón.")
    assert unparsed() == ["a"]


# ── #16: public transport ────────────────────────────────────────────────────
@pytest.fixture
def transit(full_db, monkeypatch):
    monkeypatch.setenv("GOOGLE_ROUTES_API_KEY", "g")
    from modules import travel
    sent = []

    def ask(answer, *ids):
        def post(url, json=None, headers=None, **kw):
            sent.append((json, headers))
            return Resp(answer)
        return travel.travel_times((48.1, 17.1), {i: (48.2 + n / 100, 17.2)
                                                  for n, i in enumerate(ids)}, "transit", post=post)
    return ask, sent


def test_an_element_google_failed_on_is_not_no_way(transit):
    ask, sent = transit
    assert ask([{"originIndex": 0, "duration": "600s", "condition": "ROUTE_EXISTS", "status": {}},
                {"originIndex": 1, "condition": "ROUTE_NOT_FOUND"},
                {"originIndex": 2, "status": {"code": 8, "message": "quota"}}],
               "a", "b", "c") == {"a": 10.0, "b": None}
    assert "status" in sent[0][1]["X-Goog-FieldMask"].split(",")
    got = ask([{"originIndex": 0, "duration": "900s", "condition": "ROUTE_EXISTS"}], "a", "b", "c")
    assert got == {"a": 10.0, "b": None, "c": 15.0} and len(sent[1][0]["origins"]) == 1


def test_transit_is_asked_for_a_working_morning_and_old_answers_anew(transit, full_db):
    ask, sent = transit
    from modules import travel
    c = full_db()
    travel._ensure(c)
    c.execute("INSERT INTO travel_times VALUES ('48.20000,17.20000', '48.10000,17.10000', "
              "'transit', 95, 'google', '2026-12-01')")
    c.commit()
    c.close()
    answer = [{"originIndex": 0, "duration": "600s", "condition": "ROUTE_EXISTS"}]
    assert ask(answer, "a") == {"a": 10.0}              # not the night's 95 minutes
    assert ask(answer, "a") == {"a": 10.0} and len(sent) == 1
    assert sent[0][0]["departureTime"].endswith("Z")
    friday_night = datetime.fromisoformat("2026-12-18T22:30:00+00:00")
    assert travel.next_morning(friday_night) == "2026-12-21T07:00:00Z"
    assert travel.next_morning(datetime.fromisoformat("2026-07-01T10:00:00+00:00")) == (
        "2026-07-02T06:00:00Z")


def test_the_requests_are_json(transit):
    ask, sent = transit
    ask([], "a")
    json.dumps(sent[0][0])
