"""Money figures of 22 December 2026's review: the flats you own, the offer
comparison and WHAT-IF, the short let, the backtest, the building card and the
s.r.o.'s sale. Amounts in the tests are worked out by hand, not by the engine:
an annuity is P·m / (1 − (1+m)^−n), m the monthly rate."""

from datetime import date, datetime, timedelta, timezone

import pytest

from engine import financial as fin
from tests.conftest import make_listing

TODAY = date(2026, 12, 22)


def annuity(principal, rate, months):
    m = rate / 12
    return principal * m / (1 - (1 + m) ** -months)


def owned(**kw):
    return {"id": kw.get("name", "f"), "name": "f", "market": "sk", "structure": "personal",
            "price": 120_000, "value_estimate": 130_000, **kw}


# ── A date typed the Slovak way ──────────────────────────────────────────────
@pytest.mark.parametrize("typed, stored", [
    ("2024-03-15", "2024-03-15"), ("2024-03", "2024-03"), ("15.03.2024", "2024-03-15"),
    ("15. 3. 2024", "2024-03-15"), ("3.2024", "2024-03"), ("", None), (None, None)])
def test_a_purchase_date_is_stored_one_way(full_db, typed, stored):
    from database.portfolio import get_owned_flats, save_owned_flat
    save_owned_flat({"name": "a", "bought_on": typed, "loan_start": typed})
    f = get_owned_flats()[0]
    assert (f["bought_on"], f["loan_start"]) == (stored, stored)


@pytest.mark.parametrize("typed", ["2024", "marec 2024", "31.2.2024", "2024-13-01", "15.3.24"])
def test_a_date_that_cannot_be_read_is_refused(full_db, typed):
    from database.portfolio import get_owned_flats, save_owned_flat
    with pytest.raises(ValueError, match="purchase date"):
        save_owned_flat({"name": "a", "bought_on": typed})
    assert get_owned_flats() == []


def _store_raw(lid, **values):
    """A row as the form used to save it, unchecked."""
    import database
    from database.portfolio import _ensure
    conn = database.get_conn()
    _ensure(conn)
    cols = {"id": lid, "name": lid, "market": "sk", "structure": "personal", **values}
    conn.execute(f"INSERT INTO owned_flats ({', '.join(cols)}) VALUES "
                 f"({', '.join('?' * len(cols))})", list(cols.values()))
    conn.commit()
    conn.close()


def test_rows_stored_with_a_typed_date_are_read(full_db):
    from database.portfolio import get_owned_flats
    from engine.portfolio import flat_numbers, months_between
    loan = dict(price=120_000, loan_principal=96_000, loan_rate=0.04, loan_years=30)
    _store_raw("slovak", bought_on="15.03.2024", **loan)
    _store_raw("year only", bought_on="2024", **loan)
    _store_raw("iso", bought_on="2023-01-01", **loan)
    flats = get_owned_flats()
    assert [f["bought_on"] for f in flats] == ["2023-01-01", "2024", "2024-03-15"]
    by = {f["name"]: flat_numbers(f, [], TODAY) for f in flats}
    assert by["year only"].balance == 96_000           # unknown age: nothing repaid yet
    assert by["slovak"].balance < 96_000
    assert months_between("2024", TODAY) == months_between("15.03.2024", TODAY) == 0
    assert months_between("2024-03-15", TODAY) == 33


def _portfolio_app():
    from types import SimpleNamespace
    from dashboard.tabs import portfolio
    portfolio.render(SimpleNamespace(using_demo=False, data=[]))


