"""Backups and restores, the scheduled run, the alerts and the pipeline lock:
faults found in the December 2026 review, each with the case that showed it."""

import glob
import os
import sqlite3
import sys
import threading
import time
import types
from datetime import date, datetime, timedelta, timezone

import pytest

import config
import database as db
import scheduler
from modules import backup, pipeline_state
from scheduler import TZ
from tests.conftest import make_listing

UTC = timezone.utc


# ── Backups and restores ─────────────────────────────────────────────────────
@pytest.fixture
def live(tmp_path, monkeypatch):
    """The app's own database file (not a stand-in connection), with one flat,
    and backups/ beside it. Returns the file's path."""
    data = tmp_path / "data"
    monkeypatch.setattr(backup, "BACKUP_DIR", str(tmp_path / "backups"))
    monkeypatch.setattr(backup, "DATA_DIR", str(data))
    monkeypatch.setattr(db, "SQLITE_PATH", str(data / "sovereign.db"))
    db.init_db()
    db.upsert_listing(make_listing("kept"))
    return data / "sovereign.db"


def _ids() -> set:
    conn = db.get_conn()
    try:
        return {r[0] for r in conn.execute("SELECT id FROM listings")}
    finally:
        conn.close()


def _checkpoint(path) -> None:
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()


def _data_files(live) -> list[str]:
    return sorted(p.name for p in live.parent.iterdir())


def _garbage(live):
    live.write_bytes(b"\x07 not a database \x07" * 4000)


def _truncate(live):
    with open(live, "r+b") as f:
        f.truncate(6000)


@pytest.mark.parametrize("damage", [_garbage, _truncate])
def test_a_backup_is_restored_over_a_damaged_live_database(live, damage):
    path, _ = backup.backup_database(date(2026, 12, 1))
    db.upsert_listing(make_listing("later"))
    _checkpoint(live)
    damage(live)
    hurt = live.read_bytes()
    saved = backup.restore_database(path)
    assert _ids() == {"kept"}
    # The damaged file is kept, out of the way, for whoever wants to rescue it.
    assert saved.endswith(backup.DAMAGED_SUFFIX) and os.path.dirname(saved) == backup.BACKUP_DIR
    with open(saved, "rb") as f:
        assert f.read() == hurt
    assert [n for n in _data_files(live) if not n.startswith("sovereign.db")] == []


def test_a_live_database_with_an_unreadable_table_is_kept_as_damaged(live):
    path, _ = backup.backup_database(date(2026, 12, 1))
    _checkpoint(live)
    conn = sqlite3.connect(live)
    page = conn.execute("SELECT rootpage FROM sqlite_master WHERE name = 'listings'").fetchone()[0]
    size = conn.execute("PRAGMA page_size").fetchone()[0]
    conn.close()
    with open(live, "r+b") as f:
        f.seek((page - 1) * size)
        f.write(b"\xff" * size)
    saved = backup.restore_database(path)
    assert _ids() == {"kept"}
    assert saved.endswith(backup.DAMAGED_SUFFIX) and backup.integrity_problem(saved)


def test_a_backup_is_restored_where_the_live_file_is_missing(live):
    path, _ = backup.backup_database(date(2026, 12, 1))
    for f in live.parent.iterdir():
        f.unlink()
    assert backup.restore_database(path) is None
    assert _ids() == {"kept"}


def test_a_failed_restore_puts_the_damaged_file_back(live, monkeypatch):
    path, _ = backup.backup_database(date(2026, 12, 1))
    _checkpoint(live)
    _garbage(live)
    hurt = live.read_bytes()

    real = os.replace

    def full(src, dst, **kw):
        if ".restoring-" in str(src):
            raise OSError(28, "No space left on device")
        return real(src, dst, **kw)
    monkeypatch.setattr(backup.os, "replace", full)
    monkeypatch.setattr(backup.shutil, "copyfile",
                        lambda *a, **k: full(".restoring-", ""))
    with pytest.raises(backup.BackupError, match="nothing was restored"):
        backup.restore_database(path)
    assert live.read_bytes() == hurt
    assert _data_files(live) == ["sovereign.db"]


