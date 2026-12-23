"""Places, rents, portal copies and re-scoring: a town is judged against its
own okres, a village is not the town its name contains, two flats are not one
because a portal printed only town and postcode, and a score follows its
rent. Nothing here reads the network."""

from datetime import datetime, timedelta, timezone

import pytest

from engine import duplicates as dup
from engine import regional_prices as rp
from engine import regional_prices_cz as rpcz
from engine.financial import match_rent_key
from tests.conftest import make_listing
import tests.test_alerts as ta

db, tg, every_deal_pays = ta.db, ta.tg, ta.every_deal_pays


def _iso(days_ago=0):
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat()


def _cz_key(district):
    return match_rent_key(district, market="cz")


# ── Czech towns and their okres ───────────────────────────────────────────────
@pytest.mark.parametrize("district,okres", [
    ("Litvínov", "Most"), ("Havířov", "Karviná"), ("Třinec", "Frýdek-Místek"),
    ("Otrokovice", "Zlín"), ("Orlová", "Karviná"), ("Kralupy nad Vltavou", "Mělník"),
    ("havirov", "Karviná"), ("Havířov - Šumbark", "Karviná"),
    ("Brandýs nad Labem-Stará Boleslav", "Praha-východ")])
def test_a_czech_town_that_is_no_okres_town_has_a_benchmark(district, okres):
    assert rpcz.okres_for_district(district) == okres
    median, where = rp.median_source(district, market="cz")
    assert median == rpcz.OKRES_MEDIAN[okres] and where == f"okres {okres}"


@pytest.mark.parametrize("district,okres", [
    ("Horní Benešov", "Bruntál"), ("Dolní Benešov", "Opava"), ("Starý Jičín", "Nový Jičín"),
    ("Uhelná Příbram", "Havlíčkův Brod"), ("Výškov", "Louny"),
    ("Vyškov", "Vyškov"), ("Vyskov", "Vyškov"), ("Benešov", "Benešov"),
    ("Benešov u Prahy", "Benešov"), ("Zlín - Malenovice", "Zlín")])
def test_a_longer_name_is_not_the_okres_town_inside_it(district, okres):
    assert rpcz.okres_for_district(district) == okres


@pytest.mark.parametrize("form", [
    "{}, okres {}", "{} (okres {})", "{}, okr. {}", "{} (okr. {})", "{} okres {}"])
def test_a_stated_okres_is_used_and_the_town_keeps_its_own_rent(form):
    for town, okres, key in (("Litvínov - Janov", "Most", "litvínov"),
                             ("Otrokovice", "Zlín", "otrokovice"),
                             ("Litovel", "Olomouc", "litovel"),
                             ("Nová Ves", "Praha-východ", "nová ves"),
                             ("Janov", "Děčín", "janov")):
        district = form.format(town, okres)
        assert rpcz.okres_for_district(district) == okres, district
        assert _cz_key(district) == key, district


def test_a_shared_name_without_its_okres_stays_unresolved():
    for shared in ("Nová Ves", "Janov", "Lhota"):
        assert rpcz.okres_for_district(shared) is None
        assert rp.median_source(shared, market="cz") == (None, "")


def test_a_town_beside_a_big_city_does_not_take_the_citys_rent():
    assert _cz_key("Otrokovice, Zlín") == "otrokovice"
    assert _cz_key("Litovel, Olomouc") == "litovel"
    # A part of the city named first is still the city's.
    assert _cz_key("Malenovice, Zlín") == "zlín"
    assert _cz_key("Nová Ves, Ostrava") == "ostrava"
    assert _cz_key("Praha 7 - Holešovice") == "praha 7"


def test_a_village_in_brno_venkov_is_not_brnos_district_of_that_name():
    assert rpcz.brno_district("Slatina, okres Brno-venkov") is None
    assert rpcz.brno_district("Brno - Slatina") == "Slatina"
    assert rpcz.brno_district("Slatina, okres Brno-město") == "Slatina"


# ── Portal copies ─────────────────────────────────────────────────────────────
def _row(lid, **kw):
    return {"id": lid, "url": f"https://x/{lid}", "market": "cz", "district": "Ostrava",
            "address_raw": "Ostrava 700 30", "size_m2": 62.0, "price_eur": 3_000_000.0,
            "rooms": None, "floor": None, "scraped_at": "2026-09-01", **kw}


@pytest.mark.parametrize("district,address", [
    ("Ostrava", "Ostrava 700 30"), ("Kladno", "Kladno 27201"),
    ("Plzeň 3 - Skvrňany", "Plzeň 3 - Skvrňany"), ("Ústí nad Labem", "Ústí nad Labem 400 01")])
