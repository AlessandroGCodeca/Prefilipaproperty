"""Slovak scrapers: where a flat is, how big it is, what it costs, and what a
failed read may and may not change. Synthetic ads and pages only; no request
leaves the tests."""

import json
import sys
import types

import pytest
from bs4 import BeautifulSoup

import enrich_pending
import repair_prices
from engine import regional_prices as rp
from engine.financial import match_rent_key
from scraper import bazos, nehnutelnosti as neh, rentals, textparse, topreality
from tests.conftest import make_listing

NOW = "2026-12-22T08:00:00+00:00"
TR_URL = "https://www.topreality.sk/predaj-byt-r1234567.html"


def _card_html(title, desc, price, place, n=1, slug="x"):
    href = f"/inzerat/{n}/{slug}.php"
    return (f'<div class="inzeraty inzeratyflex"><div class="inzeratynadpis">'
            f'<a href="{href}"><img class="obrazek" src="x.jpg"></a>'
            f'<h2 class="nadpis"><a href="{href}">{title}</a></h2>'
            f'<div class="popis">{desc}</div></div>'
            f'<div class="inzeratycena"><b>{price}</b></div>'
            f'<div class="inzeratylok">{place}</div></div>')


def _bazos(title, desc="Byt 60 m2", price="120 000 €", place="Nitra<br>949 01", **kw):
    card = BeautifulSoup(_card_html(title, desc, price, place, **kw), "html.parser")
    return bazos._build_listing_from_card(card, card.select_one("h2 a"))


def _tr(title, body, ld=None, url=TR_URL):
    script = f'<script type="application/ld+json">{json.dumps(ld)}</script>' if ld else ""
    return topreality._build_listing_from_detail(
        url, f'<html><head><meta property="og:title" content="{title}">{script}</head>'
             f"<body>{body}</body></html>", NOW)


class _Page:
    """A detail page as the browser hands it over."""

    def __init__(self, text="", title="", headings=(), status=200, html=None):
        self.text, self.headings, self.status = text, list(headings), status
        self.html = html if html is not None else (
            f"<html><head><title>{title}</title></head><body>{text}</body></html>")
        self.url = "https://www.nehnutelnosti.sk/detail/JuTest1"

    def goto(self, url, **kw):
        return types.SimpleNamespace(status=self.status)

    def wait_for_timeout(self, ms):
        pass

    def content(self):
        return self.html

    def evaluate(self, js):
        return self.text

    def eval_on_selector_all(self, selector, js):
        return [[h, False] if isinstance(h, str) else list(h) for h in self.headings]


def _detail(**kw):
    return neh._scrape_detail_page(_Page(**kw), "https://www.nehnutelnosti.sk/detail/JuTest1")


# ── Bazoš: the portal's own location decides the town ────────────────────────
@pytest.mark.parametrize("place,title,desc,want", [
    ("Šamorín<br>931 01", "2-izbový byt", "60 m2, Bratislava 25 min", "Šamorín"),
    ("Handlová<br>972 51", "2-izbový byt", "60 m2. Martin 0905 000 000", "Handlová"),
    ("Dubnica nad Váhom<br>018 41", "2-izbový byt", "60 m2, dobré spojenie Trenčín",
     "Dubnica nad Váhom"),
    # A village the matcher has never heard of.
    ("Lužianky<br>951 41", "2-izbový byt", "60 m2, autobus Nitra každých 20 min", "Lužianky"),
    ("Lužianky<br>951 41", "2-izbový byt pri Nitre, Nitra 5 min", "60 m2", "Lužianky"),
    ("Veľké Testovce<br>951 41", "2-izbový byt", "60 m2, autobus Nitra", "Veľké Testovce"),
    ("Žilina<br>010 08", "2-izbový byt", "60 m2, Martin 0905 000 000", "Žilina"),
    # Refined to a city part of that same city.
    ("Bratislava<br>821 07", "2-izbový byt Vrakuňa", "60 m2", "Vrakuňa, Bratislava"),
    ("Bratislava<br>831 06", "2-izbový byt v Rači", "60 m2", "Rača, Bratislava"),
    ("Bratislava<br>831 06", "2-izbový byt", "60 m2 v Petržalke", "Petržalka, Bratislava"),
    ("Košice<br>040 01", "2-izbový byt Staré Mesto", "60 m2", "Staré Mesto, Košice"),
    # No location: the ad's own words are all there is.
    ("", "2-izbový byt v Nitre", "60 m2", "Nitra"),
    ("851 01", "2-izbový byt", "60 m2 v Petržalke", "Petržalka, Bratislava"),
    # The field names no town itself; the title does.
    ("Slovensko", "2-izbový byt, Trnava", "60 m2, Bratislava 40 min", "Trnava"),
])
def test_a_bazos_sale_keeps_the_portals_own_location(place, title, desc, want):
    rec = _bazos(title, desc, place=place)
    assert rec["district"] == want
    assert rec["address_raw"] == want