def test_a_restore_that_fails_midway_leaves_the_live_database(live, monkeypatch):
    path, _ = backup.backup_database(date(2026, 12, 1))
    db.upsert_listing(make_listing("later"))
    from database import accounts
    accounts.create("alex", "correct horse battery")

    def dies(conn, rows):
        raise RuntimeError("killed")
    monkeypatch.setattr(backup, "_keep_accounts", dies)
    with pytest.raises(RuntimeError):
        backup.restore_database(path)
    assert _ids() == {"kept", "later"}
    assert accounts.count() == 1
    assert not [n for n in _data_files(live) if n.startswith(".")]


def test_a_locked_live_database_is_left_alone_and_said_so(live, monkeypatch):
    # Python's online backup retries a locked database for ever: the restore
    # hung instead of saying what holds it.
    path, _ = backup.backup_database(date(2026, 12, 1))
    db.upsert_listing(make_listing("later"))
    real = db.get_conn

    def impatient():
        c = real()
        c.execute("PRAGMA busy_timeout = 50")
        return c
    monkeypatch.setattr(db, "get_conn", impatient)
    monkeypatch.setattr(backup, "LOCK_WAIT_S", 0.3, raising=False)
    writer = sqlite3.connect(live)
    writer.execute("BEGIN IMMEDIATE")
    said = []

    def restore():
        try:
            backup.restore_database(path)
        except backup.BackupError as e:
            said.append(str(e))
    t = threading.Thread(target=restore, daemon=True)
    t.start()
    t.join(15)
    hung = t.is_alive()
    writer.rollback()
    writer.close()
    t.join(15)
    assert not hung
    assert "in use by another program" in said[0] and "nothing was restored" in said[0]
    assert _ids() == {"kept", "later"}


def test_a_restore_keeps_the_logins_of_today(live):
    # A copy from before accounts turned the login off: whoever reached the
    # address was in, with admin rights.
    from database import accounts
    before, _ = backup.backup_database(date(2026, 11, 30))
    accounts.create("alex", "correct horse battery")
    accounts.create("bea", "blue paper lantern sky")
    with_both, _ = backup.backup_database(date(2026, 12, 5))
    accounts.set_password("alex", "a newer longer password")
    accounts.delete("bea")
    for path in (before, with_both):
        backup.restore_database(path)
        assert [a["username"] for a in accounts.list_accounts()] == ["alex"]
        assert accounts.check_password("alex", "a newer longer password")
        assert accounts.get("alex")["role"] == "admin"


def test_the_backups_logins_come_back_where_there_are_none(live):
    from database import accounts
    accounts.create("alex", "correct horse battery")
    path, _ = backup.backup_database(date(2026, 12, 5))
    accounts._change("alex", "DELETE FROM accounts WHERE username = ?", ("alex",),
                     keeps_admin=True)
    backup.restore_database(path)
    assert accounts.count() == 1


def test_a_restore_that_lost_the_logins_says_so(live, caplog):
    path, _ = backup.backup_database(date(2026, 11, 30))
    _checkpoint(live)
    _garbage(live)
    backup.restore_database(path)
    assert "WITHOUT A LOGIN" in caplog.text


def test_a_backup_leaves_no_files_beside_it(live):
    path, _ = backup.backup_database(date(2026, 12, 1))
    assert _data_files(live) == ["sovereign.db"]
    saved = backup.save_live_copy()
    assert backup.integrity_problem(path) is None and backup.integrity_problem(saved) is None
    # A copy made by an older version is still in write-ahead-log mode.
    old = os.path.join(backup.BACKUP_DIR, "sovereign-2026-10-01.db")
    conn = sqlite3.connect(old)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE t (x)")
    conn.commit()
    conn.close()
    assert backup.integrity_problem(old) is None
    assert sorted(os.listdir(backup.BACKUP_DIR)) == sorted(
        os.path.basename(p) for p in (path, saved, old))


def test_a_failed_backup_leaves_no_readable_copy(live, monkeypatch):
    def full(src, dst, *a):
        dst.write(b"half")
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(backup.shutil, "copyfileobj", full)
    with pytest.raises(OSError):
        backup.backup_database(date(2026, 12, 1))
    assert _data_files(live) == ["sovereign.db"]
    assert os.listdir(backup.BACKUP_DIR) == []


