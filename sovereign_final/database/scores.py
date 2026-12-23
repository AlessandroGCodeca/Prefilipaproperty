"""
database/scores.py — Cashflow and location scores: writing them, the queues of listings still
to score, and the requeue rules that send a stale score back.
"""

import re
from datetime import datetime, timezone

import database as _db  # get_conn through the package: tests swap database.get_conn
from database.schema import (
    _CASHFLOW_NEW_COLUMNS, _LOCATION_NEW_COLUMNS, _ensure_cashflow_columns,
    _ensure_enrichment_columns, _ensure_location_columns, _ensure_market_columns,
    _has_table, _market_kw, _market_sql,
)


def clear_cashflow_scores() -> int:
    """Delete all cashflow scores and reset scored listings back to PENDING so
    the next 💰 CASHFLOW SCORE run re-scores every listing from scratch.

    Needed whenever the engine's assumptions change (RENT_PER_M2, tax rates,
    mortgage rate, cost model) — get_unscored_cashflow() only picks up listings
    with no existing score, so without this the updated figures never reach
    already-scored rows. Returns the number of score rows removed.
    """
    conn = _db.get_conn()
    try:
        n = conn.execute("DELETE FROM cashflow_scores").rowcount
        conn.execute(
            "UPDATE listings SET classification='PENDING' "
            "WHERE classification IN ('GREEN','YELLOW','WHITE')"
        )
        conn.commit()
    finally:
        conn.close()
    return n


def _drop_cashflow_score(conn, listing_id: str) -> bool:
    """Discard one listing's cashflow score so the next scoring run redoes it.

    A score worked out while the district was blank used the €6.50/m² default
    rent — about half what a Bratislava flat earns. get_unscored_cashflow()
    only picks up rows with no score, so filling the district alone would
    leave that wrong score in place for good. Classification goes back to
    PENDING only when it came from the score being dropped.
    """
    if not _has_table(conn, "cashflow_scores"):
        return False     # a DB (or test fixture) that never scored anything
    n = conn.execute(
        "DELETE FROM cashflow_scores WHERE listing_id=?", (listing_id,)
    ).rowcount
    if n:
        conn.execute(
            "UPDATE listings SET classification='PENDING' "
            "WHERE id=? AND classification IN ('GREEN','YELLOW','WHITE')",
            (listing_id,),
        )
    return n > 0


def _drop_location_score(conn, listing_id: str) -> bool:
    """Discard one listing's location row so the next Location IQ run scores
    it again (get_unscored_location only picks up rows with none)."""
    if not _has_table(conn, "location_scores"):
        return False
    return conn.execute(
        "DELETE FROM location_scores WHERE listing_id=?", (listing_id,)
    ).rowcount > 0


def requeue_scores_without_benchmark(market: str | None = None) -> int:
    """Drop the scores worked out with no regional median for a district that
    has one now, so the next scoring run classifies them against it.

    A district engine.regional_prices didn't know scored WHITE ("no regional
    price benchmark"), and get_unscored_cashflow() never looks at a scored row
    again — so a town added to the price tables later would stay WHITE for
    good. `market` keeps it to one market's listings (None: all) — a run
    scoped to one market must not drop another's scores it won't redo.
    Returns the number of scores dropped."""
    from engine.regional_prices import regional_median_price
    conn = _db.get_conn()
    try:
        _ensure_market_columns(conn)
        only, params = _market_sql(conn, market, "l.")
        rows = conn.execute(f"""
            SELECT l.id, l.district, l.market FROM listings l
            JOIN cashflow_scores c ON c.listing_id = l.id
            WHERE c.regional_median_m2 IS NULL AND l.is_active = 1{only}
        """, params).fetchall()
        n = sum(_drop_cashflow_score(conn, r["id"]) for r in rows
                if regional_median_price(r["district"] or "",
                                         **_market_kw(r["market"])) is not None)
        conn.commit()
    finally:
        conn.close()
    return n


