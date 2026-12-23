"""Czech scrapers, the ScraperAPI route, the property-tax updates and the tax
year: a flat abroad, a stated okres, an outage taken for a refusal, a year
that turns while the app runs."""

import json
import socket
from datetime import date, datetime, timedelta, timezone

import pytest
import requests

import config
import markets
import scraper._http as http
from engine import property_tax_cz as ptc
from engine import property_tax_sk as tax
from engine import regional_prices_cz as rpcz
from modules import tax_rates as tr
from modules import tax_rates_cz as trc
from scraper import bazos_cz, bezrealitky, cz_common, idnes, rentals_cz, sreality
from scraper import property_tax_rates as scr
from scraper import tax_coefficients_cz as cz
from tests.conftest import make_listing
from tests.test_cz_scrapers import (ADVERT, B, H, FakeResponse, _bazos_card, _card, _next_data,
                                    _offline, _rows, robots)  # noqa: F401
from tests.test_tax_coefficients_cz import FakeSources

KEY = "k3y-s3cr3t-0123456789"
YEAR = tax.TABLE_YEAR


# ── iDNES: the okres a card states ────────────────────────────────────────────
@pytest.mark.parametrize("info, district, okres", [
    ("Černokostelecká, Říčany, okres Praha-východ", "Říčany, okres Praha-východ", "Praha-východ"),
    ("Havířov, okres Karviná", "Havířov, okres Karviná", "Karviná"),
    ("Písek, okres Hradec Králové", "Písek, okres Hradec Králové", "Hradec Králové"),
    ("Kladno, okres Chrudim", "Kladno, okres Chrudim", "Chrudim"),
    ("Ostrava - Poruba, okres Ostrava-město", "Ostrava - Poruba", "Ostrava-město"),
    ("Písek, okres Písek", "Písek", "Písek"),
    ("Bory, Plzeň 3 - Bory, okres Plzeň-město", "Plzeň 3 - Bory", "Plzeň-město"),
    ("Horní Benešov, okres Bruntál", "Horní Benešov, okres Bruntál", "Bruntál"),
    ("Jičíněves, okres Jičín", "Jičíněves, okres Jičín", "Jičín"),
    ("Univerzitní, Praha 10 - Malešice", "Praha 10 - Malešice", "Hlavní město Praha"),
])
def test_idnes_keeps_the_okres_a_card_states(info, district, okres):
    assert idnes.split_place(info) == (district, info)
    assert rpcz.okres_for_district(district) == okres


def test_stored_idnes_rows_get_their_okres_back(full_db):
    import database as db
    rows = (("old", "Říčany", "Lipová, Říčany, okres Praha-východ"),
            ("mine", "Praha 10", "Lipová, Říčany, okres Praha-východ"),      # corrected by hand
            ("same", "Písek", "Písek, okres Písek"))
    for lid, district, address in rows:
        db.upsert_listing(make_listing(lid, source="idnes", market="cz", district=district,
                                       address_raw=address, price_eur=5e6))
        db.set_lv_status(lid, "PASS", "", "clean")
    from modules.cashflow_runner import run_scoring
    run_scoring(market="cz")

    def scored():
        conn = full_db()
        try:
            return {r[0] for r in conn.execute("SELECT listing_id FROM cashflow_scores")}
        finally:
            conn.close()
    before = scored()
    assert idnes.restore_okres() == 1
    assert {r["id"]: r["district"] for r in _rows(full_db, "idnes")} == {
        "old": "Říčany, okres Praha-východ", "mine": "Praha 10", "same": "Písek"}
    assert scored() == before - {"old"}
    assert idnes.restore_okres() == 0


# ── A flat abroad ─────────────────────────────────────────────────────────────
@pytest.mark.parametrize("title", [
    "Prodej apartmánu 2+kk 62 m2 Bulharsko, Slunečné pobřeží", "Byt 2+kk v Egyptě u moře",
    "Apartmán 1+kk Hurghada", "Byt 3+kk na Slovensku", "Prodej bytu Španělsko - Torrevieja",
    "Byt 2+kk Budva, Černá Hora", "Prodám byt 2+1 Bratislava, Slovensko"])