def test_a_flat_with_a_bad_date_can_be_corrected_and_removed(full_db):
    pytest.importorskip("streamlit")
    from streamlit.testing.v1 import AppTest
    from database.portfolio import get_owned_flats
    _store_raw("bad", bought_on="2024", price=120_000, rent_monthly=600)
    at = AppTest.from_function(_portfolio_app, default_timeout=60).run()
    assert not at.exception, [e.value for e in at.exception]
    assert any("2024" in w.value and "can't be read" in w.value for w in at.warning)
    save = next(b for b in at.button if b.label == "💾 SAVE")
    save.click().run()                                 # still unreadable: said, not raised
    assert not at.exception
    assert any(w.value.startswith("The purchase date “2024” can't be read") for w in at.warning)
    at.text_input(key="pf_bad_bought_on").set_value("15.3.2024")
    next(b for b in at.button if b.label == "💾 SAVE").click().run()
    assert not at.exception and get_owned_flats()[0]["bought_on"] == "2024-03-15"
    at.checkbox(key="pf_sure_bad").check().run()        # removing a flat asks first
    at.button(key="pf_del_bad").click().run()
    assert not at.exception and get_owned_flats() == []


# ── The loan after its fixation, and after its term ──────────────────────────
FIXED = dict(loan_principal=96_000, loan_rate=0.012, loan_years=25, fixation_years=5,
             reset_rate=0.045, rent_monthly=600, hoa_monthly=100)


def test_the_payment_follows_the_reset():
    """€96,000 at 1.2 % over 25 years: €370.56 a month, €79,031.20 left after
    5 years; that over 20 years at 4.5 %: €499.99. In the sixth year €3,505.37
    of the 12 payments is interest and €76,536.68 is left."""
    from engine.portfolio import flat_numbers
    n = flat_numbers(owned(loan_start="2020-12-01", **FIXED), [], TODAY)          # 72 paid
    assert n.payment == pytest.approx(499.99, abs=0.01)
    assert n.payments_12m == pytest.approx(5_999.88, abs=0.02)
    assert n.balance == pytest.approx(76_536.68, abs=0.02)
    # Rent 7,200 − fee 1,200 = 6,000; less the €500 exemption, 19 % of 5,500 = 1,045.
    assert n.tax_year_est == pytest.approx(1_045)
    assert n.cash_flow_12m == pytest.approx(6_000 - 5_999.88 - 1_045, abs=0.02)
    before = flat_numbers(owned(loan_start="2024-12-01", **FIXED), [], TODAY)
    assert before.payment == pytest.approx(370.56, abs=0.01)
    # Six payments at each rate in the year it changes.
    mixed = flat_numbers(owned(loan_start="2021-06-01", **FIXED), [], TODAY)
    assert mixed.payments_12m == pytest.approx(6 * 370.56 + 6 * 499.99, abs=0.1)


def test_a_repaid_loan_costs_nothing():
    from engine.portfolio import flat_numbers
    loan = dict(loan_principal=60_000, loan_rate=0.0, loan_years=5, rent_monthly=600)
    done = flat_numbers(owned(loan_start="2019-01-01", **loan), [], TODAY)
    assert (done.payment, done.payments_12m, done.balance) == (0, 0, 0)
    # 60 payments of €1,000, the last in month 60; 63 months on, 9 fell in the year.
    last = flat_numbers(owned(loan_start="2021-09-01", **loan), [], TODAY)
    assert (last.payment, last.payments_12m) == (0, 9_000)
    young = flat_numbers(owned(loan_start="2026-11-01", **loan), [], TODAY)
    assert (young.payments_12m, young.balance) == (12_000, 59_000)    # against a whole year's rent


def test_a_loan_needs_its_term(full_db):
    from database.portfolio import save_owned_flat
    from engine.portfolio import flat_numbers
    with pytest.raises(ValueError, match="term"):
        save_owned_flat({"name": "a", "loan_principal": 50_000, "loan_rate": 0.04})
    # Stored without one before: owed in full, not paid off.
    n = flat_numbers(owned(loan_principal=50_000, loan_rate=0.04), [], TODAY)
    assert n.balance == 50_000 and n.equity == 80_000


