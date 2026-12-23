"""
scraper/bazos.py — MFC PROPERTY
Scrapes private-seller listings from reality.bazos.sk
"""

import logging
import hashlib, time, re
from datetime import datetime, timezone

from bs4 import BeautifulSoup

import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from config import SCRAPE_DELAY_SEC, SALE_PRICE_MIN_EUR
from database import upsert_listing, init_db
from scraper._http import get, make_session
from scraper.nehnutelnosti import (
    _deactivate_non_apartments as _deactivate_no_flats, _extract_location_from_text,
)
from scraper.rentals import _names_a_place, _same_part_named_city
from scraper.textparse import (
    bazos_title_link, is_excluded_listing, is_off_market, rooms_from_title,
)

log = logging.getLogger(__name__)

BASE         = "https://reality.bazos.sk"
CATEGORY     = "/predam/byt/"
# Bazos paginates with an offset number appended to the path: /predam/byt/20/
PAGE_URL     = BASE + CATEGORY + "{offset}/"
# No query-string fallback (?hledat=…&cenaod=…): Bazoš's robots.txt disallows
# those search URLs for every crawler, so only the path-based pages are read.
PAGE_SIZE    = 20

# Plausible apartment sale prices — anything outside this range is treated as
# a deposit, monthly rent, or fee rather than a real sale price. The floor is
# a setting (config.SALE_PRICE_MIN_EUR); the per-region check comes after.
_PRICE_MIN = SALE_PRICE_MIN_EUR
_PRICE_MAX = 10_000_000


def _is_plausible_price(v: float) -> bool:
    return _PRICE_MIN <= v <= _PRICE_MAX


def _price(text: str) -> float:
    if not text:
        return 0.0
    has_currency = False
    candidates: list[float] = []
    # Match prices with a € or EUR suffix and either grouped digits or 4–8 plain digits.
    # Never starting at the 2 of "m2": "70 m2 139 000 €" is not 2 139 000 €.
    for m in re.finditer(r"(?<!\d)(?<!m)(\d{1,3}(?:[\s\xa0  ]\d{3})+|\d{4,8})\s*(?:€|EUR)", text, re.I):
        has_currency = True
        try:
            v = float(re.sub(r"[\s\xa0  ]", "", m.group(1)))
            if _is_plausible_price(v):
                candidates.append(v)
        except ValueError:
            pass
    if candidates:
        return max(candidates)
    # If currency markers were present but none plausible (e.g. only deposits
    # and fees), don't fall through to bare-digit strip — that would
    # concatenate the digits of all rejected matches into one bogus number.
    if has_currency:
        return 0.0
    # Fallback: bare digits (no currency symbol) — only accept if plausible.
    digits = re.sub(r"[^\d]", "", text)
    if digits:
        try:
            v = float(digits)
            if _is_plausible_price(v):
                return v
        except ValueError:
            pass
    return 0.0


def _size(text: str) -> float:
    """Apartment area from free card text. Bounded to a plausible flat size so
    a stated balcony/loggia area is not mistaken for the flat itself."""
    from scraper.textparse import area_from_text
    return area_from_text(text)


def _district(text: str) -> str:
    parts = [p.strip() for p in (text or "").split(",")]
    return parts[-1] if parts else ""


_POSTCODE_RE = re.compile(r"(?<!\d)\d{3}\s?\d{2}(?!\d)")


def _location(place: str, title: str, card_text: str) -> str:
    """Where a card's flat is.

    The portal's own location field decides the town, as for a rental
    (rentals.build_rental): the title and the text only refine it to a part of
    that same city ("Bratislava" + "v Rači"). Another town they name —
    "Bratislava 25 min", a seller called Martin — is not where the flat is. A
    field naming a place the matcher does not know (a village) is stored as
    it stands, without its postcode: the engine finds a municipality's kraj.
    The ad's words place the flat only when the field names nothing."""
    own = _extract_location_from_text(place)
    if own:
        for text in (title, card_text):
            found = _extract_location_from_text(f"{place} {text}")
            if (found.endswith(", " + own)
                    or _same_part_named_city(place, own, found, title)):
                return found
        return own
    if not _names_a_place(place):
        return _extract_location_from_text(card_text)
    from engine.regional_prices import kraj_for_district
    name = _POSTCODE_RE.sub("", place).strip(" ,-")
    if kraj_for_district(name):
        return name
    # Neither a town nor a municipality ("Slovensko", a street): the title may
    # name the town.
    return _extract_location_from_text(title) or name


