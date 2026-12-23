"""
scraper/topreality.py — MFC PROPERTY
Scrapes for-sale apartment listings from topreality.sk.

topreality.sk is a traditional server-rendered Slovak real-estate site.
First attempts via HTTP (with ScraperAPI proxy if configured), falls back
to Playwright if HTTP returns nothing or hits a WAF.

  python3 -m scraper.topreality          # direct run, 3 pages
"""

import logging
import hashlib, time, re, json, unicodedata
from urllib.parse import urljoin, urlparse
from datetime import datetime, timezone

from bs4 import BeautifulSoup

import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from config import SCRAPE_DELAY_SEC, DETAIL_REFRESH_DAYS, SALE_PRICE_MIN_EUR
from database import (
    upsert_listing, init_db, get_fresh_detail_urls, mark_details_enriched,
    touch_listings,
)
from scraper._http import get, make_session
from scraper.nehnutelnosti import (
    _MULTI_PRICE_PAGE_THRESHOLD, _detail_district, _extract_location_from_text,
    _location_on_page, _name_villages, deactivate_excluded,
)
from scraper.textparse import (
    PRICE_ON_REQUEST, area_from_page, is_excluded_listing, is_other_price,
    rooms_from_title, strip_diacritics,
)
from engine.regional_prices import pick_sale_price as _pick_sale_price
from scraper.geo import pin_from_ld, pin_from_meta

log = logging.getLogger(__name__)

BASE = "https://www.topreality.sk"

# Search URL — confirmed working format from debug_topreality.py output.
# (Older candidates kept as a fallback list in case the URL scheme changes.)
SEARCH_URL_CANDIDATES = [
    BASE + "/vyhladavanie/byty/predaj?page={page}",
    BASE + "/vyhladavanie-byty-predaj/strana-{page}.html",
    BASE + "/byty-predaj.html?strana={page}",
    BASE + "/inzercia.html?type=ponuka&action=predaj&category=byty&strana={page}",
]

# topreality.sk uses {slug}-r{6-8 digit ID}.html for every listing page,
# regardless of property type. We then filter by URL keywords to keep
# only apartments-for-sale.
DETAIL_HREF_PATTERNS = [
    re.compile(r"-r\d{6,8}\.html(?:$|[?#])"),
]

ENERGY_VALID = {"A0", "A1", "A", "B", "C", "D", "E", "F", "G"}


# ── Field extraction helpers (mostly cribbed from nehnutelnosti.py) ───────────
# Plausible apartment sale price range. Numbers below the floor are almost
# always deposits / monthly fees / per-m² rates, not the actual sale price.
# The floor is a setting (config.SALE_PRICE_MIN_EUR); the per-region check
# comes after.
_PRICE_MIN = SALE_PRICE_MIN_EUR
_PRICE_MAX = 10_000_000


def _is_plausible_price(v: float) -> bool:
    return _PRICE_MIN <= v <= _PRICE_MAX


def _price_from_text(t: str, size_m2: float = 0.0, district: str = "") -> float:
    """Extract the apartment sale price from rendered text.

    The page carries other € amounts (deposit, monthly fee, parking spot,
    per-m² rate), all smaller than the sale price — so of the plausible
    candidates we want the largest.

    But it also renders *other listings* (recommendations, the agency's own
    portfolio), whose prices can be far larger. Taking the largest outright
    attached one agency's €1,250,000 property to seven of its unrelated flats.
    So when the listing's size is known, candidates implying an absurd €/m²
    for the region are dropped first; the largest of what survives is the
    sale price. With no size there is nothing to check against. Three or more
    distinct prices are several properties', and none of them is ours to pick
    (as in nehnutelnosti._fallback_price).
    """
    if not t:
        return 0.0
    candidates: list[float] = []
    # Never starting at the 2 of "m2": "70 m2 139 000 €" is not 2 139 000 €.
    for m in re.finditer(r"(?<!\d)(?<!m)(\d{1,3}(?:[\s\xa0  ]\d{3})+|\d{4,8})\s*€", t):
        try:
            v = float(re.sub(r"[\s\xa0  ]", "", m.group(1)))
            if _is_plausible_price(v) and not is_other_price(t, m.start(), v):
                candidates.append(v)
        except ValueError:
            pass
    if len(set(candidates)) >= _MULTI_PRICE_PAGE_THRESHOLD:
        return 0.0
    return _pick_sale_price(candidates, size_m2, district)


