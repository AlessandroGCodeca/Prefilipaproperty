"""Tests for modules/risk_data — real construction / noise / flood answers.

No network: Overpass, Nominatim and the SVP flood service are replaced by
fixture payloads shaped like their real JSON answers.
"""

import pytest

from config import (
    CONSTRUCTION_RADIUS_M, NOISE_PRIMARY_M, NOISE_MAJOR_ROAD_M, AMENITY_RADIUS_METERS,
)
from modules import risk_data as rd

LAT, LNG = 48.1500, 17.1300


def _node(tags, lat=LAT, lon=LNG):
    return {"type": "node", "lat": lat, "lon": lon, "tags": tags}


def _way(tags, lat=LAT, lon=LNG):
    return {"type": "way", "center": {"lat": lat, "lon": lon}, "tags": tags}


class TestClassifyOsm:
    def test_quiet_street(self):
        out = rd.classify_osm([_node({"shop": "supermarket"}),
                               _node({"amenity": "pharmacy"}),
                               _way({"amenity": "school"})], LAT, LNG)
        assert out["construction"] is False and out["noise"] is False
        assert (out["grocery_count"], out["pharmacy_count"], out["school_count"]) == (1, 1, 1)
        assert out["nearest_transit_m"] is None

    def test_construction_site(self):
        out = rd.classify_osm([_way({"landuse": "construction", "name": "Nivy Tower"})], LAT, LNG)
        assert out["construction"] is True
        assert "Nivy Tower" in out["construction_detail"]
        assert str(CONSTRUCTION_RADIUS_M) in out["construction_detail"]

    @pytest.mark.parametrize("tags,needle", [
        ({"highway": "primary", "name": "Bajkalská"}, f"primary road ≤{NOISE_PRIMARY_M} m (Bajkalská)"),
        ({"highway": "motorway", "ref": "D1"}, f"motorway/trunk ≤{NOISE_MAJOR_ROAD_M} m (D1)"),
        ({"railway": "rail", "name": "Trať 120"}, "railway"),
        ({"aeroway": "aerodrome", "iata": "BTS", "name": "Letisko M. R. Štefánika"}, "airport"),
    ])
    def test_noise_sources(self, tags, needle):
        out = rd.classify_osm([_way(tags)], LAT, LNG)
        assert out["noise"] is True and needle in out["noise_detail"]

    def test_tram_stop_is_transit_not_noise(self):
        out = rd.classify_osm([_node({"railway": "tram_stop"}, lat=LAT + 0.002)], LAT, LNG)
        assert out["noise"] is False
        assert out["nearest_transit_m"] == pytest.approx(222, abs=3)

    def test_nearest_of_several_stops(self):
        out = rd.classify_osm([_node({"highway": "bus_stop"}, lat=LAT + 0.004),
                               _node({"public_transport": "platform"}, lat=LAT + 0.001)], LAT, LNG)
        assert out["nearest_transit_m"] == pytest.approx(111, abs=2)


class TestQuery:
    def test_query_asks_each_radius(self):
        q = rd.overpass_query(LAT, LNG)
        assert f"around:{CONSTRUCTION_RADIUS_M},48.150000,17.130000" in q
        assert f'around:{NOISE_PRIMARY_M},48.150000,17.130000)["highway"="primary"]' in q
        assert f"around:{AMENITY_RADIUS_METERS}" in q
        assert '[!"service"]' in q       # sidings and yards are not main lines


class TestFlood:
    def test_inside_the_mapped_extent(self):
        flood, detail = rd.classify_flood({"results": [
            {"layerId": 24, "layerName": "Hranica záplavy Q100", "attributes": {"OBJECTID": 7}}]})
        assert flood is True and "Q100" in detail

    def test_outside(self):
        assert rd.classify_flood({"results": []})[0] is False

    def test_raster_nodata_is_outside(self):
        assert rd.classify_flood({"results": [
            {"layerName": "Hladina Q100", "attributes": {"Pixel Value": "NoData"}}]})[0] is False

    def test_service_error_is_unknown(self):
        assert rd.classify_flood({"error": {"code": 400}})[0] is None

    def test_identify_params(self):
        p = rd.flood_identify_params(LAT, LNG)
        assert p["geometry"] == f"{LNG},{LAT}" and p["sr"] == 4326
        assert p["layers"].startswith("all:") and p["tolerance"] == 0