def test_a_samorin_flat_is_judged_against_its_own_region():
    rec = _bazos("2-izbový byt", "60 m2, Bratislava 25 min", place="Šamorín<br>931 01")
    assert rp.regional_median_price(rec["district"]) == rp.REGIONAL_MEDIAN_PRICE_PER_M2["TT"]


# ── A page's menu does not place the flat ────────────────────────────────────
MENU = "Byty Bratislava Byty na predaj Kontakt "


@pytest.mark.parametrize("title,want", [
    ("2 izbový byt, Prievidza", "Prievidza"),
    ("2 izbový byt v Prievidzi", "Prievidza"),
    ("2 izbový byt, Šamorín", "Šamorín"),
    ("2 izbový byt v Seredi", "Sereď"),
    ("2 izbový byt, Lužianky", "Lužianky"),        # a village: its own title segment
    ("2 izbový byt v Bratislave", "Bratislava"),   # the title itself says so
    ("Pekný byt po rekonštrukcii", ""),            # only the menu names a hub
])
def test_topreality_reads_the_town_from_the_title_before_the_page(title, want):
    assert _tr(title, MENU + "58 m2 Cena: 126 000 €")["district"] == want


@pytest.mark.parametrize("title,want", [
    ("2 izbový byt, Prievidza", "Prievidza"),
    ("2 izbový byt, Lužianky", "Lužianky"),
    ("Pekný byt po rekonštrukcii", ""),
])
def test_nehnutelnosti_reads_the_town_from_the_title_before_the_page(title, want):
    listing = neh._minimal_listing("https://www.nehnutelnosti.sk/detail/JuTest1", "", NOW)
    neh._apply_detail(listing, _detail(title=title, text=MENU + "Úžitková plocha 58 m²",
                                       headings=["126 000 €"]))
    assert listing["district"] == want


def test_a_page_naming_its_town_still_gives_it():
    assert _tr("Pekný byt", MENU + "Lokalita: Senec 58 m2")["district"] == "Senec"
    assert _tr("Pekný byt", "Lokalita: Petržalka 58 m2")["district"] == "Petržalka, Bratislava"


def test_the_listings_description_may_name_a_hub():
    ld = {"@type": "Apartment", "description": "Slnečný byt v Bratislave, 58 m2"}
    assert _tr("Pekný byt", MENU + "58 m2", ld)["district"] == "Bratislava"


# ── Floor area ───────────────────────────────────────────────────────────────
@pytest.mark.parametrize("text,area", [
    ("Byt s predzáhradkou 120 m2, úžitková plocha bytu 64 m2", 64.0),
    ("terasa 35 m2, výmera bytu 78 m2", 78.0),
    ("pozemok 1 250 m2, byt 58 m2", 58.0),
    ("3-izbový byt, terasa 40 m², 82 m²", 82.0),
    ("Byt s terasou o výmere 35 m2, byt má 78 m2", 78.0),
    ("Garáž 18 m2, 2-izbový byt 55 m2", 55.0),
    ("2-izbový byt s 40 m2 terasou, celková plocha 55 m2", 55.0),
    ("obývačka 25 m2, spálňa 16 m2, úžitková plocha 64 m2", 64.0),
    ("Prodej 2+kk, zahrada 120 m2, podlahová plocha 54 m2", 54.0),
    ("sklep 16 m2, byt 3+1 78 m2", 78.0),
    # What was read before is read still.
    ("byt so záhradou 72 m2", 72.0),
    ("byt so záhradou 72 m", 72.0),
    ("Byt s balkónom 64 m2, celkom 70 m2 s pivnicou", 64.0),
    ("3-izbový byt 78 m2 terasa 20 m2", 78.0),
    ("Predám byt 64 m2, úžitková plocha 72 m2 s lodžiou", 64.0),
    ("Bratislava 821 01 78 m2", 78.0),
    ("Bratislava 851 01 120 m2", 120.0),
    ("Garáž 18 m2", 18.0),
    ("úžitková plocha vrátane terasy 90 m2", 90.0),
    # Not a flat's size, and nothing else is stated.
    ("Byt, pozemok 1 250 m2", 0.0),
    ("Byt, záhrada 120 m2", 0.0),
])
def test_the_flats_own_area_is_read(text, area):
    assert textparse.area_from_text(text) == area


@pytest.mark.parametrize("text,area", [
    ("Plocha terasy 24 m² Úžitková plocha 64 m²", 64.0),
    ("Plocha terasy 24 m² Byt má 64 m²", 64.0),
    ("Výmera pozemku 1 250 m² Podlahová plocha 58 m²", 58.0),
    ("Výmera pozemku 1 250 m² 58 m²", 58.0),
    ("Úžitková plocha\n\n46,41 m²", 46.41),
    ("65 m² Podobné ponuky 3-izbový byt 74 m²", 65.0),
])
def test_a_detail_pages_area_is_the_flats(text, area):
    assert topreality._size_from_text(text) == area
    assert _detail(text=text, title="Byt")["size"] == area