def requeue_scores_with_stale_class(market: str | None = None) -> int:
    """Drop the scores whose class or max offers no longer match what the
    engine gives for the listing's price, size and district today — a
    regional median that moved, or a class rule that changed (classify()
    judging at 4 decimals, so a flat exactly 20% under the median is GREEN
    now, not YELLOW). get_unscored_cashflow() never looks at a scored row
    again, so without this they would keep the old answer for good.
    `market` keeps it to one market's listings (None: all). Returns the
    number of scores dropped."""
    from engine.financial import class_at_price, max_offer_price
    conn = _db.get_conn()
    try:
        if not _has_table(conn, "cashflow_scores"):
            return 0
        _ensure_cashflow_columns(conn)
        _ensure_market_columns(conn)
        only, params = _market_sql(conn, market, "l.")
        rows = conn.execute(f"""
            SELECT l.id, l.price_eur, l.size_m2, l.district, l.rooms, l.market,
                   c.classification, c.max_price_green, c.max_price_yellow
            FROM listings l JOIN cashflow_scores c ON c.listing_id = l.id
            -- Only what get_unscored_cashflow() would score again.
            WHERE l.is_active = 1 AND l.price_eur > 0 AND l.size_m2 > 0
              AND l.lv_status != 'REJECTED'{only}
        """, params).fetchall()
        stale = [
            r["id"] for r in rows
            if (class_at_price(r["price_eur"], r["size_m2"], r["district"] or "",
                               r["rooms"], **_market_kw(r["market"]))
                != r["classification"]
                or max_offer_price(r["size_m2"], r["district"] or "", "GREEN",
                                   rooms=r["rooms"], **_market_kw(r["market"]))
                != r["max_price_green"]
                or max_offer_price(r["size_m2"], r["district"] or "", "YELLOW",
                                   rooms=r["rooms"], **_market_kw(r["market"]))
                != r["max_price_yellow"])
        ]
        n = sum(_drop_cashflow_score(conn, lid) for lid in stale)
        conn.commit()
    finally:
        conn.close()
    return n


def requeue_scores_with_stale_property_tax(market: str = "sk") -> int:
    """Drop the scores of `market` whose property tax is no longer what the
    engine charges — a rate or coefficient was updated from the official
    sources (modules/tax_rates, modules/tax_rates_cz) — so the next scoring
    run redoes them. Compares each score's stored property_tax_monthly with
    the tax at today's figures, so it drops only the listings the change
    reaches. Returns how many it dropped."""
    from engine.financial import property_tax_annual
    conn = _db.get_conn()
    try:
        if not _has_table(conn, "cashflow_scores"):
            return 0
        only, params = _market_sql(conn, market, "l.")
        rows = conn.execute(f"""
            SELECT l.id, l.price_eur, l.size_m2, l.district, c.property_tax_monthly
            FROM listings l JOIN cashflow_scores c ON c.listing_id = l.id
            WHERE l.is_active = 1 AND l.price_eur > 0 AND l.size_m2 > 0
              AND l.lv_status != 'REJECTED'{only}
        """, params).fetchall()
        n = 0
        for r in rows:
            now = round(property_tax_annual(r["price_eur"], r["size_m2"], r["district"] or "",
                                            market=market) / 12, 2)
            if r["property_tax_monthly"] is None or abs(now - r["property_tax_monthly"]) > 0.011:
                n += _drop_cashflow_score(conn, r["id"])
        conn.commit()
    finally:
        conn.close()
    return n


