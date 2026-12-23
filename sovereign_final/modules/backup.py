"""
modules/backup.py — a daily copy of the database, and a plain export of what
you typed into it.

Everything lives in one SQLite file, in Docker on a named volume, so
`docker compose down -v` (or a broken volume) took the deal pipeline, notes
and contract drafts with it. Before each scheduled run this writes

  backups/sovereign-YYYY-MM-DD.db.gz  a full, consistent copy (SQLite's online
                                      backup — safe while the dashboard writes),
                                      gzip-compressed: a database file shrinks
                                      several times
  backups/your-data-YYYY-MM-DD.json   deal stages and their history, notes and
                                      vibe scores, contract drafts, and the flat
                                      LV numbers you entered — readable without
                                      the app

and keeps, of each kind, the newest BACKUP_KEEP_DAILY (7) days, the newest
copy of each of the last BACKUP_KEEP_WEEKLY (4) weeks and of each of the last
BACKUP_KEEP_MONTHLY (6) months: half a year back in less room than two weeks
of plain daily copies took. Older plain .db backups are still read, restored
and pruned the same way. In Docker, backups/ is a folder on this computer
(docker-compose.yml), outside the volume.

  python -m modules.backup                          back up now
  python -m modules.backup restore <file.db[.gz]>   put a copy back (the live
                                                    database is saved first as
                                                    backups/pre-restore-<time>.db)
  python -m modules.backup check <file.db[.gz]>     is a copy a sound database?

Every new copy is opened and checked (SQLite's quick_check) before it counts.
After it, the database gets its upkeep (upkeep()): fresh query statistics on
every run, and once a month a VACUUM, which gives back the room deleted rows
left (deed texts past LV_TEXT_RETENTION_DAYS, old price history).

Off the disk: set BACKUP_COPY_DIR in .env to a synced folder (on a Mac,
~/Library/Mobile Documents/com~apple~CloudDocs/Sovereign-backups is iCloud
Drive) and each run copies the new backups there too. Keep it private: the
backups hold title-deed texts with owners' names.

In Docker: `docker compose stop scheduler`, then
`docker compose exec dashboard python -m modules.backup restore backups/<file>.db`,
then `docker compose start scheduler`. Restoring goes through SQLite, not a
file copy, so a write-ahead log left beside the live file can't corrupt it.
Only a live file SQLite can no longer read is replaced: it is moved to
backups/pre-restore-<time>.damaged.db and the copy takes its place.
"""

import contextlib
import glob
import gzip
import json
import logging
import os
import re
import shutil
import sqlite3
import sys
import time
from datetime import date, datetime, timezone
from urllib.parse import quote

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import database
from config import (BACKUP_DIR, BACKUP_KEEP, BACKUP_KEEP_DAILY, BACKUP_KEEP_MONTHLY,
                    BACKUP_KEEP_WEEKLY, DATA_DIR)

log = logging.getLogger("sovereign")

DB_PREFIX, DATA_PREFIX = "sovereign-", "your-data-"
DB_SUFFIX = ".db.gz"
# A dated backup's name: its kind, its day, and what it is (".db" is the
# plain copy older versions wrote).
_DATED = re.compile(r"^(sovereign-|your-data-)(\d{4}-\d{2}-\d{2})\.(db\.gz|db|json)$")
# The live database as it was just before a restore wrote over it.
PRE_RESTORE_PREFIX = "pre-restore-"
# ... and when that file was damaged: the file itself, moved out of the way.
DAMAGED_SUFFIX = ".damaged.db"
# What a run that died leaves in backups/: this module's own unfinished files,
# and the side files of a finished copy.
_LEFTOVER = re.compile(r"^(sovereign-|your-data-|pre-restore-).*"
                       r"(\.part(-wal|-shm|-journal)?|\.db-(wal|shm))$")
# The files SQLite keeps beside a database.
_SIDE_FILES = ("-wal", "-shm", "-journal")
# How long a copy waits for another program's lock before it gives up.
LOCK_WAIT_S = 60
# Unfinished files older than this were left by a run that died.
LEFTOVER_AGE_S = 3600


class BackupError(Exception):
    pass