class TestGeocodePrecision:
    @pytest.mark.parametrize("res,prec", [
        ({"addresstype": "building"}, "address"),
        ({"addresstype": "road"}, "street"),
        ({"addresstype": "suburb"}, "area"),
        ({"addresstype": "city"}, "area"),
    ])
    def test_nominatim(self, res, prec):
        assert rd.nominatim_precision(res) == prec

    @pytest.mark.parametrize("res,prec", [
        ({"geometry": {"location_type": "ROOFTOP"}, "types": ["street_address"]}, "address"),
        ({"geometry": {"location_type": "GEOMETRIC_CENTER"}, "types": ["route"]}, "street"),
        ({"geometry": {"location_type": "APPROXIMATE"}, "types": ["sublocality"]}, "area"),
    ])
    def test_google(self, res, prec):
        assert rd.google_precision(res) == prec


class TestAssess:
    NOISY = [_way({"highway": "primary", "name": "Bajkalská"}),
             _node({"highway": "bus_stop"}, lat=LAT + 0.001)]

    def test_precise_address_gets_every_answer(self, monkeypatch):
        monkeypatch.setattr(rd, "check_flood", lambda la, ln: (False, "outside"))
        out = rd.assess(LAT, LNG, "address", osm_elements=self.NOISY)
        assert (out["construction"], out["noise"], out["flood"]) == (False, True, False)
        assert out["nearest_transit_m"] == pytest.approx(111, abs=2)

    def test_area_geocode_judges_nothing(self, monkeypatch):
        monkeypatch.setattr(rd, "check_flood",
                            lambda la, ln: pytest.fail("asked about a centroid"))
        out = rd.assess(LAT, LNG, "area", osm_elements=self.NOISY)
        assert (out["construction"], out["noise"], out["flood"]) == (None, None, None)
        assert "too vague" in out["noise_detail"]
        assert out["nearest_transit_m"] is not None     # area facts still useful

    def test_osm_down_is_unknown(self, monkeypatch):
        monkeypatch.setattr(rd, "fetch_osm", lambda la, ln: None)
        monkeypatch.setattr(rd, "check_flood", lambda la, ln: (None, "unreachable"))
        out = rd.assess(LAT, LNG, "address")
        assert (out["construction"], out["noise"], out["flood"]) == (None, None, None)
        assert out["osm_ok"] is False