def test_a_title_that_names_another_country(title):
    assert cz_common.is_abroad(title)


@pytest.mark.parametrize("title", [
    "Prodej bytu 2+1, ulice Bulharská, Praha 10", "Byt 3+1 Španělská, Praha 2",
    "Byt 2+kk Italská", "Prodej bytu 2+kk České Švýcarsko, Krásná Lípa",
    "Byt v Českém Švýcarsku", "Byt 2+1 Mikulov, 5 km do Rakouska", "Byt 1+1 u hranic s Polskem",
    "Byt 2+1 s výhledem na Slovensko", "Byt 2+kk, kuchyně z Itálie", "Prodej bytu 3+1 Černá Hora",
    "Prodej bytu 2+1 Srbsko, okres Beroun", "Byt 2+1, 3 km Rakousko", "Byt hranice Polsko"])
def test_a_czech_title_that_only_mentions_one(title):
    assert not cz_common.is_abroad(title)


def test_no_czech_municipality_reads_as_abroad():
    names = {m[0] for m in ptc._DATA["municipalities"]}
    assert len(names) > 5_000
    assert [n for n in names if cz_common.is_abroad(f"Prodej bytu 2+kk {n}", n)] == []


def test_bazos_leaves_out_a_flat_abroad():
    page = ("<html>" + _bazos_card(1, "Prodej apartmánu 2+kk 62 m2 Bulharsko, Slunečné pobřeží",
                                   "1 950 000 Kč", "Ostrava<br>702 00")
            + _bazos_card(2, "Prodej bytu 2+kk 62 m2 Bulharská", "2 950 000 Kč",
                          "Ostrava<br>702 00") + "</html>")
    assert [r["title"] for r in bazos_cz.parse_page(page)] == ["Prodej bytu 2+kk 62 m2 Bulharská"]


def test_idnes_leaves_out_a_flat_abroad():
    html = (_card(H, "prodej bytu 2+kk 54 m²", "Nesebar, Bulharsko", "95 000 EUR")
            + _card("a" * 24, "prodej bytu 2+kk 54 m²", "Kyrenia, Kypr", "3 000 000 Kč")
            + _card("b" * 24, "prodej bytu 2+kk 54 m²", "Bulharská, Praha 10", "6 480 000 Kč"))
    assert [r["district"] for r in idnes.parse_search(html)] == ["Praha 10"]


def test_sreality_and_the_rentals_leave_one_out_too():
    item = {"hash_id": 7, "advert_name": "Prodej bytu 2+kk 54 m²", "price_czk": 3_000_000,
            "locality": {"city": "Hurghada", "district": "Egypt"}}
    assert sreality.listing_from_estate(item) is None
    ad = ("bazos_cz", "https://x.cz/1", "Pronájem bytu 2+kk 50 m2 Španělsko", "Hezký byt.")
    assert rentals_cz.build_rental(*ad, location="Ostrava 702 00", rent=15_000) is None
    ad = (*ad[:2], "Pronájem bytu 2+kk 50 m2", "Hezký byt.")
    assert rentals_cz.build_rental(*ad, location="Ostrava 702 00", rent=15_000)


@pytest.mark.parametrize("over, kept", [
    ({"city": "Burgas", "cityDistrict": "", "gps": {"lat": 42.5, "lng": 27.47}}, False),
    ({"city": "Alicante", "cityDistrict": "", "gps": {"lat": 38.3, "lng": -0.5}}, False),
    ({"city": "Limassol", "cityDistrict": "", "gps": None, "address": "Limassol, Kypr"}, False),
    ({"gps": {"lat": 0, "lng": 0}}, True),
    ({"gps": {"lat": 16.607, "lng": 49.195}}, True),          # swapped
    ({"gps": {"lat": 42.66, "lng": 27.71}}, True),            # a Czech town, a wrong pin
])
def test_bezrealitky_tells_a_flat_abroad(over, kept):
    rec = bezrealitky.listing_from_advert({**ADVERT, **over}, B + "1000002-nabidka-prodej-bytu-x")
    assert bool(rec) is kept