def _private(path: str) -> None:
    """Readable and writable by this computer's user only: a backup holds the
    deeds' texts with owners' names, deal files and your notes. Ignored where
    the system has no such permissions (Windows) or refuses.

    `docker compose exec` runs as root and the app doesn't: a file root makes
    is handed to the owner of its folder, or the app couldn't open it."""
    try:
        os.chmod(path, 0o600)
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            folder = os.stat(os.path.dirname(os.path.abspath(path)))
            os.chown(path, folder.st_uid, folder.st_gid)
    except OSError:
        pass


def _remove_db(path: str) -> None:
    """Delete a database file and the files SQLite left beside it."""
    for p in (path, *(path + s for s in _SIDE_FILES)):
        with contextlib.suppress(OSError):
            os.remove(p)


def _sqlite_code(e: sqlite3.Error) -> int | None:
    """SQLite's primary result code of an error; None when it has none."""
    code = getattr(e, "sqlite_errorcode", None)
    return code & 0xFF if code is not None else None


def _is_busy(e: sqlite3.Error) -> bool:
    return _sqlite_code(e) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)


def _is_damage(e: sqlite3.Error) -> bool:
    """The file itself can't be read: not a database, malformed, or the disk
    fails under it. Not "locked", "read-only" or "disk full", where the live
    database is sound."""
    return _sqlite_code(e) in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB,
                               sqlite3.SQLITE_IOERR)


def _copy(src, dst) -> None:
    """SQLite's online backup of `src` over `dst`, in one transaction: `dst`
    is the whole copy or stays as it was. Python retries a locked database
    for ever; this gives up after LOCK_WAIT_S."""
    gives_up = time.monotonic() + LOCK_WAIT_S

    def progress(status, remaining, total):
        if (status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
                and time.monotonic() >= gives_up):
            raise BackupError("the database is in use by another program")
    src.backup(dst, progress=progress)


def _copy_to_file(src, path: str) -> None:
    """A finished, closed copy of `src` in a new file at `path`, with no side
    files. Whatever a failure leaves is deleted."""
    _remove_db(path)                    # left by a run that died mid-copy
    try:
        dst = sqlite3.connect(path)
        try:
            _private(path)
            _copy(src, dst)
            # The copy takes over the live file's write-ahead-log mode, in
            # which merely opening it leaves -wal and -shm files beside it.
            dst.execute("PRAGMA journal_mode=DELETE")
        finally:
            dst.close()
    except BaseException:
        _remove_db(path)
        raise


@contextlib.contextmanager
def _plain(path: str):
    """The backup at `path` as a plain database file: itself, or, for a .gz,
    a decompressed copy beside the live database that is deleted afterwards.
    Raises BackupError when a .gz can't be decompressed."""
    if not path.endswith(".gz"):
        yield path
        return
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = os.path.join(DATA_DIR, f".unpacked-{os.getpid()}-{os.path.basename(path)[:-3]}")
    try:
        try:
            with gzip.open(path, "rb") as src, open(tmp, "wb") as dst:
                _private(tmp)
                shutil.copyfileobj(src, dst, 1 << 20)
        except (OSError, EOFError) as e:      # not gzip, or cut short
            raise BackupError(f"{type(e).__name__}: {e}") from None
        yield tmp
    finally:
        _remove_db(tmp)


def _open_to_read(path: str):
    """A read-only connection to a finished copy. Without a write-ahead log
    beside it the file is opened as immutable, so that reading a copy made in
    that mode doesn't leave -wal and -shm files."""
    wal = path + "-wal"
    alone = not (os.path.exists(wal) and os.path.getsize(wal))
    return sqlite3.connect(f"file:{quote(path, safe='/:' + os.sep)}?mode=ro"
                           + ("&immutable=1" if alone else ""), uri=True)


def integrity_problem(path: str) -> str | None:
    """None when SQLite reads the file at `path` (a .db, or a .db.gz) as a
    sound database (PRAGMA quick_check); else what is wrong with it."""
    try:
        with _plain(path) as plain:
            conn = _open_to_read(plain)
            try:
                rows = [r[0] for r in conn.execute("PRAGMA quick_check").fetchall()]
                conn.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()
            finally:
                conn.close()
    except BackupError as e:
        return str(e)
    except sqlite3.DatabaseError as e:
        return f"{type(e).__name__}: {e}"
    return None if rows == ["ok"] else "; ".join(rows[:3])


