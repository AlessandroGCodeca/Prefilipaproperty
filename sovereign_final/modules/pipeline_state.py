"""
modules/pipeline_state.py — who is running the pipeline, and how the last
scheduled run went.

Two processes run pipeline work against one database: the scheduler (daily at
06:00) and the dashboard's sidebar buttons. Nothing stopped both from
scraping a portal or checking LVs at the same time. PipelineLock is a lock
they both take. It lives in the database they already share: SQLite's own
locking works across the two Docker containers, a lock file would not on
every platform. The holder refreshes a heartbeat while it works, so a lock
left behind by a process that died frees itself after STALE_AFTER_S, once it
has been watched for CONFIRM_S: when the computer wakes, a run in progress has
an old heartbeat too, until its next beat.

The scheduler also writes STATUS_FILE at the start and end of every attempt,
failed or not, so the dashboard can show when the pipeline last ran and
whether it worked. A full run started from the dashboard (▶ RUN EVERYTHING)
writes it the same way. A pipeline whose every scraper failed used to be recorded
as done, and nothing on the dashboard said so.

Each market (markets.py) runs its own pipeline and has its own status file:
STATUS_FILE is Slovakia's, as it always was; another market's sits beside it
(pipeline_status_cz.json). The one lock is shared by both.
"""

import json
import logging
import os
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta

import pytz

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import database
from config import DATA_DIR

log = logging.getLogger("sovereign")

STATUS_FILE   = os.path.join(DATA_DIR, "pipeline_status.json")
# The time zone the dashboard shows times in: the scheduler's (scheduler.TZ).
LOCAL_TZ      = pytz.timezone("Europe/Bratislava")
HEARTBEAT_S   = 30
STALE_AFTER_S = 300
# How long an old heartbeat is watched for a new beat before its run counts as
# dead: a beat's interval, and time to write it.
CONFIRM_S     = HEARTBEAT_S + 15
# A successful run older than this means the scheduler isn't running.
OVERDUE_AFTER = timedelta(hours=30)


# ── Lock ──────────────────────────────────────────────────────────────────────
class PipelineBusy(Exception):
    """Someone else holds the pipeline lock."""

    def __init__(self, lock: dict):
        self.lock = lock
        # Old, but not yet watched long enough to be taken over.
        self.checking = _stale(lock)
        super().__init__(describe_lock(lock) if not self.checking else
                         f"{lock.get('holder') or 'Another run'} hasn't reported for over "
                         f"{STALE_AFTER_S // 60} minutes. Checking whether it stopped, or this "
                         f"computer was only asleep")


class LockLost(Exception):
    """This process's run lost the pipeline lock to another one."""


# Set when the lock this process held was taken over; a run checks it before
# each step (scheduler), so that two runs don't go on side by side.
_lost = threading.Event()


def lock_lost() -> bool:
    return _lost.is_set()


def describe_lock(lock: dict, now: datetime | None = None) -> str:
    """'scheduler is running (since 06:00)'. The lock row's time is UTC
    (database.try_lock_pipeline); it is shown in Bratislava time, as every
    other time on the dashboard is."""
    when = _parse(lock.get("acquired_at"))
    local = when.astimezone(LOCAL_TZ).isoformat() if when else None
    return (f"{lock.get('holder') or 'Another run'} is running "
            f"(since {_short_time(local, now)})")


class PipelineLock:
    """`with PipelineLock("scheduler"):` — raises PipelineBusy when the lock
    is still held by someone else after `wait_s` seconds."""

    def __init__(self, holder: str, wait_s: float = 0, poll_s: float = 15):
        self.holder, self.wait_s, self.poll_s = holder, wait_s, poll_s
        self.token = uuid.uuid4().hex
        self._stop = threading.Event()
        self._beat: threading.Thread | None = None

    def acquire(self) -> None:
        deadline = time.monotonic() + self.wait_s
        while True:
            # Taken only if it is free, or its holder has been watched long
            # enough to be known dead.
            busy = database.try_lock_pipeline(self.holder, self.token, float("inf"))
            if busy and _lock_abandoned(busy):
                busy = database.try_lock_pipeline(self.holder, self.token, STALE_AFTER_S)
            if busy is None:
                break
            left = deadline - time.monotonic()
            if left <= 0:
                raise PipelineBusy(busy)
            time.sleep(min(self.poll_s, left))
        _lost.clear()
        self._beat = threading.Thread(target=self._heartbeat, daemon=True,
                                      name="pipeline-lock-heartbeat")
        self._beat.start()

    def release(self) -> None:
        self._stop.set()
        try:
            database.unlock_pipeline(self.token)
        except Exception as e:
            # Not fatal: the heartbeat has stopped, so the row goes stale and
            # the next run takes it over.
            log.warning(f"Couldn't release the pipeline lock: {e}")

    def _heartbeat(self) -> None:
        while not self._stop.wait(HEARTBEAT_S):
            try:
                if not database.heartbeat_pipeline_lock(self.token):
                    if self._stop.is_set():         # released meanwhile
                        return
                    _lost.set()
                    log.warning("Pipeline lock lost: it went stale and was taken over.")
                    return
            except Exception as e:
                log.warning(f"Pipeline lock heartbeat failed: {e}")

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc):
        self.release()
        return False


# ── Scheduled-run status ──────────────────────────────────────────────────────
def status_file(market: str = "sk") -> str:
    """The market's status file: STATUS_FILE for Slovakia, a sibling named
    for the market otherwise. Read at call time, so moving STATUS_FILE
    moves every market's."""
    if (market or "sk") == "sk":
        return STATUS_FILE
    base, ext = os.path.splitext(STATUS_FILE)
    return f"{base}_{market}{ext or '.json'}"