def requeue_scores_with_stale_rent(market: str = "sk", rates: dict | None = None) -> int:
    """Drop the scores of `market` whose rent is no longer what the engine
    gives: the live rate in `rates` (engine.rent_comps.load_live_rates) moved,
    a flat type got a rate of its own, or the listing's district was
    corrected. The rebuild of the comps compares only with the rebuild before
    it, so a rate drifting 1.8 % at a time never reached a scored listing.
    Compares each score's stored rent with today's, at the comps' own
    threshold, and the place the rent is for. Returns how many it dropped."""
    from engine.financial import get_rent_estimate, match_rent_key
    from engine.regional_prices import place_abroad
    from engine.rent_comps import RESCORE_THRESHOLD
    kw = _market_kw(market)
    conn = _db.get_conn()
    try:
        if not _has_table(conn, "cashflow_scores"):
            return 0
        _ensure_cashflow_columns(conn)
        _ensure_enrichment_columns(conn)
        only, params = _market_sql(conn, market, "l.")
        rows = conn.execute(f"""
            SELECT l.id, l.size_m2, l.district, l.address_raw, l.rooms, l.has_parking,
                   l.furnished, l.has_balcony, c.estimated_rent_eur, c.rent_key
            FROM listings l JOIN cashflow_scores c ON c.listing_id = l.id
            -- Only what get_unscored_cashflow() would score again.
            WHERE l.is_active = 1 AND l.price_eur > 0 AND l.size_m2 > 0
              AND l.lv_status != 'REJECTED'{only}
        """, params).fetchall()
        n = 0
        for r in rows:
            district, stored = r["district"] or "", r["estimated_rent_eur"]
            moved = bool(r["rent_key"]) and r["rent_key"] != match_rent_key(district, **kw)
            if not moved and stored:
                try:
                    now = get_rent_estimate(district, r["size_m2"], rooms=r["rooms"],
                                            parking=r["has_parking"], furnished=r["furnished"],
                                            balcony=r["has_balcony"], rates=rates, **kw)
                except LookupError:      # no rent there any more: the comps'
                    continue             # rebuild decides, it knows why
                moved = abs(now / stored - 1) >= RESCORE_THRESHOLD
            if moved or place_abroad(district, r["address_raw"]):
                n += _drop_cashflow_score(conn, r["id"])
        conn.commit()
    finally:
        conn.close()
    return n


def requeue_scores_from_older_model(market: str | None = None) -> int:
    """Drop the scores worked out by an older version of the engine
    (engine.financial.SCORING_MODEL_VERSION) or under another year's tax
    table than the one scoring uses now (config.tax_rules), so the next
    scoring run redoes them. A new tax year's table, or a change to how the
    figures are worked out, would otherwise reach only listings scored after
    it. `market` keeps it to one market's listings (None: all). Returns the
    number of scores dropped."""
    import markets
    from engine.financial import SCORING_MODEL_VERSION
    conn = _db.get_conn()
    try:
        if not _has_table(conn, "cashflow_scores"):
            return 0
        _ensure_cashflow_columns(conn)
        _ensure_market_columns(conn)
        only, params = _market_sql(conn, market, "l.")
        rows = conn.execute(f"""
            SELECT l.id, l.market, c.model_version, c.tax_year, c.ltv_used,
                   c.mortgage_rate_used
            FROM listings l JOIN cashflow_scores c ON c.listing_id = l.id
            -- Only what get_unscored_cashflow() would score again.
            WHERE l.is_active = 1 AND l.price_eur > 0 AND l.size_m2 > 0
              AND l.lv_status != 'REJECTED'{only}
        """, params).fetchall()
        # Each market has its own tax tables, so its own current year.
        years: dict[str, int | None] = {}

        def tax_year(market):
            m = markets.normalize(market)
            if m not in years:
                try:
                    years[m] = markets.tax_rules(market=m)["year"]
                except LookupError:          # no table yet: nothing to compare
                    years[m] = None
            return years[m]
        # ... and the LTV a bank lends at today: it moves with the date (the
        # investor cap from INVESTOR_LTV_FROM) and with PROPERTIES_OWNED.
        ltvs: dict[str, float | None] = {}

        def ltv_now(market):
            from engine.financial import default_ltv
            m = markets.normalize(market)
            if m not in ltvs:
                try:
                    ltvs[m] = default_ltv(**_market_kw(m))
                except LookupError:
                    ltvs[m] = None
            return ltvs[m]
        # ... and the mortgage rate in use: yours, or the market average read
        # from the central bank (modules/market_rates), which moves monthly.
        rates: dict[str, float | None] = {}

        def rate_now(market):
            from modules.market_rates import rate_in_use
            m = markets.normalize(market)
            if m not in rates:
                try:
                    rates[m] = rate_in_use(m)
                except (LookupError, TypeError):
                    rates[m] = None
            return rates[m]
        n = sum(_drop_cashflow_score(conn, r["id"]) for r in rows
                if r["model_version"] is None
                or r["model_version"] != SCORING_MODEL_VERSION
                or r["tax_year"] is None or r["tax_year"] != tax_year(r["market"])
                or (ltv_now(r["market"]) is not None
                    and (r["ltv_used"] is None
                         or abs(r["ltv_used"] - ltv_now(r["market"])) > 1e-9))
                or (rate_now(r["market"]) is not None and r["mortgage_rate_used"] is not None
                    and abs(r["mortgage_rate_used"] - rate_now(r["market"])) > 1e-9))
        conn.commit()
    finally:
        conn.close()
    return n