def keep_days(days, daily: int = None, weekly: int = None, monthly: int = None) -> set:
    """Of the days that have a backup, the ones to keep: the newest `daily`
    days, and the newest day of each of the newest `weekly` ISO weeks and of
    each of the newest `monthly` months."""
    daily = BACKUP_KEEP_DAILY if daily is None else daily
    weekly = BACKUP_KEEP_WEEKLY if weekly is None else weekly
    monthly = BACKUP_KEEP_MONTHLY if monthly is None else monthly
    newest_first = sorted(set(days), reverse=True)
    keep = set(newest_first[:max(daily, 0)])
    for count, bucket in ((weekly, lambda d: d.isocalendar()[:2]),
                          (monthly, lambda d: (d.year, d.month))):
        seen = set()
        for d in newest_first:
            b = bucket(d)
            if b in seen:
                continue
            if len(seen) >= count:
                break
            seen.add(b)
            keep.add(d)
    return keep


def _prune_dated(folder: str) -> int:
    """Delete the dated backups in `folder` that keep_days() lets go, each kind
    on its own. Returns how many went."""
    kinds: dict[str, dict[date, list[str]]] = {}
    for path in glob.glob(os.path.join(folder, "*")):
        m = _DATED.match(os.path.basename(path))
        if m and os.path.isfile(path):
            day = date.fromisoformat(m.group(2))
            kinds.setdefault(m.group(1), {}).setdefault(day, []).append(path)
    gone = 0
    for by_day in kinds.values():
        keep = keep_days(by_day)
        for day, paths in by_day.items():
            if day not in keep:
                for path in paths:
                    os.remove(path)
                    gone += 1
    return gone


def _reach_days() -> int:
    """How many days back the dated copies reach, as retention_text() says."""
    return max(BACKUP_KEEP_MONTHLY * 30 if BACKUP_KEEP_MONTHLY > 0 else
               BACKUP_KEEP_WEEKLY * 7 if BACKUP_KEEP_WEEKLY > 0 else BACKUP_KEEP_DAILY, 1)


def retention_text() -> str:
    """How far back the backups reach, for the privacy notice and the erase
    button: what an erased owner's data may still sit in."""
    parts = [f"the newest {BACKUP_KEEP_DAILY} days"]
    if BACKUP_KEEP_WEEKLY > 0:
        parts.append(f"one a week for {BACKUP_KEEP_WEEKLY} weeks")
    if BACKUP_KEEP_MONTHLY > 0:
        parts.append(f"one a month for {BACKUP_KEEP_MONTHLY} months")
    reach = (f"about {BACKUP_KEEP_MONTHLY} months" if BACKUP_KEEP_MONTHLY > 0 else
             f"about {BACKUP_KEEP_WEEKLY} weeks" if BACKUP_KEEP_WEEKLY > 0 else
             f"{BACKUP_KEEP_DAILY} days")
    return (", ".join(parts[:-1]) + " and " + parts[-1] if len(parts) > 1 else parts[0]) \
        + f", so the oldest is up to {reach} old"

# What a person typed or decided — the part of the database no scrape can
# rebuild.
_USER_TABLES = {
    "deal_stages":        "SELECT * FROM deal_stages ORDER BY listing_id",
    "deal_stage_history": "SELECT * FROM deal_stage_history ORDER BY changed_at",
    "annotations":        "SELECT * FROM annotations ORDER BY created_at",
    "contract_drafts":    "SELECT * FROM contract_drafts ORDER BY generated_at",
    # The due-diligence checklist, and which documents a deal has (their
    # contents are in the .db copy, not in this readable export).
    "deal_checklist":     "SELECT * FROM deal_checklist ORDER BY listing_id, item",
    "building_facts":     "SELECT * FROM building_facts ORDER BY listing_id",
    "owned_flats":        "SELECT * FROM owned_flats ORDER BY id",
    "owned_ledger":       "SELECT * FROM owned_ledger ORDER BY flat_id, month",
    "sold_prices":        "SELECT * FROM sold_prices ORDER BY id",
    "deal_files":         "SELECT id, listing_id, kind, name, mime, size, uploaded_at "
                          "FROM deal_files ORDER BY uploaded_at",
    "alert_rules":        "SELECT * FROM alert_rules ORDER BY position",
    "starred":            "SELECT * FROM starred ORDER BY starred_at",
    "viewing":            "SELECT * FROM viewing ORDER BY listing_id",          # UX4
    "saved_searches":     "SELECT * FROM saved_searches ORDER BY name",         # UX1
    # Who can log in, without the password hashes (those stay in the .db copy).
    "accounts":           "SELECT username, role, disabled, created_at, last_login_at "
                          "FROM accounts ORDER BY username",
}