# ── The portfolio's tax ──────────────────────────────────────────────────────
def test_a_czech_flat_takes_the_flat_rate_when_larger():
    """Rent 300,000, costs 15,600: 30 % flat rate = 90,000 is more, so 15 % of
    210,000 = 31,500, not 15 % of 284,400 = 42,660."""
    from engine.portfolio import flat_numbers
    n = flat_numbers(owned(market="cz", price=6_000_000, rent_monthly=25_000, hoa_monthly=1_300),
                     [], TODAY)
    assert n.tax_year_est == pytest.approx(31_500)


def test_a_company_deducts_depreciation():
    """Rent 8,400 − fee 1,680 − 120,000/40 = 3,720. 10 % = 372, then 7 % of the
    3,348 paid out = 234.36: 606.36 together."""
    from engine.portfolio import flat_numbers
    n = flat_numbers(owned(structure="sro", rent_monthly=700, hoa_monthly=140), [], TODAY)
    assert n.tax_year_est == pytest.approx(606.36)


def test_interest_is_deducted_when_you_set_it(monkeypatch):
    """6,000 net − 3,505.37 interest − 500 = 1,994.63 at 19 %."""
    from engine.portfolio import flat_numbers
    monkeypatch.setattr(fin, "PERSONAL_INTEREST_DEDUCTIBLE", True)
    n = flat_numbers(owned(loan_start="2020-12-01", **FIXED), [], TODAY)
    assert n.tax_year_est == pytest.approx(1_994.63 * 0.19, abs=0.01)


def test_one_exemption_and_one_minimum_tax_however_many_flats():
    from engine.portfolio import portfolio_numbers
    # Three flats netting 6,000 each: 19 % of (18,000 − 500) = 3,325, not 3 × 1,045.
    flats = [owned(id=str(i), rent_monthly=600, hoa_monthly=100) for i in range(3)]
    taxes = [n.tax_year_est for n in portfolio_numbers(flats, [], TODAY)]
    assert taxes == pytest.approx([3_325 / 3] * 3, abs=0.01)
    # Two s.r.o. flats: (8,400 − 3,600 − 3,000) × 2 = 3,600; 360 + 7 % of 3,240 = 586.80.
    firm = [owned(id=str(i), structure="sro", rent_monthly=700, hoa_monthly=300) for i in range(2)]
    assert sum(n.tax_year_est for n in portfolio_numbers(firm, [], TODAY)) == pytest.approx(586.8)
    # No profit at all: one minimum tax of €340.
    empty = [owned(id=str(i), structure="sro") for i in range(2)]
    assert [n.tax_year_est for n in portfolio_numbers(empty, [], TODAY)] == [170, 170]
    # A flat at a loss carries none of the tax and lowers the rest's:
    # 6,000 − 1,200 − 500 = 4,300 at 19 % = 817.
    mixed = portfolio_numbers([owned(id="a", rent_monthly=600, hoa_monthly=100),
                               owned(id="b", hoa_monthly=100)], [], TODAY)
    assert [n.tax_year_est for n in mixed] == pytest.approx([817, 0])
    # Each market and owner apart.
    apart = portfolio_numbers([flats[0], firm[0]], [], TODAY)
    assert apart[0].tax_year_est == pytest.approx(1_045)


# ── Your own lower LTV ───────────────────────────────────────────────────────
def test_the_investor_cap_never_raises_your_ltv(monkeypatch):
    monkeypatch.setattr(fin, "LTV_RATIO", 0.5)
    assert fin.default_ltv(2, on="2026-12-01") == 0.5
    assert fin.default_ltv(0, on="2026-12-01") == 0.5
    # €120,000 at 50 %: a loan of 60,000.
    monkeypatch.setattr(fin, "PROPERTIES_OWNED", 3)
    assert fin.analyse(120_000, 55, "Nitra").loan_amount == 60_000
    monkeypatch.setattr(fin, "LTV_RATIO", 0.8)
    assert fin.default_ltv(2, on="2026-12-01") == 0.7