def test_bezrealitky_retires_one_and_keeps_it_retired(monkeypatch, robots, full_db):  # noqa: F811
    import database as db
    robots("https://www.bezrealitky.cz", "User-agent: *\nDisallow: /search*\n")
    good, bad = B + ADVERT["uri"], B + "1000009-nabidka-prodej-bytu-x"
    advert = {**ADVERT, "id": "1000009", "city": "Burgas", "cityDistrict": "",
              "gps": {"lat": 42.66, "lng": 27.71}}
    db.upsert_listing(make_listing("old", source="bezrealitky", market="cz", url=bad,
                                   district="Varna", address_raw="Varna"))
    pages = {bezrealitky.SITEMAP_INDEX: FakeResponse(
                 text=f"<urlset><url><loc>{good}</loc></url><url><loc>{bad}</loc></url></urlset>"),
             good: FakeResponse(text=_next_data(ADVERT)), bad: FakeResponse(text=_next_data(advert))}
    _offline(monkeypatch, bezrealitky, pages)

    def active():
        return {r["url"]: r["is_active"] for r in _rows(full_db, "bezrealitky")}
    bezrealitky.run(max_pages=1)
    assert active() == {good: 1, bad: 0}
    pages[bad] = FakeResponse(503, "busy")              # not read this time
    bezrealitky.run(max_pages=1)
    assert active() == {good: 1, bad: 0}
    pages[bad] = FakeResponse(text=_next_data({**ADVERT, "id": "1000009"}))
    bezrealitky.run(max_pages=1)                        # a Czech flat for sale after all
    assert active() == {good: 1, bad: 1}


def test_a_page_with_another_advert_retires_nothing(monkeypatch, robots, full_db):  # noqa: F811
    import database as db
    robots("https://www.bezrealitky.cz", "User-agent: *\nDisallow: /search*\n")
    url = B + ADVERT["uri"]
    db.upsert_listing(make_listing("x", source="bezrealitky", market="cz", url=url,
                                   district="Brno", address_raw="Brno"))
    _offline(monkeypatch, bezrealitky, {
        bezrealitky.SITEMAP_INDEX: FakeResponse(text=f"<urlset><url><loc>{url}</loc></url></urlset>"),
        url: FakeResponse(text=_next_data({**ADVERT, "id": "5", "offerType": "PRONAJEM"}))})
    bezrealitky.run(max_pages=1)
    assert _rows(full_db, "bezrealitky")[0]["is_active"] == 1


def test_stored_flats_abroad_are_retired(full_db):
    import database as db
    for lid, src, title, district in (
            ("a", "bazos_cz", "Apartmán 2+kk Bulharsko, Nesebar", "Ostrava"),
            ("b", "bazos_cz", "Prodej bytu 2+kk", "Ostrava"),
            ("c", "idnes", "prodej bytu 2+kk", "Bulharsko")):
        db.upsert_listing(make_listing(lid, source=src, market="cz", title=title, district=district,
                                       address_raw=district, price_eur=3e6))
    cz_common.cleanup("bazos_cz")
    cz_common.cleanup("idnes")
    assert {r["id"]: r["is_active"] for s in ("bazos_cz", "idnes")
            for r in _rows(full_db, s)} == {"a": 0, "b": 1, "c": 0}


# ── The ScraperAPI route ──────────────────────────────────────────────────────
def _response(url, body=b"<html><a href='vzn.pdf'>VZN</a></html>", **headers):
    r = requests.Response()
    r.status_code, r.url, r._content, r.reason = 200, url, body, "OK"
    r.headers.update({"content-type": "text/html", **headers})
    return r


def _dns_error():
    from urllib3.exceptions import MaxRetryError, NameResolutionError
    cause = NameResolutionError("x.sk", None, socket.gaierror(-3, "Temporary failure"))
    return requests.ConnectionError(MaxRetryError(None, "/", cause))