@pytest.mark.parametrize("text", ["Byt 70 m2 139 000 €", "Byt 70m2 139 000 €"])
def test_the_2_of_m2_is_no_part_of_the_price(text):
    assert bazos._price(text) == topreality._price_from_text(text) == 139_000.0
    assert neh._prices_in(text) == [139_000.0]


# ── Topreality's price ───────────────────────────────────────────────────────
SIMILAR = " Podobné ponuky 3 izbový byt Trnava 229 000 €"


@pytest.mark.parametrize("body,price", [
    ("70 m2 Cena: 139 000 €" + SIMILAR, 139_000.0),
    ("70 m2 139 000 €" + SIMILAR, 139_000.0),
    ("70 m2 Cena dohodou" + SIMILAR, 0.0),
    ("70 m2 Cena: na vyžiadanie" + SIMILAR, 0.0),
    ("70 m2 Cena: info v RK 229 000 €", 0.0),
    ("70 m2 Pôvodná cena: 149 000 € Cena: 139 000 €", 139_000.0),
    ("70 m2 Cena od 119 000 €", 0.0),
    ("Hľadať: Cena od do 70 m2 Cena 139 000 €", 139_000.0),
    ("70 m2 139 000 € 189 000 € 229 000 €", 0.0),        # whose price is which?
    ("70 m2 rezervačná záloha 15 000 € 139 000 €", 139_000.0),
    ("70 m2 Cena 139 000 € (1 986 €/m²)", 139_000.0),
    ("Ďalšie ponuky Kontakt 70 m2 139 000 €", 139_000.0),  # a menu entry, not a section
])
def test_topreality_reads_the_listings_own_price(body, price):
    assert _tr("3 izbový byt, Trnava", body)["price_eur"] == price


def test_topreality_takes_no_starting_price_of_a_project():
    ld = {"@type": "Apartment", "floorSize": {"value": 70},
          "offers": {"@type": "AggregateOffer", "lowPrice": 119_000, "highPrice": 240_000}}
    assert _tr("3 izbový byt, Trnava", "Projekt", ld)["price_eur"] == 0.0
    ld["offers"] = {"@type": "Offer", "price": "139000"}
    assert _tr("3 izbový byt, Trnava", "Projekt", ld)["price_eur"] == 139_000.0


# ── Nehnutelnosti's price ────────────────────────────────────────────────────
@pytest.mark.parametrize("heading,text,price", [
    ("Cena dohodou", "Garážové státie za 18 000 € Karta 189 000 €", None),
    ("Info v RK", "Karta 189 000 €", None),
    ("139 000 € s DPH", "Pôvodne 159 000 €", 139_000.0),
    ("139 000 € + provízia", "", 139_000.0),
    ("Byt", "Garážové státie za 18 000 €", None),
    ("Byt", "Cena: dohodou Karta 189 000 €", None),
    ("Byt", "Cena 139 000 € Karta: cena dohodou", 139_000.0),
    ("Byt", "Garážové státie za 18 000 €, byt 139 000 €", 139_000.0),
    ("Byt", "Pôvodná cena 159 000 €, teraz 139 000 €", 139_000.0),
    ("Byt", "Byt s garážou 139 000 €", 139_000.0),
    ("Byt", "Cena vrátane garáže 139 000 €", 139_000.0),
])
def test_a_price_on_request_takes_no_other_figure(heading, text, price):
    d = _detail(title="3-izbový byt, Trnava", text="Úžitková plocha 70 m² " + text,
                headings=[heading])
    assert d.get("price") == price


def test_a_card_on_request_does_not_hide_a_gone_listing():
    grid = [(f"{p} 000 €", True) for p in range(140, 260, 10)] + [("Cena dohodou", True)]
    assert _detail(title="Podobné", text="x", headings=grid) == {"gone": True}


# ── One bad page does not end the run ────────────────────────────────────────
def _stub_neh_run(monkeypatch, pages):
    class _PW:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    fake = types.ModuleType("playwright.sync_api")
    fake.sync_playwright = _PW
    monkeypatch.setitem(sys.modules, "playwright", types.ModuleType("playwright"))
    monkeypatch.setitem(sys.modules, "playwright.sync_api", fake)
    monkeypatch.setattr(neh, "_check_playwright", lambda: True)
    monkeypatch.setattr(neh, "_open_browser", lambda pw: (
        types.SimpleNamespace(close=lambda: None), None, None))
    monkeypatch.setattr(neh, "time", types.SimpleNamespace(sleep=lambda s: None))

    def page(pg, capture, n, *a):
        got = pages[n - 1]
        if isinstance(got, Exception):
            raise got
        return got
    monkeypatch.setattr(neh, "_scrape_page_playwright", page)


