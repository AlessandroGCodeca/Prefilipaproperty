"""Date and time-zone slips, and slips in the latest dashboard features:
a failed answer, a photo that breaks off, photos saved twice, old sessions."""

from datetime import date, datetime, timezone

import pytest

import tests.test_app_smoke as smoke
from tests.conftest import make_listing

pytest.importorskip("streamlit")
from streamlit.testing.v1 import AppTest  # noqa: E402

db = smoke.db
populated_db = smoke.populated_db
_isolated_runs = smoke._isolated_runs


# ── Ask about this flat ──────────────────────────────────────────────────────
def _ask_page():
    from dashboard import ask
    ask.render({"id": "a1", "price_eur": 100_000}, demo=False, cz=False)


def test_a_question_claude_did_not_answer_can_be_asked_again(db, monkeypatch):
    from modules import llm_enrichment
    calls = []

    def answer(q, facts):
        calls.append(q)
        return None if len(calls) == 1 else {"answer": "Because.", "figures_used": []}
    monkeypatch.setattr(llm_enrichment, "is_enabled", lambda: True)
    monkeypatch.setattr(llm_enrichment, "ask_about_flat", answer)
    at = AppTest.from_function(_ask_page).run()
    at.toggle(key="ask_t_a1").set_value(True).run()
    at.text_input(key="ask_q_a1").set_value("Why C?").run()
    at.button(key="ask_b_a1").click().run()
    assert at.warning
    at.button(key="ask_b_a1").click().run()
    assert len(calls) == 2 and not at.warning
    at.button(key="ask_b_a1").click().run()
    assert len(calls) == 2, "an answer is kept, not paid for twice"


# ── A listing's photo ────────────────────────────────────────────────────────
class _Answer:
    status_code, headers = 200, {}

    def iter_content(self, _n):
        import requests
        yield b"\xff\xd8"
        raise requests.exceptions.ChunkedEncodingError("cut")

    def close(self):
        pass


@pytest.mark.real_photos
def test_a_photo_cut_off_halfway_is_no_photo(monkeypatch):
    import requests

    from dashboard import photos
    monkeypatch.setattr(photos, "_public", lambda host: True)
    monkeypatch.setattr(requests, "get", lambda *a, **k: _Answer())
    photos._photo.clear()
    assert photos.listing_photo("https://img.example/cut.jpg") is None


@pytest.mark.real_photos
@pytest.mark.parametrize("url", ["https://img.example:99999/a.jpg", "http://[::1/a.jpg",
                                 "https://" + "a" * 70 + ".example/a.jpg"])
def test_a_broken_photo_address_is_no_photo(url, monkeypatch):
    import socket
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, *a: host.encode("idna") and [])
    from dashboard import photos
    photos._photo.clear()
    assert photos.listing_photo(url) is None


# ── The clock on the wall is Bratislava's ────────────────────────────────────
def test_days_ago_counts_calendar_days_in_bratislava():
    from dashboard.fmt import days_since
    now = datetime(2027, 1, 1, 8, 0, tzinfo=timezone.utc)             # 09:00 on 1 January
    assert days_since("2026-12-31T21:00:00+00:00", now) == 1          # 22:00 on 31 December
    assert days_since("2026-12-31T23:30:00+00:00", now) == 0          # 00:30 on 1 January
    # The nights the clocks change are 23 and 25 hours long.
    assert days_since("2027-03-27T22:30:00+00:00",
                      datetime(2027, 3, 28, 22, 0, tzinfo=timezone.utc)) == 2
    assert days_since("2027-01-02T08:00:00+00:00", now) == 0          # never negative


def test_a_title_check_after_midnight_carries_that_days_date():
    from dashboard.fmt import lv_checked_label
    text = lv_checked_label({"lv_status": "PASS", "lv_checked_at": "2026-12-31T23:30:00+00:00"})
    assert "1. 1. 2027" in text


def _today_page():
    from types import SimpleNamespace

    from dashboard.tabs import today
    today.render(SimpleNamespace(using_demo=False, greens=[], yellows=[], whites=[]))


def test_the_last_visit_is_shown_in_bratislava_time(db):
    at = AppTest.from_function(_today_page)
    at.session_state["_since"] = datetime(2026, 12, 31, 23, 30, tzinfo=timezone.utc)
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    assert "1 Jan, 00:30" in "\n".join(m.value for m in at.markdown)


def test_a_gone_flats_last_day_is_bratislavas():
    from modules import alerts
    line = alerts._gone_line({"title": "Byt", "price_eur": 1.0, "stage": "VIEWING",
                              "_last_seen": datetime(2026, 12, 31, 23, 30, tzinfo=timezone.utc)})
    assert "last seen 01.01." in line


def test_the_managers_letter_is_dated_in_bratislava(monkeypatch):
    from modules import contract_draft, spravca_letter
    monkeypatch.setattr(contract_draft, "local_now", lambda: datetime(2027, 1, 1, 0, 30))
    assert "01.01.2027" in spravca_letter.build_letter({"district": "Trnava"})