def test_a_town_and_its_postcode_are_no_street(district, address):
    a = _row("a", district=district, address_raw=address)
    b = _row("b", district=district, address_raw=address, size_m2=62.9)
    assert dup._street(a) is None
    # 0.9 m² apart with nothing else to go by: two flats.
    assert not dup.is_same_flat(a, b)


def test_a_bazos_flat_matches_its_copy_that_names_the_street():
    bazos = _row("a")
    other = _row("b", address_raw="Opavská 12, Ostrava")
    assert dup._street(other) == "opavska"
    assert dup.is_same_flat(bazos, other)
    assert not dup.is_same_flat(_row("c", address_raw="Hlavní 3, Ostrava"), other)


@pytest.mark.parametrize("market,a,b", [
    ("cz", "Brno - Líšeň", "Brno - Bystrc"), ("cz", "Ostrava - Poruba", "Zábřeh, Ostrava"),
    ("sk", "Žilina - Vlčince", "Žilina - Solinky"), ("sk", "Ružinov, Bratislava",
                                                     "Vrakuňa, Bratislava"),
    ("cz", "Janov, okres Děčín", "Janov, okres Svitavy")])
def test_two_parts_of_one_city_are_two_flats(market, a, b):
    x = _row("a", market=market, district=a, address_raw=a)
    y = _row("b", market=market, district=b, address_raw=b)
    assert not dup.is_same_flat(x, y)
    # One building put in neighbouring parts by two agencies: the photo says so.
    if "okres" not in a:
        photo = {"primary_image_url": "https://img/1.jpg"}
        assert dup.is_same_flat({**x, **photo}, {**y, **photo})


@pytest.mark.parametrize("market,a,b", [
    ("cz", "Brno - Líšeň", "Brno"), ("cz", "Brno - Líšeň", "Líšeň, Brno"),
    ("sk", "Žilina - Vlčince", "Vlčince, Žilina"), ("sk", "Žilina - Vlčince", "Žilina"),
    ("sk", "Košice - Sídlisko KVP", "KVP, Košice"),
    ("sk", "Bratislava II - Ružinov", "Ružinov, Bratislava"),
    ("cz", "Litvínov - Janov, okres Most", "Litvínov")])
def test_an_unnamed_or_differently_written_part_is_compatible(market, a, b):
    assert dup.is_same_flat(_row("a", market=market, district=a, address_raw=a),
                            _row("b", market=market, district=b, address_raw=b))


def test_two_villages_stored_under_their_okres_town_are_two_flats():
    def sk(lid, address):
        return _row(lid, market="sk", district="Nitra", address_raw=address)
    assert not dup.is_same_flat(sk("a", "Lehota, okres Nitra"), sk("b", "Čakajovce, okres Nitra"))
    assert dup.is_same_flat(sk("a", "Lehota, okres Nitra"), sk("b", "Nitra"))


def test_a_followed_copy_is_the_one_shown():
    rows = [{"id": "star", "dup_group": "cheap", "price_eur": 101_000, "lv_status": "PENDING"},
            {"id": "cheap", "dup_group": "cheap", "price_eur": 100_000, "lv_status": "PENDING"}]
    assert [r["id"] for r in dup.one_per_flat(rows)] == ["cheap"]
    assert [r["id"] for r in dup.one_per_flat(rows, followed={"star"})] == ["star"]
    # A verified title deed still comes first.
    rows[1]["lv_status"] = "PASS"
    assert [r["id"] for r in dup.one_per_flat(rows, followed={"star"})] == ["cheap"]


def test_the_dashboard_shows_the_starred_copy(full_db, monkeypatch):
    from streamlit.testing.v1 import AppTest
    import database
    from tests import test_app_smoke as smoke
    for lid, price in (("star", 101_000.0), ("cheap", 100_000.0)):
        database.upsert_listing(make_listing(lid, price_eur=price, scraped_at=_iso(3),
                                             last_seen_at=_iso()))
    assert database.mark_duplicates() == 2
    database.set_starred("star", True)
    seen = []
    real = dup.one_per_flat
    monkeypatch.setattr(dup, "one_per_flat",
                        lambda rows, *a, **k: seen.append(real(rows, *a, **k)) or seen[-1])
    at = AppTest.from_file(smoke.APP, default_timeout=60).run()
    assert not at.exception
    assert [r["id"] for r in seen[-1]] == ["star"]