@pytest.fixture
def web(monkeypatch):
    """Direct reads give `web["direct"]`, ScraperAPI's `web["proxy"]` — a
    response or an error."""
    monkeypatch.setattr(http, "_proxied", {})
    monkeypatch.setattr(http, "SCRAPER_API_KEY", KEY)
    monkeypatch.setattr(config, "SCRAPER_API_KEY", KEY)
    monkeypatch.setattr(http, "SCRAPER_API_MODE", "fallback")
    monkeypatch.setattr(http.time, "sleep", lambda s: None)
    state = {"direct": None, "proxy": None, "asked": [], "sent": {}}

    def get(self, url, **kw):
        state["asked"].append(url)
        state["sent"] = dict(self.headers)
        via = url.startswith(http.SCRAPER_API_BASE)
        got = state["proxy" if via else "direct"]
        if isinstance(got, Exception):
            raise got
        if got is None:
            got = _response(url)
        if via:                             # as requests leaves it on the answer
            got.url = url
        return got
    monkeypatch.setattr(requests.Session, "get", get)
    return state


@pytest.mark.parametrize("error", [
    _dns_error(), requests.ConnectionError(OSError(101, "Network is unreachable")),
    requests.ConnectionError(OSError(10051, "A socket operation was attempted"))])
def test_no_network_here_is_not_the_site_refusing(web, error):
    import errno
    if error.args[0].args[0] == 101:
        error.args[0].errno = errno.ENETUNREACH
    web["direct"] = error
    with pytest.raises(requests.ConnectionError):
        http.get("https://x.sk/1")
    assert web["asked"] == ["https://x.sk/1"] and not http.is_proxied("https://x.sk/")
    http.make_session("https://x.sk/")
    assert not http.is_proxied("https://x.sk/")


def test_a_dropped_connection_is_remembered_only_if_scraperapi_got_through(web):
    web["direct"] = requests.ConnectionError("Connection reset by peer")
    web["proxy"] = requests.ConnectionError("Connection reset by peer")
    with pytest.raises(requests.ConnectionError):
        http.get("https://x.sk/1")
    assert not http.is_proxied("https://x.sk/")
    web["proxy"] = None
    assert http.get("https://x.sk/1").status_code == 200
    assert http.is_proxied("https://x.sk/")


def test_the_route_is_timed_by_the_wall_clock(web, monkeypatch):
    # monotonic() stands still while the computer sleeps.
    monkeypatch.setattr(http.time, "monotonic", lambda: 5.0)
    now = [1_000_000.0]
    monkeypatch.setattr(http.time, "time", lambda: now[0])
    http._remember_blocked("https://x.sk/", "HTTP 403")
    now[0] += http.ROUTE_TTL_S + 1
    assert not http.is_proxied("https://x.sk/")


def test_a_proxied_page_keeps_its_own_address(web):
    web["direct"] = requests.ConnectionError("Connection reset by peer")
    doc = scr.fetch("https://mesto.sk/dane/")
    assert any(KEY in u for u in web["asked"])
    assert doc.url == "https://mesto.sk/dane/"
    assert [u for _, u, _ in scr._links(doc, "mesto.sk", about_tax=True)] == [
        "https://mesto.sk/dane/vzn.pdf"]
    web["proxy"] = _response("", **{"Sa-Final-Url": "https://www.mesto.sk/nove/"})
    assert http.get("https://mesto.sk/dane/").url == "https://www.mesto.sk/nove/"
    web["proxy"] = _response("", **{"Sa-Final-Url": f"{http.SCRAPER_API_BASE}/?api_key={KEY}"})
    assert http.get("https://mesto.sk/dane/").url == "https://mesto.sk/dane/"


def test_brotli_is_not_asked_for_with_a_key_either(web):
    scr._get("https://bratislava.sk/")
    assert web["asked"] == ["https://bratislava.sk/"]
    assert "br" not in web["sent"]["Accept-Encoding"]