def check_reachable() -> tuple[int, str]:
    try:
        r = get(BASE + CATEGORY, timeout=10)
        return r.status_code, r.text[:300].strip().replace("\n", " ")
    except Exception as e:
        return 0, str(e)


def _build_listing_from_card(card, link) -> dict | None:
    """Build a listing record from a known card element + the listing link inside it."""
    href = link.get("href", "")
    if not href.startswith("http"):
        href = BASE + "/" + href.lstrip("/")
    if "/inzerat/" not in href:
        return None

    card_text = card.get_text(" ", strip=True)
    title = link.get_text(strip=True) or card_text[:80]
    # The /predam/byt/ category still carries rentals, houses, garages and
    # shares of a flat ("Predám 1/2 bytu") — dropped here as the other Slovak
    # scrapers drop them.
    if is_excluded_listing(title, href):
        return None

    # Price — bazos uses div.inzeratycena. _price() validates the value falls
    # within a plausible apartment sale-price range, rejecting deposits/fees.
    price = 0.0
    price_tag = card.select_one("div.inzeratycena, .cena, [class*='cena']")
    if price_tag:
        price = _price(price_tag.get_text())
    if not price:
        price = _price(card_text)

    # Size — search the card description text for m² patterns
    size = _size(card_text) or _size(title)

    # Location — bazos uses div.inzeratylok
    loc = card.select_one("div.inzeratylok, .lokalita, [class*='lokalita'], [class*='mesto']")
    addr = loc.get_text(" ", strip=True) if loc else ""
    matched = _location(addr, title, card_text)

    # Image
    img_tag = card.select_one("img[src]")
    img = img_tag.get("src", "") if img_tag else ""
    if img and not img.startswith("http"):
        img = "https:" + img if img.startswith("//") else BASE + img

    uid = hashlib.md5(href.encode(), usedforsecurity=False).hexdigest()
    now = datetime.now(timezone.utc).isoformat()
    return {
        "id": uid, "source": "bazos", "url": href, "url_hash": uid,
        "title": title[:200], "description": card_text[:500],
        "price_eur": price, "size_m2": size,
        "rooms": rooms_from_title(title) or rooms_from_title(card_text),
        "floor": None, "year_built": None,
        "energy_class": "UNKNOWN",
        "address_raw": matched or addr or title,
        "district": matched or _district(addr),
        "city": "",
        "primary_image_url": img, "image_urls": img,
        "classification": "PENDING", "lv_status": "PENDING",
        "scraped_at": now, "last_seen_at": now,
    }


def _build_listing_from_link(link) -> dict | None:
    """Fallback: walk up from a stray /inzerat/ link to find a card-like ancestor."""
    card = link.parent
    for _ in range(6):
        if card is None:
            return None
        cls = " ".join(card.get("class") or [])
        if "inzeratyflex" in cls or ("inzerat" in cls and card.name == "div"):
            break
        card = card.parent
    return _build_listing_from_card(card, link) if card else None


class _Page(list):
    """The listings kept from one search page. `cards` counts the ads it held,
    kept or not, and `off_market` the addresses of the sold, reserved and
    wanted ones."""

    def __init__(self):
        super().__init__()
        self.cards = 0
        self.off_market: list[str] = []


