"""The dashboard acting on the wrong flat, losing what was typed, or stopping
on an odd row: each test is one such case found by using the app."""

import os
from datetime import datetime, timedelta, timezone

import pytest

pytest.importorskip("streamlit")
from streamlit.testing.v1 import AppTest  # noqa: E402

from tests.conftest import make_listing  # noqa: E402

APP = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app.py")
PINS = ((48.37, 17.58), (48.38, 17.60), (48.39, 17.62), (49.22, 18.74))


@pytest.fixture
def db(monkeypatch, tmp_path):
    import database
    monkeypatch.setattr(database, "SQLITE_PATH", str(tmp_path / "dash.db"))
    database.init_db()
    return database


def add(db, lid, district, price, size, **kw):
    now = datetime.now(timezone.utc)
    row = dict(last_seen_at=now.isoformat(), scraped_at=(now - timedelta(days=9)).isoformat())
    db.upsert_listing(make_listing(lid, district=district, price_eur=float(price),
                                   size_m2=size, **{**row, **kw}))


@pytest.fixture
def flats(db):
    """Four scored flats: three in Trnava, one in Žilina."""
    add(db, "trnava-a", "Trnava", 99_000, 54.0)
    add(db, "trnava-b", "Trnava", 85_000, 50.0)
    add(db, "trnava-c", "Trnava", 120_000, 61.0)
    add(db, "zilina-d", "Žilina", 100_000, 55.0)
    from modules.cashflow_runner import run_scoring
    run_scoring()
    for (lat, lng), lid in zip(PINS, ("trnava-a", "trnava-b", "trnava-c", "zilina-d")):
        db.upsert_location(dict(
            listing_id=lid, lat=lat, lng=lng, nearest_transit_m=300, amenity_count=5,
            grocery_count=1, pharmacy_count=1, school_count=1, construction_risk=0,
            noise_flag=0, flood_zone=0, walkability_score=70, industrial_zone=0,
            industrial_zone_name=None, location_score=80, location_tier="PRIME",
            scored_at=datetime.now(timezone.utc).isoformat(), construction_detail=None,
            noise_detail=None, flood_detail=None, geo_precision="street", risk_checked_at=None))
    return db


def run_app(**state) -> AppTest:
    at = AppTest.from_file(APP, default_timeout=120)
    for k, v in state.items():
        at.session_state[k] = v
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    return at


def click_in_card(at, monkeypatch, change):
    """Run the page as a browser does after a click inside a card: only the
    cards (fragments) run again, with the row they were drawn from. AppTest
    itself always runs the whole page, which hides a card left out of date."""
    import streamlit.testing.v1.local_script_runner as lsr
    real = lsr.RerunData
    ids = list(at._fragment_storage._fragments)
    assert ids, "no card on the page"
    change()
    with monkeypatch.context() as m:
        m.setattr(lsr, "RerunData", lambda **kw: real(**kw, fragment_id_queue=list(ids)))
        at.run()
    return at


# ── A ticked row stays the flat it was ticked on ─────────────────────────────
def _table(at, column):
    return next(d for d in at.dataframe if column in d.value.columns)


def _tick(at, table, rows):
    """What the browser sends for ticked rows: their numbers, nothing else."""
    at.session_state[table.key] = {"selection": {"rows": rows, "columns": [], "cells": []}}


@pytest.mark.parametrize("column", ["Grade", "Class"])       # TRIAGE TABLE, MAP
def test_a_ticked_row_is_dropped_when_a_filter_changes_the_rows(flats, column):
    """The browser remembers ticked row NUMBERS, so after a filter row 0 was
    another flat and row 3 no longer existed (IndexError: the page stopped)."""
    at = run_app()
    table = _table(at, column)
    assert len(table.value) == 4
    _tick(at, table, [3])
    at.text_input(key="fl_district").set_value("Trnava")
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    assert len(_table(at, column).value) == 3


def test_a_ticked_row_never_becomes_another_flat(flats):
    """Row 0 ticked, then a filter that puts another flat in row 0: Star and
    Pass acted on that other flat."""
    at = run_app()
    table = _table(at, "Grade")
    row = list(table.value["District"]).index("Žilina")
    _tick(at, table, [0 if row else 1])           # a Trnava flat
    at.text_input(key="fl_district").set_value("Žilina" if row else "Trnava")
    at.run()
    assert not [m for m in at.markdown if 'class="pick-t"' in m.value]


def test_a_tick_stays_while_the_rows_stay(flats):
    at = run_app()
    _tick(at, _table(at, "Grade"), [0])
    at.run()
    assert [m for m in at.markdown if 'class="pick-t"' in m.value]


