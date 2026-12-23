"""
repair_prices.py — re-read listings whose stored price looks like it came from
a different listing, using the current extraction.

Until recently the scrapers took the largest € figure on a detail page as the
sale price. Every nehnutelnosti page also renders a promoted-listings strip, so
that figure was often a neighbouring property's: €1,250,000 ended up on seven
unrelated flats, €1,399,000 on three of 200, 188 and 114 m². The extraction now
reads the listing's own price heading instead — but only for listings it reads
again, and a row with a price and a size already looks complete to
get_fresh_detail_urls(), so the wrong values sit there untouched.

This opens each suspect listing's page and settles it:

  new price found   → stored, replacing the wrong one (or confirming a right one)
  listing gone      → deactivated: the page shows a grid of similar listings
                      where the listing was, so there is no price to repair
  no price on page  → cleared, because the stored value came from the guessing
                      that has since been removed; the row goes back to PENDING
                      for the dev-project harvest or a later read to fill

A page that could not be opened settles nothing: the listing keeps its price.

  python3 repair_prices.py [max_listings] [--dry-run] [topreality]

Default max_listings=100. --dry-run reports what it would change and writes
nothing. Reads nehnutelnosti.sk listings; with "topreality", Topreality.sk's,
whose pages gave a neighbour's price in the same way (over plain HTTP, without
a browser).
"""
import contextlib
import logging
import sys
import os
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from database import (  # noqa: E402
    deactivate_listings, get_shared_price_listings, set_listing_price,
)
from scraper.nehnutelnosti import (  # noqa: E402
    SEARCH_PAGE, _open_browser, _scrape_detail_page,
)

SOURCE = "nehnutelnosti"
SOURCES = (SOURCE, "topreality")


def _parse_args(argv) -> tuple[int, bool]:
    dry_run = "--dry-run" in argv
    limit = 100
    for a in argv:
        if a.isdigit():
            limit = int(a)
            break
    return limit, dry_run


def repeated_across_sizes(proposals) -> set:
    """Ids whose proposed price would land on listings of more than one size.

    A read that returns the same price for differently-sized flats has read
    something other than those flats — the exact fault being repaired. Left
    unchecked, the first repair run replaced one shared price with another,
    writing €697,800 onto seven listings of 104 to 178 m², and gave different
    answers on two passes minutes apart because the carousel it was reading
    rotates. So a proposal that repeats is not written.
    """
    sizes_by_price: dict = {}
    for p in proposals:
        if not p["price"]:
            continue
        sizes_by_price.setdefault(p["price"], set()).add(
            round(float(p["size_m2"] or 0), 2)
        )
    repeated = {price for price, sizes in sizes_by_price.items() if len(sizes) > 1}
    return {p["id"] for p in proposals if p["price"] in repeated}


def _read_topreality(session, url: str) -> dict:
    """A Topreality listing's page as _scrape_detail_page gives a
    Nehnutelnosti one: {} when it was not read, {"gone": True} when the site
    says it does not exist."""
    from scraper import topreality
    status, html = topreality._fetch(url, session)
    time.sleep(0.4)
    if status in (404, 410):
        return {"gone": True}
    if status != 200:
        return {}
    listing = topreality._build_listing_from_detail(url, html, "")
    if not listing:
        return {}
    return {"title": listing["title"], "size": listing["size_m2"], "price": listing["price_eur"]}


def _read_proposals(page, suspects, read=None) -> tuple[list, int]:
    """Read every suspect's page first, deciding nothing yet. `read(page,
    url)` reads one; a page it could not read counts as failed."""
    read = read or _scrape_detail_page
    proposals, failed = [], 0
    for i, row in enumerate(suspects, 1):
        try:
            detail = read(page, row["url"])
        except Exception as e:
            print(f"  [{i}/{len(suspects)}] read error: {e}", flush=True)
            failed += 1
            continue
        if not detail:
            # Not opened (network, timeout, a refusal). That is no page
            # without a price, and clearing on it would wipe a good one.
            print(f"  [{i}/{len(suspects)}] not read: {row['url']}", flush=True)
            failed += 1
            continue
        proposals.append({
            "id": row["id"],
            "url": row["url"],
            "title": row["title"] or row["url"],
            "old": float(row["price_eur"] or 0),
            "size_m2": float(row["size_m2"] or 0),
            "price": float(detail.get("price") or 0),
            "gone": bool(detail.get("gone")),
        })
        if i % 20 == 0 or i == len(suspects):
            print(f"  read {i}/{len(suspects)}", flush=True)
    return proposals, failed