def scrape_page(offset: int, session=None) -> _Page | None:
    """One search page's listings, or None when the page could not be read —
    which is not the same as an empty page, the end of the results."""
    # The path-based listing pages only: robots.txt allows these.
    url = PAGE_URL.format(offset=offset) if offset else BASE + CATEGORY
    try:
        r = get(url, session=session, timeout=20)
    except Exception as e:
        log.warning(f"    ⚠️ Offset {offset} ({url}): {e}")
        return None
    if r.status_code != 200:
        log.warning(f"    ⚠️ Offset {offset}: HTTP {r.status_code}")
        return None

    soup = BeautifulSoup(r.text, "html.parser")
    results = _Page()

    def add(link, build, *args):
        href = link.get("href", "")
        try:
            rec = build(*args)
            if rec:
                results.append(rec)
            elif "/inzerat/" in href and is_off_market(link.get_text(strip=True), href):
                results.off_market.append(href)
        except Exception as e:
            log.warning(f"    ⚠️ Card error: {e}")

    # Primary: real card class is "inzeraty inzeratyflex" (confirmed from live DOM)
    cards = (
        soup.select("div.inzeratyflex")
        or soup.select("div.inzeraty.inzeratyflex")
        or soup.select("div[class*='inzeratyflex']")
    )
    if cards:
        results.cards = len(cards)
        for card in cards:
            link = bazos_title_link(card)
            if link:
                add(link, _build_listing_from_card, card, link)
    else:
        # Fallback: collect all /inzerat/ links (avoids missing listings)
        links = {}
        for link in soup.select("a[href*='/inzerat/']"):
            links.setdefault(link.get("href", ""), link)
        results.cards = len(links)
        for link in links.values():
            add(link, _build_listing_from_link, link)
    return results


_AD_NUMBER_RE = re.compile(r"/inzerat/(\d+)/")


def _rows_of_ad(conn, url: str) -> list:
    """Every stored row of the ad at `url`, the oldest first. Bazoš knows an ad
    by its number; the rest of the address is its title, which changes when
    the seller edits it."""
    m = _AD_NUMBER_RE.search(url or "")
    if not m:
        return []
    return conn.execute(
        "SELECT id, url FROM listings WHERE source='bazos' AND url LIKE ? "
        "ORDER BY scraped_at, id", (f"%/inzerat/{m.group(1)}/%",)).fetchall()


def _keep_one_row(url: str) -> None:
    """Point the ad's oldest row — the one with its price history, the owner's
    notes and the deal stage — at the address the ad has now, so upsert_listing
    updates it instead of adding a second flat. A newer row an earlier version
    added for the same ad is deactivated, not deleted: it keeps what was
    entered on it, and takes the old address (addresses are unique)."""
    from database import get_conn
    conn = get_conn()
    try:
        rows = _rows_of_ad(conn, url)
        if not rows or (len(rows) == 1 and rows[0][1] == url):
            return
        keep_id, old_url = rows[0][0], rows[0][1]
        if old_url != url:
            holder = next((r[0] for r in rows[1:] if r[1] == url), None)
            if holder:
                conn.execute("UPDATE listings SET url=? WHERE id=?", (f"{url}#{holder}", holder))
            conn.execute("UPDATE listings SET url=? WHERE id=?", (url, keep_id))
            if holder:
                conn.execute("UPDATE listings SET url=? WHERE id=?", (old_url, holder))
        for r in rows[1:]:
            conn.execute("UPDATE listings SET is_active=0 WHERE id=?", (r[0],))
        conn.commit()
    finally:
        conn.close()


def _deactivate_ads(hrefs) -> int:
    """Deactivate the stored rows of ads now sold, reserved or wanted. The ad's
    title changed, so its address did too: they are found by number."""
    if not hrefs:
        return 0
    from database import get_conn
    conn = get_conn()
    try:
        n = sum(conn.execute("UPDATE listings SET is_active=0 WHERE id=? AND is_active=1",
                             (r[0],)).rowcount
                for href in hrefs for r in _rows_of_ad(conn, href))
        conn.commit()
    finally:
        conn.close()
    if n:
        log.info(f"  ↳ {n} bazos ads now sold, reserved or not for sale")
    return n