def test_the_january_warning_names_the_table_in_use(monkeypatch):
    """Two years on, it isn't last year's table that scores."""
    from modules import yearly
    import markets
    newest = markets.tax_rules(2030, "sk")["year"]
    texts = [r["text"] for r in yearly.due(date(newest + 2, 1, 5)) if r["market"] == "sk"]
    assert texts and f"still uses {newest}'s" in texts[0]


# ── My flats' ledger ─────────────────────────────────────────────────────────
@pytest.mark.parametrize("month", ["2027-13", "2027-00", "2027-1 ", "20a7-01", "2027-+1"])
def test_a_month_that_does_not_exist_is_refused(db, month):
    from database.portfolio import set_ledger_month
    with pytest.raises(ValueError):
        set_ledger_month("f1", month, 500, 0)
    set_ledger_month("f1", "2028-02", 500, 0)


# ── Remembered filters ───────────────────────────────────────────────────────
def test_a_portal_added_later_is_not_hidden_by_the_remembered_filters(db, monkeypatch):
    import streamlit as st

    from dashboard import filters
    monkeypatch.setattr(st, "session_state", {})
    filters.init(["bazos", "topreality", "sreality"], ["Best"])
    st.session_state["fl_sources"] = ["bazos", "sreality"]            # topreality unticked
    filters.save_last()
    st.session_state.clear()                                          # a new session
    filters.init(["bazos", "topreality", "sreality", "bezrealitky"], ["Best"])
    assert st.session_state["fl_sources"] == ["bazos", "sreality", "bezrealitky"]


def test_filters_whose_portals_are_all_gone_show_every_portal():
    from dashboard import filters
    assert filters._valid("fl_sources", ["old"], ["bazos"], []) == ["bazos"]
    assert filters._valid("fl_sources", [], ["bazos"], []) == []      # unticked by the user


# ── The viewing form ─────────────────────────────────────────────────────────
def _viewing_page():
    from dashboard import viewing
    viewing.render({"id": "g1", "price_eur": 0, "size_m2": 0}, demo=False, cz=False)


def test_saving_the_photos_twice_keeps_one_of_each(populated_db, monkeypatch):
    from types import SimpleNamespace

    import streamlit as st

    from database import deal_docs
    shot = SimpleNamespace(name="a.jpg", type="image/jpeg", file_id="f1", getvalue=lambda: b"x")
    kept = []
    monkeypatch.setattr(st, "file_uploader", lambda *a, **k: [shot])
    monkeypatch.setattr(deal_docs, "add_deal_file", lambda *a: kept.append(a[2]))
    at = AppTest.from_function(_viewing_page).run()
    at.button(key="vw_save_ph_g1").click().run()
    at.button(key="vw_save_ph_g1").click().run()
    assert not at.exception, [e.value for e in at.exception]
    assert kept == ["viewing-a.jpg"]


# ── A new password ends the other sessions ───────────────────────────────────
def test_a_reset_password_logs_other_sessions_out(db, monkeypatch):
    import streamlit as st

    from database import accounts
    from dashboard import login
    accounts.create("owner", "correct horse battery")
    accounts.create("guest", "correct horse battery")
    monkeypatch.setattr(login, "mode", lambda: "accounts")
    monkeypatch.setattr(st, "session_state", type("S", (dict,), {})())
    st.session_state.update(_authed=True, **{login.USER_KEY: accounts.get("guest")})
    login.resume_session()
    login.resume_session()
    assert st.session_state.get("_authed")
    accounts.set_password("guest", "another long passphrase")
    login.resume_session()
    assert not st.session_state.get("_authed")
    # The session that changed its own password carries on (dashboard/account.py).
    st.session_state.update({"_authed": True, login.USER_KEY: accounts.get("guest"),
                             login.PW_STAMP_KEY: accounts.password_stamp("guest")})
    login.resume_session()
    assert st.session_state.get("_authed")


# ── READ IT NOW beside a running pipeline ────────────────────────────────────
def test_read_it_now_leaves_the_scoring_to_a_run_that_is_on(db, monkeypatch):
    from dashboard import find
    from modules import cashflow_runner
    from modules.pipeline_state import PipelineLock
    ran = []
    monkeypatch.setattr(cashflow_runner, "run_scoring", lambda *a, **k: ran.append(1))
    monkeypatch.setitem(find.READERS, "topreality.sk",
                        ("Topreality.sk", lambda url: make_listing("x9", url=url)))
    with PipelineLock("scheduler"):
        said = find.read_now("https://www.topreality.sk/a.html")
    assert not ran and "scheduler is running" in said
    assert "and scored" in find.read_now("https://www.topreality.sk/a.html") and ran == [1]


def test_read_it_now_says_when_the_scoring_failed(db, monkeypatch):
    from dashboard import find
    from modules import cashflow_runner

    def broken(*a, **k):
        raise RuntimeError("database is locked")
    monkeypatch.setattr(cashflow_runner, "run_scoring", broken)
    monkeypatch.setitem(find.READERS, "topreality.sk",
                        ("Topreality.sk", lambda url: make_listing("x9", url=url)))
    assert "couldn't be scored" in find.read_now("https://www.topreality.sk/a.html")