def test_the_sidebar_names_the_cap_only_when_it_lowers_the_ltv(full_db, monkeypatch):
    pytest.importorskip("streamlit")
    import config
    from tests.test_app_smoke import markdown_of, run_app
    monkeypatch.setattr(config, "LTV_RATIO", 0.5)
    monkeypatch.setattr(fin, "LTV_RATIO", 0.5)
    md = markdown_of(run_app())
    assert "Scoring LTV 50%" in md and "3rd+ property → 70% cap" not in md


# ── WHAT-IF ──────────────────────────────────────────────────────────────────
ROW = {"id": "w1", "title": "Byt", "district": "Žilina", "price_eur": 100_000.0, "size_m2": 55.0,
       "rooms": 2, "market": "sk"}


def _what_if_app(row, offers):
    from types import SimpleNamespace
    import streamlit as st
    from dashboard.tabs import what_if
    st.session_state.setdefault("wi_offers_on", offers)
    what_if.render(SimpleNamespace(data=[row], market="sk", using_demo=False))


@pytest.fixture
def what_if_app(full_db):
    pytest.importorskip("streamlit")
    from streamlit.testing.v1 import AppTest

    def run(row=ROW, offers=False):
        at = AppTest.from_function(_what_if_app, args=(row, offers), default_timeout=60).run()
        pick = at.selectbox(key="wi_pick")
        pick.set_value(pick.options[1]).run()
        assert not at.exception, [e.value for e in at.exception]
        return at
    return run


def _line(at, label):
    df = next(d.value for d in at.dataframe if "Personal (FO)" in d.value.columns)
    return float(df[df.iloc[:, 0] == label].iloc[0]["Personal (FO)"])


def test_what_if_uses_the_buildings_real_fee(what_if_app):
    from database.building import set_building_facts
    before = _line(what_if_app(), "Net surplus")
    est = fin.calc_hoa(55)
    set_building_facts("w1", {"hoa_monthly": est + 120})
    at = what_if_app()
    tax = round(fin.property_tax_annual(100_000, 55, "Žilina") / 12, 2)
    assert _line(at, "HOA + property tax") == pytest.approx(est + 120 + tax, abs=0.01)
    assert _line(at, "Net surplus") < before
    # Another size is another flat: the estimate again.
    at.number_input(key="wi_size_w1").set_value(60.0).run()
    assert _line(at, "HOA + property tax") < est + 120


def test_a_rent_of_0_in_what_if_is_an_empty_flat(what_if_app):
    at = what_if_app()
    rent = next(n for n in at.number_input if n.label.startswith("Rent"))
    assert rent.value > 0
    rent.set_value(0).run()
    assert not at.exception
    assert _line(at, "Rent") == 0 and _line(at, "Net surplus") == -_line(at, "Total costs")


def test_what_if_starts_from_your_own_ltv(what_if_app, monkeypatch):
    import config
    monkeypatch.setattr(config, "LTV_RATIO", 0.5)
    monkeypatch.setattr(fin, "LTV_RATIO", 0.5)
    monkeypatch.setattr(fin, "PROPERTIES_OWNED", 2)
    at = what_if_app()
    assert at.toggle(key="wi_inv").value is True         # the cap holds, though it lowers nothing
    slider = next(s for s in at.slider if s.label == "LTV %")
    assert slider.value == 50
    slider.set_value(60).run()
    assert not any("won't lend" in w.value for w in at.warning)     # 60 % is under the 70 % cap
    next(s for s in at.slider if s.label == "LTV %").set_value(75).run()
    assert any("70%" in w.value and "won't lend" in w.value for w in at.warning)


# ── Comparing offers ─────────────────────────────────────────────────────────
NAN = float("nan")