def upsert_cashflow(data: dict):
    """Store one listing's score. Columns added after the first schema
    (_CASHFLOW_NEW_COLUMNS) default to NULL when the caller leaves them out."""
    conn = _db.get_conn()
    try:
        _ensure_cashflow_columns(conn)
        conn.execute("""
            INSERT OR REPLACE INTO cashflow_scores
            (listing_id, estimated_rent_eur, mortgage_monthly, hoa_monthly,
             property_tax_monthly, vacancy_cost, maintenance_monthly, management_monthly,
             income_tax_personal, health_levy_personal, total_costs_personal,
             surplus_personal, ratio_personal,
             income_tax_sro, health_levy_sro, total_costs_sro,
             surplus_sro, ratio_sro,
             noi_monthly, cap_rate,
             cash_on_cash, net_rental_yield, gross_yield,
             principal_paydown_monthly, total_return_annual, total_roi,
             regional_median_m2, market_discount,
             acquisition_costs, total_cash_invested,
             optimal_structure, classification,
             annual_sro_saving, sro_break_even_months,
             scored_at, mortgage_rate_used, ltv_used, loan_term_years,
             max_price_green, max_price_yellow,
             stress_surplus_sro, stress_ratio_sro,
             stress_surplus_personal, stress_ratio_personal,
             irr_sro, irr_personal, rent_source,
             sro_rate_used, sro_ltv_used, mortgage_monthly_sro,
             total_cash_invested_sro, sro_running_cost_monthly, rent_key,
             tax_year, model_version)
            VALUES
            (:listing_id,:estimated_rent_eur,:mortgage_monthly,:hoa_monthly,
             :property_tax_monthly,:vacancy_cost,:maintenance_monthly,:management_monthly,
             :income_tax_personal,:health_levy_personal,:total_costs_personal,
             :surplus_personal,:ratio_personal,
             :income_tax_sro,:health_levy_sro,:total_costs_sro,
             :surplus_sro,:ratio_sro,
             :noi_monthly,:cap_rate,
             :cash_on_cash,:net_rental_yield,:gross_yield,
             :principal_paydown_monthly,:total_return_annual,:total_roi,
             :regional_median_m2,:market_discount,
             :acquisition_costs,:total_cash_invested,
             :optimal_structure,:classification,
             :annual_sro_saving,:sro_break_even_months,
             :scored_at,:mortgage_rate_used,:ltv_used,:loan_term_years,
             :max_price_green,:max_price_yellow,
             :stress_surplus_sro,:stress_ratio_sro,
             :stress_surplus_personal,:stress_ratio_personal,
             :irr_sro,:irr_personal,:rent_source,
             :sro_rate_used,:sro_ltv_used,:mortgage_monthly_sro,
             :total_cash_invested_sro,:sro_running_cost_monthly,:rent_key,
             :tax_year,:model_version)
        """, {**dict.fromkeys(_CASHFLOW_NEW_COLUMNS), **data})
        conn.execute(
            "UPDATE listings SET classification=? WHERE id=?",
            (data["classification"], data["listing_id"])
        )
        conn.commit()
    finally:
        conn.close()