# The page's own "Cena" label and what follows it, on folded text: a price, or
# the words that stand in for one.
_PRICE_LABEL_RE = re.compile(
    r"(?<![^\W\d_])cena(?:\s+(?:nehnutelnosti|bytu|predaja|spolu|celkom|je|s\s+dph))*\s*:?\s*"
    r"(?:(?P<price>\d{1,3}(?:[\s\xa0]\d{3})+|\d{4,8})\s*€|(?P<request>" + PRICE_ON_REQUEST + r"))")
# Where other listings start.
_OTHER_LISTINGS_RE = re.compile(
    r"(?:podobne|dalsie|odporucane|suvisiace|ine)\s+(?:ponuky|nehnutelnosti|inzeraty|byty)"
    r"|mohlo by vas zaujimat")
# A menu may name that section too; it stands at the top of the page.
_MENU_CHARS = 1500


def _own_price(text: str, size_m2: float = 0.0, district: str = "") -> float:
    """The listing's own asking price on its page, or 0.0 when it states none.

    What the page's "Cena" label says decides; without one, what
    _price_from_text finds. Both read only up to where the similar offers
    start: a dearer flat there used to give the listing its price, and a
    "Cena dohodou" one got a neighbour's."""
    text = unicodedata.normalize("NFC", text or "")
    folded = strip_diacritics(text.lower())
    end, menu = len(folded), 0
    for m in _OTHER_LISTINGS_RE.finditer(folded):
        if _PRICE_LABEL_RE.search(folded, 0, m.start()) or "€" in folded[:m.start()]:
            end = m.start()
            break
        if m.start() >= _MENU_CHARS:
            return 0.0                   # only other listings' prices follow
        menu = m.end()
    for m in _PRICE_LABEL_RE.finditer(folded, menu, end):
        if m.group("request"):
            return 0.0
        v = float(re.sub(r"[\s\xa0]", "", m.group("price")))
        if _is_plausible_price(v) and not is_other_price(folded, m.start(), v):
            return v
    return _price_from_text(text[:end], size_m2=size_m2, district=district)


def _size_from_text(t: str) -> float:
    return area_from_page(t)


def _energy_from_text(t: str) -> str:
    if not t:
        return "UNKNOWN"
    m = re.search(r"energetick[aá]\s+(?:trieda|certifik\w*)[^A-Z]{0,30}\b([A-G][01]?)\b",
                  t, re.I)
    if m:
        cls = m.group(1).upper()
        if cls in ENERGY_VALID:
            return cls
    return "UNKNOWN"


# ── Card / detail-page parsers ────────────────────────────────────────────────
def _extract_listing_links(html: str) -> list[str]:
    """Pull all detail-page hrefs from a search results page."""
    soup = BeautifulSoup(html, "lxml")

    # topreality renders relative hrefs like "./foo-r12345.html". A <base href>
    # tag in the page (or just the site root) tells us how to resolve them.
    base_tag = soup.find("base")
    base_href = base_tag.get("href") if base_tag and base_tag.get("href") else BASE + "/"

    found: set[str] = set()
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if not href or href.startswith(("#", "javascript:", "mailto:")):
            continue
        full = urljoin(base_href, href)
        if "topreality.sk" not in full:
            continue
        path = urlparse(full).path
        if not any(p.search(path) for p in DETAIL_HREF_PATTERNS):
            continue
        if is_excluded_listing(path):
            continue
        # Strip query/fragment so the same listing isn't seen twice
        clean = full.split("#")[0].split("?")[0]
        found.add(clean)
    return sorted(found)