def test_what_a_killed_backup_left_is_swept_by_the_next_run(live):
    os.makedirs(backup.BACKUP_DIR)
    old = time.time() - 2 * 3600
    left = [live.parent / ".backup-2026-11-01.tmp", live.parent / ".unpacked-7-x.db"]
    left += [live.parent.parent / "backups" / n for n in
             ("sovereign-2026-11-01.db.gz.part", "pre-restore-2026-11-01_100000.db-shm")]
    kept = [live.parent.parent / "backups" / n for n in
            ("pre-restore-2026-11-01_100000.db", "pre-restore-2026-11-02_100000.damaged.db-wal")]
    for p in left + kept:
        p.write_bytes(b"x")
        os.utime(p, (old, old))
    running = live.parent / ".unpacked-8-y.db"       # another process, right now
    running.write_bytes(b"x")
    backup.run_backup(date(2026, 12, 1))
    assert [p.name for p in left if p.exists()] == []
    assert all(p.exists() for p in [*kept, running])


def test_a_copy_saved_before_a_restore_goes_when_the_privacy_notice_says(live, monkeypatch):
    monkeypatch.setattr(backup, "BACKUP_KEEP_MONTHLY", 6)
    os.makedirs(backup.BACKUP_DIR)
    for name, days in (("2026-01-01_100000.db", 190), ("2026-06-01_100000.db", 170)):
        p = os.path.join(backup.BACKUP_DIR, backup.PRE_RESTORE_PREFIX + name)
        with open(p, "w") as f:
            f.write("x")
        when = time.time() - days * 86400
        os.utime(p, (when, when))
    assert "about 6 months" in backup.retention_text()
    assert backup.prune() == 1
    assert os.listdir(backup.BACKUP_DIR) == ["pre-restore-2026-06-01_100000.db"]


def test_the_off_site_export_follows_a_change_of_the_same_size(live, tmp_path):
    db.add_annotation("kept", "quiet street", 8)
    dest = tmp_path / "usb"
    path = backup.export_user_data(date(2026, 12, 1))
    backup.copy_off_site(str(dest))
    with open(path, encoding="utf-8") as f:
        text = f.read()
    with open(path, "w", encoding="utf-8") as f:
        f.write(text.replace('"vibe_score": 8', '"vibe_score": 2'))
    later = time.time() + 60
    os.utime(path, (later, later))
    assert backup.copy_off_site(str(dest)).startswith("1 file(s)")
    assert '"vibe_score": 2' in (dest / os.path.basename(path)).read_text(encoding="utf-8")
    assert backup.copy_off_site(str(dest)).startswith("0 file(s)")


def test_the_image_leaves_out_the_mac_launchers_environment():
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(here, "Start MFC PROPERTY.command"), encoding="utf-8") as f:
        assert ".venv" in f.read()
    with open(os.path.join(here, ".dockerignore"), encoding="utf-8") as f:
        ignored = {line.strip().rstrip("/") for line in f}
    assert {".venv", "venv", "env"} <= ignored


# ── A failed title deed outlives its ad ──────────────────────────────────────
def _flags(conn_fn) -> dict:
    c = conn_fn()
    try:
        return {r[0]: (r[1], r[2]) for r in
                c.execute("SELECT id, dup_group, dup_lv_failed FROM listings")}
    finally:
        c.close()


def _set(conn_fn, lid, **cols):
    c = conn_fn()
    c.execute(f"UPDATE listings SET {', '.join(f'{k} = ?' for k in cols)} WHERE id = ?",
              (*cols.values(), lid))
    c.commit()
    c.close()


class TestFailedCopyTakenDown:
    @pytest.fixture
    def flats(self, full_db):
        for lid, source, price in (("n1", "nehnutelnosti", 150_000), ("t1", "topreality", 149_000),
                                   ("b1", "bazos", 151_000)):
            db.upsert_listing(make_listing(lid, source=source, price_eur=price, size_m2=60))
        _set(full_db, "t1", lv_status="REJECTED", lv_checked_at="2026-12-01T06:00:00+00:00",
             is_active=0)
        return full_db

    def test_every_copy_still_listed_keeps_the_warning(self, flats):
        assert db.mark_duplicates() == 2
        assert _flags(flats) == {"n1": ("n1", 1), "b1": ("n1", 1), "t1": (None, None)}

    def test_another_flat_is_not_marked(self, flats):
        _set(flats, "t1", floor=7)
        _set(flats, "n1", floor=2)
        db.mark_duplicates()
        # b1 names no floor, but shares its group with a flat on another one.
        assert {i: f for i, (_g, f) in _flags(flats).items()} == {"n1": None, "b1": None,
                                                                 "t1": None}

    def test_a_deed_read_clean_since_clears_its_own_listing(self, flats):
        _set(flats, "n1", lv_status="PASS", lv_checked_at="2026-12-10T06:00:00+00:00")
        db.mark_duplicates()
        assert _flags(flats)["n1"][1] is None and _flags(flats)["b1"][1] == 1

    def test_one_read_clean_before_it_failed_does_not(self, flats):
        _set(flats, "n1", lv_status="PASS", lv_checked_at="2026-11-10T06:00:00+00:00")
        db.mark_duplicates()
        assert _flags(flats)["n1"][1] == 1


