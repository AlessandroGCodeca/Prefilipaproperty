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


# ── Slovak villages and the towns inside their names ─────────────────────────
@pytest.mark.parametrize("district,kraj", [
    ("Borský Svätý Jur", "TT"), ("Slovenské Nové Mesto", "KE"), ("Slanské Nové Mesto", "KE"),
    ("Trnavá Hora", "BB"), ("Martinček", "ZA"), ("Trnava pri Laborci", "KE"),
    ("Modra nad Cirochou", "PO"), ("Mníšek nad Popradom", "PO")])
def test_a_village_is_not_the_town_its_name_contains(district, kraj):
    assert rp.median_source(district)[0] == rp.REGIONAL_MEDIAN_PRICE_PER_M2[kraj]
    assert match_rent_key(district) == rp.KRAJ_NAMES[kraj].lower()


@pytest.mark.parametrize("district,key", [
    ("Trnava", "trnava"), ("Trnava - Prednádražie", "trnava"), ("Svätý Jur", "bratislavský kraj"),
    ("Bánovce nad Bebravou", "bánovce"), ("Nové Mesto nad Váhom", "nové mesto nad váhom"),
    ("Nové Mesto, Bratislava", "nové mesto"), ("Turčianske Jaseno", "turčianske"),
    ("Zvolenská Slatina", "zvolenská"), ("Trnavá Hora, Trnava", "trnava"),
    ("Žiar", "žiar nad hronom"), ("Martin - Priekopa", "martin")])
def test_the_towns_themselves_keep_their_rent(district, key):
    assert match_rent_key(district) == key


@pytest.mark.parametrize("district,okres", [
    ("Šaštín-Stráže", "Senica"), ("Hodruša-Hámre", "Žarnovica"), ("Cabaj-Čápor", "Nitra"),
    ("Výčapy-Opatovce", "Nitra"), ("Chocholná-Velčice", "Trenčín"),
    ("Nedožery-Brezany", "Prievidza"), ("Šaštín - Stráže", "Senica")])
def test_a_name_with_a_hyphen_finds_its_okres(district, okres):
    found = rp.municipality_okres(district)
    assert found and found[0] == okres
    assert rp.median_source(district)[0] == rp.REGIONAL_MEDIAN_PRICE_PER_M2[found[1]]


def test_names_that_differ_only_in_diacritics_are_told_apart():
    assert rp.municipality_okres("Lazany")[0] == "Prievidza"
    assert rp.municipality_okres("Lažany")[0] == "Prešov"
    # Without diacritics it could be Sklabiná (Veľký Krtíš) or Sklabiňa (Martin).
    assert rp.municipality_okres("Sklabina") is None


@pytest.mark.parametrize("district", [
    "Košice - okolie", "Košice – okolie", "Valaliky, okres Košice - okolie", "Košice-okolie",
    "kosice okolie"])
def test_kosice_okolie_is_not_the_city(district):
    assert match_rent_key(district) == "košice-okolie"


def test_a_detail_page_does_not_put_nove_mesto_villages_in_bratislava():
    from scraper.nehnutelnosti import _detail_district
    assert _detail_district("Slovenské Nové Mesto") == "Slovenské Nové Mesto"
    assert _detail_district("Slanské Nové Mesto") == "Slanské Nové Mesto"
    assert _detail_district("Nové Mesto, Bratislava") == "Nové Mesto, Bratislava"


# ── A score follows its rent ──────────────────────────────────────────────────
def _score(lid):
    import database
    conn = database.get_conn()
    try:
        r = conn.execute("SELECT estimated_rent_eur, rent_key FROM cashflow_scores "
                         "WHERE listing_id = ?", (lid,)).fetchone()
    finally:
        conn.close()
    return dict(r) if r else None


def _rentals(n, rate, *, district="Žilina", rooms=2, market="sk", tag="r"):
    import database
    from engine.rent_comps import rebuild_rent_comps
    from engine.rent_comps_cz import rebuild_rent_comps as rebuild_cz
    for i in range(n):
        database.upsert_rental({
            "id": f"{tag}{i}", "source": "t", "url": f"https://x/{tag}/{i}", "title": "byt",
            "rent_eur": rate * 50.0, "size_m2": 50.0, "rooms": rooms, "district": district,
            "rent_key": match_rent_key(district, market=market), "energies_included": 0,
            "furnished": "unfurnished", "scraped_at": _iso(), "last_seen_at": _iso(),
            "market": market, "currency": "CZK" if market == "cz" else "EUR"})
    (rebuild_cz if market == "cz" else rebuild_rent_comps)()


@pytest.mark.parametrize("market,district,rate,price", [
    ("sk", "Žilina", 10.0, 100_000.0), ("cz", "Kladno", 300.0, 3_500_000.0)])