def _build_listing_from_detail(url: str, html: str, now: str) -> dict | None:
    """Parse one detail-page HTML into our DB schema."""
    soup = BeautifulSoup(html, "lxml")
    body_text = soup.get_text(" ", strip=True)

    # Title — prefer og:title / page <title>
    title = ""
    og = soup.find("meta", attrs={"property": "og:title"})
    if og and og.get("content"):
        title = og["content"].strip()
    if not title and soup.title:
        title = re.sub(r"\s*[\|\-]\s*topreality.*$", "", soup.title.text, flags=re.I).strip()

    # JSON-LD
    ld_data: dict = {}
    for tag in soup.find_all("script", attrs={"type": "application/ld+json"}):
        try:
            blob = json.loads(tag.string or "")
        except Exception:
            continue
        for b in (blob if isinstance(blob, list) else [blob]):
            if not isinstance(b, dict):
                continue
            t = b.get("@type", "")
            if isinstance(t, list):
                t = t[0] if t else ""
            if t not in ("Product", "Apartment", "House", "Residence",
                         "RealEstateListing", "Place", "Accommodation"):
                continue
            if not title and b.get("name"):
                title = str(b["name"])
            if b.get("description") and not ld_data.get("description"):
                ld_data["description"] = str(b["description"])
            offers = b.get("offers")
            if isinstance(offers, list) and offers:
                offers = offers[0]
            if isinstance(offers, dict):
                # Never lowPrice: a project's cheapest unit ("od €119,000"),
                # not this flat's price (as in nehnutelnosti._merge_ld).
                p = offers.get("price")
                if p and not ld_data.get("price"):
                    try:
                        v = float(p)
                        if _is_plausible_price(v):
                            ld_data["price"] = v
                    except (TypeError, ValueError):
                        pass
            addr = b.get("address")
            if isinstance(addr, dict):
                parts = [addr.get(k, "") for k in
                         ("streetAddress", "addressLocality", "addressRegion")]
                joined = ", ".join(p for p in parts if p)
                if joined:
                    ld_data["address"] = joined
            elif isinstance(addr, str):
                ld_data["address"] = addr
            fs = b.get("floorSize")
            if isinstance(fs, dict) and fs.get("value"):
                try:
                    ld_data["size"] = float(fs["value"])
                except (TypeError, ValueError):
                    pass
            if not ld_data.get("pin"):
                ld_data["pin"] = pin_from_ld(b)

    # Size and address first: both feed the price sanity check below, which
    # needs a €/m² to judge a candidate against its region.
    size = ld_data.get("size") or _size_from_text(body_text)
    address = ld_data.get("address", "")

    # Description for modules/description_enrichment — JSON-LD first, then the
    # meta description as a (truncated) fallback.
    description = ld_data.get("description", "")
    if not description:
        og_desc = soup.find("meta", attrs={"property": "og:description"}) \
            or soup.find("meta", attrs={"name": "description"})
        if og_desc and og_desc.get("content"):
            description = og_desc["content"]

    # Fallback when JSON-LD has no address (common on topreality detail pages):
    # the listing's own title and description, then the rendered page.
    if not address:
        address = _location_on_page(title, description, body_text)

    # "Petržalka, Bratislava" stays whole, and a JSON-LD address that ends in
    # its region gives the town (see nehnutelnosti._detail_district).
    district = _detail_district(address)
    price = ld_data.get("price") or _own_price(
        body_text, size_m2=size, district=district or address
    )

    # Image
    img = ""
    og_img = soup.find("meta", attrs={"property": "og:image"})
    if og_img and og_img.get("content"):
        img = og_img["content"]

    energy = _energy_from_text(body_text)

    if not (price or size):
        # Listing has no usable data — likely an archived page or category link
        return None

    # The listing's own map pin, which the LV filter finds the building by.
    pin = ld_data.get("pin") or pin_from_meta(html)

    uid = hashlib.md5(url.encode(), usedforsecurity=False).hexdigest()
    return {
        "id": uid, "source": "topreality", "url": url, "url_hash": uid,
        "title": (title or "")[:200], "description": (description or "")[:8000],
        "price_eur": float(price or 0.0), "size_m2": float(size or 0.0),
        "rooms": rooms_from_title(title or ""), "floor": None, "year_built": None,
        "energy_class": energy,
        "address_raw": address,
        "district": district,
        "city": "",
        "primary_image_url": img, "image_urls": img,
        "classification": "PENDING", "lv_status": "PENDING",
        "scraped_at": now, "last_seen_at": now,
        "lat": pin[0] if pin else None, "lng": pin[1] if pin else None,
    }