# ── The stale check after a portal went unread ───────────────────────────────
class TestStaleAfterAGap:
    @staticmethod
    def _ago(days):
        return (datetime.now(UTC) - timedelta(days=days)).isoformat()

    def _run(self, conn_fn, days_ago, listings=50, source="bazos"):
        c = conn_fn()
        c.execute("INSERT INTO portal_runs (market, source, run_at, listings, error) "
                  "VALUES ('sk', ?, ?, ?, ?)",
                  (source, self._ago(days_ago), listings, "" if listings else "blocked"))
        c.commit()
        c.close()

    def _listing(self, lid, days_ago):
        db.upsert_listing(make_listing(lid, scraped_at=self._ago(60),
                                       last_seen_at=self._ago(days_ago)))

    @pytest.fixture
    def conn_fn(self, full_db):
        c = full_db()
        from database.portal_runs import _ensure_portal_runs
        _ensure_portal_runs(c)
        c.commit()
        c.close()
        return full_db

    def test_the_first_run_after_the_gap_retires_nothing(self, conn_fn):
        self._listing("a", 25)
        self._run(conn_fn, 25)
        for d in range(1, 25):
            self._run(conn_fn, d, listings=0)       # blocked
        self._run(conn_fn, 0)
        assert db.deactivate_stale_listings(days=21, market="sk", sources=["bazos"]) == 0

    def test_it_goes_once_unseen_for_as_long_as_the_portal_was_read(self, conn_fn):
        self._listing("a", 40)
        self._run(conn_fn, 40)
        for d in range(0, 15):                      # back for 14 days: 7 + 14
            self._run(conn_fn, d)
        assert db.deactivate_stale_listings(days=21) == 1

    def test_read_every_day_or_once_a_week_it_is_21_days_as_before(self, conn_fn):
        for every in (1, 7):
            c = conn_fn()
            c.execute("DELETE FROM portal_runs")
            c.execute("DELETE FROM listings")
            c.commit()
            c.close()
            self._listing("old", 22)
            self._listing("new", 20)
            for d in range(0, 61, every):
                self._run(conn_fn, d)
            assert db.deactivate_stale_listings(days=21) == 1, every
            c = conn_fn()
            assert [r[0] for r in c.execute("SELECT id FROM listings WHERE is_active = 1")] == ["new"]
            c.close()

    def test_a_gap_longer_than_the_run_log_is_still_known(self, conn_fn):
        self._listing("a", 120)
        self._run(conn_fn, 121)
        self._run(conn_fn, 120)
        db.record_portal_run("sk", "bazos", self._ago(0), returned=50)
        assert db.deactivate_stale_listings(days=21) == 0
        c = conn_fn()
        assert c.execute("SELECT COUNT(*) FROM portal_runs").fetchone()[0] == 2
        c.close()


# ── The database's own upgrades ──────────────────────────────────────────────
def test_a_point_abroad_is_not_put_back_on_a_listing(full_db):
    for lid, lat, lng in (("home", 49.22, 18.74), ("abroad", 42.66, 27.73),
                          ("put_back", 42.66, 27.73)):
        db.upsert_listing(make_listing(lid))
        db.upsert_location({**dict.fromkeys(
            ("nearest_transit_m", "amenity_count", "grocery_count", "pharmacy_count",
             "school_count", "construction_risk", "noise_flag", "flood_zone",
             "walkability_score", "industrial_zone", "industrial_zone_name", "location_score",
             "location_tier")), "listing_id": lid, "lat": lat, "lng": lng,
            "scored_at": "2026-12-01"})
    _set(full_db, "home", lat=None, lng=None, coords_source=None)
    _set(full_db, "put_back", lat=42.66, lng=27.73, coords_source="geocode")   # an earlier start
    for _ in range(2):
        db.init_db()
        c = full_db()
        rows = {r[0]: tuple(r)[1:] for r in
                c.execute("SELECT id, lat, lng, coords_source FROM listings")}
        c.close()
        assert rows == {"home": (49.22, 18.74, "geocode"), "abroad": (None, None, None),
                        "put_back": (None, None, None)}