# ── A card's own buttons ─────────────────────────────────────────────────────
def test_save_stage_shows_the_new_stage_on_the_card_and_the_board(flats, monkeypatch):
    """A click in a card redrew that card only, from the row it was drawn
    with: the header and the board kept the old stage."""
    at = run_app(**{"card_trnava-a": True})

    def save():
        at.selectbox(key="stg_trnava-a").set_value("OFFER")
        at.button(key="stgb_trnava-a").click()
    click_in_card(at, monkeypatch, save)
    assert not at.exception, [e.value for e in at.exception]
    assert flats.get_deal_stages()["trnava-a"]["stage"] == "OFFER"
    assert [e.label for e in at.expander if "[OFFER]" in e.label]


def test_reverify_checks_the_lv_number_in_the_box(flats, monkeypatch):
    """A wrong LV number checked, then the right one typed back: the card
    compared the box with the row from before the first check, took it as
    unchanged and checked the wrong number again."""
    conn = flats.get_conn()
    conn.execute("UPDATE listings SET lv_number='111', cadastral_area='Trnava' WHERE id='trnava-a'")
    conn.commit()
    conn.close()
    asked = []

    def reverify(lid, lv_number=None, cadastral_area=""):
        asked.append(lv_number)
        if lv_number is not None:
            c = flats.get_conn()
            c.execute("UPDATE listings SET lv_number=? WHERE id=?", (lv_number, lid))
            c.commit()
            c.close()
        return {"status": "UNVERIFIED", "detail": "stub"}
    from modules import debt_bot
    monkeypatch.setattr(debt_bot, "reverify", reverify)
    at = run_app(**{"card_trnava-a": True})
    for number in ("222", "111"):
        def check(number=number):
            at.text_input(key="lvno_trnava-a").set_value(number)
            at.button(key="rv_trnava-a").click()
        click_in_card(at, monkeypatch, check)
        assert not at.exception, [e.value for e in at.exception]
    assert asked == ["222", "111"]


def test_reverify_keeps_the_pasted_deed_that_is_in_the_box(db, monkeypatch):
    """The Czech twin: the výpis text put back to what it was first."""
    add(db, "ostrava-a", "Ostrava", 2_100_000, 62.0, market="cz", currency="CZK", source="sreality")
    from modules.cashflow_runner import run_scoring
    run_scoring()
    db.set_lv_document("ostrava-a", "první výpis")
    from modules import debt_bot
    monkeypatch.setattr(debt_bot, "reverify",
                        lambda *a, **k: {"status": "UNVERIFIED", "detail": "stub"})
    at = run_app(**{"card_ostrava-a": True})
    for text in ("druhý výpis", "první výpis"):
        def check(text=text):
            at.text_area(key="lvdoc_ostrava-a").set_value(text)
            at.button(key="rv_ostrava-a").click()
        click_in_card(at, monkeypatch, check)
    assert db.get_lv_document("ostrava-a") == "první výpis"


def test_a_flat_with_no_title_and_no_district_opens(db):
    """The header sliced None: the whole page stopped. The energy class,
    empty in the database, was shown as "None"."""
    add(db, "bare", None, 80_000, 50.0, title=None, address_raw=None, energy_class=None)
    from modules.cashflow_runner import run_scoring
    run_scoring()
    conn = db.get_conn()                         # only a GREEN or YELLOW flat has a card
    conn.execute("UPDATE cashflow_scores SET classification='GREEN'")
    conn.execute("UPDATE listings SET energy_class=NULL")
    conn.commit()
    conn.close()
    at = run_app(card_bare=True)
    html = "\n".join(m.value for m in at.markdown)
    assert ">None<" not in html


def test_portal_text_in_the_energy_class_is_escaped(db):
    add(db, "xss", "Trnava", 80_000, 50.0, energy_class="<img src=x onerror=alert(1)>")
    from modules.cashflow_runner import run_scoring
    run_scoring()
    at = run_app(card_xss=True)
    assert "<img src=x onerror=alert(1)>" not in "\n".join(m.value for m in at.markdown)


def test_a_negative_amount_has_its_sign_before_the_euro():
    from dashboard.fmt import amt
    assert amt({}, -1234) == "-€1,234"
    assert amt({}, 1234, "/mo") == "€1,234/mo"
    assert amt({}, None) == "—"


# ── DEAL PIPELINE ────────────────────────────────────────────────────────────
def _pick(at, key, part):
    box = at.selectbox(key=key)
    box.set_value(next(o for o in box.options if part in o))
    return at.run()


def test_a_note_typed_for_one_deal_is_not_saved_on_another(flats):
    flats.set_deal_stage("trnava-a", "VIEWING", "Saturday 10:00")
    flats.set_deal_stage("trnava-b", "OFFER", "offered 80k")
    at = run_app()
    _pick(at, "pipe_pick", "trnava-a")
    assert at.text_input(key="pipe_note").value == "Saturday 10:00"
    at.text_input(key="pipe_note").set_value("seller is in a hurry").run()
    _pick(at, "pipe_pick", "trnava-b")
    assert at.text_input(key="pipe_note").value == "offered 80k"
    next(b for b in at.button if b.label == "MOVE DEAL").click().run()
    assert flats.get_deal_stages()["trnava-b"]["note"] == "offered 80k"