def test_a_rent_that_drifts_slowly_reaches_a_scored_listing(full_db, market, district, rate,
                                                            price):
    import database
    from engine.financial import get_rent_estimate
    from engine.rent_comps import load_live_rates
    from modules.cashflow_runner import run_scoring
    _rentals(20, rate, district=district, market=market)
    database.upsert_listing(make_listing("a", district=district, address_raw=district,
                                         market=market, price_eur=price))
    run_scoring(market=market)
    before = _score("a")["estimated_rent_eur"]
    for step in range(1, 9):                       # each under the 2 % threshold
        _rentals(20, rate * 1.015 ** step, district=district, market=market)
        run_scoring(market=market)
    now = get_rent_estimate(district, 55.0, rooms=2, market=market,
                            rates=load_live_rates(market=market))
    assert now > before * 1.05
    assert _score("a")["estimated_rent_eur"] == pytest.approx(now, rel=0.02)


def test_a_flat_types_first_own_rate_reaches_a_scored_listing(full_db):
    import database
    from engine.financial import get_rent_estimate
    from engine.rent_comps import load_live_rates
    from modules.cashflow_runner import run_scoring
    from config import RENT_COMP_ASKING_HAIRCUT as cut, RENT_COMP_PRIOR_WEIGHT as k
    # Two-room flats at 13: the district's live rate, × 1.15 for one room.
    _rentals(60, 13.0, tag="two")
    database.upsert_listing(make_listing("a", rooms=1, size_m2=35.0))
    run_scoring()
    # Six one-room comps whose blended rate is the plain baseline, 10: "the
    # same" as the rate the rebuild took for the one before.
    ask = (10.0 * (6 + k) - k * 11.5) / (6 * cut)
    _rentals(6, ask, rooms=1, tag="one")
    assert load_live_rates()["žilina#r1"] == pytest.approx(10.0, rel=0.02)
    run_scoring()
    now = get_rent_estimate("Žilina", 35.0, rooms=1, rates=load_live_rates())
    assert _score("a")["estimated_rent_eur"] == pytest.approx(now, rel=0.02)


def test_scoring_twice_does_not_redo_a_current_score(full_db):
    import database
    from modules.cashflow_runner import run_scoring
    _rentals(20, 10.0)
    database.upsert_listing(make_listing("a", has_parking=1))
    assert run_scoring() == 1 and run_scoring() == 0


@pytest.mark.parametrize("old,new,key", [
    ("Košice", "Košice I", "košice i"), ("Levice", "Komárno", "komárno")])
def test_a_corrected_district_is_scored_again(full_db, old, new, key):
    import database
    from engine.financial import get_rent_estimate
    from modules.cashflow_runner import run_scoring
    database.upsert_listing(make_listing("a", district=old, address_raw=old))
    run_scoring()
    database.upsert_listing(make_listing("a", district=new, address_raw=new))
    assert _score("a") is None                     # dropped when it was saved
    run_scoring()
    assert _score("a") == {"estimated_rent_eur": get_rent_estimate(new, 55.0, rooms=2),
                           "rent_key": key}
    # The same place written another way keeps its score.
    database.upsert_listing(make_listing("a", district=new.upper(), address_raw=new))
    assert _score("a") is not None


def test_a_score_already_stored_with_another_places_rent_is_redone(full_db):
    import database
    from modules.cashflow_runner import run_scoring
    database.upsert_listing(make_listing("a", district="Košice", address_raw="Košice"))
    run_scoring()
    conn = database.get_conn()
    conn.execute("UPDATE listings SET district = 'Košice I'")
    conn.commit()
    conn.close()
    run_scoring()
    assert _score("a")["rent_key"] == "košice i"


# ── Flats abroad ──────────────────────────────────────────────────────────────
def test_only_a_country_named_as_its_own_part_is_abroad():
    assert rp.place_abroad("Nesebar, Bulharsko") and rp.place_abroad("", "Hurghada (Egypt)")
    assert rp.place_abroad("Španielsko") and rp.place_abroad("Alicante - Španělsko")
    for home in ("Černá Hora", "Rakúsy", "Polská 4, Praha 2", "Žilina", "", None):
        assert not rp.place_abroad(home)


def test_a_flat_abroad_is_neither_scored_nor_waiting(full_db):
    import database
    from modules.cashflow_runner import run_scoring, waiting_for_rent
    database.upsert_listing(make_listing("bg", market="cz", currency="CZK", price_eur=2e6,
                                         district="Bulharsko", address_raw="Nesebar, Bulharsko"))
    database.upsert_listing(make_listing("nv", market="cz", currency="CZK", price_eur=2e6,
                                         district="Nová Ves", address_raw="Nová Ves"))
    database.upsert_listing(make_listing("es", district="Alicante",
                                         address_raw="Alicante, Španielsko"))
    assert waiting_for_rent("cz") == {"nová ves": 1}
    assert run_scoring() == 0
    assert _score("es") is None                    # not at Slovakia's default rent