class TestRiskBackfill:
    def test_old_rows_get_real_answers(self, full_db, monkeypatch):
        import database as db
        import modules.location_iq as liq
        from tests.conftest import make_listing
        db.upsert_listing(make_listing("a", lv_status="PASS", address_raw="Miletičova 1, Bratislava"))
        c = full_db()
        c.execute("UPDATE listings SET lv_status='PASS'")
        c.execute("INSERT INTO location_scores (listing_id, lat, lng, construction_risk, "
                  "noise_flag, flood_zone) VALUES ('a', 48.15, 17.13, 0, 0, 0)")
        c.commit()
        c.close()
        monkeypatch.setattr(liq, "geocode_precise", lambda a: (48.1501, 17.1301, "address"))
        monkeypatch.setattr(liq.risk_data, "assess", lambda la, ln, p: {
            "construction": True, "construction_detail": "1 within 300 m",
            "noise": None, "noise_detail": "OSM unreachable",
            "flood": False, "flood_detail": "outside"})
        monkeypatch.setattr(liq.time, "sleep", lambda s: None)
        assert liq.run_risk_backfill() == 1
        c = full_db()
        row = dict(c.execute("SELECT * FROM location_scores WHERE listing_id='a'").fetchone())
        c.close()
        assert (row["construction_risk"], row["noise_flag"], row["flood_zone"]) == (1, None, 0)
        assert row["geo_precision"] == "address" and row["risk_tried_at"]
        # Noise unanswered: not checked yet, so the next run asks again.
        assert row["risk_checked_at"] is None
        assert [r["listing_id"] for r in db.get_location_rows_missing_risk()] == ["a"]

    @staticmethod
    def _old_row(full_db, lv_status="PASS", pin=None, score=80, tier="PRIME"):
        """A listing with a location row from the stub era: every risk flag a
        stored 0, no risk_checked_at, a score that counted both 'clear's."""
        import database as db
        from tests.conftest import make_listing
        db.upsert_listing(make_listing("a", address_raw="Miletičova 1, Bratislava"))
        c = full_db()
        c.execute("UPDATE listings SET lv_status=?", (lv_status,))
        if pin:
            c.execute("UPDATE listings SET lat=?, lng=?, coords_source='listing'", pin)
        c.execute("INSERT INTO location_scores (listing_id, lat, lng, nearest_transit_m, "
                  "amenity_count, construction_risk, noise_flag, flood_zone, "
                  "location_score, location_tier, walkability_score) "
                  "VALUES ('a', 48.15, 17.13, 300, 5, 0, 0, 0, ?, ?, ?)",
                  (score, tier, score))
        c.commit()
        c.close()

    @staticmethod
    def _risk(construction=False, noise=False, flood=False):
        return lambda la, ln, p: {
            "construction": construction, "construction_detail": "",
            "noise": noise, "noise_detail": "", "flood": flood, "flood_detail": ""}

    def test_unverified_listings_are_backfilled(self, full_db, monkeypatch):
        # The location step scores UNVERIFIED listings too, so their stub-era
        # rows need real answers as much as PASS ones do.
        import database as db
        import modules.location_iq as liq
        self._old_row(full_db, lv_status="UNVERIFIED")
        assert [r["listing_id"] for r in db.get_location_rows_missing_risk()] == ["a"]
        monkeypatch.setattr(liq, "geocode_precise", lambda a: (48.1501, 17.1301, "address"))
        monkeypatch.setattr(liq.risk_data, "assess", self._risk())
        monkeypatch.setattr(liq.time, "sleep", lambda s: None)
        assert liq.run_risk_backfill() == 1
        assert db.get_location_rows_missing_risk() == []

    def test_rejected_listings_are_not_backfilled(self, full_db):
        import database as db
        self._old_row(full_db, lv_status="REJECTED")
        assert db.get_location_rows_missing_risk() == []

    def test_portal_pin_beats_a_geocode(self, full_db, monkeypatch):
        import modules.location_iq as liq
        self._old_row(full_db, pin=(48.1601, 17.1401))
        monkeypatch.setattr(liq, "geocode_precise",
                            lambda a: pytest.fail("geocoded despite the portal's pin"))
        seen = []

        def assess(la, ln, p):
            seen.append((la, ln, p))
            return self._risk()(la, ln, p)
        monkeypatch.setattr(liq.risk_data, "assess", assess)
        monkeypatch.setattr(liq.time, "sleep", lambda s: None)
        assert liq.run_risk_backfill() == 1
        assert seen == [(48.1601, 17.1401, "street")]
        c = full_db()
        row = dict(c.execute("SELECT lat, lng, geo_precision FROM location_scores").fetchone())
        c.close()
        assert row == {"lat": 48.1601, "lng": 17.1401, "geo_precision": "street"}

    def test_score_and_tier_follow_the_new_flags(self, full_db, monkeypatch):
        # Stub era: transit 300 m (+30), 5 amenities (+20), no construction
        # (+20), no noise (+20) → 90 PRIME. A real noise source makes it POOR
        # and takes the noise points away.
        import modules.location_iq as liq
        self._old_row(full_db, score=90, tier="PRIME")
        monkeypatch.setattr(liq, "geocode_precise", lambda a: (48.1501, 17.1301, "address"))
        monkeypatch.setattr(liq.risk_data, "assess", self._risk(noise=True))
        monkeypatch.setattr(liq.time, "sleep", lambda s: None)
        assert liq.run_risk_backfill() == 1
        c = full_db()
        row = dict(c.execute("SELECT location_score, location_tier, walkability_score, "
                             "noise_flag FROM location_scores").fetchone())
        c.close()
        assert row == {"location_score": 70, "location_tier": "POOR",
                       "walkability_score": 70, "noise_flag": 1}

    def test_unknown_flags_earn_half_the_points(self, full_db, monkeypatch):
        # Unknown (None) is neither a finding nor a clear: transit 300 m (+30),
        # 5 amenities (+20), construction and noise unknown (+10 each) → 70.
        # It used to keep all 40 points, so an unchecked flat outscored a
        # checked one with a real road beside it.
        import modules.location_iq as liq
        self._old_row(full_db, score=90, tier="PRIME")
        monkeypatch.setattr(liq, "geocode_precise", lambda a: (48.1501, 17.1301, "address"))
        monkeypatch.setattr(liq.risk_data, "assess", self._risk(construction=None, noise=None))
        monkeypatch.setattr(liq.time, "sleep", lambda s: None)
        liq.run_risk_backfill()
        c = full_db()
        row = dict(c.execute("SELECT location_score, location_tier FROM location_scores").fetchone())
        c.close()
        assert row == {"location_score": 70, "location_tier": "SOLID"}