# ── Page fetchers ─────────────────────────────────────────────────────────────
def _fetch(url: str, sess=None) -> tuple[int, str]:
    try:
        r = get(url, session=sess, timeout=25)
        return r.status_code, r.text
    except Exception:
        return 0, ""


def _fetch_failure(statuses: list[int]) -> str:
    """Why the search pages gave no listings, from the status each fetch got
    (0 = no HTTP response at all: DNS, timeout, proxy or connection error).

    Only a page that loaded, or a 404 on every URL, says the site changed. A
    connection that never answered, or a 403/429/5xx, says nothing about the
    URL scheme — blaming it sends you editing SEARCH_URL_CANDIDATES for what
    is really a network, proxy or blocking problem.

    The first status is the current search URL's. When it got no answer or was
    refused, that is the reason: the outdated candidates after it load a
    generic page whatever is wrong."""
    if statuses and statuses[0] not in (200, 404, 410):
        statuses = statuses[:1]
    if any(s == 200 for s in statuses):
        return ("Topreality: the search pages loaded but held no listings. The site "
                "likely changed its URL scheme or page markup — update "
                "SEARCH_URL_CANDIDATES and DETAIL_HREF_PATTERNS in scraper/topreality.py.")
    if any(s == 0 for s in statuses):
        return ("Topreality: could not reach the site (no response — network, DNS, "
                "timeout or proxy error). Check the connection and SCRAPER_API_KEY, "
                "then retry; the scraper itself is probably fine.")
    if all(s in (404, 410) for s in statuses):
        return ("Topreality: every search URL answered 'not found'. The site likely "
                "changed its URL scheme — update SEARCH_URL_CANDIDATES in "
                "scraper/topreality.py.")
    codes = ", ".join(str(s) for s in sorted(set(statuses)))
    return (f"Topreality: the site (or ScraperAPI) refused the search pages (HTTP {codes}). "
            "It may be blocking requests or be down; retry later — the URL scheme "
            "is probably unchanged.")


def _detect_search_url(sess) -> str:
    """Probe candidates until we find one returning detail-page links.
    Raises RuntimeError saying what went wrong when none does."""
    statuses: list[int] = []
    for i, fmt in enumerate(SEARCH_URL_CANDIDATES):
        url = fmt.format(page=1)
        status, html = _fetch(url, sess)
        if i == 0 and status not in (200, 404, 410):
            # The URL known to work: one dropped connection or 503 must not
            # cost the portal its run.
            time.sleep(SCRAPE_DELAY_SEC)
            again, html = _fetch(url, sess)
            # Two different failures: the first is the one to report.
            status = again if again == 200 else status
        statuses.append(status)
        if status == 200 and len(html) > 5000:
            links = _extract_listing_links(html)
            if links:
                log.info(f"  ✓ search URL works: {fmt} ({len(links)} links page 1)")
                return fmt
            log.info(f"  · {fmt} → 200 but 0 links")
        else:
            log.warning(f"  · {fmt} → {'no response' if status == 0 else f'HTTP {status}'}, "
                        f"len={len(html)}")
    raise RuntimeError(_fetch_failure(statuses))