@pytest.mark.parametrize("ensure, table, column", [
    (lambda c: __import__("database.personal").personal.ensure_by_user(c, "annotations"),
     "annotations", "by_user"),
    (db._ensure_enrichment_columns, "listings", "lv_soft_flags"),
    (db._ensure_market_columns, "listings", "currency"),
    (db._ensure_location_columns, "location_scores", "risk_tried_at"),
    (db._ensure_cashflow_columns, "cashflow_scores", "model_version"),
    (db._ensure_rent_comps_columns, "rent_comps", "eur_per_m2"),
    (db._ensure_dev_project_column, "listings", "is_dev_project"),
])
def test_two_processes_can_upgrade_one_database(live, ensure, table, column):
    """The second one read "missing" before the first added the column."""
    class Late:
        """A connection whose PRAGMA table_info is from a moment ago."""

        def __init__(self, conn):
            self.conn = conn

        def execute(self, sql, *args):
            got = self.conn.execute(sql, *args)
            if "table_info" in sql and f"({table})" in sql:
                return [r for r in got.fetchall() if r[1] != column]
            return got

        def __getattr__(self, name):
            return getattr(self.conn, name)
    conn = db.get_conn()
    try:
        ensure(conn)
        ensure(Late(conn))
        assert column in {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
    finally:
        conn.close()


def test_since_your_last_visit_is_your_own(live, monkeypatch):
    import streamlit as st

    from dashboard.tabs import today
    from database import accounts

    def visit(name, when):
        monkeypatch.setattr(st, "session_state", {})
        monkeypatch.setattr("database.personal.actor", lambda: name)
        return today.since_last_visit(when)
    day = datetime(2026, 12, 15, 9, tzinfo=UTC)
    visit("", day)                                   # before there were accounts
    accounts.create("anna", "correct horse battery")
    accounts.create("bea1", "blue paper lantern sky")
    assert visit("anna", day + timedelta(days=3)) == day       # the owner's, taken over
    assert visit("bea1", day + timedelta(days=6)) == day - timedelta(days=1)    # their first
    assert visit("anna", day + timedelta(days=6, hours=1)) == day + timedelta(days=3)


# ── Keys and rates ───────────────────────────────────────────────────────────
def test_a_failed_ping_does_not_log_the_ping_address(monkeypatch, caplog):
    import requests

    from modules import heartbeat, redact
    secret = "0b7c1f3e-1111-2222-3333-444455556666"
    monkeypatch.setenv("HEALTHCHECK_URL", f"https://hc-ping.com/{secret}")
    error = (f"HTTPSConnectionPool(host='hc-ping.com', port=443): Max retries exceeded with "
             f"url: /{secret}/start (Caused by NameResolutionError)")

    def down(*a, **k):
        raise requests.ConnectionError(error)
    assert heartbeat.ping("start", post=down) is False
    assert secret not in caplog.text and "ConnectionError" in caplog.text
    assert secret not in redact.redact(error) and "hc-ping.com" in redact.redact(error)


def test_removing_the_arad_key_removes_its_error(monkeypatch):
    from modules import market_rates
    monkeypatch.setattr(market_rates, "fetch_sk", lambda get=None: None)
    monkeypatch.setenv("CZ_ARAD_API_KEY", "wrong-key")
    monkeypatch.setenv("CZ_ARAD_RATE_INDICATOR", "X1")

    def refuses(*a, **k):
        return types.SimpleNamespace(status_code=400, json=lambda: {
            "message": {"en": "Invalid API key"}})
    market_rates.refresh(get=refuses)
    assert "last attempt failed" in market_rates.describe("cz")
    monkeypatch.setenv("CZ_ARAD_API_KEY", "")
    market_rates.refresh(get=refuses)
    assert "last attempt failed" not in market_rates.describe("cz")