def backup_database(day: date | None = None) -> tuple[str, bool]:
    """Copy the database to backups/sovereign-<day>.db.gz. Returns (path,
    written). A day's first copy is kept: it is the state before that day's
    first run, and a retry later that day must not overwrite it (a plain .db
    of that day, from before the backups were compressed, counts too)."""
    day = day or date.today()
    os.makedirs(BACKUP_DIR, exist_ok=True)
    target = os.path.join(BACKUP_DIR, f"{DB_PREFIX}{day.isoformat()}{DB_SUFFIX}")
    for existing in (target, target[:-3]):
        if os.path.exists(existing):
            return existing, False
    # Build the copy beside the live database, then move the finished file
    # across: a half-written backup never sits in backups/ under its real
    # name, and SQLite only ever writes to the volume it already works on.
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = os.path.join(DATA_DIR, f".backup-{day.isoformat()}.tmp")
    part = target + ".part"
    # A failure (a full disk, say) leaves neither file: each is a readable
    # copy of the whole database.
    try:
        src = database.get_conn()
        try:
            _copy_to_file(src, tmp)
        finally:
            src.close()
        # Opened and checked before it counts as a backup: a copy that can't be
        # read would only be found out on the day it is needed.
        problem = integrity_problem(tmp)
        if problem:
            raise BackupError(f"the copy of the database failed SQLite's check ({problem}) — "
                              f"no backup was written; the live database may be damaged")
        # An older backup may predate columns the code now expects. The dashboard
        # only runs init_db() once per process, so bring the schema up to date here.
        database.init_db()
        with open(tmp, "rb") as src, gzip.open(part, "wb", compresslevel=6) as dst:
            _private(part)
            shutil.copyfileobj(src, dst, 1 << 20)
        os.replace(part, target)
    finally:
        _remove_db(tmp)
        with contextlib.suppress(OSError):
            os.remove(part)
    return target, True


def _sweep_leftovers() -> None:
    """Delete what a run that died left behind: unfinished copies, and the
    empty -wal/-shm files older versions left beside the copies saved before a
    restore. Only old ones: another process may be writing one right now."""
    old = time.time() - LEFTOVER_AGE_S
    for path in (*glob.glob(os.path.join(glob.escape(DATA_DIR), ".backup-*")),
                 *glob.glob(os.path.join(glob.escape(DATA_DIR), ".unpacked-*")),
                 *glob.glob(os.path.join(glob.escape(DATA_DIR), ".restoring-*")),
                 *(p for p in glob.glob(os.path.join(glob.escape(BACKUP_DIR), "*"))
                   if _LEFTOVER.match(os.path.basename(p)))):
        # A damaged database's own write-ahead log is kept with it.
        if path.endswith(tuple(DAMAGED_SUFFIX + s for s in _SIDE_FILES)):
            continue
        with contextlib.suppress(OSError):
            if os.path.getmtime(path) >= old:
                continue
            if path.endswith(".db-wal") and os.path.getsize(path):
                continue                # holds writes not yet in its database
            os.remove(path)


def export_user_data(day: date | None = None) -> str:
    """Write deal stages, notes, contract drafts and entered LV numbers to
    backups/your-data-<day>.json (overwritten by later runs that day)."""
    day = day or date.today()
    os.makedirs(BACKUP_DIR, exist_ok=True)
    conn = database.get_conn()
    try:
        out = {"exported_at": datetime.now(timezone.utc).isoformat()}
        for name, sql in _USER_TABLES.items():
            out[name] = ([dict(r) for r in conn.execute(sql).fetchall()]
                         if database._has_table(conn, name) else [])
        # Enough of each listing those rows refer to (and of every flat whose
        # own LV you entered) to find it again without the database.
        # Not every table is about one listing (alert rules, saved searches,
        # your own flats): a row without a listing_id names none.
        ids = {r.get("listing_id") for name in _USER_TABLES for r in out[name]} - {None}
        rows = conn.execute(
            "SELECT id, url, title, district, price_eur, size_m2, lv_number, "
            "cadastral_area, lv_status, is_active FROM listings "
            "WHERE COALESCE(lv_number, '') != '' OR id IN (SELECT value FROM json_each(?)) "
            "ORDER BY id", (json.dumps(sorted(ids)),)).fetchall()
        out["listings"] = [dict(r) for r in rows]
    finally:
        conn.close()
    path = os.path.join(BACKUP_DIR, f"{DATA_PREFIX}{day.isoformat()}.json")
    tmp = path + ".part"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1, default=str)
    os.replace(tmp, path)
    _private(path)
    return path