class _Resp:
    def __init__(self, payload, status=200):
        self._payload, self.status_code = payload, status

    def json(self):
        return self._payload


class TestServiceGuards:
    def test_overpass_timeout_is_no_answer(self, monkeypatch):
        monkeypatch.setattr(rd.time, "sleep", lambda s: None)
        monkeypatch.setattr(rd.requests, "post", lambda *a, **k: _Resp(
            {"elements": [], "remark": "runtime error: Query timed out in \"query\""}))
        assert rd.fetch_osm(LAT, LNG) is None

    def test_overpass_answer(self, monkeypatch):
        monkeypatch.setattr(rd.requests, "post", lambda *a, **k: _Resp(
            {"elements": [_node({"highway": "bus_stop"})]}))
        assert len(rd.fetch_osm(LAT, LNG)) == 1

    @pytest.mark.parametrize("meta,ok", [
        ({"name": "Hranica záplavy Q100", "geometryType": "esriGeometryPolygon"}, True),
        ({"name": "Q100 raster", "type": "Raster Layer"}, True),
        ({"name": "Záplavová čiara Q100", "geometryType": "esriGeometryPolyline"}, False),
        ({"error": {"code": 400, "message": "Invalid layer"}}, False),
    ])
    def test_flood_layer_must_be_areas(self, monkeypatch, meta, ok):
        monkeypatch.setattr(rd, "_flood_layers_checked", None)
        monkeypatch.setattr(rd.requests, "get", lambda *a, **k: _Resp(meta))
        assert rd.flood_layers_usable()[0] is ok

    def test_a_line_layer_makes_flood_unknown_not_outside(self, monkeypatch):
        monkeypatch.setattr(rd, "_flood_layers_checked",
                            (False, "flood layer 3 is esriGeometryPolyline"))
        flood, detail = rd.check_flood(LAT, LNG)
        assert flood is None and "Polyline" in detail


# ── Overpass at capacity (the local install's report of 4 Dec) ──────────────
A, B = "https://a.example/api/interpreter", "https://b.example/api/interpreter"


class _Busy:
    """requests.post stand-in: answers from `script` in turn, recording the
    servers asked; an exception class in the script is raised."""

    def __init__(self, script):
        self.script, self.asked = list(script), []

    def __call__(self, url, **kw):
        self.asked.append(url)
        got = self.script.pop(0)
        if isinstance(got, type) and issubclass(got, Exception):
            raise got("handshake")
        return got


@pytest.fixture
def two_servers(monkeypatch):
    slept = []
    monkeypatch.setattr(rd, "OVERPASS_URL", f"{A}, {B}")
    monkeypatch.setattr(rd.time, "sleep", slept.append)
    return slept