def _ctx(structure="PERSONAL", **irr):
    return {"price": 200_000, "size": 55, "district": "Bratislava I", "structure": structure,
            "irr_kw": {"rent": 900.0, "hold_years": 10, "appreciation": 0.03, "rent_growth": 0.025,
                       "exit_cost_rate": 0.035, **irr}}


def _offer(bank, **kw):
    return {"Bank": bank, "Rate %": 4.0, "Fixed for (years)": 3, "Rate after %": 5.0,
            "Term (years)": 25, "LTV %": 80, "Fees once": 0.0, "Monthly costs": 0.0, **kw}


def test_blank_cells_of_an_offer_are_their_defaults():
    from dashboard.tabs.what_if import compare_offers
    blank = {"Rate after %": NAN, "Fixed for (years)": NAN}
    typed, left = compare_offers(_ctx(), [
        _offer("typed", **{"Rate after %": None, "Fixed for (years)": 0}),
        _offer("blank", **blank, **{"Fees once": NAN, "Monthly costs": NAN})])
    assert {**left, "Bank": 0} == {**typed, "Bank": 0}
    assert left["IRR %"] < 50 and left["Payment"] == pytest.approx(annuity(160_000, 0.04, 300))


def test_a_line_left_out_is_named():
    from dashboard.tabs.what_if import compare_offers, unread_offers
    empty = dict.fromkeys(_offer("x"), NAN)
    lines = [_offer("A"), _offer("no term", **{"Term (years)": NAN}), _offer(None, **{"Rate %": NAN}),
             {**empty, "Bank": None}]
    assert [o["Bank"] for o in compare_offers(_ctx(), lines)] == ["A"]
    assert unread_offers(lines) == ["no term", "—"]


def test_the_page_names_the_line_left_out(what_if_app, monkeypatch):
    import pandas as pd
    from dashboard.tabs import what_if
    monkeypatch.setattr(what_if, "offers_default", lambda base: pd.DataFrame(
        [_offer("A"), _offer("Tatra", **{"LTV %": NAN})], columns=what_if.OFFER_COLUMNS))
    at = what_if_app(offers=True)
    assert any("Left out" in w.value and "Tatra" in w.value for w in at.warning)
    assert any("Best over the hold: A" in c.value for c in at.caption)


def test_an_irr_of_flows_that_are_not_numbers_is_none():
    assert fin.irr([NAN, 10, 110]) is None
    assert fin.irr([-100, 10, NAN]) is None
    assert fin.irr([-100, 10, 110]) == pytest.approx(0.10, abs=1e-4)


def test_the_companys_offer_keeps_its_premium_after_the_fixation():
    """4 % resetting to 5 %, 1 pp premium, 70 % of €200,000: €140,000 at 5 %
    is €818.43 a month; what is left after 3 years, at 6 % over 22, €894.07."""
    from dashboard.tabs.what_if import compare_offers
    sro = dict(sro_ltv=0.7, sro_rate_premium=0.01, sro_running_cost=1_200.0)
    o = compare_offers(_ctx("SRO", **sro), [_offer("A")])[0]
    assert o["Payment"] == pytest.approx(818.43, abs=0.01)
    assert o["Payment after fixation"] == pytest.approx(894.07, abs=0.01)
    # The projection owes what that loan owes: a year into the new rate.
    left = 140_000.0
    for month in range(48):
        rate, pay = (0.05, 818.4260581) if month < 36 else (0.06, 894.0718626)
        left -= pay - left * rate / 12
    r = fin.project_irr(200_000, 55, "Bratislava I", structure="SRO", rent=900, ltv=0.8, rate=0.04,
                        term_years=25, hold_years=4, fixation_years=3, reset_rate=0.05,
                        sro_ltv=0.7, sro_rate_premium=0.01)
    assert r.loan_balance_exit == pytest.approx(left, abs=0.05)
    p = fin.project_irr(200_000, 55, "Bratislava I", structure="PERSONAL", rent=900, ltv=0.7,
                        rate=0.05, term_years=25, hold_years=4, fixation_years=3, reset_rate=0.06)
    assert p.loan_balance_exit == r.loan_balance_exit