def upsert_location(data: dict):
    conn = _db.get_conn()
    try:
        _ensure_location_columns(conn)
        conn.execute("""
            INSERT OR REPLACE INTO location_scores
            (listing_id, lat, lng, nearest_transit_m, amenity_count,
             grocery_count, pharmacy_count, school_count,
             construction_risk, noise_flag, flood_zone,
             walkability_score, industrial_zone, industrial_zone_name,
             location_score, location_tier, scored_at,
             construction_detail, noise_detail, flood_detail,
             geo_precision, risk_checked_at, risk_tried_at,
             facts_checked_at, geo_checked_at)
            VALUES
            (:listing_id,:lat,:lng,:nearest_transit_m,:amenity_count,
             :grocery_count,:pharmacy_count,:school_count,
             :construction_risk,:noise_flag,:flood_zone,
             :walkability_score,:industrial_zone,:industrial_zone_name,
             :location_score,:location_tier,:scored_at,
             :construction_detail,:noise_detail,:flood_detail,
             :geo_precision,:risk_checked_at,:risk_tried_at,
             :facts_checked_at,:geo_checked_at)
        """, {**dict.fromkeys(_LOCATION_NEW_COLUMNS), **data})
        _mirror_point(conn, data)
        conn.commit()
    finally:
        conn.close()


def _mirror_point(conn, data: dict) -> None:
    """Mirror coordinates onto the listing row — the dashboard (satellite view,
    MAPS buttons) reads l["lat"]/l["lng"] via get_all_active's l.*, and
    location_scores' lat/lng are not part of that select. A portal's own pin
    is never overwritten by a geocode.
    The same check as a scraped pin: a geocode outside the listing's
    country (a namesake village abroad) is not put on its row."""
    if data.get("lat") is None or data.get("lng") is None:
        return
    import sqlite3

    from scraper.geo import as_pin
    try:
        row = conn.execute("SELECT market FROM listings WHERE id=?",
                           (data["listing_id"],)).fetchone()
    except sqlite3.OperationalError:     # a database from before markets
        row = None
    market = (row[0] if row and row[0] else "sk")
    if not as_pin(data["lat"], data["lng"], market):
        return
    _ensure_enrichment_columns(conn)
    conn.execute(
        "UPDATE listings SET lat=:lat, lng=:lng, coords_source='geocode' "
        "WHERE id=:listing_id "
        "  AND (coords_source IS NULL OR coords_source != 'listing')", data)


def forget_unanswered_places() -> int:
    """Rows written while OpenStreetMap was down used to say 9999 m to
    transit and no shops, as if that had been looked up: make them unknown
    until they are answered. Returns how many rows changed."""
    conn = _db.get_conn()
    try:
        _ensure_location_columns(conn)
        n = conn.execute("""
            UPDATE location_scores SET nearest_transit_m=NULL, amenity_count=NULL,
                grocery_count=NULL, pharmacy_count=NULL, school_count=NULL
            WHERE facts_checked_at IS NULL AND nearest_transit_m >= 9999
              AND amenity_count = 0
              AND (construction_detail='OSM unreachable' OR noise_detail='OSM unreachable')
        """).rowcount
        conn.commit()
    finally:
        conn.close()
    return n


def get_geocodes_to_recheck(market: str | None = None) -> list[dict]:
    """Location rows geocoded before geo_checked_at existed whose precision
    may be wrong: "street" (a whole quarter used to count as one) and "area"
    (the listing's street may have become known since)."""
    conn = _db.get_conn()
    try:
        _ensure_location_columns(conn)
        _ensure_enrichment_columns(conn)
        _ensure_market_columns(conn)
        only, params = _market_sql(conn, market, "l.")
        rows = conn.execute(f"""
            SELECT lc.listing_id, lc.lat, lc.lng, lc.geo_precision,
                   l.address_raw, l.district, l.market
            FROM location_scores lc JOIN listings l ON l.id = lc.listing_id
            WHERE lc.geo_checked_at IS NULL AND lc.geo_precision IN ('street', 'area')
              AND COALESCE(l.coords_source, '') != 'listing'
              AND l.is_active = 1 AND l.lv_status IN ('PASS', 'UNVERIFIED'){only}
            ORDER BY lc.rowid
        """, params).fetchall()
    finally:
        conn.close()
    return [dict(r) for r in rows]