def test_a_key_stored_with_a_source_is_taken_out(full_db, monkeypatch):
    keyed = f"{http.SCRAPER_API_BASE}/?api_key={KEY}&url=https%3A%2F%2Fmesto.sk%2Fvzn%3Fid%3D%221%22"
    page = 'https://mesto.sk/vzn?id="1"'
    monkeypatch.setattr(tr, "_scrubbed", set())
    conn = full_db()
    conn.execute("INSERT INTO property_tax_rates (town, name, tax_year, rate, source_url, document,"
                 " excerpt, origin, saved_at) VALUES ('mesto','Mesto',2026,1,?,'d','e','scraped','x')",
                 (keyed,))
    conn.execute("INSERT INTO property_tax_checks (town, name, status, message, source_url, detail,"
                 " checked_at) VALUES ('mesto','Mesto','new','m',?,?,'2026-12-01')",
                 (keyed, json.dumps({"upcoming": {"url": keyed}, "visited": [["https://a.sk", "x"]]})))
    conn.commit()
    conn.close()
    conn = tr._conn()
    try:
        assert conn.execute("SELECT source_url FROM property_tax_rates").fetchone()[0] == page
        r = conn.execute("SELECT source_url, detail FROM property_tax_checks").fetchone()
        assert r[0] == page
        assert json.loads(r[1]) == {"upcoming": {"url": page}, "visited": [["https://a.sk", "x"]]}
    finally:
        conn.close()


# ── 🏛️ UPDATE TAX RATES with no connection (Slovakia) ─────────────────────────
@pytest.fixture
def sk(full_db, monkeypatch):
    """The button with `names` as its towns, each read as sk["sites"] says:
    an outcome's blocked text, or a rate."""
    state = {"sites": {}, "online": True}
    monkeypatch.setattr(tax, "_stored", None)
    monkeypatch.setattr(tr, "refresh_municipalities", lambda *a, **k: 0)
    monkeypatch.setattr(scr, "online", lambda: state["online"], raising=False)
    monkeypatch.setattr(scr, "TOWNS", {})
    monkeypatch.setattr(tr, "towns", lambda *a: {
        n: scr.Town(n, (f"https://{i}.sk",)) for i, n in enumerate(state["sites"])})

    def check(town, year, **kw):
        site = state["sites"][town.name]
        res = scr.TownResult(town.name, fetched=1)
        if isinstance(site, str):
            res.blocked = site
        else:
            res.readings = [scr.Reading(rates=[site], url="https://x.sk/v.pdf", title="VZN",
                                        tax_year=2026, dated=True, kind="ordinance", excerpt="e")]
            res.current, res.upcoming, res.conflict = scr.pick(res.readings, year)
        return res
    monkeypatch.setattr(scr, "check_town", check)

    def checks():
        conn = full_db()
        try:
            return {r["name"]: dict(r) for r in conn.execute("SELECT * FROM property_tax_checks")}
        finally:
            conn.close()
    state["checks"] = checks
    return state


REFUSED = "the site refused or reset the connection"


def test_offline_the_button_changes_nothing(sk):
    sk["sites"] = {f"Obec {i}": 0.5 for i in range(60)}
    assert tr.update(year=YEAR)["counts"] == {"new": 60}
    before = sk["checks"]()
    sk["sites"] = dict.fromkeys(sk["sites"], REFUSED)
    sk["online"] = False
    s = tr.update(year=YEAR, full=True)
    assert sk["checks"]() == before
    assert s["offline"] and s["outcomes"] == [] and s["left"] == 60
    assert "no internet connection" in tr.summary_text(s)
    s = tr.update(year=YEAR, only=["Obec 1"])           # one town, the same
    assert s["offline"] and sk["checks"]() == before