# ── ONE-CLICK CLOSE ──────────────────────────────────────────────────────────
def test_a_price_agreed_for_one_flat_is_not_the_next_flats(db):
    """Two flats at the same asking price shared one price box."""
    add(db, "same-1", "Trnava", 99_000, 54.0)
    add(db, "same-2", "Žilina", 99_000, 58.0)
    from modules.cashflow_runner import run_scoring
    run_scoring()
    at = run_app()

    def box(label):
        return next(n for n in at.number_input if n.label.startswith(label))
    _pick(at, "close_sel", "same-1")
    box("Agreed Price").set_value(91_000)
    box("Deposit").set_value(9_000)
    at.run()
    assert box("Agreed Price").value == 91_000
    _pick(at, "close_sel", "same-2")
    assert box("Agreed Price").value == 99_000
    assert box("Deposit").value == 2_000


@pytest.mark.parametrize("price,deposit", [(0, 2_000), (1_500, 2_000)])
def test_no_contract_with_a_price_below_its_deposit(flats, price, deposit):
    """It printed "Dohodnutá cena: 0,00 €" and a balance below zero, and kept
    the draft."""
    at = run_app()
    next(t for t in at.text_input if t.label.startswith("Full Name")).set_value("Ján Kupec")
    next(n for n in at.number_input if n.label.startswith("Agreed")).set_value(price)
    next(n for n in at.number_input if n.label.startswith("Deposit")).set_value(deposit)
    next(b for b in at.button if b.label == "GENERATE CONTRACT DRAFT").click().run()
    assert not at.exception
    assert not [t for t in at.text_area if t.label == "CONTRACT DRAFT"]
    assert [e for e in at.error if "price" in e.value.lower()]


def test_the_slovak_contract_names_the_buyer_in_slovak():
    from modules.contract_draft import build_contract_draft
    text = build_contract_draft({}, buyer_name="Ján Kupec", ownership="Personal", agreed_price=1)
    assert "Forma vlastníctva: fyzická osoba" in text
    assert "Personal" not in text
    text = build_contract_draft({}, buyer_name="X", ownership="s.r.o.", agreed_price=1)
    assert "Forma vlastníctva: s.r.o." in text


# ── Viewing mode ─────────────────────────────────────────────────────────────
def _viewing(at):
    at.toggle(key="viewmode_trnava-a").set_value(True).run()
    assert not at.exception, [e.value for e in at.exception]
    return at


def _save_viewing(at):
    next(b for b in at.button if b.label == "SAVE THE VIEWING").click()
    at.run()
    assert not at.exception, [e.value for e in at.exception]


def test_saving_the_viewing_twice_keeps_one_impression(flats):
    """SAVE pressed again after one more tick stored the impression again."""
    at = _viewing(run_app(**{"card_trnava-a": True}))
    at.text_area(key="vw_notes_trnava-a").set_value("bright, quiet street")
    _save_viewing(at)
    at.checkbox(key="vw_damp_trnava-a").set_value(True)
    _save_viewing(at)
    assert [a["note"] for a in flats.get_annotations("trnava-a")] == ["bright, quiet street"]
    at.text_area(key="vw_notes_trnava-a").set_value("second visit: damp cellar")
    _save_viewing(at)
    assert len(flats.get_annotations("trnava-a")) == 2


def test_a_viewing_note_without_its_tick_is_kept(flats):
    """A note typed beside an unticked line was dropped without a word."""
    from database.viewing import get_viewing
    at = _viewing(run_app(**{"card_trnava-a": True}))
    at.text_input(key="vw_heating_note_trnava-a").set_value("boiler from 1998")
    _save_viewing(at)
    assert get_viewing("trnava-a")["problems"] == {"heating": "boiler from 1998"}
    # Its tick is set for you, so the next SAVE keeps it and unticking drops it.
    _save_viewing(at)
    assert get_viewing("trnava-a")["problems"] == {"heating": "boiler from 1998"}
    assert at.checkbox(key="vw_heating_trnava-a").value
    at.checkbox(key="vw_heating_trnava-a").set_value(False)
    _save_viewing(at)
    assert get_viewing("trnava-a")["problems"] == {}