def test_a_search_page_that_fails_does_not_end_the_run(full_db, monkeypatch):
    one = make_listing("n1", source="nehnutelnosti")
    three = make_listing("n3", source="nehnutelnosti")
    _stub_neh_run(monkeypatch, [([one], [], [], []), RuntimeError("page is navigating"),
                                ([three], [], [], [])])
    cleaned = []
    monkeypatch.setattr(neh, "_backfill_blank_districts", lambda: cleaned.append(1) or 0)
    assert neh.run(max_pages=3) == 2
    assert cleaned == [1]


def test_a_run_whose_every_page_failed_says_why(full_db, monkeypatch):
    _stub_neh_run(monkeypatch, [RuntimeError("page is navigating")] * 2)
    with pytest.raises(RuntimeError, match="page is navigating"):
        neh.run(max_pages=2)


def test_a_search_page_still_navigating_is_read_again(monkeypatch):
    class Navigating(_Page):
        calls = 0

        def content(self):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("Unable to retrieve content because the page is navigating")
            return self.html

        def eval_on_selector_all(self, selector, js):
            return [{"href": "https://www.nehnutelnosti.sk/detail/JuA1/byt-nitra",
                     "text": "2-izbový byt, Nitra"}]
    monkeypatch.setattr(neh, "_scrape_detail_page", lambda page, url: {"price": 1e5, "size": 50.0})
    got, *_ = neh._scrape_page_playwright(Navigating(), neh._ApiCapture(), 1, set(), set())
    assert [r["url"] for r in got] == ["https://www.nehnutelnosti.sk/detail/JuA1"]


# ── Pages that are not the listing ───────────────────────────────────────────
@pytest.mark.parametrize("status", [404, 410])
def test_a_not_found_page_means_the_listing_is_gone(status):
    assert _detail(title="Stránka sa nenašla", text="Byty Žilina", status=status) == {"gone": True}


@pytest.mark.parametrize("status", [403, 429, 500, 503])
def test_a_refused_page_was_not_read(status):
    assert _detail(title="Pardon Our Interruption", text="Žilina", status=status) == {}


def test_a_page_with_nothing_about_the_flat_does_not_renew_it(full_db, monkeypatch):
    import database as db
    monkeypatch.setattr(enrich_pending, "get_conn", full_db)
    db.upsert_listing(make_listing("p1", source="nehnutelnosti", title="", price_eur=0.0,
                                   district="", address_raw=""))
    row = enrich_pending.fetch_pending()[0]
    assert enrich_pending.settle(row, {"title": "Pardon Our Interruption"}, NOW) == set()
    conn = full_db()
    r = conn.execute("SELECT title, last_seen_at FROM listings").fetchone()
    conn.close()
    assert (r["title"], r["last_seen_at"]) == ("", "2026-09-01T08:00:00+00:00")
    assert enrich_pending.settle(row, {"title": "Byt", "size": 55.0}, NOW) == set()
    conn = full_db()
    assert conn.execute("SELECT last_seen_at FROM listings").fetchone()[0] == NOW
    conn.close()


# ── repair_prices ────────────────────────────────────────────────────────────
SUSPECT = {"id": "s1", "url": "https://x/s1", "title": "Byt", "price_eur": 139_000.0,
           "size_m2": 60.0}


def test_repair_leaves_a_price_whose_page_was_not_read(monkeypatch):
    monkeypatch.setattr(repair_prices, "_scrape_detail_page", lambda page, url: {})
    assert repair_prices._read_proposals(None, [SUSPECT]) == ([], 1)
    monkeypatch.setattr(repair_prices, "_scrape_detail_page",
                        lambda page, url: {"title": "Byt", "size": 60.0})
    proposals, failed = repair_prices._read_proposals(None, [SUSPECT])
    assert failed == 0 and repair_prices.decide(proposals[0], set()) == ("cleared", 0)


