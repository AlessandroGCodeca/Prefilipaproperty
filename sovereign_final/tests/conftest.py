"""Shared fixtures.

full_db: an isolated SQLite file with the real schema (database.SQLITE_SCHEMA
plus every column migration init_db runs), with database.get_conn patched to
open it. For tests that exercise several tables together; the older tests
build only the tables they need.
"""

import os
import sqlite3
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


@pytest.fixture(autouse=True)
def _no_stored_tax_rates(monkeypatch):
    """The engine charges a town's property tax from its table plus the rates
    the dashboard's UPDATE TAX RATES stored (engine.property_tax_sk). A
    test sees the table alone, whatever a real data/sovereign.db holds; one
    about stored rates sets them itself."""
    from engine import property_tax_cz, property_tax_sk
    monkeypatch.setattr(property_tax_sk, "_stored", {})
    monkeypatch.setattr(property_tax_cz, "_stored", {})


@pytest.fixture(autouse=True)
def _no_cached_district_prices():
    """engine.price_comps_cz keeps the district factors it read for a few
    minutes; each test reads its own database's."""
    from engine import price_comps_cz
    price_comps_cz.reload()
    yield
    price_comps_cz.reload()


@pytest.fixture(autouse=True)
def _overpass_not_paused():
    """modules.risk_data pauses Overpass after points in a row without an
    answer: a pause left by one test would answer None for the next."""
    from modules import risk_data
    risk_data.reset_osm_pause()
    yield
    risk_data.reset_osm_pause()


@pytest.fixture(autouse=True)
def _no_real_database(monkeypatch, tmp_path):
    """No test opens the real data/sovereign.db. A test that reaches
    database.get_conn() without a database of its own (engine.property_tax_sk
    reads the municipality list through it) gets an empty file of its own;
    full_db, and a test that sets its own path, still replace this."""
    import database
    monkeypatch.setattr(database, "SQLITE_PATH", str(tmp_path / "sovereign.db"))


@pytest.fixture(autouse=True)
def _no_live_photos(monkeypatch, request):
    """No test downloads a listing's photo (dashboard/photos.py); one about
    the photos replaces _download itself, or (marked real_photos) keeps it
    and stubs requests.get."""
    from dashboard import photos
    monkeypatch.setattr(photos, "_failed", {})
    if request.node.get_closest_marker("real_photos"):
        return

    def _offline(url):
        raise photos.NoPhoto("no network in tests")
    monkeypatch.setattr(photos, "_download", _offline)


@pytest.fixture(autouse=True)
def _no_live_fx_rate(monkeypatch, tmp_path):
    """No test fetches the ČNB rate or reads or writes the real
    data/fx_rate.json; one about modules/fx_rate stubs _fetch itself."""
    from modules import fx_rate

    def _offline(timeout=15):
        raise fx_rate.FxError("no network in tests")
    monkeypatch.setattr(fx_rate, "_fetch", _offline)
    monkeypatch.setattr(fx_rate, "_fetch_ecb", _offline)
    monkeypatch.setattr(fx_rate, "CACHE_PATH", str(tmp_path / "fx_rate.json"))


@pytest.fixture(autouse=True)
def _no_live_market_rates(monkeypatch, tmp_path):
    """No test reads the ECB or ARAD, or the real data/market_rates.json; the
    model's rates stay what this process started with. A test about
    modules/market_rates passes its own `get`."""
    import config
    import markets
    from engine import financial
    from modules import market_rates
    monkeypatch.setattr(config, "MARKET_RATES_PATH", str(tmp_path / "market_rates.json"))

    def _offline(get=None):
        if get is None:
            raise OSError("no network in tests")
        return real_sk(get=get)
    real_sk = market_rates.fetch_sk
    monkeypatch.setattr(market_rates, "fetch_sk", _offline)
    for mod in (config, financial):
        monkeypatch.setattr(mod, "MORTGAGE_RATE_PA", mod.MORTGAGE_RATE_PA)
    monkeypatch.setattr(markets, "SK", markets.SK)
    monkeypatch.setattr(markets, "CZ", markets.CZ)
    monkeypatch.setitem(markets.MARKETS, "sk", markets.MARKETS["sk"])
    monkeypatch.setitem(markets.MARKETS, "cz", markets.MARKETS["cz"])


