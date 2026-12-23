"""
engine/portfolio.py — the flats you own, in numbers: the loan's balance
today, your equity, the last twelve months as they really were (the ledger),
the tax on them, and how the model's assumptions compare with your own
figures — the one place the model meets what actually happened.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date

from engine import financial


def months_between(start: str | None, today: date) -> int:
    """Whole months from a "YYYY-MM-DD" (or "YYYY-MM") date to `today`. 0 for
    a date that can't be read: one bad date must not take the page down."""
    m = re.match(r"(\d{4})-(\d{2})(?!\d)", start or "")
    if not m or not 1 <= int(m[2]) <= 12:
        return 0
    return max((today.year - int(m[1])) * 12 + today.month - int(m[2]), 0)


def loan_months(principal: float, rate: float, years: int, fixation_years: int | None = None,
                reset_rate: float | None = None) -> list[tuple[float, float, float]]:
    """Per month of the loan: (payment, interest in it, balance after it),
    with the annuity reset at the end of a fixation, as
    financial.loan_schedule does yearly. Empty without a loan or a term."""
    if principal <= 0 or not years:
        return []
    out = []
    bal, r = principal, rate / 12
    payment = financial.calc_mortgage(principal, rate, years)
    for n in range(years * 12):
        if fixation_years and reset_rate is not None and n == fixation_years * 12 and bal > 0:
            r = reset_rate / 12
            payment = financial.calc_mortgage(bal, reset_rate, years - fixation_years)
        interest = bal * r
        repaid = min(payment - interest, bal)
        bal -= repaid
        out.append((interest + repaid, interest, max(bal, 0.0)))
    return out


def balance_after(principal: float, rate: float, years: int, months: int,
                  fixation_years: int | None = None, reset_rate: float | None = None) -> float:
    """The loan's balance after `months` payments."""
    schedule = loan_months(principal, rate, years, fixation_years, reset_rate)
    if not schedule:
        return 0.0
    return round(schedule[min(months, len(schedule)) - 1][2] if months > 0 else principal, 2)


@dataclass
class FlatNumbers:
    id: str
    name: str
    currency: str
    value: float
    value_source: str
    balance: float
    equity: float
    payment: float                 # the monthly payment due now; 0 once repaid
    payments_12m: float
    rent_12m: float
    costs_12m: float
    vacancy_rate: float | None
    months_on_record: int
    tax_year_est: float
    cash_flow_12m: float
    gross_yield: float
    net_yield: float
    model_rent: float | None
    model_hoa: float | None


def _year_of(f: dict, ledger: list[dict], today: date) -> dict:
    """One flat's rent, costs and loan over the last twelve months, before
    tax. The ledger's months as they were; the planned rent and costs fill
    the rest."""
    principal = f.get("loan_principal") or 0
    paid = months_between(f.get("loan_start") or f.get("bought_on"), today)
    schedule = loan_months(principal, f.get("loan_rate") or 0, f.get("loan_years") or 0,
                           f.get("fixation_years"), f.get("reset_rate"))
    # The twelve payments up to today; a younger loan's first twelve, since the
    # rent beside them is a whole year's too. Fewer in the year it is repaid.
    start = max(paid - 12, 0)
    year = schedule[start:start + 12]
    if schedule:
        balance = schedule[min(paid, len(schedule)) - 1][2] if paid else principal
    else:
        balance = principal         # stored without its term: nothing says it is repaid
    cutoff = f"{today.year - 1}-{today.month:02d}"
    recent = [m for m in ledger if m["month"] > cutoff][-12:]
    n = len(recent)
    planned_rent = f.get("rent_monthly") or 0
    planned_costs = (f.get("hoa_monthly") or 0) + (f.get("other_costs_monthly") or 0)
    return {
        "rent": sum(m.get("rent_received") or 0 for m in recent) + planned_rent * (12 - n),
        "costs": sum(m.get("costs") or 0 for m in recent) + planned_costs * (12 - n),
        "months": n,
        "vacancy": (sum(m.get("vacant_days") or 0 for m in recent) / (n * 30.4)) if n else None,
        "interest": sum(i for _, i, _ in year), "payments": sum(p for p, _, _ in year),
        "payment": schedule[paid][0] if paid < len(schedule) else 0.0,
        "balance": round(balance, 2),
    }