@pytest.mark.parametrize("status,body,outcome,price", [
    (200, "70 m2 Cena: 139 000 €" + SIMILAR, "corrected", 139_000.0),
    (200, "70 m2 Cena dohodou" + SIMILAR, "cleared", 0.0),
    (404, "", "deactivated", 229_000.0),
    (503, "", None, 229_000.0),
    (0, "", None, 229_000.0),
])
def test_repair_reads_topreality_too(full_db, monkeypatch, capsys, status, body, outcome, price):
    import database as db
    for i, size in ((1, 70.0), (2, 90.0)):
        db.upsert_listing(make_listing(
            f"t{i}", source="topreality", price_eur=229_000.0, size_m2=size, district="Trnava",
            url=f"https://www.topreality.sk/byt-r100000{i}.html"))
    page = (f'<html><head><meta property="og:title" content="3 izbový byt, Trnava"></head>'
            f"<body>{body}</body></html>")
    monkeypatch.setattr(topreality, "make_session", lambda base: None)
    monkeypatch.setattr(topreality, "_fetch", lambda url, sess=None: (
        (status, page) if "1000001" in url else (0, "")))
    monkeypatch.setattr(repair_prices.time, "sleep", lambda s: None)
    monkeypatch.setattr(sys, "argv", ["repair_prices.py", "topreality"])
    assert repair_prices.main() == 0
    conn = full_db()
    r = conn.execute("SELECT price_eur, is_active FROM listings WHERE id='t1'").fetchone()
    other = conn.execute("SELECT price_eur FROM listings WHERE id='t2'").fetchone()[0]
    conn.close()
    assert r["price_eur"] == price and other == 229_000.0
    assert r["is_active"] == (0 if outcome == "deactivated" else 1)


# ── What is no flat for sale, and what is ────────────────────────────────────
OFF_MARKET = [
    "PREDANÉ - 3-izbový byt, Nitra", "REZERVOVANÉ 2-izbový byt", "Rezervovaný 2-izb. byt, Senec",
    "3-izbový byt, Nitra - REZERVOVANÉ", "3-izbový byt (predané)", "REZERVÁCIA: 2-izbový byt",
    "Kúpim 3-izbový byt do 110 000 €", "Hľadám 2-izbový byt v Nitre", "Vymením 2i byt za 3i",
]


@pytest.mark.parametrize("title", OFF_MARKET + [
    "Prenajmem 2-izbový byt", "Prenajmeme byt v centre", "Dám do podnájmu 2-izbový byt",
    "Podnájom 2-izbový byt",
    "4-izbová drevostavba", "4-izbová radovka, Senec", "Predám dom, 4-izbový",
    "Bytový dom na predaj", "Predaj bytového domu, 6 bytov",
    "Ponúkame na predaj dom", "Predám vilu", "Predám 5-izbovú vilu", "Zámena: 3i za 2i",
    # Unchanged.
    "Prenájom 2-izbového bytu", "Apartmán v hoteli", "Byt v dražbe", "Hotel na predaj",
    "Prenájom bytu, vhodný pre pár",
])
def test_no_flat_for_sale_is_excluded(title):
    assert textparse.is_excluded_listing(title)


@pytest.mark.parametrize("title", [
    "Predám alebo vymením 3-izbový byt", "Vymením alebo predám 2-izbový byt",
    "3-izbový byt, rezervované parkovacie státie", "Hľadáte byt? 2-izbový v Nitre",
    "Investičný 2-izbový byt, vhodný na prenájom", "2-izbový byt ideálny aj na prenájom",
    "Predaj 2-izbového bytu s prenájomníkom", "2-izbový byt s možnosťou prenájmu",
    "Predám 2-izbový byt, vhodný na krátkodobý prenájom",
    "2-izbový byt pri hoteli Park", "3-izbový byt, Hotelová, Nitra", "3-izbový byt oproti hotelu",
    "Záhradné mesto - 2-izbový byt", "2-izbový v novej budove", "3-izbový pri obchodnom centre",
    "3-izbový byt v bytovom dome", "Bytový dom Zelený, 3-izbový byt",
    "3-izbová novostavba, Dúbravka", "Predám 2-izbový, dom po rekonštrukcii",
    "https://www.nehnutelnosti.sk/detail/developersky-projekt/JuX/dom-nad-jazerom",
])
def test_a_flat_for_sale_is_kept(title):
    assert not textparse.is_excluded_listing(title)


def test_a_rental_ad_is_still_a_rental_comp():
    for title in ("Prenajmem 2-izbový byt", "Dám do podnájmu 2-izbový byt"):
        rec = rentals.build_rental("bazos", "https://x/1", title, "55 m2, 650 € mesačne",
                                   location="Nitra 949 01", now=NOW)
        assert rec and rec["district"] == "Nitra"


def test_a_stored_flat_that_becomes_reserved_leaves_the_list_with_its_price(full_db, monkeypatch):
    import database as db
    for source, mod in (("nehnutelnosti", neh), ("topreality", topreality), ("bazos", bazos)):
        db.upsert_listing(make_listing(f"{source}-r", source=source,
                                       title="REZERVOVANÉ - 3-izbový byt, Nitra"))
        db.upsert_listing(make_listing(f"{source}-g", source=source, title="Garáž, Nitra"))
        db.upsert_listing(make_listing(f"{source}-f", source=source, title="3-izbový byt, Nitra"))
        assert mod._deactivate_non_apartments() == 2
    conn = full_db()
    got = {r["id"]: (r["is_active"], r["price_eur"]) for r in conn.execute("SELECT * FROM listings")}
    conn.close()
    for source in ("nehnutelnosti", "topreality", "bazos"):
        assert got[f"{source}-r"] == (0, 100_000.0)
        assert got[f"{source}-g"] == (0, 0.0)
        assert got[f"{source}-f"] == (1, 100_000.0)