# ── The s.r.o.'s loss in the year of the sale ────────────────────────────────
def test_the_sale_years_loss_lowers_the_companys_gain(monkeypatch):
    """No loan, no rent: the year costs 1,200 fee + 1,200 running = a loss of
    2,400. Sold for 110,000 after 100,000: a gain of 10,000. Taxed on 7,600:
    21 % = 1,596, then 7 % of 6,004 = 420.28; the year alone would have paid
    the €340 minimum. The sale costs 1,676.28 of tax."""
    monkeypatch.setattr(fin, "property_tax_annual", lambda *a, **k: 0.0)
    monkeypatch.setattr(fin, "ACQUISITION_COST_RATE", 0.0)
    r = fin.project_irr(100_000, 50, "Nitra", structure="SRO", rent=0, ltv=0, hold_years=1,
                        appreciation=0.10, exit_cost_rate=0.0, hoa_override=100,
                        sro_running_cost=1_200)
    assert r.exit_tax == pytest.approx(1_676.28, abs=0.01)
    assert r.cash_flows[1] == pytest.approx(110_000 - 2_400 - 1_596 - 420.28, abs=0.01)


# ── The real fee wherever a stored score is reworked ─────────────────────────
def _with_real_fee():
    r = fin.analyse(100_000, 55, "Žilina", rooms=2, hoa_override=180)
    return {**ROW, **fin.result_to_db_dict(r), **fin.deal_extras(r)}


def test_the_draft_uses_the_real_fee():
    from modules.contract_draft import figures_at_price
    row = _with_real_fee()
    assert figures_at_price(row, 100_000)["surplus_sro"] == pytest.approx(row["surplus_sro"], abs=0.05)


def test_the_memo_uses_the_real_fee(monkeypatch):
    from modules.memo import build_memo_pdf
    row = _with_real_fee()
    real, seen = fin.project_irr, {}

    def spy(*a, structure, **k):
        seen[structure] = real(*a, structure=structure, **k)
        return seen[structure]
    monkeypatch.setattr(fin, "project_irr", spy)
    build_memo_pdf(row)
    assert (seen["PERSONAL"].irr, seen["SRO"].irr) == (row["irr_personal"], row["irr_sro"])


def test_the_flip_holds_at_the_real_fee():
    from engine.building import flip
    est = fin.calc_hoa(55)
    base = flip(90_000, 55, "Žilina", "original", rooms=2)
    real = flip(90_000, 55, "Žilina", "original", rooms=2, hoa_monthly=est + 100)
    assert real.holding - base.holding == pytest.approx(100 * base.months)


# ── The short let ────────────────────────────────────────────────────────────
def _scored(price, size, district, market):
    r = fin.analyse(price, size, district, market=market)
    return {**fin.result_to_db_dict(r), "price_eur": price, "size_m2": size,
            "district": district, "market": market}


def test_the_short_let_deducts_interest_as_the_long_let_does():
    """Praha 2, 8.5M Kč at 70 %: about 325,000 Kč of interest in the year is
    more than the short let nets (247,935), so there is no tax on it."""
    from engine.short_let import scenario
    row = _scored(8_500_000, 50, "Praha 2", "cz")
    s = scenario(row)
    assert s.tax_monthly == 0
    assert s.surplus_monthly == pytest.approx(-19_011.69 + 3_099.19, abs=0.05)
    # Without a loan the 30 % flat rate (151,767 of 505,890) is less than the
    # costs (257,955): 15 % of the 247,935 left, a month.
    free = scenario({**row, "ltv_used": 0, "mortgage_monthly": 0})
    assert free.tax_monthly == pytest.approx(3_099.19, abs=0.01)