def mark_geocode_checked(listing_id: str, moved_to: tuple | None = None) -> None:
    """The row's geocode stands under the current rules — or, with `moved_to`
    (lat, lng, precision), is replaced: what was judged at the old one is
    forgotten and the row goes to the front of the risk backfill. Transit and
    shops are kept when the point is the same."""
    now = datetime.now(timezone.utc).isoformat()
    conn = _db.get_conn()
    try:
        _ensure_location_columns(conn)
        if moved_to:
            lat, lng, precision = moved_to
            conn.execute("""
                UPDATE location_scores SET nearest_transit_m=NULL, amenity_count=NULL,
                    grocery_count=NULL, pharmacy_count=NULL, school_count=NULL,
                    facts_checked_at=NULL
                WHERE listing_id=? AND (lat IS NOT ? OR lng IS NOT ?)
            """, (listing_id, lat, lng))
            conn.execute("""
                UPDATE location_scores SET lat=?, lng=?, geo_precision=?,
                    construction_risk=NULL, construction_detail=NULL,
                    noise_flag=NULL, noise_detail=NULL, flood_zone=NULL, flood_detail=NULL,
                    risk_checked_at=NULL, risk_tried_at=NULL
                WHERE listing_id=?
            """, (lat, lng, precision, listing_id))
            _mirror_point(conn, {"listing_id": listing_id, "lat": lat, "lng": lng})
        conn.execute("UPDATE location_scores SET geo_checked_at=? WHERE listing_id=?",
                     (now, listing_id))
        conn.commit()
    finally:
        conn.close()


# A street with its house number: "Nábrežná 12", "Hlavná 5/A, Košice" — but
# not a numbered city district ("Praha 4", "Košice 1").
_HOUSE_NUMBER_RE = re.compile(
    r"([^\W\d_]{3,})\.?\s+\d+\s?[a-z]?(?:/\d*\s?[a-z]?)?\s*(?:,|$)", re.I)
_NUMBERED_CITIES = {"praha", "bratislava", "košice", "brno", "plzeň", "ostrava",
                    "pardubice", "liberec"}


def has_house_number(address: str | None) -> bool:
    return any(m.group(1).lower() not in _NUMBERED_CITIES
               for m in _HOUSE_NUMBER_RE.finditer(address or ""))


def _address_moved(conn, listing_id: str, old: str | None, new: str | None) -> bool:
    """A listing's address changed: drop its location row when the new text
    can place it better — it was located only to an area and the new address
    says more, or its street and house number are other ones. A rewording, or
    a vaguer address, keeps the row (each geocode may be paid)."""
    def norm(a):
        return " ".join((a or "").casefold().split())
    old, new = norm(old), norm(new)
    if not new or new in old or not _has_table(conn, "location_scores"):
        return False
    row = conn.execute("SELECT geo_precision FROM location_scores WHERE listing_id=?",
                       (listing_id,)).fetchone()
    if row is None:
        return True                     # never located: worth trying at once
    if row[0] != "area" and not (has_house_number(old) and has_house_number(new)
                                 and old.split(",")[0] != new.split(",")[0]):
        return False
    return _drop_location_score(conn, listing_id)


