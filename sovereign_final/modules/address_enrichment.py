"""
modules/address_enrichment.py — wire normalize_address into the pipeline.

Some listings arrive with a messy or partial address_raw but a blank district
(JSON-LD without locality, premium listings, odd slug forms). A blank district
makes engine.financial.get_rent_estimate fall through to the €6.50/m² default
rate, which understates rent for anything in a real city — distorting the
cashflow and deal scores.

This runs the Claude-powered normalize_address() helper (modules/llm_enrichment)
on those listings and writes back a district the rent matcher can resolve.

Degrades gracefully: a no-op returning 0 when no ANTHROPIC_API_KEY is set.
addr_normalized is only set once normalize_address returns (so a definitive
"can't determine" isn't retried), while transient call failures (None) are left
to retry on the next run, bounded by `limit`.
"""

import logging
import sys, os

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from database import get_unnormalized_addresses, update_address
from modules import llm_enrichment
from modules.llm_enrichment import (address_request, ask_json_many, is_enabled,
                                    normalize_address)

log = logging.getLogger(__name__)


def _compose_district(norm: dict) -> str:
    """Build the district string the rent matcher resolves best.

    get_rent_estimate does fuzzy substring matching, so "Suburb, City" lets it
    match either the specific suburb rate or fall back to the city anchor. We
    join district (suburb) + city, de-duplicated and order-preserving, dropping
    blanks — e.g. {district:'Ružinov', city:'Bratislava'} -> 'Ružinov, Bratislava',
    {district:'', city:'Nitra'} -> 'Nitra', {district:'Nitra', city:'Nitra'} -> 'Nitra'.
    """
    seen: list[str] = []
    for part in (norm.get("district"), norm.get("city")):
        part = (part or "").strip()
        if part and part not in seen:
            seen.append(part)
    return ", ".join(seen)


def run_address_enrichment(limit: int = 200, progress_callback=None,
                           market: str | None = None, batch: bool = False) -> int:
    """Resolve blank districts for up to `limit` listings via normalize_address
    — `market`'s only, or every market's (None), each in its own language.
    batch=True (the daily run) asks Claude for all of them in one Message
    Batch at half the price (llm_enrichment.ask_json_many).

    Returns the number of listings for which a non-empty district was resolved.
    """
    if not is_enabled():
        log.info("ℹ️  Address normalization skipped — no ANTHROPIC_API_KEY set.")
        return 0

    pending = (get_unnormalized_addresses(limit) if market is None
               else get_unnormalized_addresses(limit, market=market))
    if not pending:
        log.info("✅ No addresses to normalize.")
        return 0

    log.info(f"🗺️  Normalizing {len(pending)} addresses via Claude...")
    llm_enrichment.reset_errors()
    answered = 0
    batched = None
    if batch:
        asks = [address_request(r["address_raw"], r.get("market") or "sk") for r in pending]
        got = iter(ask_json_many([a for a in asks if a]))
        batched = [next(got) if a else None for a in asks]
    fixed = 0
    for i, row in enumerate(pending, 1):
        if progress_callback:
            progress_callback(i, len(pending))

        row_market = row.get("market") or "sk"
        if batched is not None:
            norm = batched[i - 1]
        else:
            norm = (normalize_address(row["address_raw"]) if row_market == "sk"
                    else normalize_address(row["address_raw"], market=row_market))
        if norm is None:
            # Transient failure — leave addr_normalized=0 to retry; `limit` caps cost.
            if batched is None and llm_enrichment.outage():
                log.warning(f"  ⚠️ stopped after {i} of {len(pending)}: {llm_enrichment.outage()}")
                break
            continue
        answered += 1

        district = _compose_district(norm)
        try:
            update_address(row["id"], district, (norm.get("city") or "").strip())
            if district:
                fixed += 1
        except Exception as ex:
            log.warning(f"  ⚠️ store error for {row['id']}: {ex}")

        if i % 20 == 0 or i == len(pending):
            log.info(f"  progress {i}/{len(pending)} (resolved: {fixed})")

    if batch:
        # The daily run's step shows as failed, not "✅ 0". The dashboard's
        # buttons go on to their next step (scoring) without Claude.
        llm_enrichment.check_answered(len(pending), answered)
    log.info(f"✅ Address normalization done. {fixed} districts resolved.")
    return fixed


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    from database import init_db
    init_db()
    run_address_enrichment()