def test_a_short_let_that_never_wins_says_so():
    from engine.short_let import scenario
    row = _scored(20_000_000, 150, "Praha 1", "cz")
    assert scenario(row, occupancy=1.0).surplus_monthly < row["surplus_personal"]
    assert scenario(row).break_even_occupancy is None
    wins = scenario({**row, "surplus_personal": -90_000})
    assert 0 < wins.break_even_occupancy < 1


def _short_let_app(row):
    from dashboard.building_view import render_short_let
    render_short_let(row, True)


def test_the_card_says_never(full_db):
    pytest.importorskip("streamlit")
    from streamlit.testing.v1 import AppTest
    row = {**_scored(20_000_000, 150, "Praha 1", "cz"), "id": "p"}
    at = AppTest.from_function(_short_let_app, args=(row,), default_timeout=60).run()
    at.toggle(key="str_p").set_value(True).run()
    assert not at.exception, [e.value for e in at.exception]
    assert any("never, even fully booked" in m.value for m in at.markdown)


# ── The backtest and a portal that didn't answer ─────────────────────────────
def test_a_portal_that_went_quiet_is_not_a_sale(full_db):
    import database
    from engine import backtest
    now = datetime.now(timezone.utc)

    def add(lid, seen_days_ago, active=1):
        database.upsert_listing(make_listing(lid, price_eur=100_000.0, size_m2=50.0,
                                             district="Žilina"))
        conn = database.get_conn()
        conn.execute("UPDATE listings SET scraped_at=?, last_seen_at=?, is_active=? WHERE id=?",
                     ((now - timedelta(days=40)).isoformat(),
                      (now - timedelta(days=seen_days_ago)).isoformat(), active, lid))
        conn.commit()
        conn.close()
    add("seen", 0)
    add("quiet", 4)
    add("retired", 25, active=0)
    out = backtest.outcomes(["seen", "quiet", "retired"])
    assert {k: v["gone"] for k, v in out.items()} == {"seen": False, "retired": True}
    row = backtest.asking_vs("sk")[0]
    assert (row["Listed"], row["Last asking of flats that left n"]) == (1, 1)


# ── What the ad says of the building ─────────────────────────────────────────
@pytest.mark.parametrize("text, amount", [
    ("fond oprav 1.200 Kč", 1_200), ("fond oprav 1 200 Kč", 1_200), ("fond oprav 1.200,50 Kč", 1_200.5),
    ("fond opráv 45,50 €", 45.5), ("fond opráv 45.5 €", 45.5), ("fond opráv 45 €", 45)])
def test_a_dot_groups_thousands(text, amount):
    from engine.building import parse_ad
    assert parse_ad(text)["fund_monthly"] == amount


def test_monthly_costs_with_a_dot():
    from engine.building import parse_ad
    assert parse_ad("Měsíční náklady 4.500 Kč")["costs_monthly"] == 4_500


@pytest.mark.parametrize("text, construction", [
    ("Tehlový byt, indukčný panel, vstavaná rúra", "brick"),
    ("Cihlový dům, na střeše solární panely", "brick"),
    ("Byt s varným panelom a solárnymi panelmi", None),
    ("Tehlový dom, nové panelové radiátory", "brick"),
    ("Panelák, nie je zateplený", "panel"), ("byt v panelovom dome", "panel"),
    ("Panelový dom, tehlové jadro", "panel"), ("3-izbový byt, 68 m2, panel, balkón", "panel"),
    ("Byt 3+1 panel 75 m2", "panel"), ("OV, panel. 3. poschodie", "panel"),
    ("Kuchyňa: rúra, ovládací panel.", None), ("na stene LCD panel, klíma", None),
    ("Konštrukcia: panel", "panel"), ("Stavba: Panelová", "panel"), ("panel. dom", "panel"),
    ("Prodej bytu v panelovém domě", "panel")])
def test_only_the_building_makes_a_panel_block(text, construction):
    from engine.building import parse_ad
    assert parse_ad(text)["construction"] == construction
