"""
scheduler.py — MFC PROPERTY
Runs the full pipeline every day at 06:00 CET.
On launch it runs only to catch up: when no run has succeeded since the last
06:00 (first start, the machine was off at 06:00, or the run failed).
Restarting the container, Docker Desktop or the PC does not re-run a pipeline
that already ran today. A 06:00 the machine slept through (the process was
suspended, not restarted) runs once when it wakes. A catch-up that runs
past the next 06:00 then runs the markets that 06:00 still owes.
A run succeeds when at least one portal returned listings; a portal that
returns none fails its step, and its listings are not retired as stale
(each portal's count per run: database/portal_runs.py). A failed run (every scraper
blocked, say) is retried hourly, up to three times, and one that found no
internet every ten minutes, uncounted; each attempt's outcome is
written to data/pipeline_status.json, which the dashboard shows.
Keep this running alongside the dashboard.

The dashboard's ▶ RUN EVERYTHING button runs the same pipeline through
run_all_markets(), for anyone who runs the dashboard without this scheduler.

Markets (markets.py): Slovakia and Czechia each have their own pipeline —
their own portals (SCRAPERS[market]), steps, success record, retries and
status file — run one after the other under the one shared pipeline lock. A
market whose run fails, or whose step raises, does not stop the other's.
run_pipeline() with no market is the Slovak pipeline, exactly as before.
"""

import contextlib
import importlib
import logging, sys, os
import socket
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from logging.handlers import RotatingFileHandler

from apscheduler.schedulers.blocking import BlockingScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
import pytz

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from config import DATA_DIR, LOGS_DIR, PORTALS_SIDE_BY_SIDE
from modules.redact import redact

log = logging.getLogger("sovereign")
TZ  = pytz.timezone("Europe/Bratislava")
RUN_HOUR = 6

# When the last successful pipeline run finished — beside the database, on
# the sovereign_data volume in Docker, so it outlives the container.
LAST_RUN_FILE = os.path.join(DATA_DIR, "last_pipeline_run")


LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_BACKUPS   = 5


def _setup_logging() -> None:
    os.makedirs(LOGS_DIR, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s  %(levelname)-8s  %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=[
            # Rotated: at LOG_MAX_BYTES the file becomes scheduler.log.1 (and
            # so on, LOG_BACKUPS of them), so a scheduler left running for
            # months never fills the disk.
            RotatingFileHandler(os.path.join(LOGS_DIR, "scheduler.log"), encoding="utf-8",
                                maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUPS),
            logging.StreamHandler(sys.stdout),
        ],
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)   # one line per Claude call
    # No key from .env reaches the log file, even inside an error's URL.
    from modules import redact
    redact.install()


def last_slot(now: datetime) -> datetime:
    """The most recent scheduled run time (06:00 Bratislava) at or before
    `now`. Localised per day, so it stays 06:00 across a DST change."""
    day = now.astimezone(TZ).date()
    slot = TZ.localize(datetime(day.year, day.month, day.day, RUN_HOUR))
    if slot > now:
        day -= timedelta(days=1)
        slot = TZ.localize(datetime(day.year, day.month, day.day, RUN_HOUR))
    return slot


def last_run_file(market: str = "sk") -> str:
    """LAST_RUN_FILE for Slovakia; a sibling named for any other market."""
    return LAST_RUN_FILE if market == "sk" else f"{LAST_RUN_FILE}_{market}"


def read_last_run(market: str = "sk") -> datetime | None:
    try:
        with open(last_run_file(market), encoding="utf-8") as f:
            when = datetime.fromisoformat(f.read().strip())
    except (OSError, ValueError):
        return None
    return when if when.tzinfo else None


def record_run(when: datetime, market: str = "sk") -> None:
    path = last_run_file(market)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(when.isoformat())


def catch_up_due(now: datetime, last_run: datetime | None) -> bool:
    """Whether a run is owed at startup: none has succeeded since the last
    06:00. A run interrupted before it finished (the PC shut down mid-run) or
    one that failed left no record, so it is owed too."""
    # A success recorded in the future was written while the clock was
    # ahead: it says nothing about the 06:00s since.
    return last_run is None or last_run < last_slot(now) or last_run > now


# A failed run is tried again RETRY_AFTER later, up to MAX_ATTEMPTS a day
# (06:00 plus three retries): a portal that blocked the 06:00 run is often
# back within the hour.
RETRY_AFTER  = timedelta(hours=1)
MAX_ATTEMPTS = 4
# How long a run waits for a dashboard button's job to finish.
LOCK_WAIT_S  = 3600

# A run needs the internet: when the computer has just woken, the Wi-Fi may
# still be coming back. The scheduler's run waits this long for it, then gives
# up for OFFLINE_RETRY without using up one of the day's attempts.
NETWORK_WAIT_S, NETWORK_POLL_S = 300, 15
OFFLINE_RETRY = timedelta(minutes=10)
OFFLINE = "no internet connection"