def test_a_score_a_flat_abroad_already_has_is_dropped(full_db):
    import database
    from modules.cashflow_runner import run_scoring
    database.upsert_listing(make_listing("es", district="Alicante", address_raw="Alicante"))
    assert run_scoring() == 1
    conn = database.get_conn()
    conn.execute("UPDATE listings SET address_raw = 'Alicante, Španielsko'")
    conn.commit()
    conn.close()
    assert run_scoring() == 0 and _score("es") is None


# ── No "days to let" from ads that were only pushed down the results ─────────
def test_the_rent_comps_claim_no_days_to_let(full_db):
    import database
    from engine.rent_comps import rebuild_rent_comps, rooms_table, type_note
    # Seen on one day, then pushed off the pages the scraper reads.
    for i, (first, last) in enumerate([(30, 0)] + [(20, 19)] * 4 + [(2, 0)] * 4):
        database.upsert_rental({
            "id": f"r{i}", "source": "bazos", "url": f"https://x/{i}", "title": "byt",
            "rent_eur": 500.0, "size_m2": 50.0, "rooms": 2, "district": "Žilina",
            "rent_key": "žilina", "energies_included": 0, "furnished": "unfurnished",
            "scraped_at": _iso(first), "last_seen_at": _iso(last)})
    rebuild_rent_comps()
    rows = rooms_table()
    assert rows and all("Days to let" not in r for r in rows)
    note = type_note("Žilina", 2, rows)
    assert "rental comps" in note and "days" not in note


# ── Telegram: one flat, whichever portals list it ────────────────────────────
def _flat(database, lid, price, *, scraped=5, **over):
    from modules.cashflow_runner import run_scoring
    database.upsert_listing(make_listing(lid, price_eur=price, scraped_at=_iso(scraped),
                                         last_seen_at=_iso(), **over))
    database.set_lv_status(lid, "UNVERIFIED", "", "no flat LV yet")
    run_scoring()
    database.mark_duplicates()


def test_a_flat_is_announced_once_however_its_copies_change(db, tg, every_deal_pays):
    from modules import alerts
    alerts.run()                                    # the first run's baseline
    _flat(db, "a", 100_000.0)
    assert alerts.run().startswith("sent: 1 deal")
    _flat(db, "b", 100_000.0, scraped=1)            # a second portal: grouped now
    assert alerts.run() == "nothing new"
    _flat(db, "c", 99_000.0, scraped=0)             # a cheaper copy: the new primary
    assert {l["dup_group"] for l in db.get_all_active()} == {"c"}
    assert alerts.run() == "nothing new"
    db.deactivate_listings(["https://example.sk/a", "https://example.sk/b"])
    db.mark_duplicates()                            # only the late copy is left
    assert alerts.run() == "nothing new"


def test_a_flat_told_under_an_older_versions_key_is_still_told(db, tg, every_deal_pays):
    from modules import alerts
    _flat(db, "a", 100_000.0)
    _flat(db, "b", 99_000.0)
    # What the app recorded while "a" was the primary, before copies counted.
    alerts._mark_sent([("deal", "__baseline__"), ("deal", "group:a"), ("deal-green", "group:a")])
    assert alerts.run() == "nothing new"
    assert all(alerts.is_told(l, alerts._sent("deal")) for l in alerts.qualifying_deals())


def test_a_cut_on_a_told_flat_is_a_cut_not_a_new_deal(db, tg, every_deal_pays):
    from modules import alerts
    alerts.run()
    _flat(db, "a", 100_000.0)
    alerts.run()
    _flat(db, "b", 100_000.0, scraped=0)
    _flat(db, "a", 98_000.0)                        # the cut makes "a" the cheapest
    assert alerts.run() == "sent: 0 deal(s), 0 now GREEN, 1 cut again, 0 gone, 0 tracked " \
                           "cut(s), 0 issue(s)"
    assert alerts.run() == "nothing new"


def test_another_flat_is_still_new(db, tg, every_deal_pays):
    from modules import alerts
    alerts.run()
    _flat(db, "a", 100_000.0)
    alerts.run()
    _flat(db, "z", 80_000.0, size_m2=48.0)
    assert alerts.run().startswith("sent: 1 deal")


def test_a_followed_flat_is_gone_only_when_no_portal_lists_it(db, tg):
    from modules import alerts
    for lid in ("a", "b", "old"):
        size = 80.0 if lid == "old" else 55.0
        db.upsert_listing(make_listing(lid, price_eur=250_000.0, size_m2=size,
                                       scraped_at=_iso(9), last_seen_at=_iso()))
    db.set_starred("a", True)
    db.set_starred("old", True)
    db.deactivate_listings(["https://example.sk/old"])
    alerts.run()                                    # baseline: "old" is noted
    db.deactivate_listings(["https://example.sk/a"])
    assert alerts.gone_news() == []                 # "b" still offers it
    db.deactivate_listings(["https://example.sk/b"])
    assert [g["id"] for g in alerts.gone_news()] == ["a"]