# ── A Bazoš run ──────────────────────────────────────────────────────────────
def _bazos_run(monkeypatch, pages, max_pages=None):
    """bazos.run() over `pages`: each a list of cards, or a list of replies (a
    status or an exception) for a page asked for more than once."""
    asked = []

    def get(url, **kw):
        tail = url.rstrip("/").rsplit("/", 1)[-1]
        n = int(tail) // bazos.PAGE_SIZE if tail.isdigit() else 0
        asked.append(n)
        got = pages[n] if n < len(pages) else ""
        if isinstance(got, list):
            got = got.pop(0) if len(got) > 1 else got[0]
        if isinstance(got, Exception):
            raise got
        if isinstance(got, int):
            return types.SimpleNamespace(status_code=got, text="")
        return types.SimpleNamespace(status_code=200, text=f"<html><body>{got}</body></html>")
    monkeypatch.setattr(bazos, "get", get)
    monkeypatch.setattr(bazos, "check_reachable", lambda: (200, ""))
    monkeypatch.setattr(bazos, "make_session", lambda **kw: None)
    monkeypatch.setattr(bazos, "time", types.SimpleNamespace(sleep=lambda s: None))
    return bazos.run(max_pages=max_pages or len(pages)), asked


def _flat(n, title="2-izbový byt", price="120 000 €", **kw):
    return _card_html(title, "Byt 60 m2", price, "Nitra 949 01", n=n, **kw)


def test_a_bazos_page_that_times_out_is_retried_and_does_not_end_the_run(full_db, monkeypatch, caplog):
    total, asked = _bazos_run(monkeypatch, [
        _flat(1), [TimeoutError("read timed out")], [503, _flat(3)], _flat(4), ""], max_pages=9)
    assert total == 3
    assert asked == [0, 1, 1, 2, 2, 3, 4]
    assert "1 of 5 pages" in caplog.text


def test_a_bazos_page_of_cards_we_do_not_keep_is_not_the_end(full_db, monkeypatch):
    total, _ = _bazos_run(monkeypatch, [_flat(1), _flat(2, title="Garáž"), _flat(3)])
    assert total == 2


def test_a_dead_connection_stops_the_bazos_run(full_db, monkeypatch):
    _, asked = _bazos_run(monkeypatch, [_flat(1)] + [[TimeoutError("x")]] * 9)
    assert max(asked) == bazos._MAX_FAILED_IN_A_ROW


def test_a_retitled_bazos_ad_stays_one_listing_and_shows_its_price_cut(full_db, monkeypatch):
    _bazos_run(monkeypatch, [_flat(181234567, slug="pekny-byt")])
    _bazos_run(monkeypatch, [_flat(181234567, title="Znížená cena 2-izbový byt",
                                   price="99 000 €", slug="znizena-cena")])
    conn = full_db()
    rows = conn.execute("SELECT id, url, price_eur, is_active FROM listings").fetchall()
    prices = [r[0] for r in conn.execute("SELECT price_eur FROM price_history ORDER BY rowid")]
    conn.close()
    assert len(rows) == 1
    assert rows[0]["url"].endswith("/inzerat/181234567/znizena-cena.php")
    assert (rows[0]["price_eur"], rows[0]["is_active"]) == (99_000.0, 1)
    assert prices == [120_000.0, 99_000.0]


def test_a_bazos_ad_already_stored_twice_becomes_its_older_row(full_db, monkeypatch):
    import database as db
    base = "https://reality.bazos.sk/inzerat/181234567/"
    db.upsert_listing(make_listing("old", url=base + "a.php", price_eur=120_000.0,
                                   now="2026-11-01T08:00:00+00:00"))
    db.upsert_listing(make_listing("new", url=base + "b.php", price_eur=99_000.0,
                                   now="2026-12-01T08:00:00+00:00"))
    for _ in range(2):                                     # and stays so
        _bazos_run(monkeypatch, [_flat(181234567, price="99 000 €", slug="b")])
        conn = full_db()
        got = {r["id"]: (r["url"], r["price_eur"], r["is_active"])
               for r in conn.execute("SELECT * FROM listings")}
        conn.close()
        assert got["old"] == (base + "b.php", 99_000.0, 1)
        assert got["new"] == (base + "a.php", 99_000.0, 0)      # kept, not deleted


def test_a_stored_bazos_ad_retitled_reserved_leaves_the_list(full_db, monkeypatch):
    _bazos_run(monkeypatch, [_flat(7, slug="byt") + _flat(8)])
    _bazos_run(monkeypatch, [_flat(7, title="REZERVOVANÉ 2-izbový byt", slug="rezervovane")
                             + _flat(8)])
    conn = full_db()
    got = {r["url"].split("/")[4]: (r["is_active"], r["price_eur"])
           for r in conn.execute("SELECT * FROM listings")}
    conn.close()
    assert got == {"7": (0, 120_000.0), "8": (1, 120_000.0)}