# Each market's portals, in the order its pipeline reads them. A portal's name
# is also its host (online() looks it up).
SCRAPERS = {
    "sk": (("Nehnutelnosti.sk", "scraper.nehnutelnosti"),
           ("Bazos.sk",         "scraper.bazos"),
           ("Topreality.sk",    "scraper.topreality")),
    # Sreality.cz is the largest Czech portal, but its robots.txt disallows
    # the whole site (see BLOCKED), so it isn't read.
    "cz": (("Bezrealitky.cz",   "scraper.bezrealitky"),
           ("Reality.iDNES.cz", "scraper.idnes"),
           ("Bazos.cz",         "scraper.bazos_cz")),
}
# Portals left out of a market's run, and why. 🔗 TEST CZ SITES re-checks
# them live.
BLOCKED = {
    "cz": (("Sreality.cz", "scraper.sreality",
            "robots.txt disallows the whole site to crawlers other than the named "
            "search engines (User-agent: * / Disallow: /)"),),
}
STEP_COUNT = 14          # the Slovak pipeline's steps


def step_count(market: str = "sk") -> int:
    """How many steps a market's pipeline has."""
    return STEP_COUNT if market == "sk" else 1 + len(SCRAPERS[market]) + len(_CZ_STEPS)


def active_markets() -> list[str]:
    """The markets with at least one portal to read — the ones a run covers."""
    return [m for m in SCRAPERS if SCRAPERS[m]]
# Listings the "Fill missing details" step re-reads per run. Listings whose
# page never shows a size stay on its list, so a run re-reads at most this
# many of them instead of all of them every day.
FILL_DETAILS_LIMIT = 100


def online(market_codes) -> bool:
    """Whether the name of any of these markets' portals can be looked up. Behind a
    proxy the lookups are the proxy's, so there it is taken as yes."""
    if urllib.request.getproxies().get("https"):
        return True
    for m in market_codes:
        for host, _module in SCRAPERS.get(m, ()):
            try:
                socket.getaddrinfo(host.lower(), 443)
                return True
            except (OSError, UnicodeError):
                continue
    return False