def decide(p: dict, rejected: set) -> tuple[str, float | None]:
    """What one read settles: (outcome, price to write, or None for no write).

    A gone listing is checked first. Its page states no price, so without this
    it would fall through to "cleared" — back to PENDING, where it sat until
    the three-week staleness sweep noticed what the page already said.
    """
    if p.get("gone"):
        return "deactivated", None
    if p["price"] and p["id"] in rejected:
        return "rejected", 0
    if p["price"] and abs(p["price"] - p["old"]) < 1:
        return "confirmed", None
    if p["price"]:
        return "corrected", p["price"]
    return "cleared", 0


@contextlib.contextmanager
def _browser_page():
    """A browser page warmed up on the search index."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        browser, page, capture = _open_browser(pw)
        page.remove_listener("response", capture)
        try:
            # Warm up Imperva on the index before hitting detail pages.
            try:
                page.goto(SEARCH_PAGE.format(page=1),
                          wait_until="domcontentloaded", timeout=30000)
                page.wait_for_timeout(2000)
            except Exception as e:
                print(f"Warm-up page failed ({e}) — trying the listings anyway.")
            yield page
        finally:
            browser.close()


def main() -> int:
    limit, dry_run = _parse_args(sys.argv[1:])

    source = next((s for s in SOURCES if s in sys.argv[1:]), SOURCE)
    suspects = get_shared_price_listings(source, limit=limit)
    if not suspects:
        print("No listing shares a price with a differently-sized listing. "
              "Nothing to repair.")
        return 0

    print(f"{len(suspects)} listings share a price with a differently-sized "
          f"listing (limit {limit})"
          f"{'  — DRY RUN, nothing will be written' if dry_run else ''}\n")

    if source == "topreality":
        from scraper import topreality
        proposals, failed = _read_proposals(
            topreality.make_session(topreality.BASE), suspects, _read_topreality)
    else:
        with _browser_page() as page:
            proposals, failed = _read_proposals(page, suspects)

    rejected = repeated_across_sizes(proposals)
    corrected = cleared = confirmed = deactivated = 0

    print()
    for p in proposals:
        per_m2 = f"{p['old'] / p['size_m2']:,.0f}" if p["size_m2"] else "?"
        label = p["title"][:44].replace("\n", " ")

        outcome, write = decide(p, rejected)
        if outcome == "deactivated":
            deactivated += 1
            verdict = "deactivated (listing gone — page shows similar listings)"
            if not dry_run:
                deactivate_listings([p["url"]])
        elif outcome == "rejected":
            cleared += 1
            verdict = (f"REJECTED €{p['price']:,.0f} — that price came back for "
                       f"differently-sized listings too; cleared instead")
        elif outcome == "confirmed":
            confirmed += 1
            verdict = "confirmed"
        elif outcome == "corrected":
            corrected += 1
            verdict = f"corrected → €{p['price']:,.0f}"
        else:
            cleared += 1
            verdict = "cleared (page states no single price)"

        if write is not None and not dry_run:
            set_listing_price(p["id"], write)
        if verdict != "confirmed":
            print(f"  €{p['old']:,.0f} ({per_m2} €/m², {p['size_m2']:g} m²)  "
                  f"{label}\n        → {verdict}", flush=True)

    print(f"\nDone. corrected {corrected}, cleared {cleared}, "
          f"deactivated {deactivated}, confirmed {confirmed}, failed {failed}."
          + ("\n(dry run — nothing was written)" if dry_run else ""))
    if cleared and not dry_run:
        print("Cleared rows are PENDING with no detail_enriched_at stamp, so "
              "the next scrape reads them again.")
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    raise SystemExit(main())