def get_location_rows_missing_risk(limit: int = 100, market: str | None = None) -> list[dict]:
    """Location rows whose risk answers are still to come, for active listings
    the location step scores — LV PASS and UNVERIFIED, as in
    get_unscored_location: rows written before real risk data existed, and
    rows OpenStreetMap didn't answer for (risk_checked_at NULL, or stamped
    "OSM unreachable" by a version that marked them checked all the same),
    rows whose transit or shops may never have been answered (none stored, and
    no facts_checked_at), and rows the flood map didn't answer for — "layer
    not found" included, which one failed request used to put on every flat
    (a layer that really is missing is worded differently now, and final).
    `market` keeps one market's rows (None: all).
    Least recently asked first, so a point that never gets an answer doesn't
    hold the others back. Carries the listing's own map pin (listing_lat/
    listing_lng, coords_source), the stored point and its precision, and the
    stored transit and amenity facts, so the score can be recomputed with the
    new flags."""
    conn = _db.get_conn()
    try:
        _ensure_location_columns(conn)
        _ensure_enrichment_columns(conn)
        _ensure_market_columns(conn)
        only, params = _market_sql(conn, market, "l.")
        rows = conn.execute(f"""
            SELECT lc.listing_id, lc.lat, lc.lng, lc.geo_precision,
                   lc.nearest_transit_m, lc.amenity_count, lc.facts_checked_at,
                   lc.construction_risk, lc.construction_detail,
                   lc.noise_flag, lc.noise_detail, lc.flood_zone, lc.flood_detail,
                   l.address_raw, l.district, l.energy_class,
                   l.lat AS listing_lat, l.lng AS listing_lng, l.coords_source,
                   l.market
            FROM location_scores lc JOIN listings l ON l.id = lc.listing_id
            WHERE (lc.risk_checked_at IS NULL
                   OR lc.construction_detail = 'OSM unreachable'
                   OR lc.noise_detail = 'OSM unreachable'
                   OR lc.nearest_transit_m IS NULL OR lc.amenity_count IS NULL
                   OR (lc.facts_checked_at IS NULL
                       AND (lc.nearest_transit_m >= 9999 OR lc.amenity_count = 0))
                   OR (lc.flood_zone IS NULL
                       AND (lc.flood_detail LIKE 'flood service %'
                            OR lc.flood_detail LIKE 'flood layer % not found%')))
              AND l.is_active = 1
              AND l.lv_status IN ('PASS', 'UNVERIFIED'){only}
            ORDER BY lc.risk_tried_at IS NOT NULL, lc.risk_tried_at, lc.rowid
            LIMIT ?
        """, (*params, limit)).fetchall()
    finally:
        conn.close()
    return [dict(r) for r in rows]


def mark_risk_tried(listing_id: str) -> None:
    """The risk backfill could not ask about the row just now: it stays due,
    behind the rows not asked for longer."""
    conn = _db.get_conn()
    try:
        _ensure_location_columns(conn)
        conn.execute("UPDATE location_scores SET risk_tried_at=? WHERE listing_id=?",
                     (datetime.now(timezone.utc).isoformat(), listing_id))
        conn.commit()
    finally:
        conn.close()


def update_location_risk(listing_id: str, risk: dict, checked: bool = True) -> None:
    """Write construction / noise / flood answers (and the geocode precision
    they were judged at) onto an existing location row. lat/lng, the transit
    and amenity facts, and the location score and tier recomputed from the new
    flags, are written when given and kept otherwise. `checked` False: the
    answers are incomplete (OpenStreetMap or the flood map didn't answer), so
    the row stays due for another try."""
    now = datetime.now(timezone.utc).isoformat()
    conn = _db.get_conn()
    try:
        _ensure_location_columns(conn)
        conn.execute("""
            UPDATE location_scores SET
                construction_risk=:construction_risk,
                construction_detail=:construction_detail,
                noise_flag=:noise_flag, noise_detail=:noise_detail,
                flood_zone=:flood_zone, flood_detail=:flood_detail,
                geo_precision=:geo_precision, risk_checked_at=:risk_checked_at,
                risk_tried_at=:risk_tried_at,
                lat=COALESCE(:lat, lat), lng=COALESCE(:lng, lng),
                location_score=COALESCE(:location_score, location_score),
                location_tier=COALESCE(:location_tier, location_tier),
                walkability_score=COALESCE(:walkability_score, walkability_score),
                nearest_transit_m=COALESCE(:nearest_transit_m, nearest_transit_m),
                amenity_count=COALESCE(:amenity_count, amenity_count),
                grocery_count=COALESCE(:grocery_count, grocery_count),
                pharmacy_count=COALESCE(:pharmacy_count, pharmacy_count),
                school_count=COALESCE(:school_count, school_count),
                facts_checked_at=COALESCE(:facts_checked_at, facts_checked_at)
            WHERE listing_id=:listing_id
        """, {"lat": None, "lng": None, "location_score": None,
              "location_tier": None, "walkability_score": None,
              "nearest_transit_m": None, "amenity_count": None, "grocery_count": None,
              "pharmacy_count": None, "school_count": None, "facts_checked_at": None,
              **risk, "listing_id": listing_id,
              "risk_checked_at": now if checked else None, "risk_tried_at": now})
        conn.commit()
    finally:
        conn.close()