def test_a_dead_site_is_recorded_and_tried_again_the_next_day(sk, full_db):
    sk["sites"] = {"Obec A": 0.5, "Obec B": REFUSED,
                   "Obec C": "the site answered 403 (Access Forbidden)"}
    s = tr.update(year=YEAR)
    assert s["counts"] == {"new": 1, "blocked": 2} and not s.get("offline")

    def due_after(days):
        then = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        conn = full_db()
        conn.execute("UPDATE property_tax_checks SET checked_at=?", (then,))
        conn.commit()
        conn.close()
        return {o.town for o in tr.update(year=YEAR)["outcomes"]}
    assert due_after(0) == set()
    assert due_after(2) == {"Obec B"}
    assert due_after(31) == {"Obec A", "Obec B", "Obec C"}


def test_a_connection_lost_part_way_stops_the_run(sk, monkeypatch):
    monkeypatch.setattr(tr, "WORKERS", 1)               # one at a time: Obec A answers first
    sk["sites"] = {"Obec A": 0.5, **{f"Obec {i}": REFUSED for i in range(100)}}
    sk["online"] = False
    s = tr.update(year=YEAR)
    assert s["counts"] == {"new": 1} and s["left"] == 100 and s["offline"]
    assert set(sk["checks"]()) == {"Obec A"}
    assert "lost part-way" in tr.summary_text(s)


def test_a_refusal_leaves_a_review_to_accept(sk):
    sk["sites"] = {"Pezinok": 0.6}                       # the table charges 1.00
    tr.update(year=YEAR)
    assert sk["checks"]()["Pezinok"]["status"] == "review"
    sk["sites"] = {"Pezinok": "the site answered 403 (Access Forbidden)"}
    for _ in range(2):
        tr.update(year=YEAR, only=["Pezinok"])
    row = sk["checks"]()["Pezinok"]
    assert row["status"] == "review" and row["message"].count("Last try") == 1
    assert "0.60" in row["message"] and "403" in row["message"]
    assert tr.accept("Pezinok") is None
    assert tax.rate_source("Pezinok", YEAR)[0] == 0.6


def test_a_town_that_answers_at_all_is_not_unreached():
    def fetcher(url, session=None):
        raise scr.Blocked("the site answered 403 (Access Forbidden)")
    town = scr.Town("Obec", ("https://obec.sk",))
    assert not tr.assess(town, scr.check_town(town, YEAR, fetcher=fetcher, delay=0)).unreached

    def dead(url, session=None):
        raise scr.Blocked(scr.NO_CONNECTION)
    assert tr.assess(town, scr.check_town(town, YEAR, fetcher=dead, delay=0)).unreached


# ── The Czech ordinances ──────────────────────────────────────────────────────
@pytest.fixture
def stored_cz(full_db, monkeypatch):
    monkeypatch.setattr(ptc, "_stored", None)
    return full_db


class Flaky(FakeSources):
    fail: set = set()

    def text(self, oid):
        if oid in self.fail:
            self.read.append(oid)
            raise requests.ReadTimeout("Read timed out")
        return super().text(oid)


def test_an_ordinance_not_downloaded_is_tried_again(stored_cz):
    src = Flaky()
    src.fail = {"SPP3"}
    s = trc.update(year=2026, sources=src)
    assert not any("Hostivice" in u for u in s["unreadable"])
    assert s["not_reached"] == 1 and s["read_now"] == 2
    assert "couldn't be downloaded this time" in trc.summary_text(s)
    assert ptc.coefficients("Hostivice", 2026)[1] == 1.0
    src.fail = set()
    assert trc.update(year=2026, sources=src)["not_reached"] == 0
    assert ptc.coefficients("Hostivice", 2026)[1] == 2.1
    assert src.read.count("SPP2") == 1                   # a scan is still read once


def test_a_failed_download_stored_earlier_is_tried_again(stored_cz):
    src = FakeSources()
    trc.update(year=2026, sources=src)
    conn = stored_cz()
    conn.execute("UPDATE cz_ordinances SET parsed=NULL, problem='HTTPError: 503 Server Error' "
                 "WHERE id='SPP3'")
    conn.commit()
    conn.close()
    assert [u["publisher"] for u in trc.unreadable()] == ["Obec Krakov"]
    assert trc.update(year=2026, sources=src)["read_now"] == 1
    assert ptc.coefficients("Hostivice", 2026)[1] == 2.1