def prune() -> int:
    """Delete the database copies and data exports keep_days() lets go, and
    the copies saved before a restore: all but the newest BACKUP_KEEP, and
    any older than the dated copies reach, since that is how long an erased
    owner's data is said to stay (retention_text). Returns how many went."""
    gone = _prune_dated(BACKUP_DIR)
    saved = sorted(glob.glob(os.path.join(BACKUP_DIR, f"{PRE_RESTORE_PREFIX}*.db")))
    too_old = time.time() - _reach_days() * 86400
    over = set(saved[:-BACKUP_KEEP]) if BACKUP_KEEP > 0 else set()
    for path in saved:
        if path in over or os.path.getmtime(path) < too_old:
            os.remove(path)
            _remove_db(path)            # its side files
            gone += 1
    return gone


def _off_site_is_current(path: str, target: str) -> bool:
    """Whether `target` is already the copy of `path`. The day's export is
    written again by every run and can keep its size with a digit changed, so
    its time counts too (within 2 s: a USB disk may store times no finer)."""
    return (os.path.exists(target)
            and os.path.getsize(target) == os.path.getsize(path)
            and os.path.getmtime(path) <= os.path.getmtime(target) + 2)


def copy_off_site(dest: str | None = None) -> str:
    """Copy backups/ into `dest` (BACKUP_COPY_DIR: an iCloud Drive or other
    synced folder, or a USB disk), so a disk failure or theft doesn't take the
    only copies with the database. The same days are kept there as here
    (keep_days). Returns a summary; "" when no folder is set. A failure
    (the disk isn't plugged in, iCloud refuses) raises BackupError and never
    touches the local backups."""
    dest = os.path.expanduser((dest or os.getenv("BACKUP_COPY_DIR") or "").strip())
    if not dest:
        return ""
    try:
        os.makedirs(dest, exist_ok=True)
        copied = 0
        for path in sorted(glob.glob(os.path.join(BACKUP_DIR, "*"))):
            name = os.path.basename(path)
            if not os.path.isfile(path) or name.endswith(".part") or name.startswith(
                    PRE_RESTORE_PREFIX):
                continue
            target = os.path.join(dest, name)
            if not _off_site_is_current(path, target):
                shutil.copy2(path, target + ".part")
                os.replace(target + ".part", target)
                _private(target)
                copied += 1
        _prune_dated(dest)
    except OSError as e:
        raise BackupError(f"the copy to {dest} failed: {e}") from e
    return f"{copied} file(s) copied to {dest}"


# ── Upkeep (EF6) ─────────────────────────────────────────────────────────────
# A VACUUM rewrites the whole file to give back the room deleted rows left;
# once a month is enough for a database that mostly grows.
VACUUM_EVERY_DAYS = 30


def _db_mb(path: str) -> float:
    """The database's size on disk, its write-ahead log included."""
    total = 0
    for p in (path, path + "-wal"):
        with contextlib.suppress(OSError):
            total += os.path.getsize(p)
    return total / 1e6


def upkeep(day: date | None = None) -> str:
    """Every run: PRAGMA optimize, so SQLite's query planner works from fresh
    statistics. When the last VACUUM is VACUUM_EVERY_DAYS old (or there never
    was one): VACUUM, then empty the write-ahead log it filled. Run after the
    day's backup. A busy database only postpones the VACUUM to the next run.
    The day of the last VACUUM is kept in the database itself (table upkeep).
    Returns a summary for the run's log ("" when there is nothing to say)."""
    day = day or date.today()
    conn = database.get_conn()
    conn.isolation_level = None              # VACUUM can't run in a transaction
    try:
        path = conn.execute("PRAGMA database_list").fetchone()[2] or ""
        # Every step below can meet the dashboard mid-write ("database is
        # locked"): the whole upkeep then waits for the next run.
        conn.execute("CREATE TABLE IF NOT EXISTS upkeep (name TEXT PRIMARY KEY, value TEXT)")
        row = conn.execute("SELECT value FROM upkeep WHERE name = 'last_vacuum'").fetchone()
        try:
            last = date.fromisoformat(row[0]) if row else None
        except (TypeError, ValueError):
            last = None
        conn.execute("PRAGMA optimize")
        if last and (day - last).days < VACUUM_EVERY_DAYS:
            return ""
        before = _db_mb(path)
        conn.execute("VACUUM")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("INSERT OR REPLACE INTO upkeep (name, value) VALUES ('last_vacuum', ?)",
                     (day.isoformat(),))
    except sqlite3.OperationalError as e:
        log.warning(f"Upkeep: postponed ({e})")
        return "⚠ database upkeep postponed to the next run (it was busy)"
    finally:
        conn.close()
    return f"database compacted ({before:.1f} → {_db_mb(path):.1f} MB)"