def rescore_unknown_risk_locations(compute) -> int:
    """Recompute location_score and location_tier (and walkability_score)
    with `compute(transit_m, amenities, construction, noise, energy)` for
    every location row whose construction or noise is unknown, from what the
    row stores. Returns how many rows changed."""
    conn = _db.get_conn()
    try:
        _ensure_location_columns(conn)
        rows = conn.execute("""
            SELECT lc.listing_id, lc.nearest_transit_m, lc.amenity_count,
                   lc.construction_risk, lc.noise_flag, lc.location_score,
                   lc.location_tier, l.energy_class
            FROM location_scores lc JOIN listings l ON l.id = lc.listing_id
            WHERE lc.construction_risk IS NULL OR lc.noise_flag IS NULL
        """).fetchall()
        changed = 0
        for r in rows:
            transit = r["nearest_transit_m"]
            score, tier = compute(
                9999.0 if transit is None else transit, {"amenities": r["amenity_count"] or 0},
                None if r["construction_risk"] is None else bool(r["construction_risk"]),
                None if r["noise_flag"] is None else bool(r["noise_flag"]), r["energy_class"])
            if (score, tier) != (r["location_score"], r["location_tier"]):
                conn.execute("UPDATE location_scores SET location_score=?, location_tier=?, "
                             "walkability_score=? WHERE listing_id=?",
                             (score, tier, score, r["listing_id"]))
                changed += 1
        conn.commit()
    finally:
        conn.close()
    return changed


def get_unscored_cashflow(market: str | None = None):
    # SELECT l.* (not an explicit column list) so optional enrichment columns
    # like has_parking / furnished flow through to the scorer when present,
    # without a column-list edit each time the schema grows. Each row carries
    # its market; `market` keeps one market's (None: all).
    conn = _db.get_conn()
    try:
        only, params = _market_sql(conn, market, "l.")
        rows = conn.execute(f"""
            SELECT l.*
            FROM listings l
            LEFT JOIN cashflow_scores c ON l.id = c.listing_id
            WHERE l.lv_status != 'REJECTED' AND c.listing_id IS NULL
              AND l.price_eur > 0 AND l.size_m2 > 0 AND l.is_active=1{only}
        """, params).fetchall()
    finally:
        conn.close()
    return [dict(r) for r in rows]


def get_unscored_location():
    """The listings Location IQ still has to locate: listings never tried
    first (oldest first, as before), then the ones whose geocode failed,
    least recently tried first. Without that order the same listings that
    never geocode came first on every run and filled its per-run limit, and
    the listings behind them were never located."""
    conn = _db.get_conn()
    try:
        _ensure_enrichment_columns(conn)
        _ensure_market_columns(conn)
        rows = conn.execute("""
            SELECT l.id, l.address_raw, l.energy_class, l.district,
                   l.lat, l.lng, l.coords_source, l.market
            FROM listings l
            LEFT JOIN location_scores lc ON l.id = lc.listing_id
            WHERE l.lv_status IN ('PASS', 'UNVERIFIED')
              AND lc.listing_id IS NULL AND l.is_active=1
            ORDER BY l.location_tried_at IS NOT NULL, l.location_tried_at, l.rowid
        """).fetchall()
    finally:
        conn.close()
    return [dict(r) for r in rows]


def mark_location_tried(listing_id: str) -> None:
    """Record that Location IQ could not geocode the listing just now, so the
    next run tries it after every listing not yet tried."""
    conn = _db.get_conn()
    try:
        _ensure_enrichment_columns(conn)
        conn.execute("UPDATE listings SET location_tried_at=? WHERE id=?",
                     (datetime.now(timezone.utc).isoformat(), listing_id))
        conn.commit()
    finally:
        conn.close()
