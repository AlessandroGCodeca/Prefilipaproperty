"""The day the dashboard retired a listing (listings.retired_at), which TODAY's
"last 30 days" of gone flats counts from."""

import pytest

import tests.test_alerts as ta
from tests.test_alerts import _now
from tests.test_alerts_s14_s18 import _fresh, _gone_flat, _retire

db = ta.db


def _retired_at(db, lid):
    conn = db.get_conn()
    try:
        return conn.execute("SELECT retired_at FROM listings WHERE id=?", (lid,)).fetchone()[0]
    finally:
        conn.close()


def test_todays_30_days_run_from_the_day_a_flat_was_retired(db):
    from engine import backtest
    _fresh(db, "x")
    _gone_flat(db, "g", days_ago_seen=35)       # its portal was down for a while
    db.set_starred("g", True)
    assert backtest.gone_followed(within_days=30) == []
    _retire(db, "g")                            # today: the owner is told now
    assert [g["id"] for g in backtest.gone_followed(within_days=30)] == ["g"]
    conn = db.get_conn()
    conn.execute("UPDATE listings SET retired_at=? WHERE id='g'", (_now(32),))
    conn.commit()
    conn.close()
    assert backtest.gone_followed(within_days=30) == []


@pytest.mark.parametrize("sql", [
    "UPDATE listings SET is_active=0 WHERE id='g'",
    "UPDATE listings SET is_active=0, price_eur=0, classification='WHITE' WHERE id='g'"])
def test_whatever_retires_a_flat_dates_it(db, sql):
    _gone_flat(db, "g")
    assert _retired_at(db, "g") is None
    conn = db.get_conn()
    assert conn.execute(sql).rowcount == 1
    conn.commit()
    conn.close()
    first = _retired_at(db, "g")
    assert first[:10] == _now()[:10]
    conn = db.get_conn()                        # retired already: the day stays
    conn.execute("UPDATE listings SET retired_at='2026-01-02T00:00:00+00:00' WHERE id='g'")
    conn.execute(sql)
    conn.commit()
    conn.close()
    assert _retired_at(db, "g").startswith("2026-01-02")
    _fresh(db, "g")                             # advertised again
    assert _retired_at(db, "g") is None


def test_a_flat_retired_before_the_date_was_kept_counts_from_its_last_sighting(db):
    from engine import backtest
    _fresh(db, "x")
    _gone_flat(db, "g", days_ago_seen=10)
    db.set_starred("g", True)
    _retire(db, "g")
    conn = db.get_conn()
    conn.execute("UPDATE listings SET retired_at=NULL WHERE id='g'")
    conn.commit()
    conn.close()
    assert [g["id"] for g in backtest.gone_followed(within_days=30)] == ["g"]
    assert backtest.gone_followed(within_days=8) == []