def _deactivate_category_pages() -> int:
    """Older scraper versions saved category-filter pages (URLs ending in
    -k{ID}.html like 1-izbovy-byt-k102.html) as if they were listings. Real
    listing URLs end in -r{6-8 digit ID}.html (DETAIL_HREF_PATTERNS). Mark any
    active topreality row whose URL doesn't match the listing pattern as
    inactive — they have no price/size/district and just inflate counts."""
    from database import get_conn
    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT id, url FROM listings WHERE source='topreality' AND is_active=1"
        ).fetchall()
        stale = [
            rid for rid, url in rows
            if not any(p.search(url or "") for p in DETAIL_HREF_PATTERNS)
        ]
        if stale:
            ph = ",".join("?" * len(stale))
            conn.execute(
                f"UPDATE listings SET is_active=0, classification='WHITE' "
                f"WHERE id IN ({ph})",
                stale,
            )
            conn.commit()
    finally:
        conn.close()
    if stale:
        log.info(f"  ↳ deactivated {len(stale)} topreality category-page rows "
                 f"(URL not a -r{{ID}}.html detail page)")
    return len(stale)


def _backfill_blank_districts() -> int:
    """Re-extract district for existing topreality rows with blank district by
    scanning the title / address_raw for a known city or suburb name. The
    location helper requires Slovak diacritics, so the URL slug (ASCII) won't
    match — title and og:title address_raw normally retain the diacritics."""
    _name_villages("topreality")
    from database import get_conn, fill_blank_district
    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT id, title, address_raw FROM listings "
            "WHERE source='topreality' AND (district IS NULL OR district='')"
        ).fetchall()
        updated = 0
        for row_id, title, addr in rows:
            for text in (addr, title):
                matched = _extract_location_from_text(text or "")
                if matched:
                    if fill_blank_district(conn, row_id, matched):
                        updated += 1
                    break
        conn.commit()
    finally:
        conn.close()
    if updated:
        log.info(f"  ↳ backfilled district on {updated} topreality rows")
    return updated


def _deactivate_non_apartments() -> int:
    """Mark topreality listings as inactive when the title or URL reveals a
    non-apartment (building plot, house, garage, etc.).

    URL-level filtering catches most cases at scrape time, but rows already in
    the DB from earlier runs need this cleanup pass. Also zero the price and
    set classification='WHITE' so they drop out of the GREEN/YELLOW lists.

    The match runs in Python through is_excluded_listing rather than as SQL
    LIKE clauses built from EXCLUDE_KEYWORDS: the keywords are mostly ASCII
    while titles keep their diacritics ("Predaj garáže"), and SQLite's LOWER()
    only folds ASCII, so LIKE '%garaz%' never matched those titles.
    """
    from database import get_conn
    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT id, title, url FROM listings "
            "WHERE source='topreality' AND is_active=1"
        ).fetchall()
        n = deactivate_excluded(conn, rows)
        conn.commit()
    finally:
        conn.close()
    if n:
        log.info(f"  ↳ deactivated {n} non-apartment topreality listings (title/url match)")
    return n


def _zero_bogus_prices() -> int:
    """Zero out bogus prices that an older extractor may have stored.

    Listings with price_eur below _PRICE_MIN are deposits / monthly fees /
    per-m² rates rather than the actual sale price. Setting price_eur=0
    sends them back to PENDING so they're not classified GREEN on bad data.
    """
    from database import get_conn
    conn = get_conn()
    try:
        n = conn.execute(
            "UPDATE listings SET price_eur=0, classification='PENDING' "
            "WHERE source='topreality' AND price_eur > 0 AND price_eur < ?",
            (_PRICE_MIN,),
        ).rowcount
        conn.commit()
    finally:
        conn.close()
    if n:
        log.info(f"  ↳ zeroed {n} topreality listings with bogus prices "
                 f"(< €{_PRICE_MIN:,})")
    return n