def run_backup(day: date | None = None) -> str:
    """The scheduler's backup step: copy, export, prune, and — with
    BACKUP_COPY_DIR set — a copy off this disk. Returns a summary."""
    _sweep_leftovers()
    path, written = backup_database(day)
    export_user_data(day)
    pruned = prune()
    name = os.path.basename(path)
    summary = (f"{name} {'written and checked' if written else 'already there (kept)'}, "
               f"data exported"
               + (f", {pruned} old backup(s) removed" if pruned else ""))
    # After the copy, never before it: a VACUUM rewrites the whole file. Its
    # failure never fails the run: the backup above stands.
    try:
        done = upkeep(day)
    except sqlite3.Error as e:
        done = f"⚠ database upkeep skipped ({type(e).__name__}: {e})"
    if done:
        summary += f", {done}"
    # A failed off-site copy never fails the run: the local backup stands.
    try:
        off = copy_off_site()
        if off:
            summary += f", {off}"
    except BackupError as e:
        summary += f", ⚠ off-site copy skipped ({e})"
    return summary


def _pre_restore_path(suffix: str = ".db") -> str:
    """A name not taken yet: two restores within a second must not write the
    second's copy over the first's, which may be the one that matters."""
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d_%H%M%S")
    path, n = os.path.join(BACKUP_DIR, f"{PRE_RESTORE_PREFIX}{stamp}"), 1
    base = path
    while any(os.path.exists(path + s) for s in (".db", DAMAGED_SUFFIX)):
        n += 1
        path = f"{base}-{n}"
    return path + suffix


def _live_damage() -> str | None:
    """What is wrong with the live database, read through from end to end;
    None when it is sound. Only the live file itself decides this, never an
    error of a copy: a backup folder that fails says nothing about it. Raises
    BackupError when it can't be looked at (locked, no permission)."""
    try:
        conn = database.get_conn()
        try:
            rows = [r[0] for r in conn.execute("PRAGMA quick_check").fetchall()]
        finally:
            conn.close()
    except sqlite3.DatabaseError as e:
        if not _is_damage(e):
            raise _not_restored(e) from e
        return str(e)
    return None if rows == ["ok"] else "; ".join(rows[:3])


def save_live_copy() -> str | None:
    """Copy the live database to backups/pre-restore-<time>.db (SQLite's
    online backup) and return its path; None when it holds nothing yet.

    It asks the database the app uses (database.get_conn) rather than looking
    for config.SQLITE_PATH on disk: that is the one the restore overwrites.
    As in backup_database, SQLite writes only beside the live database, and
    the finished file is then moved across."""
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = os.path.join(DATA_DIR, f".restoring-{os.getpid()}-live.db")
    part = None
    try:
        src = database.get_conn()
        try:
            if not src.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone():
                return None
            _copy_to_file(src, tmp)
        finally:
            src.close()
        problem = integrity_problem(tmp)
        if problem:
            raise BackupError(f"the copy of the live database is not sound ({problem})")
        os.makedirs(BACKUP_DIR, exist_ok=True)
        target = _pre_restore_path()
        part = target + ".part"
        shutil.copyfile(tmp, part)
        _private(part)
        os.replace(part, target)
    finally:
        _remove_db(tmp)
        if part:
            with contextlib.suppress(OSError):
                os.remove(part)
    return target