class TestOverpassRetries:
    def test_a_busy_server_is_tried_again_on_the_other_with_a_growing_pause(
            self, monkeypatch, two_servers):
        post = _Busy([_Resp({}, 502), rd.requests.exceptions.SSLError, _Resp({}, 504),
                      _Resp({"elements": [_node({"highway": "bus_stop"})]})])
        monkeypatch.setattr(rd.requests, "post", post)
        assert len(rd.fetch_osm(LAT, LNG)) == 1
        assert post.asked == [A, B, A, B]
        assert two_servers == [3, 10, 30]

    def test_a_refusal_goes_straight_to_the_next_server(self, monkeypatch, two_servers):
        post = _Busy([_Resp({}, 406), _Resp({"elements": []})])
        monkeypatch.setattr(rd.requests, "post", post)
        assert rd.fetch_osm(LAT, LNG) == []
        assert post.asked == [A, B] and two_servers == []

    def test_no_answer_anywhere_is_none_and_a_run_pauses_after_three(self, monkeypatch,
                                                                     two_servers):
        post = _Busy([rd.requests.exceptions.ConnectionError] * 12)
        monkeypatch.setattr(rd.requests, "post", post)
        for _ in range(rd.OSM_PAUSE_AFTER):
            assert rd.fetch_osm(LAT, LNG) is None
        asked = len(post.asked)
        assert asked == 4 * rd.OSM_PAUSE_AFTER
        assert rd.fetch_osm(LAT, LNG) is None               # paused: nothing asked
        assert len(post.asked) == asked
        rd.reset_osm_pause()
        post.script = [_Resp({"elements": []})]
        assert rd.fetch_osm(LAT, LNG) == []

    def test_one_answer_resets_the_count(self, monkeypatch, two_servers):
        post = _Busy([rd.requests.exceptions.SSLError] * 8 + [_Resp({"elements": []})]
                     + [rd.requests.exceptions.SSLError] * 4)
        monkeypatch.setattr(rd.requests, "post", post)
        assert rd.fetch_osm(LAT, LNG) is None and rd.fetch_osm(LAT, LNG) is None
        assert rd.fetch_osm(LAT, LNG) == []
        assert rd.fetch_osm(LAT, LNG) is None
        assert rd._osm_paused_until == 0.0

    def test_the_probe_says_what_each_server_answered(self, monkeypatch, two_servers):
        post = _Busy([_Resp({}, 406), _Resp({"elements": []})])
        monkeypatch.setattr(rd.requests, "post", post)
        assert rd.probe_overpass() == [f"{A}: refused (HTTP 406)", f"{B}: OK"]

    def test_a_server_that_refuses_is_named_once_and_left_alone(self, monkeypatch,
                                                                two_servers, caplog):
        """406 from the main server for every flat of every run (17 Nov-22 Dec)."""
        post = _Busy([_Resp({}, 406)] + [_Resp({"elements": []})] * 5)
        monkeypatch.setattr(rd.requests, "post", post)
        for _ in range(5):
            assert rd.fetch_osm(LAT, LNG) == []
        assert post.asked == [A, B, B, B, B, B]
        assert caplog.text.count("a.example refuses this app (HTTP 406)") == 1
        rd.reset_osm_pause()                                # the next run asks it again
        post.script = [_Resp({"elements": []})]
        assert rd.fetch_osm(LAT, LNG) == [] and post.asked[-1] == A

    def test_nothing_is_asked_once_every_server_refused(self, monkeypatch, two_servers):
        post = _Busy([_Resp({}, 406), _Resp({}, 403)])
        monkeypatch.setattr(rd.requests, "post", post)
        assert [rd.fetch_osm(LAT, LNG) for _ in range(5)] == [None] * 5
        assert post.asked == [A, B] and two_servers == []

    def test_an_error_page_is_logged_with_its_reason(self, monkeypatch, two_servers, caplog):
        """A server whose database is down answers 200 with an HTML page; the
        log said "not JSON" 114 times and never why."""
        page = _Resp(None)
        page.json = lambda: (_ for _ in ()).throw(ValueError("no JSON"))
        page.text = ('<body>\n<p>The data included in this document is from '
                     'www.openstreetmap.org.</p>\n<p><strong style="color:#FF0000">Error'
                     '</strong>: runtime error: open64: 2 No such file or directory '
                     '/opt/osm/db//osm3s_osm_base Unix_Socket::7 </p>\n</body>')
        monkeypatch.setattr(rd.requests, "post", lambda *a, **k: page)
        assert rd.fetch_osm(LAT, LNG) is None
        assert ("a.example: runtime error: open64: 2 No such file or directory "
                "/opt/osm/db//osm3s_osm_base Unix_Socket::7") in caplog.text

    def test_the_default_servers_allow_an_app(self):
        import config
        hosts = [u.split("/")[2] for u in config.OVERPASS_URL.split(",")]
        assert len(hosts) >= 2
        # The main server refuses this app; its operators ask apps to go elsewhere.
        assert "overpass-api.de" not in hosts
        # Private.coffee's address before it was renamed.
        assert "overpass.kumi.systems" not in hosts