def _wait_for_network(market_codes) -> bool:
    """Wait up to NETWORK_WAIT_S for the internet; whether it is there."""
    for left in range(NETWORK_WAIT_S // NETWORK_POLL_S, -1, -1):
        if online(market_codes):
            return True
        if left:
            time.sleep(NETWORK_POLL_S)
    return False


def retry_due(now: datetime, last_run: datetime | None, status: dict | None) -> bool:
    """Whether a failed run should be tried again now: no run has succeeded
    since the last 06:00, the latest attempt (this slot's) failed, and its
    retry time has come. The scheduler sets no retry time once a day's
    attempts are used up."""
    if not catch_up_due(now, last_run) or not status:
        return False
    if status.get("state") != "failed" or status.get("slot") != last_slot(now).isoformat():
        return False
    try:
        retry_at = datetime.fromisoformat(status.get("next_retry_at") or "")
    except ValueError:
        return False
    return now >= retry_at


def _step(steps: list, n: int, name: str, fn, total: int = STEP_COUNT):
    """Run one pipeline step: log it, record its outcome in `steps`, and
    never let it stop the run. fn returns (result, message); the result is
    returned, or None when the step raised. A run whose lock another run took
    over stops here (pipeline_state.LockLost)."""
    from modules import pipeline_state
    if pipeline_state.lock_lost():
        raise pipeline_state.LockLost()
    log.info(f"Step {n}/{total} — {name}")
    try:
        result, message = fn()
    except Exception as e:
        log.error(f"   ❌ {e}")
        steps.append({"step": name, "ok": False, "detail": redact(e)[:300]})
        return None
    log.info(f"   ✅ {message}")
    steps.append({"step": name, "ok": True, "detail": message})
    return result


def call_here(module: str, func: str, **kwargs):
    """Run module.func(**kwargs) in this process. The dashboard passes its own
    `call` to run_pipeline instead, which runs the browser-driven steps in a
    subprocess as its buttons do."""
    return getattr(importlib.import_module(module), func)(**kwargs)


def source_of(module: str) -> str:
    """The listings.source a portal's scraper stores: its module's name
    ("scraper.bazos_cz" → "bazos_cz")."""
    return module.rsplit(".", 1)[-1]


def portal_name(market: str, source: str) -> str:
    """A portal's name to show ("Bazos.cz") from its source, or the source
    itself for a portal no longer read (Sreality.cz's old listings)."""
    portals = [(n, m) for n, m in SCRAPERS.get(market, ())]
    portals += [(n, m) for n, m, _why in BLOCKED.get(market, ())]
    return next((n for n, m in portals if source_of(m) == source), source)


def _record_portal(market: str, module: str, started: str, returned, error: str) -> int:
    """Record what a portal returned this run (database.record_portal_run);
    the count of listings it returned. A failure to record is logged, never
    the step's failure."""
    from database import record_portal_run, count_seen_since
    error = redact(error)           # kept in the database and its backups
    try:
        return record_portal_run(market, source_of(module), started, returned, error)
    except Exception as e:
        log.error(f"   Couldn't record {module}'s run: {e}")
        try:
            return max(int(returned or 0), count_seen_since(source_of(module), market, started))
        except Exception:
            return int(returned or 0)


def _scrape(module: str, call=call_here, market: str = "sk"):
    """A portal's step. A portal that runs without an error but returns no
    listings — blocked behind a 200, or a page layout the parser no longer
    matches — fails its step, so the run says so and its listings are not
    retired as stale (housekeeping retires only the portals that returned
    listings). Each run's count is recorded for the dashboard. With no
    internet nothing is: that says nothing about the portal."""
    def run():
        from database.portal_runs import now_iso
        started = now_iso()
        try:
            n = call(module, "run", max_pages=10)
        except Exception as e:
            if not online([market]):
                raise RuntimeError(OFFLINE) from e
            _record_portal(market, module, started, 0, f"{type(e).__name__}: {e}")
            raise
        if not n and not online([market]):
            raise RuntimeError(OFFLINE)
        seen = _record_portal(market, module, started, n, "")
        if not seen:
            raise RuntimeError("returned no listings — blocked, or its page layout changed; "
                               "its listings are kept, not retired as stale")
        return seen, f"{n} listings" + (f" ({seen} seen)" if seen != n else "")
    return run


def _attempt(fn) -> tuple[bool, object, str]:
    """fn() as (ok, result, message), its error's text as the message."""
    try:
        result, message = fn()
    except Exception as e:
        return False, None, redact(e)
    return True, result, message


def _scrape_portals(steps: list, market: str, call, progress, first: int,
                    total: int) -> set:
    """Read the market's portals, each as its own step from step `first` on.
    Returns the modules that brought listings.

    Side by side (EF2, PORTALS_SIDE_BY_SIDE): each portal is a different site
    with its own pauses between pages, so reading them at the same time keeps
    each site's pace, and the reads take as long as the slowest portal
    rather than all of them added up. Their database writes still go one at
    a time (SQLite's lock, waited for up to 30 s). Each step is announced as
    its read starts and recorded, in the portals' order, once all are done."""
    portals = SCRAPERS[market]
    scraped = set()
    if not PORTALS_SIDE_BY_SIDE or len(portals) < 2:
        for i, (name, module) in enumerate(portals, start=first):
            if progress:
                progress(i, total, name)
            if _step(steps, i, name, _scrape(module, call, market), total) is not None:
                scraped.add(module)
        return scraped
    began = time.monotonic()
    with ThreadPoolExecutor(max_workers=len(portals), thread_name_prefix="portal") as pool:
        running = []
        for i, (name, module) in enumerate(portals, start=first):
            if progress:
                progress(i, total, name)
            log.info(f"Step {i}/{total} — {name} (side by side)")
            running.append(pool.submit(_attempt, _scrape(module, call, market)))
        outcomes = [f.result() for f in running]
    for (name, module), (ok, result, message) in zip(portals, outcomes):
        if ok:
            log.info(f"   ✅ {name}: {message}")
            steps.append({"step": name, "ok": True, "detail": message})
            if result is not None:
                scraped.add(module)
        else:
            log.error(f"   ❌ {name}: {message}")
            steps.append({"step": name, "ok": False, "detail": message[:300]})
    took = time.monotonic() - began
    log.info(f"   {len(portals)} portals read side by side in {int(took // 60)} min "
             f"{int(took % 60)} s")
    return scraped


def _run_steps(steps: list, call=call_here, progress=None,
               market: str = "sk") -> tuple[bool, str]:
    """The pipeline proper. Returns (ok, why not): a run is a success when at
    least one portal was read — the rest of the pipeline works on what the
    scrapers bring in, so a day with none of them has to be tried again.
    `progress(i, n, note)`, when given, hears which step is starting.

    Every step works on `market`'s listings only."""
    if market != "sk":
        return _run_market_steps(steps, market, call, progress)
    offline = False

    def step(n, name, fn):
        if progress:
            progress(n, STEP_COUNT, name)
        return _step(steps, n, name, _skip if offline and name in _NET_STEPS else fn)

    from modules.backup import run_backup
    step(1, "Backup", lambda: (None, run_backup()))

    scraped = _scrape_portals(steps, "sk", call, progress, 2, STEP_COUNT)
    offline = not scraped and not online(["sk"])

    # Listings the scrapers saved without a price, a size or a district: a
    # listing with no price or size is never scored, and the daily scrape
    # does not open its page again. Nehnutelnosti only (enrich_pending.py).
    def fill_details():
        # A portal that just blocked the scrape would make every one of these
        # page reads wait out its timeout (25 s each), on every retry.
        if "scraper.nehnutelnosti" not in scraped:
            return None, "skipped (Nehnutelnosti.sk couldn't be read this run)"
        c = call("enrich_pending", "run", limit=FILL_DETAILS_LIMIT)
        return None, (f"{c['checked']} re-read | +price {c['price']} | +size {c['size']} | "
                      f"+district {c['district']} | {c['gone']} gone")
    step(5, "Fill missing details", fill_details)

    # Rent comps. Rentals (prenájom) feed the live €/m² rents; the rebuild
    # drops the scores of listings whose district rate moved, so the scoring
    # step below re-scores them on the new rent.
    def rent():
        from scraper.rentals import run as rentals
        summary = rentals(max_pages=5)
        return None, (f"{summary.get('rentals', 0)} rentals | "
                      f"{summary.get('keys', 0)} districts | "
                      f"{summary.get('rescored', 0)} queued for re-scoring")
    step(6, "Rent comps (prenájom)", rent)

    # Housekeeping: stale-listing deactivation + dev-project flagging. With no
    # portal read today, "not seen for 21 days" says nothing about a listing,
    # so a few blocked days in a row must not retire everything.
    for i, (name, fn) in enumerate(_market_steps("sk", scraped), start=7):
        step(i, name, fn)

    if not scraped:
        return False, OFFLINE if offline else f"all {len(SCRAPERS['sk'])} scrapers failed"
    return True, ""


# The steps that do nothing but wait for timeouts when the internet is gone.
_NET_STEPS = {"Rent comps (prenájom)", "Rent comps", "LV Debt Filter", "Address Normalization",
              "Description Enrichment", "Location IQ", "Risk backfill"}


def _skip():
    return None, f"skipped ({OFFLINE})"


def _market_steps(market: str, scraped: set) -> list[tuple[str, object]]:
    """The steps after the scrapers (and, in Slovakia, the missing details
    and rent comps): housekeeping, the LV check, the optional Claude
    enrichment, scoring, location, risk and portal copies — each on
    `market`'s listings only. `scraped` holds the portals read this run."""
    def housekeeping():
        from database import deactivate_stale_listings, backfill_dev_project_flags
        from database import purge_old_lv_texts
        from config import LV_TEXT_RETENTION_DAYS
        dev = backfill_dev_project_flags()
        purged = sum(purge_old_lv_texts(LV_TEXT_RETENTION_DAYS).values())
        dev_note = f"flagged {dev} dev projects" + (
            f" | removed {purged} LV text(s) older than {LV_TEXT_RETENTION_DAYS} days"
            if purged else "")
        if not scraped:
            return None, f"{dev_note} | stale check skipped (no portal read)"
        # Per portal, and only the portals that returned listings this run: a
        # blocked or broken portal shows none of its listings, and "not seen
        # for 21 days" says nothing about them.
        stale = deactivate_stale_listings(days=21, market=market,
                                          sources=[source_of(m) for m in scraped])
        kept = [name for name, m in SCRAPERS.get(market, ()) if m not in scraped]
        return None, (f"Deactivated {stale} stale | {dev_note}"
                      + (f" | stale check skipped for {', '.join(kept)} (no listings this run)"
                         if kept else ""))

    def lv():
        from modules.debt_bot import run_debt_filter
        from modules.debt_bot import keyword_only
        p, r, u = run_debt_filter(market=market, batch=True)
        return None, (f"Clean: {p} | Rejected: {r} | Unverified: {u}"
                      + (" | keyword rules only (no ANTHROPIC_API_KEY)" if keyword_only() else ""))

    # Optional; needs ANTHROPIC_API_KEY (no-op without). Before scoring, so
    # blank districts resolve to a real rent rate instead of the €6.50/m²
    # default.
    def addresses():
        from modules.address_enrichment import run_address_enrichment
        return None, f"{run_address_enrichment(market=market, batch=True)} districts resolved"

    # Optional; needs ANTHROPIC_API_KEY. Before scoring, so parking/furnished
    # rent premiums are available to the cashflow engine.
    def descriptions():
        from modules.description_enrichment import run_description_enrichment
        return None, (f"{run_description_enrichment(market=market, batch=True)} "
                      f"descriptions parsed")

    def scoring():
        from modules.cashflow_runner import run_scoring
        return None, f"{run_scoring(market=market)} scored"

    def location():
        from modules.location_iq import run_location_scoring
        return None, f"{run_location_scoring(limit=200, market=market)} scored"

    # Noise / flood / construction for listings located before the real risk
    # data existed (bounded per run).
    def risk():
        from modules.location_iq import run_risk_backfill
        return None, f"{run_risk_backfill(limit=200, market=market)} listings"

    # Last, so it sees today's prices and LV verdicts.
    def merge():
        from database import mark_duplicates
        return None, f"{mark_duplicates(market=market)} listings in multi-portal groups"

    return [("Housekeeping", housekeeping), ("LV Debt Filter", lv),
            ("Address Normalization", addresses),
            ("Description Enrichment", descriptions), ("Cash-Flow Scoring", scoring),
            ("Location IQ", location), ("Risk backfill", risk),
            ("Merge portal copies", merge)]


# A market other than Slovakia: backup, its portals, its rent comps, then the
# shared steps above.
_CZ_STEPS = ("Rent comps",) + tuple(name for name, _ in _market_steps("cz", set()))


def _run_market_steps(steps: list, market: str, call=call_here,
                      progress=None) -> tuple[bool, str]:
    """A non-Slovak market's pipeline: its own portals and rent comps, then
    the steps every market shares (_market_steps), all on its listings."""
    total = step_count(market)
    offline = False

    def step(n, name, fn):
        if progress:
            progress(n, total, name)
        return _step(steps, n, name, _skip if offline and name in _NET_STEPS else fn, total)

    from modules.backup import run_backup
    step(1, "Backup", lambda: (None, run_backup()))

    scraped = _scrape_portals(steps, market, call, progress, 2, total)
    offline = not scraped and not online([market])
    n = 2 + len(SCRAPERS[market])

    def rent():
        from importlib import import_module
        summary = import_module(f"scraper.rentals_{market}").run(max_pages=5)
        return None, (f"{summary.get('rentals', 0)} rentals | "
                      f"{summary.get('keys', 0)} districts | "
                      f"{summary.get('rescored', 0)} queued for re-scoring")
    step(n, "Rent comps", rent)
    for i, (name, fn) in enumerate(_market_steps(market, scraped), start=n + 1):
        step(i, name, fn)

    if not scraped:
        return False, OFFLINE if offline else f"all {len(SCRAPERS[market])} scrapers failed"
    return True, ""


def run_pipeline(trigger: str = "06:00", holder: str | None = None,
                 call=call_here, progress=None, market: str = "sk") -> bool:
    """One attempt at a market's daily pipeline (Slovakia's by default).
    Records the attempt in the market's status file either way, and the
    finish time (which stops catch-ups and retries) only when it succeeded.
    Returns success.

    The scheduler takes the pipeline lock itself. The dashboard's RUN
    EVERYTHING already holds it when it calls this: it passes the name it
    holds the lock under as `holder`, so the status can tell a run in
    progress from one that died. run_all_markets holds it the same way."""
    from modules import pipeline_state

    tag = "" if market == "sk" else f" [{market.upper()}]"
    start = datetime.now(TZ)
    slot = last_slot(start).isoformat()
    prev = pipeline_state.read_status(market) or {}
    attempt = prev.get("attempt", 0) + 1 if prev.get("slot") == slot else 1
    status = {"slot": slot, "attempt": attempt, "trigger": trigger,
              "holder": holder or "scheduler",
              "state": "running", "started_at": start.isoformat(), "steps": []}
    if market != "sk":
        status["market"] = market
    _keep_missed_day(prev, slot, market)
    try:
        pipeline_state.write_status(status, market)
    except OSError as e:
        log.error(f"Couldn't write the run status: {e}")

    log.info("=" * 60)
    log.info(f"🚀 PIPELINE START{tag} — {start.strftime('%Y-%m-%d %H:%M CET')} "
             f"({trigger}, attempt {attempt})")
    log.info("=" * 60)

    ok, error = False, ""
    try:
        from database import init_db
        init_db()
        log.info("✅ DB ready")
    except Exception as e:
        log.error(f"❌ DB: {e}")
        error = f"database: {redact(e)}"
    else:
        lock = (contextlib.nullcontext() if holder else
                pipeline_state.PipelineLock("scheduler", wait_s=LOCK_WAIT_S))
        try:
            with lock:
                ok, error = _run_steps(status["steps"], call=call, progress=progress,
                                       market=market)
        except pipeline_state.PipelineBusy as busy:
            error = f"{busy} — still busy after {LOCK_WAIT_S // 60} min"
            log.error(f"❌ {error}")
        except pipeline_state.LockLost:
            # The status file is the other run's now.
            log.error(f"❌{tag} Another run took over the pipeline lock: this one stops.")
            return False

    end = datetime.now(TZ)
    summary = ""
    if status["steps"]:                 # the database opened
        try:
            from database import get_stats
            s = get_stats(market=market)
            summary = (f"🟢{s['green']} 🟡{s['yellow']} ⚪{s['white']} "
                       f"❌{s['rejected']} ⏳{s['pending']}")
        except Exception as e:
            log.error(f"Stats: {e}")
    elapsed = int((end - start).total_seconds()) // 60
    failed = [st["step"] for st in status["steps"] if not st["ok"]]
    log.info("=" * 60)
    if ok:
        log.info(f"📊{tag} Done in ~{elapsed} min | {summary}"
                 + (f" | ⚠ failed: {', '.join(failed)}" if failed else ""))
    else:
        # An attempt that began before a 06:00 and failed after it (a startup
        # catch-up at 05:45 whose portals took past 06:00 to give up) is that
        # 06:00's first failed attempt: under the slot it started in,
        # retry_due() — which only retries this slot's failure — would never
        # try it again, and the 06:00 run it ran across never fires.
        if last_slot(end).isoformat() != slot:
            slot, attempt = last_slot(end).isoformat(), 1
            status.update(slot=slot, attempt=attempt)
        if error == OFFLINE:            # not an attempt at the portals: not counted
            attempt -= 1
            status["attempt"] = attempt
        retry = (TZ.normalize(end + (OFFLINE_RETRY if error == OFFLINE else RETRY_AFTER))
                 if attempt < MAX_ATTEMPTS else None)
        if holder and holder != "scheduler":   # ▶ RUN EVERYTHING: no scheduler may be running to retry
            then = "Click ▶ RUN EVERYTHING to try again."
        elif retry:
            then = f"Retrying at {retry:%H:%M}."
        else:
            then = f"No more retries today ({attempt} attempts)."
        log.error(f"❌{tag} PIPELINE FAILED after ~{elapsed} min: {error}. {then}")
        status["next_retry_at"] = retry.isoformat() if retry else None
    log.info("=" * 60)

    status.update(state="ok" if ok else "failed", finished_at=end.isoformat(),
                  error=error, summary=summary)
    try:
        pipeline_state.write_status(status, market)
    except OSError as e:
        log.error(f"Couldn't write the run status: {e}")
    if ok:
        try:
            record_run(end, market)
        except OSError as e:
            log.error(f"Couldn't record the run: {e}")
    return ok


def _keep_missed_day(prev: dict, slot: str, market: str) -> None:
    """`prev`, about to be written over by the run of another day, says that
    its own day failed: keep that for the next Telegram message, unless you
    were told already (alerts.keep_failure). A ▶ RUN EVERYTHING you started
    yourself told you on the page."""
    if (prev.get("state") != "failed" or prev.get("slot") in (None, slot)
            or prev.get("trigger") == "dashboard"):
        return
    try:
        from modules import alerts
        alerts.keep_failure(market, prev)
    except Exception as e:
        log.error(f"Couldn't keep the failed run for the alerts: {type(e).__name__}: {e}")


def _record_offline(market: str, trigger: str) -> bool:
    """The scheduler's run found no internet: say so, with a retry in
    OFFLINE_RETRY and no attempt counted. False when that was on record for
    this 06:00 already."""
    from database import get_pipeline_lock
    from modules import pipeline_state
    now = datetime.now(TZ)
    slot = last_slot(now).isoformat()
    prev = pipeline_state.read_status(market) or {}
    if prev.get("state") == "running":
        try:
            lock = get_pipeline_lock()
        except Exception:
            lock = None
        if lock and lock.get("holder") == prev.get("holder"):
            return False                # ▶ RUN EVERYTHING is at it: its own to report
    _keep_missed_day(prev, slot, market)
    same = prev.get("slot") == slot
    status = {"slot": slot, "attempt": prev.get("attempt", 0) if same else 0,
              "trigger": trigger, "holder": "scheduler", "state": "failed",
              "started_at": now.isoformat(), "finished_at": now.isoformat(),
              "error": OFFLINE, "next_retry_at": TZ.normalize(now + OFFLINE_RETRY).isoformat(),
              "steps": [], "summary": ""}
    if market != "sk":
        status["market"] = market
    try:
        pipeline_state.write_status(status, market)
    except OSError as e:
        log.error(f"Couldn't write the run status: {e}")
    return not (same and prev.get("error") == OFFLINE)


def _offline_run(todo: list[str], trigger: str) -> dict[str, bool]:
    """What is left of a run with no internet: its record, and the day's
    backup, which needs none."""
    log.warning(f"❌ {OFFLINE} after {NETWORK_WAIT_S // 60} min. Trying again in "
                f"{OFFLINE_RETRY.seconds // 60} min; this attempt isn't counted.")
    if any([_record_offline(m, trigger) for m in todo]):
        try:
            from database import init_db
            from modules.backup import run_backup
            init_db()
            log.info(f"   Backup: {run_backup()}")
        except Exception as e:
            log.error(f"   Backup: {type(e).__name__}: {e}")
    return dict.fromkeys(todo, False)


def _record_failure(market: str, trigger: str, holder: str | None, error: str) -> None:
    """A market's attempt that raised, or never got the lock, recorded like a
    failed run_pipeline: counted against the day's attempts, with its retry
    time — so the dashboard says so and the scheduler tries it again."""
    from modules import pipeline_state
    now = datetime.now(TZ)
    slot = last_slot(now).isoformat()
    prev = pipeline_state.read_status(market) or {}
    crashed = prev.get("state") == "running" and prev.get("slot") == slot
    if crashed:
        attempt = prev.get("attempt", 1)          # the crashed run counted itself
    else:
        attempt = prev.get("attempt", 0) + 1 if prev.get("slot") == slot else 1
    retry = TZ.normalize(now + RETRY_AFTER) if attempt < MAX_ATTEMPTS else None
    status = {"slot": slot, "attempt": attempt, "trigger": trigger,
              "holder": holder or "scheduler", "state": "failed",
              "started_at": prev.get("started_at") if crashed else now.isoformat(),
              "finished_at": now.isoformat(), "error": redact(error),
              "next_retry_at": retry.isoformat() if retry else None,
              "steps": prev.get("steps", []) if crashed else [], "summary": ""}
    if market != "sk":
        status["market"] = market
    _keep_missed_day(prev, slot, market)
    try:
        pipeline_state.write_status(status, market)
    except OSError as e:
        log.error(f"Couldn't write the run status: {e}")


def _refresh_fx() -> None:
    """Today's ČNB EUR/CZK rate before the run ranks and costs Czech listings.
    A failure keeps the last rate (modules/fx_rate logs it); never the run's."""
    try:
        from modules import fx_rate
        fx_rate.refresh()
        warn = fx_rate.stale_warning()
        if warn:
            log.warning(f"⚠ {warn}")
    except Exception as e:
        log.warning(f"EUR/CZK refresh skipped: {type(e).__name__}: {e}")


def run_all_markets(trigger: str = "06:00", holder: str | None = None,
                    call=call_here, progress=None, which=None,
                    owed_at: datetime | None = None) -> dict[str, bool]:
    """Every market's pipeline, one after the other, under the one shared
    pipeline lock: {market: success}. A market whose run fails — or raises —
    is recorded as failed and the next market runs anyway. `which` (a list
    of market codes) defaults to every market with portals to read
    (active_markets()).

    `progress(i, n, note)` hears the steps of all of them as one run, each
    note prefixed with its market."""
    from modules import heartbeat, pipeline_state
    todo = list(which or active_markets())
    if not holder and not _wait_for_network(todo):
        return _offline_run(todo, trigger)
    total = sum(step_count(m) for m in todo)
    results: dict[str, bool] = {}
    # The outside watcher (HEALTHCHECK_URL) hears the start and the outcome;
    # a run that never reports back is late, and it e-mails you.
    heartbeat.ping("start")

    def run_them():
        _refresh_fx()
        # Your own figures, when the dashboard's panel changed them since
        # this process started (modules/settings).
        try:
            from modules import settings
            settings.sync()
        except Exception as e:
            log.warning(f"Settings not re-read: {type(e).__name__}: {e}")
        # The ECB's average mortgage rate (weekly at most); the scores on an
        # older rate are redone by the scoring step (modules/market_rates).
        try:
            from modules import market_rates
            moved = market_rates.refresh()
            if moved:
                log.info(f"🏦 Market rate in use changed for {', '.join(m.upper() for m in moved)} "
                         f"— those scores are redone this run.")
        except Exception as e:
            log.warning(f"Market rates not refreshed: {type(e).__name__}: {e}")
        offset = 0
        for m in todo:
            if pipeline_state.lock_lost():
                results[m] = False
                continue
            # The scheduler's run (owed_at: the time it found m owed) may have
            # waited out a ▶ RUN EVERYTHING that ran m since that 06:00.
            if owed_at and not catch_up_due(max(owed_at, datetime.now(TZ)), read_last_run(m)):
                log.info(f"   [{m.upper()}] ran since the last 06:00 while this run "
                         f"waited — not run again.")
                results[m] = True
                offset += step_count(m)
                continue
            def market_progress(i, n, note="", _o=offset, _m=m):
                if progress:
                    progress(_o + i, total, f"{_m.upper()} · {note}" if note else _m.upper())
            kwargs = dict(trigger=trigger, holder=holder or "scheduler", call=call,
                          progress=market_progress if progress else None)
            try:
                # Slovakia is called exactly as run_pipeline always was.
                results[m] = (run_pipeline(**kwargs) if m == "sk"
                              else run_pipeline(**kwargs, market=m))
            except Exception as e:
                log.error(f"❌ [{m.upper()}] pipeline crashed: {e}")
                _record_failure(m, trigger, holder, f"{type(e).__name__}: {e}")
                results[m] = False
            offset += step_count(m)

    if holder:
        run_them()
    else:
        try:
            # The lock lives in the database: a first start must create the
            # tables before taking it.
            from database import init_db
            init_db()
            with pipeline_state.PipelineLock("scheduler", wait_s=LOCK_WAIT_S):
                run_them()
        except pipeline_state.PipelineBusy as busy:
            error = f"{busy} — still busy after {LOCK_WAIT_S // 60} min"
            log.error(f"❌ {error}")
            now = datetime.now(TZ)
            for m in todo:
                # The lock holder (▶ RUN EVERYTHING, say) may have run this
                # market since the last 06:00 while we waited: its fresh
                # success stands — a "failed" over it would never be retried
                # (nothing is owed) and would show FAILED all day.
                if not catch_up_due(now, read_last_run(m)):
                    log.info(f"   [{m.upper()}] already ran since the last 06:00 — "
                             f"not recorded as failed.")
                    results[m] = True
                    continue
                _record_failure(m, trigger, None, error)
                results[m] = False
        except Exception as e:
            error = f"pipeline could not start: {type(e).__name__}: {e}"
            log.error(f"❌ {error}")
            for m in todo:
                if m not in results:
                    _record_failure(m, trigger, None, error)
                    results[m] = False
    if pipeline_state.lock_lost():
        log.error("❌ Stopped: the run that took over the pipeline lock reports instead.")
        return results
    log.info("📊 Markets: " + " | ".join(
        f"{m.upper()} {'✅' if ok else '❌'}" for m, ok in results.items()))
    heartbeat.ping("" if results and all(results.values()) else "fail",
                   body=f"{trigger}: " + ", ".join(
                       f"{m.upper()} {'ok' if ok else 'FAILED'}" for m, ok in results.items()))
    # New deals, price cuts on tracked deals, failures: one Telegram message
    # (modules/alerts; off without TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID).
    # Never fails the run.
    from modules.alerts import run_quietly
    run_quietly()
    # Each listing's class today, for the BACKTEST (engine/backtest).
    try:
        from engine.backtest import take_snapshot
        take_snapshot()
    except Exception as e:
        log.warning(f"Class snapshot not taken: {type(e).__name__}: {e}")
    # Slovak real-estate auctions from the notaries' register, once a day.
    if "sk" in results:
        from modules.auctions_sk import refresh_quietly
        refresh_quietly()
    return results


def due_markets(now: datetime, kind: str = "catch_up") -> list[str]:
    """The active markets owed a run now: kind "catch_up" (no success since
    the last 06:00) or "retry" (a failed attempt whose retry time has come)."""
    from modules import pipeline_state
    out = []
    for m in active_markets():
        last = read_last_run(m)
        if kind == "retry":
            if retry_due(now, last, pipeline_state.read_status(m)):
                out.append(m)
        elif catch_up_due(now, last):
            out.append(m)
    return out


# This process's own runs, one at a time: a retry that comes due while the
# 06:00 run is still on its next market waits for it (the next 10-minute
# tick), instead of queueing on the database lock and losing an attempt.
_RUN_GUARD = threading.Lock()


def _run_new_slot(began: datetime) -> None:
    """After a run that began before a 06:00 and ended after it, run the
    markets that 06:00 still owes. Nothing else would: the 06:00 job was
    skipped because this run was still going (APScheduler runs one instance
    at a time), or — at startup — the scheduler was armed only after it.
    A market whose own attempt ended before 06:00 (Slovakia, run first,
    failing at 05:45 while Czechia runs to 06:15) is owed with its status
    still in the earlier slot, where retry_due() never retries it. A market
    whose attempt already belongs to this slot (one that failed after 06:00,
    or never got the lock) is left to its hourly retries. `began` is
    last_slot() when the run started; the caller holds _RUN_GUARD."""
    from modules import pipeline_state
    while True:
        now = datetime.now(TZ)
        slot = last_slot(now)
        if slot <= began:
            return
        owed = [m for m in due_markets(now)
                if (pipeline_state.read_status(m) or {}).get("slot") != slot.isoformat()]
        if not owed:              # never which=[]: that would run every market
            return
        log.info(f"   The run went past {slot:%H:%M}: running "
                 f"{', '.join(m.upper() for m in owed)} for it now...")
        began = slot
        run_all_markets(trigger="catch-up", which=owed, owed_at=now)


def catch_up(now: datetime, owed: list[str]) -> None:
    """The startup's run of the markets owed one."""
    with _RUN_GUARD:
        # owed_at: a ▶ RUN EVERYTHING this waits for may run them meanwhile.
        run_all_markets(trigger="catch-up", which=owed, owed_at=now)
        # The scheduler is armed after this: a 06:00 it ran past never fires.
        _run_new_slot(last_slot(now))


def run_daily() -> None:
    with _RUN_GUARD:
        now = datetime.now(TZ)
        began = last_slot(now)
        # A retry that ran past 06:00 (this job waited on _RUN_GUARD) may
        # already have run a market for this slot.
        # APScheduler fires this at 06:00: a wall clock stepped back just
        # after its due check reads 05:59:5x, and that is still this 06:00.
        owed = due_markets(max(now, last_slot(now + timedelta(minutes=1))))
        if owed:
            run_all_markets(trigger="06:00",
                            which=None if owed == active_markets() else owed,
                            owed_at=max(now, last_slot(now + timedelta(minutes=1))))
        _run_new_slot(began)


def retry_failed_run() -> None:
    if not _RUN_GUARD.acquire(blocking=False):
        return
    try:
        due = due_markets(datetime.now(TZ), "retry")
        if due:
            run_all_markets(trigger="retry", which=due, owed_at=datetime.now(TZ))
    finally:
        _RUN_GUARD.release()


def arm(scheduler) -> None:
    """Add the daily 06:00 run and the 10-minute retry check to `scheduler`.

    The 06:00 run has no misfire grace: a process that was asleep at 06:00
    (the PC or Docker Desktop's VM suspended — neither restarts the
    container, so no startup catch-up runs) runs the missed 06:00 once when
    it wakes, at any hour, as a startup catch-up would. With a grace time
    APScheduler dropped it, and the retry check never ran it either (it
    retries failed runs only). coalesce: several missed 06:00s run once.
    APScheduler skips a 06:00 that comes while that run is still going (one
    instance at a time); run_daily then runs what it owed (_run_new_slot)."""
    scheduler.add_job(
        run_daily,
        trigger=CronTrigger(hour=RUN_HOUR, minute=0, timezone=TZ),
        id="daily_pipeline",
        misfire_grace_time=None,
        coalesce=True,
    )
    scheduler.add_job(
        retry_failed_run,
        trigger=IntervalTrigger(minutes=10, timezone=TZ),
        id="retry_failed_run",
        coalesce=True,
    )


if __name__ == "__main__":
    _setup_logging()
    log.info(f"⏰ MFC PROPERTY scheduler — 06:00 CET daily · markets: "
             f"{', '.join(m.upper() for m in active_markets())}")
    now = datetime.now(TZ)
    owed = due_markets(now)
    for m in active_markets():
        last = read_last_run(m)
        if m not in owed:
            log.info(f"   [{m.upper()}] last run finished "
                     f"{last.astimezone(TZ):%Y-%m-%d %H:%M} — not re-running on startup.")
    if owed:
        log.info(f"   No run since the last 06:00 for {', '.join(m.upper() for m in owed)} "
                 f"— running now...")
        catch_up(now, owed)

    scheduler = BlockingScheduler(timezone=TZ)
    arm(scheduler)
    log.info("✅ Scheduler armed. Next run: 06:00 CET (a failed run is retried hourly, "
             f"{MAX_ATTEMPTS - 1}× a day).")
    try:
        scheduler.start()
    except (KeyboardInterrupt, SystemExit):
        log.info("🛑 Stopped.")