def _live_accounts(damaged: bool = False) -> tuple[str, list[dict]] | None:
    """(the accounts table's CREATE statement, its rows), or None when the
    live database has no account. From a `damaged` one, whatever SQLite can
    still reach: a file cut short is otherwise refused as a whole."""
    conn = sqlite3.connect(database.SQLITE_PATH) if damaged else database.get_conn()
    try:
        if damaged:
            conn.execute("PRAGMA writable_schema=ON")
        made = conn.execute("SELECT sql FROM sqlite_master WHERE type = 'table' "
                            "AND name = 'accounts'").fetchone()
        if not made:
            return None
        cur = conn.execute("SELECT * FROM accounts")
        names = [c[0] for c in cur.description]
        rows = [dict(zip(names, r)) for r in cur.fetchall()]
    finally:
        conn.close()
    if damaged:                         # a row read as nonsense is no login
        rows = [r for r in rows if all(isinstance(r.get(k), str)
                                       for k in ("username", "pw_hash", "role", "created_at"))]
    return (made[0], rows) if rows else None


def _keep_accounts(conn, accounts: tuple[str, list[dict]]) -> None:
    """Put the live database's accounts into the copy about to be restored,
    in place of the copy's own. A copy from before there were accounts would
    otherwise turn the login off, and any copy bring back deleted accounts
    and old passwords."""
    sql, rows = accounts
    conn.execute("DROP TABLE IF EXISTS accounts")
    conn.execute(sql)
    for r in rows:
        conn.execute(f"INSERT OR IGNORE INTO accounts ({', '.join(r)}) "
                     f"VALUES ({', '.join('?' * len(r))})", tuple(r.values()))
    conn.commit()


def _count_accounts(conn) -> int:
    try:
        return conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0]
    except sqlite3.OperationalError:            # from before accounts
        return 0


def _write_over_live(prepared: str) -> None:
    """The prepared copy into the live database, through SQLite."""
    src = sqlite3.connect(prepared)
    try:
        dst = database.get_conn()
        try:
            _copy(src, dst)
        finally:
            dst.close()
    finally:
        src.close()


def _replace_damaged(prepared: str) -> str:
    """Move the live file SQLite can't read out of the way, with its side
    files, and the prepared copy into its place. Returns where the damaged
    file is. If the copy can't take its place, everything is put back."""
    live = database.SQLITE_PATH
    target = _pre_restore_path(DAMAGED_SUFFIX)
    # Renamed in its own folder first: that reads nothing from a failing disk
    # and works when backups/ is on another one.
    aside = os.path.join(os.path.dirname(live) or ".", os.path.basename(target))
    moved = []
    try:
        for s in (*_SIDE_FILES, ""):
            if os.path.exists(live + s):
                os.replace(live + s, aside + s)
                moved.append(s)
        try:
            os.replace(prepared, live)
        except OSError:                 # not on one disk: a plain copy
            shutil.copyfile(prepared, live)
        _private(live)
    except BaseException as e:
        if "" in moved:
            with contextlib.suppress(OSError):
                os.remove(live)
        for s in reversed(moved):
            os.replace(aside + s, live + s)
        if isinstance(e, OSError):
            raise BackupError(f"the damaged database couldn't be moved out of the way ({e}): "
                              f"stop the dashboard and the scheduler, then restore again — "
                              f"nothing was restored") from e
        raise
    # Then to backups/, where prune() finds it. Unreadable, it stays put.
    try:
        os.makedirs(BACKUP_DIR, exist_ok=True)
        for s in moved:
            shutil.copyfile(aside + s, target + s)
            _private(target + s)
    except OSError as e:
        _remove_db(target)
        log.warning(f"⚠ The damaged database stays beside the restored one, as {aside} ({e}). "
                    f"Delete it once you don't need it: it holds owners' names.")
        return aside
    _remove_db(aside)
    return target


def _prepare(path: str, accounts, prepared: str) -> int:
    """The backup at `path` as a finished database file at `prepared`, with
    the live database's `accounts` in it. Returns how many it has."""
    with _plain(path) as plain:
        src = _open_to_read(plain)
        try:
            _copy_to_file(src, prepared)
        finally:
            src.close()
    conn = sqlite3.connect(prepared)
    try:
        if accounts:
            _keep_accounts(conn, accounts)
        return _count_accounts(conn)
    finally:
        conn.close()


