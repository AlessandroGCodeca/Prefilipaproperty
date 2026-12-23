"""
modules/cashflow_runner.py — MFC PROPERTY
Runs the financial engine on all unscored PASS listings — each in its own
market (listings.market): a Czech listing is scored in CZK under the Czech
rules, a Slovak one exactly as before.
"""

import logging
from collections import Counter
import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from database import (
    get_unscored_cashflow, upsert_cashflow, init_db, requeue_scores_without_benchmark,
    requeue_scores_with_stale_class, requeue_scores_from_older_model,
    requeue_scores_with_stale_property_tax, requeue_scores_with_stale_rent,
)
from engine.financial import (
    analyse, result_to_db_dict, deal_extras, base_rent_rate, match_rent_key,
)
import markets

log = logging.getLogger(__name__)


def _mkw(market: str) -> dict:
    return {} if market == "sk" else {"market": market}


def _abroad(row: dict) -> bool:
    from engine.regional_prices import place_abroad
    return place_abroad(row.get("district"), row.get("address_raw"))


def _rebuild_czech_district_prices() -> None:
    """Prague's and Brno's districts against their city, from the Czech
    listings (engine/price_comps_cz) — before scoring, so a district whose
    level moved is judged against its new benchmark this run. A failure is
    logged: the districts then keep the factors they had."""
    from engine import price_comps_cz
    try:
        out = price_comps_cz.rebuild()
    except Exception as e:
        log.warning(f"  ⚠️ Czech district price levels not rebuilt: {type(e).__name__}: {e}")
        return
    if out["with_factor"] or out["rescored"]:
        log.info(f"🏙️  Czech district price levels: {out['with_factor']} of "
                 f"{out['districts']} districts measured, {out['rescored']} scores to redo.")