# ── Topreality blames the right thing ────────────────────────────────────────
PAGE = "<html>" + "x" * 6000 + "</html>"


def test_a_hiccup_on_the_real_search_url_is_retried(monkeypatch):
    first = topreality.SEARCH_URL_CANDIDATES[0].format(page=1)
    replies = {first: [(503, ""), (200, PAGE + "real")]}
    monkeypatch.setattr(topreality, "time", types.SimpleNamespace(sleep=lambda s: None))
    monkeypatch.setattr(topreality, "_fetch", lambda url, sess=None:
                        replies[url].pop(0) if replies.get(url) else (200, PAGE))
    monkeypatch.setattr(topreality, "_extract_listing_links",
                        lambda html: ["l"] if html.endswith("real") else [])
    assert topreality._detect_search_url(None) == topreality.SEARCH_URL_CANDIDATES[0]


def test_a_refused_search_url_is_not_blamed_on_the_outdated_ones(monkeypatch):
    first = topreality.SEARCH_URL_CANDIDATES[0].format(page=1)
    monkeypatch.setattr(topreality, "time", types.SimpleNamespace(sleep=lambda s: None))
    monkeypatch.setattr(topreality, "_fetch",
                        lambda url, sess=None: (503, "") if url == first else (200, PAGE))
    with pytest.raises(RuntimeError) as err:
        topreality._detect_search_url(None)
    assert "HTTP 503" in str(err.value) and "changed its URL" not in str(err.value)


def test_refused_detail_pages_are_not_blamed_on_the_link_patterns(monkeypatch):
    monkeypatch.setattr(topreality, "make_session", lambda base: None)
    monkeypatch.setattr(topreality, "time", types.SimpleNamespace(sleep=lambda s: None))
    monkeypatch.setattr(topreality, "_detect_search_url", lambda sess: "http://s/?page={page}")
    monkeypatch.setattr(topreality, "get_fresh_detail_urls", lambda *a, **k: set())
    monkeypatch.setattr(topreality, "mark_details_enriched", lambda ids: 0)
    monkeypatch.setattr(topreality, "_extract_listing_links", lambda html: [TR_URL])
    monkeypatch.setattr(topreality, "_fetch",
                        lambda url, sess=None: (403, "") if url == TR_URL else (200, PAGE))
    with pytest.raises(RuntimeError) as err:
        topreality.run(max_pages=1)
    assert "403" in str(err.value) and "DETAIL_HREF_PATTERNS" not in str(err.value)


# ── Rooms ────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("title,rooms", [
    ("Dvojizbový byt, Nitra", 2), ("Jednoizbový byt", 1), ("Trojizbový byt", 3),
    ("Štvorizbový byt", 4), ("Päťizbový byt", 5), ("Dvoj-izbový byt", 2),
    ("3i byt Žilina", 3), ("3-i byt", 3), ("3. izbový byt", 3), ("Garsoniéra, Nitra", 1),
    ("Garzoniéra", 1), ("2,5i byt", 3),
    ("Dvojizbový byt, vymením aj za 4-izbový", 2), ("3-izbový, predtým dvojizbový", 3),
    ("Byt na poschodí 3. Izby sú nepriechodné", None), ("Byt 2 i väčší", None),
    ("Dvojpodlažný byt", None),
])
def test_rooms_written_other_ways(title, rooms):
    assert textparse.rooms_from_title(title) == rooms


# ── Town from the URL slug ───────────────────────────────────────────────────
@pytest.mark.parametrize("slug,want", [
    ("3-izbovy-byt-kosice-mestska-cast-sever", "Sever, Košice"),
    ("3-izbovy-byt-kosice-mestska-cast-dargovskych-hrdinov", "Dargovských hrdinov, Košice"),
    ("3-izbovy-byt-kosice-juh", "Juh, Košice"),
    ("3-izbovy-byt-kosice-stare-mesto", "Staré Mesto, Košice"),
    ("3-izbovy-byt-bratislava-ii-rekonstrukcia", "Bratislava II"),
    ("3-izbovy-byt-bratislava-mestska-cast-petrzalka", "Petržalka, Bratislava"),
    ("krasna-garsonka-kosice", "Košice"),                   # "beautiful", not Krásna
    ("2-izbovy-byt-prievidza", "Prievidza"),
    ("2-izbovy-byt-sered", "Sereď"),
    ("2-izbovy-byt-nova-dubnica", "Nová Dubnica"),
])
def test_the_slug_names_the_place(slug, want):
    got = neh._parse_slug(f"https://www.nehnutelnosti.sk/detail/JuTest1/{slug}")
    assert got["district"] == want