def restore_database(path: str) -> str | None:
    """Replace the live database's contents with the backup at `path` (a .db
    or a .db.gz). Stop the scheduler first: a run in progress would keep
    writing over it.

    The backup is checked before anything is touched, and the live database
    is first saved as backups/pre-restore-<time>.db, so restoring the wrong
    file can be undone by restoring that one. Returns its path.

    The copy is prepared in a file of its own and goes into the live database
    in one transaction: a restore that fails midway leaves the live database
    as it was. A live file that is damaged (_live_damage) is moved to
    backups/pre-restore-<time>.damaged.db (the path returned then) and the
    copy takes its place. One that is only locked, or that can't be saved
    first, is left alone, and BackupError says so. Accounts stay the live
    database's (_keep_accounts)."""
    if not os.path.isfile(path):
        raise FileNotFoundError(path)
    problem = integrity_problem(path)
    if problem:
        raise BackupError(f"{path} is not a sound database ({problem}) — nothing was restored")
    missing = not os.path.exists(database.SQLITE_PATH)
    damage = _live_damage()
    # On their own: a page gone bad among the listings doesn't cost the logins.
    accounts = None
    try:
        accounts = _live_accounts(damaged=bool(damage))
    except sqlite3.DatabaseError as e:
        if not damage:
            raise _not_restored(e) from e
    # A damaged file can also simply seem to have none.
    unread = bool(damage) and not accounts
    saved = None
    if not damage:
        try:
            saved = save_live_copy()
        except (BackupError, sqlite3.Error, OSError) as e:
            raise BackupError(f"the live database couldn't be saved first ({e}) — "
                              f"nothing was restored") from e
    os.makedirs(DATA_DIR, exist_ok=True)
    prepared = os.path.join(DATA_DIR, f".restoring-{os.getpid()}.db")
    try:
        try:
            logins = _prepare(path, accounts, prepared)
        except (BackupError, sqlite3.Error, OSError) as e:
            raise BackupError(f"the backup couldn't be made ready ({e}) — "
                              f"nothing was restored") from e
        if not damage:
            try:
                _write_over_live(prepared)
            except sqlite3.DatabaseError as e:
                damage = _live_damage()
                if not damage:
                    raise _not_restored(e) from e
            except BackupError as e:
                raise BackupError(f"{e} — nothing was restored") from e
        if damage:
            moved = _replace_damaged(prepared)
            log.warning(f"⚠ The live database was damaged ({damage}). It is kept as {moved}, "
                        f"and the backup took its place.")
            saved = saved or moved
    finally:
        _remove_db(prepared)
    if missing:                         # made just now, perhaps by root
        for p in (database.SQLITE_PATH, *(database.SQLITE_PATH + s for s in _SIDE_FILES)):
            _private(p)
    if unread:
        log.warning("⚠ No logins could be read from the damaged database: the accounts are "
                    "the backup's, passwords included."
                    + ("" if logins else " It has none, so the dashboard opens WITHOUT A LOGIN "
                       "unless SIGNUP_PASSWORD or DASHBOARD_PASSWORD is set in .env: set one "
                       "before anyone else can reach it."))
    # An older backup may predate columns the code now expects. The dashboard
    # only runs init_db() once per process, so bring the schema up to date here.
    database.init_db()
    return saved


def _not_restored(e: sqlite3.Error) -> BackupError:
    if _is_busy(e):
        return BackupError("the live database is in use by another program: stop the scheduler "
                           "and any running step, then restore again — nothing was restored")
    return BackupError(f"the live database can't be written ({e}) — nothing was restored")


if __name__ == "__main__":
    args = sys.argv[1:]
    if args[:1] == ["restore"] and len(args) == 2:
        try:
            saved = restore_database(args[1])
        except (BackupError, FileNotFoundError) as e:
            sys.exit(f"NOT RESTORED: {e}")
        print(f"Restored {args[1]} into {database.SQLITE_PATH}."
              + (f"\nThe damaged database is kept as {saved}."
                 if saved and saved.endswith(DAMAGED_SUFFIX) else
                 f"\nThe database as it was before is saved as {saved} — restore that "
                 f"file to undo this." if saved else ""))
    elif args[:1] == ["check"] and len(args) == 2:
        problem = integrity_problem(args[1])
        print("OK — a sound database." if not problem else f"NOT SOUND: {problem}")
        sys.exit(1 if problem else 0)
    elif not args:
        print(run_backup())
    else:
        sys.exit("usage: python -m modules.backup [restore <backup.db[.gz]> | "
                 "check <backup.db[.gz]>]")