def make_full_db(path: str):
    """Give the SQLite file at `path` the real schema; return a connect()
    for it. full_db wraps this; a module-scoped fixture can call it itself."""
    import database as db

    def _conn():
        c = sqlite3.connect(path)
        c.row_factory = sqlite3.Row
        # A throwaway database needs no flush to disk on every commit (that
        # is only for surviving a power cut). On the Windows CI runner each
        # flush, and each journal file made and deleted per commit, took up to
        # 0.2 s: a test writing 700 rows ran 140 s there against 1.5 s on Linux.
        c.execute("PRAGMA synchronous=OFF")
        return c

    conn = _conn()
    # Write-ahead log, as the app's own connection (database.get_conn): one log
    # file appended to, not a journal file made and deleted per commit.
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(db.SQLITE_SCHEMA)
    db._ensure_dev_project_column(conn)
    db._ensure_cashflow_columns(conn)
    db._ensure_enrichment_columns(conn)
    db._ensure_location_columns(conn)
    db._ensure_rent_comps_columns(conn)
    conn.close()
    return _conn


@pytest.fixture
def full_db(monkeypatch):
    import database as db

    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    _conn = make_full_db(path)
    monkeypatch.setattr(db, "get_conn", _conn)
    yield _conn
    for p in (path, path + "-wal", path + "-shm"):     # WAL's two side files too
        try:
            os.unlink(p)
        except OSError:
            pass


def make_listing(lid: str, **over) -> dict:
    """A listing dict shaped like the scrapers' output."""
    now = over.pop("now", "2026-09-01T08:00:00+00:00")
    row = {
        "id": lid, "source": "bazos", "url": f"https://example.sk/{lid}",
        "url_hash": lid, "title": f"2-izbový byt {lid}", "description": "",
        "price_eur": 100_000.0, "size_m2": 55.0, "rooms": 2, "floor": None,
        "year_built": None, "energy_class": "UNKNOWN", "address_raw": "Žilina",
        "district": "Žilina", "city": "", "primary_image_url": "",
        "image_urls": "", "classification": "PENDING", "lv_status": "PENDING",
        "scraped_at": now, "last_seen_at": now,
    }
    row.update(over)
    return row


def pytest_configure(config):
    config.addinivalue_line(
        "markers", "keeps_listing_cache: the dashboard's listing cache is not "
                   "cleared before each AppTest run")
    config.addinivalue_line(
        "markers", "real_photos: dashboard/photos.py keeps its real _download "
                   "(the test stubs requests.get itself)")


@pytest.fixture(autouse=True)
def _fresh_listings_each_run(request, monkeypatch):
    """The dashboard caches its listing load for LISTINGS_TTL_S seconds
    (dashboard/listing_cache.py), so a write from outside the page shows on
    it after that limit, not at once. A dashboard test writes to the database and reruns at once: each
    AppTest run starts as if the limit had passed. A test of the cache itself
    is marked keeps_listing_cache."""
    if "keeps_listing_cache" in request.keywords:
        return
    try:
        import streamlit as st
        from streamlit.testing.v1 import AppTest
    except ImportError:
        return
    real = AppTest._run

    def _run(self, *args, **kwargs):
        st.cache_data.clear()
        return real(self, *args, **kwargs)

    monkeypatch.setattr(AppTest, "_run", _run)


@pytest.fixture(autouse=True)
def _no_real_telegram(monkeypatch):
    """config reads .env, and yours may hold a real TELEGRAM_BOT_TOKEN: no test
    may message your chat. A test of the alerts sets its own fake values."""
    import config
    monkeypatch.setattr(config, "TELEGRAM_BOT_TOKEN", "")
    monkeypatch.setattr(config, "TELEGRAM_CHAT_ID", "")
    # ... nor ping your healthcheck, nor read ARAD with your key.
    for key in ("HEALTHCHECK_URL", "CZ_ARAD_API_KEY", "CZ_ARAD_RATE_INDICATOR",
                "ORS_API_KEY", "GOOGLE_ROUTES_API_KEY"):
        monkeypatch.delenv(key, raising=False)


@pytest.fixture(autouse=True)
def _online(monkeypatch):
    """A run looks up the portals' names to see whether there is internet
    (scheduler.online): no test does. One about being offline replaces this."""
    import scheduler
    monkeypatch.setattr(scheduler, "online", lambda market_codes: True)


@pytest.fixture(autouse=True)
def _no_live_auction_register(monkeypatch):
    """No test reads the notaries' auction register; one about it passes its
    own `get` to modules/auctions_sk."""
    from modules import auctions_sk
    monkeypatch.setattr(auctions_sk, "refresh_quietly", lambda now=None: None)
    monkeypatch.setattr(auctions_sk, "PAUSE_S", 0)
    from modules import travel
    monkeypatch.setattr(travel, "PAUSE_S", 0)


@pytest.fixture(autouse=True)
def _no_calendar_reminders(monkeypatch):
    """The yearly reminders (modules/yearly) depend on today's date: a test
    run in December would see them in every message and page. Tests of them
    pass a date to yearly.due()."""
    from modules import yearly
    monkeypatch.setattr(yearly, "reminders", lambda today=None: yearly.due(today) if today else [])