def test_a_kosice_part_from_the_slug_gets_its_own_rent():
    url = "https://www.nehnutelnosti.sk/detail/JuTest1/byt-kosice-mestska-cast-sever"
    assert match_rent_key(neh._parse_slug(url)["district"]) == "košice i"


# ── A village is not the town its okres is named for ─────────────────────────
@pytest.mark.parametrize("address,want", [
    ("Hlavná 5, Ivanka pri Nitre, okres Nitra", "Ivanka pri Nitre"),
    ("Hlavná 5, 951 12 Ivanka pri Nitre, okr. Nitra", "Ivanka pri Nitre"),
    ("Hlavná 5, Ivanka pri Nitre, Nitra, Nitriansky kraj", "Ivanka pri Nitre"),
    ("Slovenská Ľupča, okres Banská Bystrica", "Slovenská Ľupča"),
    # The town itself, and its city parts.
    ("Hlavná 5, Nitra, okres Nitra", "Nitra"),
    ("Klokočina, okres Nitra", "Nitra"),
    ("okres Nitra", "Nitra"),
    # No city median to be misjudged by, or an okres rule of its own: unchanged.
    ("Hlavná 5, Dunajská Lužná, okres Senec", "Senec"),
    ("Hlavná 3, Martin nad Žitavou, okres Zlaté Moravce", "Zlaté Moravce"),
])
def test_a_village_keeps_its_name(address, want):
    assert neh._detail_district(address) == want


def test_a_village_is_judged_and_rented_as_its_kraj():
    d = neh._detail_district("Hlavná 5, Ivanka pri Nitre, okres Nitra")
    assert rp.regional_median_price(d) == rp.REGIONAL_MEDIAN_PRICE_PER_M2["NR"]
    assert match_rent_key(d) == "nitriansky kraj"


def test_stored_villages_get_their_name_back(full_db):
    import database as db
    rows = [("v", "Hlavná 5, Ivanka pri Nitre, okres Nitra", "Nitra"),
            ("t", "Hlavná 5, Nitra, okres Nitra", "Nitra"),
            ("own", "Hlavná 5, Ivanka pri Nitre, okres Nitra", "Zvolen")]
    for rid, addr, district in rows:
        db.upsert_listing(make_listing(rid, source="topreality", address_raw=addr,
                                       district=district))
    assert neh._name_villages("topreality") == 1
    assert neh._name_villages("topreality") == 0
    conn = full_db()
    got = dict(conn.execute("SELECT id, district FROM listings").fetchall())
    conn.close()
    assert got == {"v": "Ivanka pri Nitre", "t": "Nitra", "own": "Zvolen"}


def test_a_village_rental_is_no_comp_for_the_city():
    rec = rentals.build_rental("topreality", "https://x/1", "Prenájom 2-izbového bytu",
                               "55 m2", location="Hlavná 5, Ivanka pri Nitre, okres Nitra",
                               rent=500, now=NOW)
    assert rec["district"] == "Ivanka pri Nitre" and rec["rent_key"] == "nitriansky kraj"


# ── Rents ────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("text,rent", [
    ("cena 1.200 €", 1200.0), ("1.200,- € mesačne", 1200.0), ("650,-€", 650.0),
    ("650,- €", 650.0), ("650.- €", 650.0), ("1 200 €", 1200.0), ("650,50 €", 650.0),
    ("55 m2 650 €", 650.0), ("cena.650 €", 650.0), ("od 1.1.2027 650 €", 650.0),
])
def test_a_rent_written_with_dots_or_a_dash(text, rent):
    assert rentals.rent_from_text(text) == rent


def test_a_failed_page_of_bazos_rentals_does_not_end_the_comps(monkeypatch):
    def page(n, title="Prenájom 2-izbového bytu"):
        return "<html>" + _card_html(title, "55 m2", "650 € mesačne", "Nitra 949 01", n=n) + "</html>"
    pages = [page(1), TimeoutError("x"), page(3, "Prenájom garáže"), page(4), "<html></html>", page(6)]
    asked, stored = [], []

    def get(url, **kw):
        tail = url.rstrip("/").rsplit("/", 1)[-1]
        asked.append(int(tail) // 20 if tail.isdigit() else 0)
        got = pages[asked[-1]]
        if isinstance(got, Exception):
            raise got
        return types.SimpleNamespace(status_code=200, text=got)
    monkeypatch.setattr(rentals, "get", get)
    monkeypatch.setattr(rentals, "make_session", lambda **kw: None)
    monkeypatch.setattr(rentals, "time", types.SimpleNamespace(sleep=lambda s: None))
    monkeypatch.setattr(rentals, "upsert_rental", stored.append)
    assert rentals.scrape_bazos(6) == 2
    assert asked == [0, 1, 2, 3, 4]
