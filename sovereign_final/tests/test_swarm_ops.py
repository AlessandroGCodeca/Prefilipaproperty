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