def _taxes(flats: list[dict], years: list[dict]) -> list[float]:
    """Each flat's share of the year's income tax, on the engine's own rules.

    The tax is worked out once for all the flats held the same way in the same
    country: you have one €500 exemption and one set of tax bands, and a
    company one minimum tax, however many flats there are (every s.r.o. flat
    of a country is taken to be in one company). It is then shared out by the
    profit each flat made."""
    out = [0.0] * len(flats)
    groups: dict[tuple[str, bool], list[int]] = {}
    for i, f in enumerate(flats):
        groups.setdefault((f.get("market") or "sk", f.get("structure") == "sro"), []).append(i)
    for (market, sro), ids in groups.items():
        rules = financial.tax_rules() if market == "sk" else financial.markets.tax_rules(None, market)
        rent, costs, interest = (sum(years[i][k] for i in ids) for k in ("rent", "costs", "interest"))
        if sro:
            depreciation = sum(financial.sro_depreciation(flats[i].get("price") or 0,
                                                          years[i]["rent"], rules) for i in ids)
            tax = financial.calc_tax_sro(rent - costs - interest - depreciation, rent, rules)
        else:
            base = financial.personal_rental_base(
                rules, noi_annual=rent - costs, rent_annual=rent, expenses_annual=costs,
                interest_annual=interest)
            tax = financial.calc_income_tax_personal(base, rules,
                                                     financial.other_annual_income(market))
        shares = [max(years[i]["rent"] - years[i]["costs"] - years[i]["interest"], 0.0) for i in ids]
        if not sum(shares):         # a company's minimum tax in a year without a profit
            shares = [1.0] * len(ids)
        for i, share in zip(ids, shares):
            out[i] = tax * share / sum(shares)
    return out


def portfolio_numbers(flats: list[dict], ledger: list[dict],
                      today: date | None = None) -> list[FlatNumbers]:
    """Every flat's figures, in the order given. `ledger` holds all their
    months ("flat_id")."""
    today = today or date.today()
    years = [_year_of(f, [m for m in ledger if m["flat_id"] == f["id"]], today) for f in flats]
    return [_numbers(f, y, tax) for f, y, tax in zip(flats, years, _taxes(flats, years))]


def flat_numbers(f: dict, ledger: list[dict], today: date | None = None) -> FlatNumbers:
    """One flat's figures, taxed as if it were your only one."""
    return portfolio_numbers([f], ledger, today)[0]


def _numbers(f: dict, y: dict, tax: float) -> FlatNumbers:
    from engine.regional_prices import benchmark_median
    market = f.get("market") or "sk"
    mk = {"market": market}
    size = f.get("size_m2") or 0
    value, source = f.get("value_estimate"), "yours"
    if not value:
        median = benchmark_median(f.get("district") or "", f.get("rooms"), market=market)
        value, source = ((median * size, "district median") if median and size
                         else (f.get("price") or 0, "price paid"))
    price = f.get("price") or 0
    model_rent = financial.get_rent_estimate(f.get("district") or "", size, f.get("rooms"), **mk) \
        if size else None
    return FlatNumbers(
        id=f["id"], name=f.get("name") or "", currency="CZK" if market == "cz" else "EUR",
        value=round(value, 2), value_source=source, balance=y["balance"],
        equity=round(value - y["balance"], 2), payment=round(y["payment"], 2),
        payments_12m=round(y["payments"], 2),
        rent_12m=round(y["rent"], 2), costs_12m=round(y["costs"], 2), vacancy_rate=y["vacancy"],
        months_on_record=y["months"], tax_year_est=round(tax, 2),
        cash_flow_12m=round(y["rent"] - y["costs"] - y["payments"] - tax, 2),
        gross_yield=y["rent"] / price if price else 0.0,
        net_yield=(y["rent"] - y["costs"]) / price if price else 0.0,
        model_rent=model_rent, model_hoa=financial.calc_hoa(size, **mk) if size else None)


def calibration(flats: list[dict], numbers: list[FlatNumbers]) -> list[dict]:
    """The model's assumptions next to your flats' own figures."""
    rows = []
    for f, n in zip(flats, numbers):
        months = max(n.months_on_record, 1)
        if n.model_rent and f.get("rent_monthly"):
            rows.append({"Flat": n.name, "Assumption": "Rent a month",
                         "Model": round(n.model_rent), "Yours": round(f["rent_monthly"]),
                         "Gap %": round((f["rent_monthly"] / n.model_rent - 1) * 100, 1)})
        if n.model_hoa and f.get("hoa_monthly"):
            rows.append({"Flat": n.name, "Assumption": "Building fee a month",
                         "Model": round(n.model_hoa), "Yours": round(f["hoa_monthly"]),
                         "Gap %": round((f["hoa_monthly"] / n.model_hoa - 1) * 100, 1)})
        if n.vacancy_rate is not None:
            model = financial.VACANCY_RATE * 100
            rows.append({"Flat": n.name, "Assumption": f"Vacancy % ({months} months on record)",
                         "Model": round(model, 1), "Yours": round(n.vacancy_rate * 100, 1),
                         "Gap %": round((n.vacancy_rate * 100 / model - 1) * 100, 1)
                         if model else None})
    return rows
