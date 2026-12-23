"""Recorded audit items that were only partly done: the weekly digest's count
of followed flats that left the portals (S14), keys masked in every error the
app stores or shows (finding 31), and a score redone when a flat's room count
arrives late (finding 17)."""

from datetime import datetime, timedelta, timezone

import config
from tests.conftest import make_listing
import tests.test_alerts as ta
from tests.test_alerts import _now

db, tg, every_deal_pays = ta.db, ta.tg, ta.every_deal_pays

KEY = "sk+test/key=1234567890"
REFUSED = "403 for url: https://api.example.com/?api_key=sk%2Btest%2Fkey%3D1234567890"


def _gone_after_21_days(db, lid):
    db.upsert_listing(make_listing(lid, price_eur=120_000.0, scraped_at=_now(60),
                                   last_seen_at=_now(22)))
    db.set_starred(lid, True)
    db.deactivate_listings([f"https://example.sk/{lid}"])


# ── S14: the digest's "gone" ──────────────────────────────────────────────────
def test_the_digest_counts_a_flat_retired_after_three_unseen_weeks(db, tg, monkeypatch):
    """The stale check retires a flat 21 days after it was last seen: what
    went this week is what was announced this week."""
    from modules import alerts
    monkeypatch.setattr(config, "ALERT_DIGEST", True)
    db.upsert_listing(make_listing("here", scraped_at=_now(2), last_seen_at=_now()))
    alerts.gone_news()                               # the first run's baseline
    _gone_after_21_days(db, "s1")
    alerts._mark_sent([("gone", g["id"]) for g in alerts.gone_news()])
    now = datetime.now(timezone.utc)
    text = alerts.build_digest(now, alerts.digest_figures(now))
    assert "1 gone from the portals this week" in text
    # Announced this week, so not in a digest two weeks on.
    assert alerts.digest_figures(now + timedelta(days=14))["gone"] == []


def test_flats_already_gone_when_alerts_began_are_not_this_weeks(db, tg):
    from modules import alerts
    db.upsert_listing(make_listing("here", scraped_at=_now(2), last_seen_at=_now()))
    _gone_after_21_days(db, "old")
    alerts.gone_news()                               # notes it, doesn't message it
    assert alerts.digest_figures(datetime.now(timezone.utc))["gone"] == []


# ── Finding 31: no key in what the app stores or shows ────────────────────────
def test_a_failed_step_stores_no_key(monkeypatch):
    import scheduler
    monkeypatch.setenv("SCRAPER_API_KEY", KEY)

    def boom():
        raise RuntimeError(REFUSED)
    steps = []
    scheduler._step(steps, 1, "x", boom)
    assert steps[0]["ok"] is False and "***" in steps[0]["detail"]
    assert "1234567890" not in steps[0]["detail"]
    assert "1234567890" not in scheduler._attempt(boom)[2]


def test_a_portals_recorded_error_has_no_key(monkeypatch):
    import database
    import scheduler
    monkeypatch.setenv("SCRAPER_API_KEY", KEY)
    seen = []
    monkeypatch.setattr(database, "record_portal_run",
                        lambda *a: seen.append(a[-1]) or 0)
    scheduler._record_portal("sk", "scraper.bazos", _now(), 0, f"HTTPError: {REFUSED}")
    assert "1234567890" not in seen[0] and "***" in seen[0]


def test_a_failed_runs_status_has_no_key(monkeypatch):
    import scheduler
    from modules import pipeline_state
    monkeypatch.setenv("SCRAPER_API_KEY", KEY)
    kept = []
    monkeypatch.setattr(pipeline_state, "read_status", lambda m="sk": None)
    monkeypatch.setattr(pipeline_state, "write_status", lambda s, m="sk": kept.append(s))
    scheduler._record_failure("sk", "daily", None, f"HTTPError: {REFUSED}")
    assert "1234567890" not in kept[0]["error"] and "***" in kept[0]["error"]


def test_a_failed_dashboard_job_shows_no_key(db, monkeypatch):
    from modules import jobs
    monkeypatch.setenv("SCRAPER_API_KEY", KEY)

    def boom(progress):
        raise RuntimeError(REFUSED)
    assert jobs.start("TEST", boom) is None
    job = jobs.wait(30)
    assert "failed" in job.message and "1234567890" not in job.message


def test_a_subprocess_error_shows_no_key(monkeypatch):
    from dashboard import actions
    monkeypatch.setenv("SCRAPER_API_KEY", KEY)
    monkeypatch.setattr(actions, "run_killing_tree",
                        lambda *a, **k: ('{"ok": false, "error": "%s"}' % REFUSED, ""))
    assert "1234567890" not in actions._run_in_subprocess("m", "f", {})[1]
    monkeypatch.setattr(actions, "run_killing_tree", lambda *a, **k: ("", REFUSED))
    assert "1234567890" not in actions._run_in_subprocess("m", "f", {})[1]


# ── Finding 17: rooms ─────────────────────────────────────────────────────────
def test_a_room_count_that_arrives_later_rescores_the_flat(db):
    """The rent and the benchmark both read the rooms: a score made without
    them is redone, as for a corrected count."""
    db.upsert_listing(make_listing("r1", price_eur=100_000.0, rooms=None))

    def score():
        conn = db.get_conn()
        conn.execute("INSERT OR REPLACE INTO cashflow_scores (listing_id, classification) "
                     "VALUES ('r1', 'WHITE')")
        conn.commit()
        conn.close()

    def scored():
        conn = db.get_conn()
        n = conn.execute("SELECT COUNT(*) FROM cashflow_scores").fetchone()[0]
        conn.close()
        return n
    score()
    db.upsert_listing(make_listing("r1", price_eur=100_000.0, rooms=None))
    assert scored() == 1                             # nothing new: kept
    db.upsert_listing(make_listing("r1", price_eur=100_000.0, rooms=1))
    assert scored() == 0
    score()
    db.upsert_listing(make_listing("r1", price_eur=100_000.0, rooms=None))
    assert scored() == 1                             # a card without them keeps the count