def run_scoring(progress_callback=None, market: str | None = None) -> int:
    """Score every unscored listing — of `market` only, or of every market
    (None) — and return how many were scored. The stale scores it drops first
    are of the same market only: a run scoped to one market re-scores only
    that market, so another market's scores must be left as they are."""
    if market in (None, "cz"):
        _rebuild_czech_district_prices()
    requeued = requeue_scores_without_benchmark(market=market)
    if requeued:
        log.info(f"♻️  {requeued} listings now have a regional median — re-scoring them.")
    stale = requeue_scores_with_stale_class(market=market)
    if stale:
        log.info(f"♻️  {stale} scores no longer match the current class rules — re-scoring them.")
    older = requeue_scores_from_older_model(market=market)
    if older:
        log.info(f"♻️  {older} scores came from an older model or tax table — re-scoring them.")
    # Property-tax rates and coefficients updated from the official sources,
    # possibly by the other process (the dashboard's button while the
    # scheduler scores).
    from engine import property_tax_cz, property_tax_sk
    property_tax_sk.reload()
    property_tax_cz.reload()
    for m in ([market] if market else ["sk", "cz"]):
        taxed = requeue_scores_with_stale_property_tax(market=m)
        if taxed:
            log.info(f"♻️  {taxed} {m.upper()} scores used an older property tax — re-scoring them.")
    # Live €/m² from prenájom comps (engine/rent_comps), read once per run and
    # market. Empty when no rentals have been scraped yet — the baseline then
    # applies.
    from engine.rent_comps import load_live_rates
    rates_by_market: dict[str, dict] = {}

    def rates_for(m: str) -> dict:
        if m not in rates_by_market:
            rates_by_market[m] = load_live_rates() if m == "sk" else load_live_rates(market=m)
            if rates_by_market[m]:
                log.info(f"🏘️  Using live rent comps for {len(rates_by_market[m])} "
                         f"districts ({m.upper()}).")
        return rates_by_market[m]

    for m in ([market] if market else ["sk", "cz"]):
        moved = requeue_scores_with_stale_rent(market=m, rates=rates_for(m))
        if moved:
            log.info(f"♻️  {moved} {m.upper()} scores used an older rent — re-scoring them.")
    # A flat abroad has no rent, tax or median in either market: not scored.
    unscored = get_unscored_cashflow(market=market)
    listings = [r for r in unscored if not _abroad(r)]
    if len(listings) < len(unscored):
        log.info(f"  ℹ️ {len(unscored) - len(listings)} listing(s) abroad not scored.")
    if not listings:
        log.info("✅ No new listings to score.")
        return 0

    log.info(f"💰 Scoring {len(listings)} listings...")
    scored = 0
    # A market figure that isn't in markets.py yet (a Czech place with no rent
    # figure): those listings wait, counted and named once at the end.
    waiting: dict[str, list] = {}
    emojis = {"GREEN": "🟢", "YELLOW": "🟡", "WHITE": "⚪"}

    # The buildings' real fees you entered (database/building).
    from database.building import building_facts_map
    facts = building_facts_map()

    for i, row in enumerate(listings):
        if progress_callback:
            progress_callback(i + 1, len(listings))

        try:
            district = row.get("district") or ""
            m = markets.of_row(row)
            rates = rates_for(m)
            result = analyse(
                price_eur  = row["price_eur"],
                size_m2    = row["size_m2"],
                district   = district,
                listing_id = row["id"],
                rooms      = row.get("rooms"),
                parking    = row.get("has_parking"),
                furnished  = row.get("furnished"),
                balcony    = row.get("has_balcony"),
                rent_rates = rates,
                hoa_override = (facts.get(row["id"]) or {}).get("hoa_monthly"),
                **_mkw(m),
            )
            db_data = result_to_db_dict(result)
            db_data.update(deal_extras(result))
            db_data["rent_source"] = base_rent_rate(district, rates, **_mkw(m))[2]
            upsert_cashflow(db_data)
            scored += 1
            e = emojis.get(result.classification, "")
            if m == "sk":
                log.info(f"  {e} {result.classification} | €{result.price_eur:,.0f} | "
                         f"s.r.o. surplus €{result.surplus_sro:+,.0f}/mo | "
                         f"{row.get('district','?')}")
            else:
                cur = result.currency
                log.info(f"  {e} [{m.upper()}] {result.classification} | "
                         f"{markets.format_money(result.price_eur, cur)} | s.r.o. surplus "
                         f"{markets.format_money(result.surplus_sro, cur, signed=True)}/mo | "
                         f"{row.get('district','?')}")
        except LookupError as ex:
            waiting.setdefault(markets.of_row(row), []).append(str(ex))
        except Exception as ex:
            log.warning(f"  ⚠️ Score error for {row['id']}: {ex}")

    for m, why in waiting.items():
        log.info(f"  ℹ️ {len(why)} {m.upper()} listing(s) not scored — {why[0]}"
                 + (f" (and {len(set(why)) - 1} other reason(s))" if len(set(why)) > 1 else ""))
    log.info(f"✅ Cash-flow scoring done. {scored} scored.")
    return scored


def waiting_for_rent(market: str = "cz") -> dict[str, int]:
    """The listings of `market` the scorer passes over for want of a rent:
    unscored, and their town has neither a published figure (engine/rent_cz)
    nor a live rate from rental comps. {rent key: listings}, most first —
    what the dashboard shows as waiting. Slovakia always has a rent (its
    table falls back to the kraj's or the national figure): {}."""
    if markets.normalize(market) == "sk":
        return {}
    from engine.rent_comps import load_live_rates
    rates = load_live_rates(market=market)
    waiting: Counter = Counter()
    for row in get_unscored_cashflow(market=market):
        if _abroad(row):        # no rental comps will ever come for it
            continue
        district = row.get("district") or ""
        try:
            base_rent_rate(district, rates, market=market)
        except LookupError:
            waiting[match_rent_key(district, market=market)] += 1
    return dict(waiting.most_common())


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    init_db()
    run_scoring()