def _deactivate_non_apartments() -> int:
    """Deactivate stored rows whose title names no flat for sale."""
    return _deactivate_no_flats("bazos")


def _backfill_blank_districts() -> int:
    """Re-extract district from address_raw/description for existing rows that
    have a blank district. Older scraper versions stored postcodes or empty
    strings; the location helper finds the real city/suburb name."""
    from database import get_conn, fill_blank_district
    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT id, address_raw, description, title FROM listings "
            "WHERE source='bazos' AND (district IS NULL OR district='')"
        ).fetchall()
        updated = 0
        for row_id, addr, desc, title in rows:
            for text in (addr, desc, title):
                matched = _extract_location_from_text(text or "")
                if matched:
                    if fill_blank_district(conn, row_id, matched):
                        updated += 1
                    break
        conn.commit()
    finally:
        conn.close()
    if updated:
        log.info(f"  ↳ backfilled district on {updated} bazos rows from card text")
    return updated


def _zero_bogus_prices() -> int:
    """Reset prices below the plausible-apartment threshold (deposits, monthly
    rents, fees) on existing bazos rows so they re-classify as PENDING."""
    from database import get_conn
    conn = get_conn()
    try:
        n = conn.execute(
            "UPDATE listings SET price_eur=0, classification='PENDING' "
            "WHERE source='bazos' AND price_eur > 0 AND price_eur < ?",
            (_PRICE_MIN,),
        ).rowcount
        conn.commit()
    finally:
        conn.close()
    if n:
        log.info(f"  ↳ zeroed {n} bazos listings with bogus prices (< €{_PRICE_MIN:,})")
    return n


# With this many pages in a row unread, each asked for twice, the connection
# or the site is down, and the remaining pages would only wait out timeouts.
_MAX_FAILED_IN_A_ROW = 3


def run(max_pages: int = 10) -> int:
    status, snippet = check_reachable()
    if status != 200:
        raise RuntimeError(
            f"Bazos blocked or unreachable: HTTP {status} — {snippet[:120]}"
        )

    log.info(f"🔍 Bazos.sk ({max_pages} pages)...")
    session = make_session(warmup_url=BASE)
    total = asked = failed = in_a_row = 0
    for p in range(max_pages):
        offset = p * PAGE_SIZE
        asked += 1
        listings = scrape_page(offset, session=session)
        if listings is None:
            time.sleep(SCRAPE_DELAY_SEC)
            listings = scrape_page(offset, session=session)
        if listings is None:
            # One page that times out is not the end of the results.
            failed += 1
            in_a_row += 1
            if in_a_row >= _MAX_FAILED_IN_A_ROW:
                break
            continue
        in_a_row = 0
        for l in listings:
            try:
                _keep_one_row(l["url"])
                upsert_listing(l)
                total += 1
            except Exception as e:
                log.warning(f"    DB error: {e}")
        _deactivate_ads(listings.off_market)
        log.info(f"  Page {p+1} (offset={offset}): {len(listings)} found")
        if not listings.cards and p > 0:
            break  # a page that loaded without ads: the end of the results
        time.sleep(SCRAPE_DELAY_SEC)
    if failed:
        log.warning(f"  ⚠️ Bazos: {failed} of {asked} pages could not be read")

    if total == 0 and failed == asked:
        raise RuntimeError("Bazos: no page could be read (timeouts or refusals); "
                           "the scraper itself is probably fine.")
    if total == 0:
        raise RuntimeError(
            "Bazos responded but 0 listings found — "
            "URL or selectors may have changed."
        )
    _deactivate_non_apartments()
    _zero_bogus_prices()
    _backfill_blank_districts()
    from engine.regional_prices import (
        zero_below_regional_floor, zero_above_regional_ceiling,
    )
    zero_below_regional_floor("bazos")
    zero_above_regional_ceiling("bazos")
    log.info(f"✅ Bazos done. {total} upserted.")
    return total


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    init_db()
    run(max_pages=3)