def check_reachable() -> tuple[int, str]:
    try:
        r = get(BASE, timeout=10)
        return r.status_code, r.text[:200].strip().replace("\n", " ")
    except Exception as e:
        return 0, str(e)


def run(max_pages: int = 5) -> int:
    log.info(f"🔍 Topreality.sk ({max_pages} pages)...")
    sess = make_session(BASE)

    fmt = _detect_search_url(sess)   # raises, with the reason, if nothing works

    # Listings we already hold complete, recent data for. Their detail page is
    # not re-fetched; last_seen_at is touched instead so the staleness sweep
    # doesn't retire a listing that is still live on the site.
    fresh_urls = get_fresh_detail_urls("topreality", max_age_days=DETAIL_REFRESH_DAYS)
    if fresh_urls:
        log.info(f"  {len(fresh_urls)} listings already scraped in the last "
                 f"{DETAIL_REFRESH_DAYS} days — their detail pages will be skipped")

    seen_urls: set[str] = set()
    total = 0
    touched = 0
    page_statuses: list[int] = []
    detail_statuses: list[int] = []
    for p in range(1, max_pages + 1):
        url = fmt.format(page=p)
        status, html = _fetch(url, sess)
        page_statuses.append(status)
        if status != 200:
            log.warning(f"  Page {p}: {'no response' if status == 0 else f'HTTP {status}'}, "
                        f"skipping")
            continue
        links = _extract_listing_links(html)
        new_links = [u for u in links if u not in seen_urls]
        seen_urls.update(new_links)
        log.info(f"  Page {p}: {len(links)} links ({len(new_links)} new)")

        skip_links = [u for u in new_links if u in fresh_urls]
        fetch_links = [u for u in new_links if u not in fresh_urls]
        if skip_links:
            touched += touch_listings(skip_links)
            log.info(f"  Page {p}: skipped {len(skip_links)} already-scraped detail pages")

        page_count = 0
        now = datetime.now(timezone.utc).isoformat()
        enriched_ids: list[str] = []
        for detail_url in fetch_links:
            d_status, d_html = _fetch(detail_url, sess)
            detail_statuses.append(d_status)
            if d_status != 200:
                continue
            listing = _build_listing_from_detail(detail_url, d_html, now)
            if listing:
                try:
                    upsert_listing(listing)
                    enriched_ids.append(listing["id"])
                    total += 1
                    page_count += 1
                except Exception as e:
                    log.warning(f"    DB error: {e}")
            time.sleep(0.4)
        # Stamp after the upserts, so a row always exists to stamp.
        mark_details_enriched(enriched_ids)
        log.info(f"  Page {p}: upserted {page_count}")
        time.sleep(SCRAPE_DELAY_SEC)

    if total == 0 and touched == 0:
        if page_statuses and 200 not in page_statuses:
            # No page was ever read, so the link patterns were never tested.
            raise RuntimeError(_fetch_failure(page_statuses))
        if detail_statuses and 200 not in detail_statuses:
            # The links were found, so the patterns work.
            codes = ", ".join("no response" if s == 0 else f"HTTP {s}"
                              for s in sorted(set(detail_statuses)))
            raise RuntimeError(
                f"Topreality: found {len(detail_statuses)} listings, but none of their "
                f"pages could be read ({codes}). The site may be blocking requests or "
                "be down; retry later — the scraper itself is probably fine.")
        raise RuntimeError(
            "Topreality: 0 listings parsed. Check DETAIL_HREF_PATTERNS in "
            "scraper/topreality.py — the link patterns may need updating."
        )
    _deactivate_non_apartments()
    _deactivate_category_pages()
    _zero_bogus_prices()
    _backfill_blank_districts()
    from engine.regional_prices import (
        zero_below_regional_floor, zero_above_regional_ceiling,
    )
    zero_below_regional_floor("topreality")
    zero_above_regional_ceiling("topreality")
    log.info(f"✅ Topreality done. {total} upserted.")
    return total


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    init_db()
    run(max_pages=3)