def read_status(market: str = "sk") -> dict | None:
    try:
        with open(status_file(market), encoding="utf-8") as f:
            status = json.load(f)
    except (OSError, ValueError):
        return None
    return status if isinstance(status, dict) else None


def write_status(status: dict, market: str = "sk") -> None:
    """Write atomically: the dashboard reads this file while it changes."""
    path = status_file(market)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(status, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def _parse(iso: str | None) -> datetime | None:
    try:
        when = datetime.fromisoformat(iso) if iso else None
    except (TypeError, ValueError):
        return None
    return when if when and when.tzinfo else None


def _short_time(iso: str | None, now: datetime | None = None) -> str:
    """'06:42' today, else '7 Oct 06:42' — in the time zone the run wrote."""
    when = _parse(iso)
    if not when:
        return "?"
    now = now.astimezone(when.tzinfo) if now else datetime.now(when.tzinfo)
    if when.date() == now.date():
        return when.strftime("%H:%M")
    return f"{when.day} {when.strftime('%b %H:%M')}"


# The old heartbeat this process is watching, and since when (monotonic).
_watched: tuple[str, float] | None = None


def _still_silent(beat: str) -> bool:
    """Whether this old heartbeat has stood unchanged for CONFIRM_S since
    this process first saw it."""
    global _watched
    now = time.monotonic()
    if _watched is None or _watched[0] != beat:
        _watched = (beat, now)
    return now - _watched[1] >= CONFIRM_S


def _lock_abandoned(lock: dict, now: datetime | None = None) -> bool:
    """Whether the lock's holder is gone, so that the next PipelineLock takes
    it over: its heartbeat is older than STALE_AFTER_S and (unless `now` is
    given) has been watched for CONFIRM_S without a new beat."""
    return _stale(lock, now) and (now is not None or _still_silent(lock["heartbeat_at"]))


def _stale(lock: dict, now: datetime | None = None) -> bool:
    """Whether the lock's heartbeat is older than STALE_AFTER_S. A row with no
    readable heartbeat counts as kept."""
    beat = _parse(lock.get("heartbeat_at"))
    if not beat:
        return False
    return ((now or datetime.now(beat.tzinfo)) - beat).total_seconds() >= STALE_AFTER_S


def overdue(status: dict | None, now: datetime | None = None) -> bool:
    """True when the last run that finished did so more than OVERDUE_AFTER
    ago, or none ever did: the daily run isn't happening."""
    finished = _parse((status or {}).get("finished_at"))
    if not finished:
        return False
    return (now or datetime.now(finished.tzinfo)) - finished > OVERDUE_AFTER


def summarize(status: dict | None, lock: dict | None,
              now: datetime | None = None) -> tuple[str, str]:
    """(level, text) describing the last full pipeline run, for the
    dashboard: the scheduler's, or one the dashboard's ▶ RUN EVERYTHING
    started (trigger "dashboard"). level is 'ok', 'running', 'warning' or
    'error'; 'none' when no run is on record."""
    if not status:
        return ("none", "No full run on record yet. ▶ RUN EVERYTHING runs every step "
                        "below in order; the scheduler (Docker starts it) runs them "
                        "daily at 06:00.")
    def when(key):
        return _short_time(status.get(key), now)

    # Started from the dashboard: no scheduler retries it or runs it again,
    # so the text points at the button instead.
    manual = status.get("trigger") == "dashboard"
    run = "full run" if manual else "scheduled run"
    state = status.get("state")
    if state == "running":
        # Status files from before "holder" was written are the scheduler's.
        # A lock nobody keeps alive is left over from a process that died
        # mid-run (the dashboard's Terminal window closed, say).
        if (lock and lock.get("holder") == (status.get("holder") or "scheduler")
                and not _lock_abandoned(lock, now)):
            return "running", f"{run.capitalize()} in progress (started {when('started_at')})."
        if manual:
            return ("error", f"The full run started {when('started_at')} never finished — "
                             f"the dashboard stopped mid-run. Press ▶ RUN EVERYTHING "
                             f"to run it again.")
        return ("error", f"The scheduled run started {when('started_at')} never "
                         f"finished — the scheduler stopped mid-run. It runs again "
                         f"at its next start or at 06:00.")
    if state == "failed":
        retry = status.get("next_retry_at")
        if manual:
            then = "Press ▶ RUN EVERYTHING to try again."
        elif retry:
            then = f"Retrying at about {when('next_retry_at')}."
        else:
            then = "No more retries today — check the scheduler log (logs/scheduler.log)."
        return ("error", f"{run.capitalize()} {when('finished_at')} FAILED: "
                         f"{status.get('error') or 'unknown error'}. {then}")
    failed = [s["step"] for s in status.get("steps", []) if not s.get("ok")]
    finished = _parse(status.get("finished_at"))
    ref = now or datetime.now(finished.tzinfo if finished else None)
    if finished and ref - finished > OVERDUE_AFTER:
        if manual:
            return ("warning", f"Last full run {when('finished_at')}, over a day ago. "
                               f"Press ▶ RUN EVERYTHING to refresh.")
        return ("warning", f"Last scheduled run {when('finished_at')} — none since. "
                           f"Is the scheduler running?")
    if failed:
        return ("warning", f"Last {run} {when('finished_at')}: done, but "
                           f"{len(failed)} step(s) failed — {', '.join(failed)}.")
    return "ok", f"Last {run} {when('finished_at')}: {status.get('summary') or 'done'}."