def test_a_repeal_from_january_still_shows_in_january(stored_cz):
    """Olomouc is in the hand-checked table for 2026 (local 2.0); from 2027
    its coefficient is repealed, and in January the collection no longer
    lists the ordinance that set it."""
    class Repeal(FakeSources):
        def __init__(self, listed):
            super().__init__()
            self.listed = [o for o in (
                cz.Listed("A", "Olomouc", "1", "5/2023", "koef", date(2023, 9, 1), date(2024, 1, 1)),
                cz.Listed("B", "Olomouc", "1", "7/2026", "zrušení", date(2026, 9, 1),
                          date(2027, 1, 1))) if o.id in listed]

        def text(self, oid):
            return scr.Doc(oid, "docx", "Čl. 2 Město stanovuje místní koeficient pro obec ve výši 2. "
                           "Čl. 3 Účinnost" if oid == "A" else
                           "Čl. 1 Zrušuje se obecně závazná vyhláška č. 5/2023. Čl. 2 Účinnost")

        def municipality_of(self, ico):
            return {"code": "500496", "name": "Olomouc", "district": "Olomouc"}
    trc.update(year=2026, sources=Repeal("AB"))
    december = ptc.coefficients("Olomouc", 2027)[1]
    s = trc.update(year=2027, sources=Repeal("B"))
    assert ptc.coefficients("Olomouc", 2027)[1] == december == 1.0
    assert ptc.coefficients("Olomouc", 2026)[1] == 2.0
    assert s["changed"] == []


# ── The tax year ──────────────────────────────────────────────────────────────
def test_the_tax_year_turns_without_a_restart(monkeypatch):
    class Later(date):
        @classmethod
        def today(cls):
            return cls(2027, 1, 1)
    monkeypatch.setattr(config, "TAX_YEAR", 0)
    monkeypatch.setattr(config, "date", Later)
    assert config.tax_year() == tax._year() == ptc._year() == 2027
    assert config.tax_rules()["stale"] and markets.tax_rules(market="cz")["requested"] == 2027
    monkeypatch.setattr(config, "TAX_YEAR", 2026)        # set in .env: that year stands
    assert config.tax_year() == tax._year() == ptc._year() == 2026


def test_scoring_past_midnight_takes_the_new_years_table_if_there_is_one(monkeypatch):
    from engine.financial import analyse
    monkeypatch.setattr(config, "TAX_YEAR", 0)

    def on(y):
        class Day(date):
            @classmethod
            def today(cls):
                return cls(y, 1, 1)
        monkeypatch.setattr(config, "date", Day)
        return [analyse(price, 58, place, market=m).tax_year
                for price, place, m in ((98_000, "Žilina", "sk"), (4_000_000, "Praha 5", "cz"))]
    assert on(2026) == [2026, 2026]
    assert on(2027) == [2026, 2026]                      # no table yet: the latest one's
    monkeypatch.setitem(config.TAX_YEAR_RULES, 2027, config.TAX_YEAR_RULES[2026])
    monkeypatch.setitem(markets.CZ_TAX_YEAR_RULES, 2027, markets.CZ_TAX_YEAR_RULES[2026])
    assert on(2027) == [2027, 2027]
    monkeypatch.setattr(config, "TAX_YEAR", 2026)        # set in .env
    assert on(2027) == [2026, 2026]


def test_a_rate_stored_for_the_new_year_is_charged_from_1_january(monkeypatch):
    monkeypatch.setattr(config, "TAX_YEAR", 0)
    monkeypatch.setattr(tax, "_stored", {tax.town_key("Senec"): [
        {"name": "Senec", "tax_year": 2027, "rate": 0.7, "source_url": "u", "document": "d",
         "origin": "scraped", "saved_at": "2026-12-01"}]})

    def on(y):
        class Day(date):
            @classmethod
            def today(cls):
                return cls(y, 1, 1)
        monkeypatch.setattr(config, "date", Day)
        return tax.rate_source("Senec")[0]
    assert (on(2026), on(2027)) == (0.6, 0.7)