def _unanswered(la, ln, p, market="sk"):
    return {"osm_ok": False, "nearest_transit_m": None, "grocery_count": None,
            "pharmacy_count": None, "school_count": None,
            "construction": None, "construction_detail": "OSM unreachable",
            "noise": None, "noise_detail": "OSM unreachable",
            "flood": False, "flood_detail": "outside"}


class TestUnansweredPointsAreAskedAgain:
    def _listings(self, monkeypatch, n=3):
        import modules.location_iq as liq
        monkeypatch.setattr(liq, "GOOGLE_API_KEY", "")
        monkeypatch.setattr(liq, "SCRAPE_DELAY_SEC", 0)
        monkeypatch.setattr(liq.time, "sleep", lambda s: None)
        monkeypatch.setattr(liq, "get_unscored_location", lambda: [
            {"id": f"l{i}", "address_raw": f"Miletičova {i}, Bratislava", "energy_class": "B",
             "district": "Ružinov, Bratislava", "lat": 48.15, "lng": 17.13,
             "coords_source": "listing"} for i in range(n)])
        stored = []
        monkeypatch.setattr(liq, "upsert_location", stored.append)
        return liq, stored

    def test_the_step_fails_loudly_and_marks_nothing_checked(self, monkeypatch):
        liq, stored = self._listings(monkeypatch)
        monkeypatch.setattr(liq.risk_data, "assess", _unanswered)
        with pytest.raises(liq.OsmUnreachable, match="didn't answer for 3 of 3"):
            liq.run_location_scoring()
        assert len(stored) == 3                             # written all the same
        assert all(r["risk_checked_at"] is None and r["risk_tried_at"] for r in stored)
        # Unknown noise and construction earn half: 10 + 10, no transit or shops known.
        assert {r["location_score"] for r in stored} == {20}

    def test_a_few_misses_dont_fail_the_step(self, monkeypatch):
        liq, stored = self._listings(monkeypatch, n=3)
        def answered(la, ln, p, market="sk"):
            return {**_unanswered(la, ln, p), "osm_ok": True, "nearest_transit_m": 200.0,
                    "grocery_count": 3, "pharmacy_count": 1, "school_count": 0,
                    "construction": False, "noise": False}
        answers = iter([_unanswered, answered, answered])
        monkeypatch.setattr(liq.risk_data, "assess",
                            lambda la, ln, p, **k: next(answers)(la, ln, p))
        assert liq.run_location_scoring() == 3
        assert [r["risk_checked_at"] is None for r in stored] == [True, False, False]

    def test_a_vague_point_is_final_even_without_answers(self):
        import modules.location_iq as liq
        assert liq._risks_final({"construction": None, "noise": None}, "area")
        assert not liq._risks_final({"construction": None, "noise": False}, "street")

    def test_rows_stamped_unreachable_by_the_old_version_are_asked_again_on_their_point(
            self, full_db, monkeypatch):
        import database as db
        import modules.location_iq as liq
        from tests.conftest import make_listing
        db.upsert_listing(make_listing("a", address_raw="Miletičova 1, Bratislava"))
        c = full_db()
        c.execute("UPDATE listings SET lv_status='PASS'")
        c.execute("INSERT INTO location_scores (listing_id, lat, lng, nearest_transit_m, "
                  "amenity_count, construction_risk, noise_flag, construction_detail, "
                  "noise_detail, geo_precision, risk_checked_at, location_score, "
                  "location_tier) VALUES ('a', 48.151, 17.131, 300, 5, NULL, NULL, "
                  "'OSM unreachable', 'OSM unreachable', 'address', '2026-12-03', 90, 'PRIME')")
        c.commit()
        c.close()
        assert [r["listing_id"] for r in db.get_location_rows_missing_risk()] == ["a"]
        monkeypatch.setattr(liq, "geocode_precise",
                            lambda *a, **k: pytest.fail("geocoded again (maybe paid)"))
        seen = []

        def assess(la, ln, p):
            seen.append((la, ln, p))
            return TestRiskBackfill._risk(noise=True)(la, ln, p)
        monkeypatch.setattr(liq.risk_data, "assess", assess)
        monkeypatch.setattr(liq.time, "sleep", lambda s: None)
        assert liq.run_risk_backfill() == 1
        assert seen == [(48.151, 17.131, "address")]
        c = full_db()
        row = dict(c.execute("SELECT * FROM location_scores").fetchone())
        c.close()
        assert (row["construction_risk"], row["noise_flag"]) == (0, 1)
        assert row["risk_checked_at"] != "2026-12-03" and row["risk_checked_at"]
        assert (row["location_score"], row["location_tier"]) == (70, "POOR")
        assert db.get_location_rows_missing_risk() == []

    def test_the_least_recently_asked_go_first(self, full_db):
        import database as db
        from tests.conftest import make_listing
        for lid in ("a", "b", "c"):
            db.upsert_listing(make_listing(lid, address_raw=f"{lid} 1, Bratislava"))
        c = full_db()
        c.execute("UPDATE listings SET lv_status='PASS'")
        for lid, tried in (("a", "2026-12-03"), ("b", None), ("c", "2026-12-01")):
            c.execute("INSERT INTO location_scores (listing_id, lat, lng, risk_tried_at) "
                      "VALUES (?, 48.15, 17.13, ?)", (lid, tried))
        c.commit()
        c.close()
        assert [r["listing_id"] for r in db.get_location_rows_missing_risk()] == ["b", "c", "a"]

    def test_stored_scores_with_unknown_flags_are_redone(self, full_db):
        import database as db
        import modules.location_iq as liq
        from tests.conftest import make_listing
        for lid in ("unknown", "known"):
            db.upsert_listing(make_listing(lid, address_raw="x"))
        c = full_db()
        c.execute("INSERT INTO location_scores (listing_id, nearest_transit_m, amenity_count, "
                  "construction_risk, noise_flag, location_score, location_tier) VALUES "
                  "('unknown', 300, 5, NULL, NULL, 90, 'PRIME'), "
                  "('known', 300, 5, 0, 0, 90, 'PRIME')")
        c.commit()
        c.close()
        assert db.rescore_unknown_risk_locations(liq.compute_score) == 1
        assert db.rescore_unknown_risk_locations(liq.compute_score) == 0       # done once
        c = full_db()
        rows = {r[0]: (r[1], r[2]) for r in c.execute(
            "SELECT listing_id, location_score, location_tier FROM location_scores")}
        c.close()
        assert rows == {"unknown": (70, "SOLID"), "known": (90, "PRIME")}


def test_the_scheduler_reports_the_step_as_failed(monkeypatch):
    import scheduler
    import modules.location_iq as liq

    def down(**kw):
        raise liq.OsmUnreachable("3 scored, but OpenStreetMap (Overpass) didn't answer")
    monkeypatch.setattr(liq, "run_location_scoring", down)
    steps = []
    scheduler._step(steps, 1, "Location IQ",
                    lambda: (None, f"{liq.run_location_scoring(limit=200)} scored"))
    assert steps[0]["ok"] is False and "didn't answer" in steps[0]["detail"]