# ── PORTFOLIO ────────────────────────────────────────────────────────────────
def test_start_from_a_deal_fills_the_form(flats):
    """The boxes were already on the page, and a box that is keeps its value:
    the picked deal never filled them. A sold flat's ad is gone from the
    portal, so it was not even offered."""
    flats.set_deal_stage("trnava-a", "CLOSED", "")
    flats.set_deal_stage("trnava-b", "CLOSED", "")
    conn = flats.get_conn()
    conn.execute("UPDATE listings SET is_active=0 WHERE id='trnava-b'")
    conn.commit()
    conn.close()
    at = run_app()
    for lid, price in (("trnava-a", 99_000), ("trnava-b", 85_000)):
        _pick(at, "pf_from_deal", f"byt {lid}")
        prices = [n.value for n in at.number_input if n.label == "Price paid"]
        assert prices[0] == price
        assert [t.value for t in at.text_input if t.label == "District / town"][0] == "Trnava"


# ── A step that fails without a message ──────────────────────────────────────
def test_a_step_that_fails_without_a_message_is_a_failure(tmp_path):
    """str(AssertionError()) is "", and an empty error read as none."""
    from dashboard import actions
    step = tmp_path / "step.py"
    step.write_text("raise AssertionError", encoding="utf-8")
    _, err, timed_out = actions._run_in_subprocess("runpy", "run_path", {"path_name": str(step)})
    assert not timed_out and "AssertionError" in err


# ── Smaller ones ─────────────────────────────────────────────────────────────
def test_removing_an_owned_flat_asks_first(flats):
    """One click deleted the flat and every month typed for it, for good."""
    from database.portfolio import get_ledger, get_owned_flats, save_owned_flat, set_ledger_month
    fid = save_owned_flat({"name": "Mine", "price": 80_000})
    set_ledger_month(fid, "2026-01", 500, 100)
    at = run_app()
    assert at.button(key=f"pf_del_{fid}").disabled
    at.checkbox(key=f"pf_sure_{fid}").set_value(True).run()
    at.button(key=f"pf_del_{fid}").click().run()
    assert not at.exception, [e.value for e in at.exception]
    assert get_owned_flats() == [] and get_ledger() == []


def test_a_flat_at_exactly_the_median_sorts_above_one_over_it():
    """A discount of 0.0 was taken for "no benchmark" and put last."""
    from dashboard.tabs.snag_list import sort_listings
    rows = [{"id": "over", "market_discount": -0.2}, {"id": "at", "market_discount": 0.0},
            {"id": "none", "market_discount": None}, {"id": "under", "market_discount": 0.1}]
    got = [r["id"] for r in sort_listings(rows, "Biggest discount", None)]
    assert got == ["under", "at", "over", "none"]


def test_a_filter_that_hides_every_auction_says_so(flats):
    """It said none was on record and offered to read the register again."""
    from database.auctions import upsert_auction
    day = (datetime.now(timezone.utc) + timedelta(days=20)).date().isoformat()
    upsert_auction({"act_id": "a1", "auction_date": day, "municipality": "Trnava",
                    "subject_kind": "Nehnuteľná vec"})
    from database.auctions import get_auctions
    assert len(get_auctions()) == 1
    at = run_app()
    at.text_input(key="auct_town").set_value("Poprad").run()
    assert not [i for i in at.info if "No auction on record" in i.value]
    assert [i for i in at.info if "1 on record" in i.value]


def test_the_offer_sheet_leaves_out_a_size_it_does_not_know():
    import io

    from modules.offer_sheet import build_offer_sheet
    from pypdf import PdfReader
    pdf = build_offer_sheet({"id": "x", "title": "Byt", "price_eur": 90_000.0, "size_m2": None}, [])
    text = "".join(p.extract_text() for p in PdfReader(io.BytesIO(bytes(pdf))).pages)
    assert "0 m²" not in text


def test_a_new_password_logs_out_the_accounts_other_browsers(flats, monkeypatch):
    """A password is reset because someone else may know it: that person's
    open page stayed logged in."""
    import config
    from dashboard import login
    from database import accounts
    monkeypatch.setattr(config, "SIGNUP_PASSWORD", "the three of us know this")
    login.reset_attempts()
    old, new = "a first long password", "quite another password"
    accounts.create("alex", old)

    def log_in(pw):
        at = AppTest.from_file(APP, default_timeout=120).run()
        next(t for t in at.text_input if t.label == "Username").set_value("alex")
        next(t for t in at.text_input if t.label == "Password").set_value(pw)
        next(b for b in at.button if b.label == "LOG IN").click().run()
        assert at.session_state["_authed"]
        return at
    mine, other = log_in(old), log_in(old)
    for key, text in (("acct_old", old), ("acct_new1", new), ("acct_new2", new)):
        mine.text_input(key=key).set_value(text)
    next(b for b in mine.button if b.label == "CHANGE PASSWORD").click().run()
    mine.run()
    assert mine.session_state["_authed"]                # not the one who changed it
    other.run()
    assert "_authed" not in other.session_state
    login.reset_attempts()
