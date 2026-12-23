"""
scraper/nehnutelnosti.py — MFC PROPERTY
Scrapes for-sale listings from nehnutelnosti.sk.

nehnutelnosti.sk uses Imperva WAF + Next.js App Router (RSC streaming).
The only working approach is Playwright (real Chromium), which:
  1. Intercepts XHR responses from any JSON API endpoint
  2. Falls back to DOM extraction via a[href*='/detail/'] links
  3. Enriches DOM-extracted links with data from RSC chunks in the page

Install once:  pip install playwright && playwright install chromium
"""

import functools
import logging
import hashlib, time, re, json
from datetime import datetime, timezone

import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from config import SCRAPE_DELAY_SEC, DETAIL_REFRESH_DAYS, SALE_PRICE_MIN_EUR
from database import (
    upsert_listing, init_db, get_fresh_detail_urls, mark_details_enriched,
    touch_listings, deactivate_listings,
)
from scraper.textparse import (
    area_from_page, area_from_text, is_excluded_listing, is_non_apartment, is_off_market,
    is_other_price, is_price_on_request, says_price_on_request,
)
from scraper.geo import pin_from_item, pin_from_ld, pin_from_meta
from scraper.slovak_cases import locative_words

log = logging.getLogger(__name__)

BASE        = "https://www.nehnutelnosti.sk"
SEARCH_PAGE = BASE + "/vysledky/byty/slovensko/predaj?page={page}"

ENERGY_VALID = {"A0", "A1", "A", "B", "C", "D", "E", "F", "G"}

# URL patterns that signal a listing API response worth capturing
API_SIGNALS = ("/api/v2", "/api/v1", "advertisement", "listing", "advert", "search")


def _check_playwright() -> bool:
    try:
        from playwright.sync_api import sync_playwright  # noqa
        return True
    except ImportError:
        return False


# Plausible apartment sale prices — anything outside this range is treated as
# a deposit, monthly rent, "od €X" starting price, or per-m² figure rather
# than a real sale price. The floor is a setting (config.SALE_PRICE_MIN_EUR);
# the per-region check comes after.
_PRICE_MIN = SALE_PRICE_MIN_EUR
_PRICE_MAX = 10_000_000

# Prices as rendered: "342 000 €", with any of the space characters the site
# uses as a thousands separator. Never starting at the 2 of "m2": "70 m2 139
# 000 €" is not 2 139 000 €.
_PRICE_RE = re.compile(r"(?<!\d)(?<!m)(\d{1,3}(?:[\s\xa0  ]\d{3})+|\d{4,8})\s*€")

# The listing's own price is rendered as a heading; every other € figure on the
# page belongs to the promoted-listings carousel, which is styled body2/noWrap.
# A live probe of a €342 000 Ružinov flat showed its own price under
# MuiTypography-h3 while €1 399 000 / €570 720 / €446 736 / €279 800 sat in
# body2 elements — the same four on every page, which is how one price ended up
# on seven unrelated flats. The emotion hash (mui-tokrpc) changes between
# builds; MuiTypography-h3 is the stable semantic class. Real heading tags are
# included so a markup change doesn't take the whole path down with it.
_PRICE_HEADING_SELECTOR = ", ".join(
    [f"[class*='MuiTypography-h{n}']" for n in range(1, 6)] + ["h1", "h2", "h3"]
)

# "1 200 €/mes." is a monthly rent, not a sale price.
_MONTHLY_RE = re.compile(r"/\s*mes|mesiac|/\s*mo\b", re.I)

# With no own-price heading, a page showing this many distinct plausible prices
# is showing several properties (a developer project's unit list, or a page
# whose own price didn't render). Which one is ours is then unknowable, so we
# store none — the dev-project API supplies those units' real prices instead.
_MULTI_PRICE_PAGE_THRESHOLD = 3


def _is_plausible_price(v) -> bool:
    try:
        v = float(v)
    except Exception:
        return False
    return _PRICE_MIN <= v <= _PRICE_MAX


def _price(text: str) -> float:
    digits = re.sub(r"[^\d]", "", text or "")
    if not digits:
        return 0.0
    try:
        v = float(digits)
        return v if _is_plausible_price(v) else 0.0
    except Exception:
        return 0.0


def _prices_in(text: str, own_only: bool = False) -> list[float]:
    """Every plausible sale price in `text`, in the order they appear.
    `own_only` leaves out what is plainly another figure: a parking space's
    price, a former price, a project's "od …" (textparse.is_other_price)."""
    out: list[float] = []
    for m in _PRICE_RE.finditer(text or ""):
        try:
            v = float(re.sub(r"[\s\xa0  ]", "", m.group(1)))
        except ValueError:
            continue
        if _is_plausible_price(v) and not (own_only and is_other_price(text, m.start(), v)):
            out.append(v)
    return out


# The price element's whole text is the price and nothing else — "342 000 €",
# optionally labelled. Matching a heading that merely CONTAINS a price is what
# broke this the first time: the selector also matches container elements, and
# a container's innerText sweeps up every price beneath it, carousel included.
# A live repair run then wrote one carousel price onto seven listings and gave
# different answers on two passes minutes apart, because the carousel rotates.
_PRICE_ONLY_RE = re.compile(
    r"^\s*(?:cena\s*:?\s*)?"
    r"(\d{1,3}(?:[\s\xa0  ]\d{3})+|\d{4,8})"
    # "s DPH", "+ provízia" and the like still state this one price. "bez DPH"
    # does not state what the buyer pays.
    r"\s*€(?:\s*\(?\s*(?:s|vrátane|vr\.)\s*DPH\s*\)?)?"
    r"(?:\s*(?:\+|vrátane|s|vr\.)\s*prov[ií]z\w*)?\s*$",
    re.I,
)


def _heading_price(texts) -> float:
    """The sale price, from a heading whose entire text is that price.

    Returns 0.0 unless exactly one price survives. Several different
    price-only headings means the page is not stating a single price for one
    property, and picking one of them is guesswork — the same guesswork that
    put a neighbouring listing's price on this row to begin with.
    """
    found: set[float] = set()
    for t in texts or []:
        if not t or _MONTHLY_RE.search(t):
            continue
        m = _PRICE_ONLY_RE.match(t.strip())
        if not m:
            continue
        try:
            v = float(re.sub(r"[\s\xa0  ]", "", m.group(1)))
        except ValueError:
            continue
        if _is_plausible_price(v):
            found.add(v)
    return found.pop() if len(found) == 1 else 0.0


def _fallback_price(text: str, size_m2: float = 0.0, district: str = "") -> float:
    """Sale price scanned from the whole page, used when no price heading was
    found — a developer project's unit list, or a markup change.

    Several distinct prices and no heading means the page is showing several
    properties. Which one is ours is then unknowable, and guessing is how
    €1 399 000 landed on flats of 200, 188 and 114 m²; the dev-project API
    supplies those units' real prices instead. With one or two candidates the
    smaller is a deposit or a per-m² rate, so the sale price is the larger.
    """
    first = _PRICE_RE.search(text or "")
    if first and says_price_on_request(text[:first.start()]):
        return 0.0                       # "Cena dohodou", then others' prices
    candidates = _prices_in(text, own_only=True)
    if not candidates or len(set(candidates)) >= _MULTI_PRICE_PAGE_THRESHOLD:
        return 0.0
    from engine.regional_prices import pick_sale_price
    return pick_sale_price(candidates, size_m2=size_m2, district=district)


# A removed listing's URL keeps loading, but the listing is no longer on it:
# the page states no price of its own and shows a grid of about 28 "similar
# listings" instead, each card's price in MuiTypography-h5 (probed on
# /detail/JuS4u4DYlpK). A live listing's own price is an h3 and its only other
# prices are the body2 carousel, so the grid is the tell. The page already says
# the listing is gone; deactivate_stale_listings would take three weeks to agree.
_GRID_CARD_SELECTOR = "[class*='MuiTypography-h5']"

# Well under the ~28 cards seen, so a shorter grid still counts, and far above
# the carousel's four prices or the price + deposit a live listing states.
_SIMILAR_GRID_MIN_PRICES = 10

# Each price heading's text, and whether it is one of the grid's cards.
_HEADINGS_JS = (
    'els => els.map(e => [e.innerText, e.matches("' + _GRID_CARD_SELECTOR + '")])'
)


def _is_similar_listings_page(url: str, own_texts, card_texts) -> bool:
    """True when the page shows the similar-listings grid where the listing was.

    `own_texts` are the price headings outside the grid, `card_texts` the grid
    cards. Both conditions must hold:

      - no heading outside the grid is a price, of any amount. A page stating
        one is still showing a listing, whatever else is on it.
      - the grid carries many distinct prices. Card text is scanned for prices
        rather than required to BE one: a container sweeping up several cards
        here only confirms the grid, it can't put a wrong price on a row.

    A developer project's own page is never judged gone: it lists its units'
    prices with none of its own, which is the same shape.
    """
    if "/developersky-projekt/" in (url or ""):
        return False
    if any(t and _PRICE_ONLY_RE.match(t.strip()) for t in own_texts or []):
        return False
    grid = {p for t in card_texts or [] for p in _prices_in(t)}
    return len(grid) >= _SIMILAR_GRID_MIN_PRICES


def _size(text: str) -> float:
    """Apartment area from free card text. Bounded to a plausible flat size so
    a stated balcony/loggia area is not mistaken for the flat itself."""
    from scraper.textparse import area_from_text
    return area_from_text(text)


def _district(address: str) -> str:
    parts = [p.strip() for p in (address or "").split(",")]
    return parts[-1] if parts else ""


def _canonical_url(url: str) -> str:
    """Strip the trailing marketing slug from a /detail/ URL so that
    /detail/.../{id}/some-slug and /detail/.../{id}/ hash to the same row.
    Keeps the unique ID segment (the last non-slug path part) intact.
    """
    if not url or "/detail/" not in url:
        return url
    base, tail = url.split("/detail/", 1)
    tail = tail.split("?", 1)[0].split("#", 1)[0].rstrip("/")
    parts = [p for p in tail.split("/") if p]
    if not parts:
        return url
    # The ID is the last segment that doesn't contain a hyphen (slugs
    # always have hyphens; IDs are short alphanumeric tokens like Ju9cw3H1PgW).
    keep: list[str] = []
    for p in parts:
        keep.append(p)
        if "-" not in p and len(p) <= 24:
            break
    return f"{base}/detail/" + "/".join(keep)


def _own_slug_url(url: str, html: str, final_url: str = "") -> str:
    """This listing's own /detail/{id}/{slug} address, read off its page.

    Stored URLs are canonical — _canonical_url() drops the slug so every
    variant lands on one row — and the slug is where _parse_slug() finds the
    town. A page opened as /detail/{id} still carries its slugged address: in
    the browser's final URL after a redirect, the canonical link, og:url.

    Only a link carrying THIS listing's id counts. Every page links other
    listings too, and taking the first slug on it would give this row a
    neighbour's town — the location twin of the borrowed-price bug.
    """
    canon = _canonical_url(url or "")
    if "/detail/" not in canon:
        return ""
    own_id = canon.rstrip("/").rsplit("/", 1)[-1]
    pattern = re.compile(
        r"/detail/(?:developersky-projekt/)?" + re.escape(own_id)
        + r"/([A-Za-z0-9]+(?:-[A-Za-z0-9]+)+)"
    )
    for source in (final_url, html):
        m = pattern.search(source if isinstance(source, str) else "")
        if m:
            return f"{canon}/{m.group(1)}"
    return ""


# Slovak cities/towns most likely to appear in a nehnutelnosti URL slug.
# Order matters: longer/more-specific names checked first so "bratislavske"
# doesn't get matched before "bratislava". Bratislava city parts come before
# the bare "bratislava" so suburbs resolve to their finer-grained name.
_SLUG_CITIES = (
    # Towns whose names contain a Bratislava part's name. They go before the
    # parts, and _parse_slug consumes a matched name, so "kysucke-nove-mesto"
    # never also reads as Bratislava's "nove-mesto".
    "nove-mesto-nad-vahom", "nove-mesto-n-vahom", "kysucke-nove-mesto",
    # Bratislava parts (most specific first)
    "stare-mesto", "ruzinov", "vrakuna", "podunajske-biskupice", "vajnory",
    "nove-mesto", "raca", "dubravka", "karlova-ves", "lamac",
    "zahorska-bystrica", "devinska-nova-ves", "petrzalka", "rusovce",
    "jarovce", "cunovo",
    # Bratislava (after parts, so parts get matched first)
    "bratislava-i", "bratislava-ii", "bratislava-iii", "bratislava-iv",
    "bratislava-v", "bratislava",
    # Košice parts and main
    "kosice-i", "kosice-ii", "kosice-iii", "kosice-iv", "kosice-okolie",
    "kosice", "tahanovce", "barca",
    # Other major cities
    "zilina", "nitra", "trnava", "trencin", "presov", "banska-bystrica",
    "poprad", "martin", "ruzomberok", "liptovsky-mikulas", "zvolen",
    "lucenec", "spisska-nova-ves", "michalovce", "humenne", "bardejov",
    "komarno", "levice", "nove-zamky", "sala", "dunajska-streda",
    "galanta", "piestany", "hlohovec", "senica", "skalica",
    "povazska-bystrica", "puchov", "partizanske", "bytca", "cadca",
    "namestovo", "tvrdosin", "dolny-kubin",
    "brezno", "rimavska-sobota", "revuca", "rossnava", "roznava",
    "stropkov", "vranov-nad-toplou", "snina", "stara-lubovna", "kezmarok",
    "levoca", "sabinov", "trebisov", "sobrance", "topolcany",
    "zlate-moravce", "vrable", "pezinok", "senec", "malacky", "modra",
    "stupava",
    "prievidza", "handlova", "sered", "samorin", "nova-dubnica",
    "dubnica-nad-vahom", "myjava", "ilava", "banska-stiavnica", "vrutky",
    "gelnica", "medzilaborce", "svidnik", "poltar", "zarnovica",
    "turcianske-teplice", "stara-tura", "bojnice", "novaky", "holic",
    "sturovo", "kolarovo", "hurbanovo", "krompachy", "kremnica", "filakovo",
)

# Map slug-form (no diacritics, hyphens) → diacritic-correct address form.
# Used to build a clean address_raw / district even when JSON-LD is missing.
_SLUG_TO_DIACRITIC = {
    "bratislava-i": "Bratislava I", "bratislava-ii": "Bratislava II",
    "bratislava-iii": "Bratislava III", "bratislava-iv": "Bratislava IV",
    "bratislava-v": "Bratislava V",
    "kosice": "Košice", "kosice-i": "Košice I", "kosice-ii": "Košice II",
    "kosice-iii": "Košice III", "kosice-iv": "Košice IV", "kosice-okolie": "Košice-okolie",
    "zilina": "Žilina", "presov": "Prešov", "trencin": "Trenčín",
    "ruzomberok": "Ružomberok", "liptovsky-mikulas": "Liptovský Mikuláš",
    "banska-bystrica": "Banská Bystrica", "spisska-nova-ves": "Spišská Nová Ves",
    "stara-lubovna": "Stará Ľubovňa", "vranov-nad-toplou": "Vranov nad Topľou",
    "humenne": "Humenné", "kezmarok": "Kežmarok", "levoca": "Levoča",
    "trebisov": "Trebišov", "topolcany": "Topoľčany", "zlate-moravce": "Zlaté Moravce",
    "piestany": "Piešťany", "dunajska-streda": "Dunajská Streda",
    "povazska-bystrica": "Považská Bystrica", "puchov": "Púchov",
    "bytca": "Bytča", "cadca": "Čadca", "kysucke-nove-mesto": "Kysucké Nové Mesto",
    "namestovo": "Námestovo", "tvrdosin": "Tvrdošín", "dolny-kubin": "Dolný Kubín",
    "rimavska-sobota": "Rimavská Sobota", "revuca": "Revúca", "roznava": "Rožňava",
    "petrzalka": "Petržalka", "raca": "Rača", "vrakuna": "Vrakuňa",
    "podunajske-biskupice": "Podunajské Biskupice", "stare-mesto": "Staré Mesto",
    "nove-mesto": "Nové Mesto", "dubravka": "Dúbravka", "karlova-ves": "Karlova Ves",
    "lamac": "Lamač", "zahorska-bystrica": "Záhorská Bystrica",
    "devinska-nova-ves": "Devínska Nová Ves", "rusovce": "Rusovce",
    "jarovce": "Jarovce", "cunovo": "Čunovo", "ruzinov": "Ružinov",
    "tahanovce": "Ťahanovce",
    "nove-mesto-nad-vahom": "Nové Mesto nad Váhom",
    "nove-mesto-n-vahom": "Nové Mesto nad Váhom",
    "komarno": "Komárno", "nove-zamky": "Nové Zámky", "partizanske": "Partizánske",
    "lucenec": "Lučenec", "sala": "Šaľa", "vrable": "Vráble",
    "handlova": "Handlová", "sered": "Sereď", "samorin": "Šamorín",
    "nova-dubnica": "Nová Dubnica", "dubnica-nad-vahom": "Dubnica nad Váhom",
    "banska-stiavnica": "Banská Štiavnica", "vrutky": "Vrútky",
    "svidnik": "Svidník", "poltar": "Poltár", "zarnovica": "Žarnovica",
    "turcianske-teplice": "Turčianske Teplice", "stara-tura": "Stará Turá",
    "novaky": "Nováky", "holic": "Holíč", "sturovo": "Štúrovo",
    "kolarovo": "Kolárovo", "filakovo": "Fiľakovo",
}


def _kosice_part_in_slug(slug: str) -> str:
    """Košice's city part named in a slug that names Košice, or "". The parts
    whose names are ordinary words too ("sever", "krasna") count only right
    after the city or after "mestska-cast"."""
    from engine.regional_prices import KE_PART_NAMES
    bordered = f"-{slug}-"
    if "-kosice-" not in bordered:
        return ""
    for part in sorted(KE_PART_NAMES, key=len, reverse=True):
        name = part.replace(" ", "-")
        if part in ("sever", "zapad", "juh", "stare mesto", "krasna", "kvp"):
            leads = ["-mestska-cast-"] + (["-kosice-"] if part != "krasna" else [])
            if any(f"{lead}{name}-" in bordered for lead in leads):
                return KE_PART_NAMES[part]
        elif f"-{name}-" in bordered:
            return KE_PART_NAMES[part]
    return ""


def _parse_slug(url: str) -> dict:
    """Pull title + city/district hints out of a nehnutelnosti.sk URL slug.

    Two URL forms to handle:
      - /detail/{id}/{slug}                       (regular listings)
      - /detail/developersky-projekt/{id}/{slug}  (developer-project pages)

    The slug is the LAST hyphenated segment, not the first non-empty one.
    """
    out: dict = {}
    if not url or "/detail/" not in url:
        return out
    tail = url.split("/detail/", 1)[1].split("?", 1)[0].split("#", 1)[0]
    parts = [p for p in tail.split("/") if p]
    slug = ""
    for part in reversed(parts):
        if "-" in part:
            slug = part.lower()
            break
    if not slug:
        return out

    # Title: clean slug → readable text
    nice = slug.replace("-", " ").strip()
    # Drop common SEO prefixes
    nice = re.sub(r"^(predaj|na predaj|byt na predaj|predam)\s+", "", nice)
    if nice:
        out["title"] = nice[:1].upper() + nice[1:]

    # City/district: search for known city tokens with hyphen-bounded matching
    # so "raca" doesn't match "barack" and "kosice" doesn't match "kosicepiece".
    # A matched name is cut out of the slug, so a name inside it can't match
    # again: "kysucke-nove-mesto" is one town, not that town plus Bratislava's
    # "nove-mesto".
    # "mestska-cast" says that a city part follows, and names none itself.
    bordered = ("-" + slug + "-").replace("-mestska-cast-", "-")
    found_parts: list[str] = []
    kosice_part = _kosice_part_in_slug(slug)
    if kosice_part:
        found_parts, bordered = [kosice_part, "Košice"], ""
    for city_slug in _SLUG_CITIES:
        token = "-" + city_slug + "-"
        if token in bordered:
            bordered = bordered.replace(token, "-")
            nice_name = _SLUG_TO_DIACRITIC.get(
                city_slug, city_slug.replace("-", " ").title()
            )
            if nice_name not in found_parts:
                found_parts.append(nice_name)
            if len(found_parts) >= 2:
                break

    if found_parts:
        out["address"] = ", ".join(found_parts)
        # District holds the FULL joined address ("Petržalka, Bratislava")
        # so engine.get_rent_estimate's fuzzy matcher can find both the
        # specific suburb (when it's in RENT_PER_M2) and the city anchor
        # fallback (when the suburb isn't recognised).
        out["district"] = ", ".join(found_parts)

    return out


def _api_item_url(item: dict) -> tuple[str, bool]:
    """Resolve an API item's listing URL.

    Returns (url, real). `real` is False only when the item carried nothing but
    an id, so the URL had to be assumed — callers that can't afford a dead link
    reject that form.

    The dev-project unit lists don't ship a URL field; they ship the id and the
    SEO slug separately, as `sefName`. Together those are the listing's actual
    /detail/{id}/{slug} address, so that counts as real.
    """
    url = item.get("url") or item.get("seoUrl") or item.get("link") or ""
    if url:
        return (url if url.startswith("http") else BASE + url), True
    advert_id = item.get("id") or item.get("advertId") or ""
    sef_name = item.get("sefName") or item.get("seoName") or ""
    if advert_id and sef_name:
        return f"{BASE}/detail/{advert_id}/{sef_name}", True
    if advert_id:
        # /detail/{id} is the canonical form _canonical_url() reduces every
        # real listing URL to, so an item seen both ways lands on one row.
        return f"{BASE}/detail/{advert_id}", False
    return "", False


# `availability` on a dev-project unit. Only "Voľný" (free) has been observed
# live; these are the terms that unambiguously mean the unit is off the market,
# matched on the diacritic-stripped value. Anything unrecognised is kept, so an
# unseen wording can never silently drop a real listing.
_UNAVAILABLE_MARKERS = ("predan", "rezervovan", "obsaden", "nedostupn")


def _is_unavailable(item: dict) -> bool:
    raw = item.get("availability") or item.get("status") or ""
    if not isinstance(raw, str) or not raw.strip():
        return False
    from scraper.textparse import strip_diacritics
    text = strip_diacritics(raw).lower()
    return any(m in text for m in _UNAVAILABLE_MARKERS)


def _parse_api_item(item: dict, now: str, require_url_field: bool = False) -> dict | None:
    """Convert one API response object to our DB schema.

    With require_url_field, items that only carry an id are dropped rather than
    stored behind a guessed URL.
    """
    try:
        url, from_url_field = _api_item_url(item)
        if not url or (require_url_field and not from_url_field):
            return None

        price = 0.0
        price_obj = item.get("price") or item.get("priceInfo") or {}
        if isinstance(price_obj, dict):
            raw = price_obj.get("value") or price_obj.get("amount") or 0
        elif isinstance(price_obj, (int, float)):
            raw = price_obj
        else:
            raw = 0
        if _is_plausible_price(raw):
            price = float(raw)

        size = 0.0
        for key in ("usableArea", "floorArea", "area", "size"):
            v = item.get(key) or (item.get("parameters") or {}).get(key)
            if v:
                size = float(v)
                break

        title = item.get("title") or item.get("name") or item.get("heading") or ""
        if is_excluded_listing(str(title), url):
            return None
        addr_obj = item.get("location") or item.get("address") or {}
        addr = (addr_obj.get("fullAddress") or addr_obj.get("address") or
                addr_obj.get("city") or "") if isinstance(addr_obj, dict) else str(addr_obj)

        energy_raw = (item.get("energyRating") or item.get("energyClass") or "").upper()
        energy = energy_raw if energy_raw in ENERGY_VALID else "UNKNOWN"

        imgs = item.get("images") or item.get("photos") or []
        img = ""
        if imgs and isinstance(imgs, list):
            first = imgs[0]
            img = (first.get("url") or first.get("src") or first) if isinstance(first, dict) else str(first)

        # Rooms drive the ±15% per-m² multiplier in engine/financial. The
        # dev-project lists state it as subCategory ("2 izbový byt"), which
        # rooms_from_title already understands; the title is the fallback.
        from scraper.textparse import rooms_from_title
        rooms = (rooms_from_title(str(item.get("subCategory") or ""))
                 or rooms_from_title(str(title)))

        floor = item.get("floor")
        try:
            floor = int(floor) if floor is not None else None
        except (TypeError, ValueError):
            floor = None

        canon = _canonical_url(url)

        # No location field on the dev-project items, and a harvested listing
        # never has its detail page opened — so without this its district stays
        # blank and the rent estimate silently falls back to €6.50/m². The slug
        # we just built the URL from names the town ("…-corvus-atrium-malacky").
        district = _detail_district(addr)
        if not addr or not district:
            slug_data = _parse_slug(url)
            addr = addr or slug_data.get("address", "")
            district = district or slug_data.get("district", "")

        # The item's own map pin, when it ships one — the LV filter finds the
        # building by it (see scraper/geo.py).
        pin = pin_from_item(item)

        uid = hashlib.md5(canon.encode(), usedforsecurity=False).hexdigest()
        return {
            "id": uid, "source": "nehnutelnosti", "url": canon, "url_hash": uid,
            "title": str(title)[:200], "description": "",
            "price_eur": price, "size_m2": size,
            "rooms": rooms, "floor": floor, "year_built": None,
            "energy_class": energy,
            "address_raw": addr, "district": district, "city": "",
            "primary_image_url": img, "image_urls": img,
            "classification": "PENDING", "lv_status": "PENDING",
            "scraped_at": now, "last_seen_at": now,
            "lat": pin[0] if pin else None, "lng": pin[1] if pin else None,
        }
    except Exception as e:
        log.warning(f"    ⚠️  parse error: {e}")
        return None


def _extract_items_from_json(data) -> list[dict]:
    """Try common response shapes to find the listing array."""
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in ("items", "results", "adverts", "data", "listings", "offers", "advertisements"):
            v = data.get(key)
            if isinstance(v, list) and v:
                return v
        # nested under "data" dict
        inner = data.get("data")
        if isinstance(inner, dict):
            for key in ("items", "results", "adverts", "listings", "advertisements"):
                v = inner.get(key)
                if isinstance(v, list) and v:
                    return v
    return []


# Fields that only a real listing object carries. A bare id/name pair is not
# enough — the site's dropdown endpoints (report reasons, filter options) are
# shaped exactly like that, and one of them, /api/v2/advertisement/detail/
# report/form-categories, matches API_SIGNALS on every single detail page.
_LISTING_ITEM_KEYS = frozenset({
    "url", "seoUrl", "link", "sefName", "seoName", "price", "priceInfo",
    "advertId", "usableArea", "floorArea", "area", "size",
})


def _looks_like_listings(items) -> bool:
    """True when the batch carries at least one listing-shaped object.

    Guards the capture against non-listing endpoints that happen to return a
    list under one of the keys _extract_items_from_json looks for.
    """
    for item in items[:5]:
        if isinstance(item, dict) and not _LISTING_ITEM_KEYS.isdisjoint(item):
            return True
    return False


def _harvest_api_listings(items, seen: set[str], now: str,
                          require_url_field: bool = False) -> list[dict]:
    """Turn captured API items into listing records, skipping URLs already held.

    `seen` is the run-wide set of canonical URLs and is extended in place, so
    the same listing is never enriched twice — whether it turned up on two
    search pages or in both the DOM and an API response.
    """
    out: list[dict] = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        if _is_unavailable(item):
            continue
        rec = _parse_api_item(item, now, require_url_field=require_url_field)
        if not rec or rec["url"] in seen:
            continue
        seen.add(rec["url"])
        out.append(rec)
    return out


def _parse_rsc_chunks(html: str) -> list[dict]:
    """
    Extract listing URLs from Next.js RSC streaming chunks.
    The page embeds self.__next_f.push([1,"..."]) calls where each string
    is a JSON-encoded RSC payload containing the rendered component tree.
    """
    results = []
    # Extract all RSC payloads — content between the outer quotes
    chunks = re.findall(r'self\.__next_f\.push\(\[1,"((?:[^"\\]|\\.)*)"\]\)', html)
    if not chunks:
        return results

    # Each chunk is a JSON-string body; wrap in quotes and parse to unescape
    decoded_parts = []
    for chunk in chunks:
        try:
            decoded_parts.append(json.loads('"' + chunk + '"'))
        except Exception:
            # Fall back: just search the raw escaped text too
            decoded_parts.append(chunk)

    raw_text = "\n".join(decoded_parts)

    # Find all /detail/ URLs embedded in the RSC payload
    detail_urls = re.findall(
        r'(https?://(?:www\.)?nehnutelnosti\.sk/detail/[A-Za-z0-9_\-]+/[A-Za-z0-9_\-]+/?)',
        raw_text
    )
    # Also find relative /detail/ paths
    detail_paths = re.findall(r'(/detail/[A-Za-z0-9_\-]+/[A-Za-z0-9_\-]+/?)', raw_text)

    seen_urls: set[str] = set()

    # _href keeps the slug that _url drops — the town is read out of it.
    for url in detail_urls:
        canon = _canonical_url(url)
        if canon not in seen_urls:
            seen_urls.add(canon)
            uid = hashlib.md5(canon.encode(), usedforsecurity=False).hexdigest()
            results.append({"_url": canon, "_uid": uid, "_href": url})

    for path in detail_paths:
        canon = _canonical_url(BASE + path)
        if canon not in seen_urls:
            seen_urls.add(canon)
            uid = hashlib.md5(canon.encode(), usedforsecurity=False).hexdigest()
            results.append({"_url": canon, "_uid": uid, "_href": BASE + path})

    return results


def _minimal_listing(url: str, title: str, now: str) -> dict:
    canon = _canonical_url(url)
    uid = hashlib.md5(canon.encode(), usedforsecurity=False).hexdigest()
    # The card links /detail/{id}/{slug}, and the slug often names the town.
    # Everything downstream sees only canon, which has no slug, so read the
    # town out of it now. A detail-page address still takes precedence.
    slug = _parse_slug(url)
    return {
        "id": uid, "source": "nehnutelnosti", "url": canon, "url_hash": uid,
        "title": title[:200] if title else "", "description": "",
        "price_eur": 0.0, "size_m2": 0.0,
        "rooms": None, "floor": None, "year_built": None,
        "energy_class": "UNKNOWN",
        "address_raw": slug.get("address", ""),
        "district": slug.get("district", ""), "city": "",
        "primary_image_url": "", "image_urls": "",
        "classification": "PENDING", "lv_status": "PENDING",
        "scraped_at": now, "last_seen_at": now,
    }


def _merge_ld(data: dict, ld) -> None:
    """Pull fields out of a schema.org JSON-LD blob into our flat dict."""
    if not isinstance(ld, dict):
        return
    t = ld.get("@type", "")
    if isinstance(t, list):
        t = t[0] if t else ""
    if t not in ("Product", "Apartment", "House", "Residence", "RealEstateListing",
                 "SingleFamilyResidence", "Accommodation", "Place"):
        return

    name = ld.get("name")
    if name and not data.get("title"):
        data["title"] = str(name)[:200]

    desc = ld.get("description")
    if desc and not data.get("description"):
        data["description"] = str(desc)

    img = ld.get("image")
    if img and not data.get("image"):
        if isinstance(img, list) and img:
            img = img[0]
        if isinstance(img, dict):
            img = img.get("url", "")
        data["image"] = str(img)

    offers = ld.get("offers")
    if isinstance(offers, list) and offers:
        offers = offers[0]
    if isinstance(offers, dict):
        # Only accept the exact "price" field. For developer projects, JSON-LD
        # often exposes lowPrice/highPrice — those are starting/ceiling unit
        # prices ("od €143,900"), not a single listing's sale price, so we
        # skip them and let the visible-text scan handle the real number.
        p = offers.get("price")
        if p and _is_plausible_price(p):
            data["price"] = float(p)

    addr = ld.get("address")
    if isinstance(addr, dict):
        parts = [addr.get(k, "") for k in
                 ("streetAddress", "addressLocality", "addressRegion", "postalCode")]
        joined = ", ".join(p for p in parts if p)
        if joined and not data.get("address"):
            data["address"] = joined
    elif isinstance(addr, str) and not data.get("address"):
        data["address"] = addr

    if not data.get("pin"):
        pin = pin_from_ld(ld)
        if pin:
            data["pin"] = pin

    fs = ld.get("floorSize")
    if isinstance(fs, dict):
        v = fs.get("value")
        if v:
            try:
                data["size"] = float(v)
            except (TypeError, ValueError):
                pass

    rooms = ld.get("numberOfRooms") or ld.get("numberOfBedrooms")
    if rooms:
        try:
            data["rooms"] = int(float(rooms))
        except (TypeError, ValueError):
            pass


def _safe_content(page) -> str:
    """Fetch page.content(); retry once on RSC-streaming race errors."""
    for _ in range(2):
        try:
            return page.content()
        except Exception as e:
            log.debug(f"    page.content() failed ({type(e).__name__}: {e}); retrying")
            try:
                page.wait_for_timeout(800)
            except Exception as e2:
                log.debug(f"    wait before the retry failed: {type(e2).__name__}: {e2}")
    return ""


def _detail_links(page) -> list[dict]:
    """The /detail/ links on a search page, asked again once when the page was
    navigating (see _safe_content)."""
    for last in (False, True):
        try:
            return page.eval_on_selector_all(
                "a[href*='/detail/']",
                "els => els.map(e => ({href: e.href, text: e.innerText.trim().slice(0,200)}))"
            )
        except Exception as e:
            if last:
                log.warning(f"    ⚠️  links not read: {type(e).__name__}: {str(e)[:120]}")
            else:
                page.wait_for_timeout(800)
    return []


def _safe_text(page) -> str:
    """Get fully rendered visible text from the page (more reliable than HTML)."""
    try:
        return page.evaluate("() => document.body ? document.body.innerText : ''") or ""
    except Exception:
        return ""


def _scrape_detail_page(page, url: str) -> dict:
    """Open one /detail/ page in the same browser session and pull structured fields.

    Returns {"gone": True} and nothing else when the page shows the
    similar-listings grid in place of the listing (_is_similar_listings_page)
    or answers 404 / 410, and {} when it was not read: an error or block page
    (403, 429, 5xx) has a title and town names of its own, none of them the
    listing's.
    """
    data: dict = {}
    try:
        response = page.goto(url, wait_until="domcontentloaded", timeout=25000)
        page.wait_for_timeout(900)
    except Exception:
        return data
    status = getattr(response, "status", None)
    if status in (404, 410):
        return {"gone": True}
    if isinstance(status, int) and status >= 400:
        log.info(f"      HTTP {status} — page not read: {url}")
        return data

    html = _safe_content(page)
    if not html:
        return data

    # 1. JSON-LD schema.org (most reliable when present)
    for m in re.finditer(
        r'<script[^>]*type="application/ld\+json"[^>]*>(.*?)</script>',
        html, re.DOTALL,
    ):
        try:
            blob = json.loads(m.group(1).strip())
        except Exception:
            continue
        for b in (blob if isinstance(blob, list) else [blob]):
            _merge_ld(data, b)

    # 2. og:image / og:title meta fallbacks
    if not data.get("image"):
        m = re.search(r'<meta\s+property="og:image"\s+content="([^"]+)"', html)
        if m:
            data["image"] = m.group(1)
    if not data.get("title"):
        m = re.search(r'<meta\s+property="og:title"\s+content="([^"]+)"', html)
        if m:
            data["title"] = m.group(1)[:200]
        else:
            m = re.search(r'<title>([^<]+)</title>', html)
            if m:
                t = re.sub(r'\s*[\|\-]\s*[Nn]ehnute.*$', '', m.group(1)).strip()
                data["title"] = t[:200]

    if not data.get("pin"):
        pin = pin_from_meta(html)
        if pin:
            data["pin"] = pin

    # Description — JSON-LD carries the full free text when present; fall back
    # to the meta description (truncated, but enough for feature extraction).
    if not data.get("description"):
        m = re.search(r'<meta\s+property="og:description"\s+content="([^"]+)"', html)
        if not m:
            m = re.search(r'<meta\s+name="description"\s+content="([^"]+)"', html)
        if m:
            data["description"] = m.group(1)

    # The listing's own slugged address, which _apply_detail reads the town
    # from when nothing on the page states one.
    try:
        final_url = page.url
    except Exception:
        final_url = ""
    slug_url = _own_slug_url(url, html, final_url)
    if slug_url:
        data["slug_url"] = slug_url

    # 3. For price/size/energy/address, regex on rendered visible text — more
    #    reliable than HTML because these fields are often split across spans.
    text = ""
    if not (data.get("price") and data.get("size") and data.get("energy")
            and data.get("address")):
        text = _safe_text(page)

    # Address — JSON-LD often omits it on PREMIUM listings. The listing's own
    # words first (title, slug, description), then the rendered page.
    if not data.get("address"):
        addr = _location_on_page(data.get("title", ""), data.get("description", ""),
                                 text, slug_url)
        if addr:
            data["address"] = addr

    # Size — the labelled figure, then the first plausible "N m²" on the page
    # that is not a terrace's or plot's, then the title's (Bazos-style
    # headlines).
    if not data.get("size"):
        size_value = area_from_page(text or html) or area_from_text(
            data.get("title") or "", bare_m=False)
        if size_value:
            data["size"] = size_value

    # Price — read the listing's own price heading first. Every other € figure
    # on the page is a carousel card (see _PRICE_HEADING_SELECTOR), and the
    # listing's own price is frequently NOT the largest of them: the €342 000
    # Ružinov flat shares its page with a €1 399 000 promoted listing.
    # The selector matches container elements too, whose innerText carries the
    # whole carousel with it — _heading_price() is what rejects those, by
    # requiring a heading's entire text to be the price.
    on_request = False
    if not data.get("price"):
        try:
            headings = page.eval_on_selector_all(_PRICE_HEADING_SELECTOR, _HEADINGS_JS)
        except Exception:
            headings = []
        heading = _heading_price([h[0] for h in headings])
        # "Cena dohodou": the listing states no price, so any figure on the
        # page is another's (a neighbour's, the garage's).
        on_request = any(not h[1] and is_price_on_request(h[0]) for h in headings)
        if heading:
            data["price"] = heading
        elif not on_request and _is_similar_listings_page(
            url,
            own_texts=[h[0] for h in headings if not h[1]],
            card_texts=[h[0] for h in headings if h[1]],
        ):
            # The listing is gone. Nothing else read off this page is about it
            # — the title, text and towns belong to the similar listings — so
            # the verdict is all that comes back.
            return {"gone": True}

    # Fallback — scan the visible text. Reached when the price heading is
    # absent, which happens on a developer project's unit list and would happen
    # if the markup changed. The smaller figures here are deposits ("rezervačná
    # záloha 1 000 €") and per-m² rates, so of what remains the sale price is
    # the largest; pick_sale_price() first drops candidates implying an absurd
    # €/m² for the region, which is why the size block above runs before this.
    if not data.get("price") and not on_request:
        fallback = _fallback_price(
            text or html,
            size_m2=data.get("size") or 0.0,
            district=_detail_district(data.get("address") or "") or (data.get("address") or ""),
        )
        if fallback:
            data["price"] = fallback

    # Energy class — "Energetická trieda B" or similar
    if not data.get("energy"):
        m = re.search(r"energetick[aá]\s+(?:trieda|certifik\w*)[^A-Z]{0,30}\b([A-G][01]?)\b",
                      text or html, re.I)
        if m:
            cls = m.group(1).upper()
            if cls in ENERGY_VALID:
                data["energy"] = cls

    return data


_GENERIC_TITLES = {"premium", "top", "exclusive", "exkluzivne", "exkluzívne", ""}

# Suburbs (specific) → "Suburb, Parent City" so engine.get_rent_estimate
# can match either the suburb (Petržalka → 10.5 €/m²) or fall back to the
# city anchor (Bratislava → BA IV rate). Order matters: longest/most-specific
# names first so "Devínska Nová Ves" wins over "Bratislava".
# Each entry is (pattern, name, parent city) — parent is "" for a city.
_TEXT_LOCATION_PATTERNS: list[tuple[re.Pattern, str, str]] = []

# Bratislava city parts with generic names ("Old Town", "New Town"). Košice has
# a Staré Mesto of its own, so these go to another city the text names, unless
# the text mentions Bratislava in any form ("v Bratislave", "Bratislavský kraj").
_GENERIC_CITY_PARTS = {"Staré Mesto", "Nové Mesto"}
_MENTIONS_BRATISLAVA = re.compile(r"(?<!\w)bratislav", re.IGNORECASE)

# The regional hubs. Pages and cards name them for other reasons than where
# the flat is — a site menu ("Byty Bratislava"), a commute ("pre ľudí
# pracujúcich v Bratislave") — so they count only when the text names no
# other town or city part.
_HUB_CITIES = {"Bratislava", "Košice"}

# A name in the nominative right after one of these is not where the flat is:
# a direction ("diaľnica smer Senec", "rýchly výjazd na Senec" — a flat is
# placed with "v"/"vo" and the locative, "na" + a nominative-looking name is
# where you drive to) or a person ("Maklér: Martin Horváth", "Kontakt: Ing.
# Martin", "Volajte Martin", "pán Martin", "Ing. Martin …").
_TITLE_BEFORE_NAME = r"(?:ing|mgr|bc|judr|mudr|phdr|rndr|dr|doc|prof)\.\s*"
# "na <town>" after a way of getting there ("rýchly výjazd na Senec", "výhľad
# na Nové Mesto", "autobus priamo na Malacky", "10 min na Senec") is a
# direction; a bare "byt na Petržalka" in a hurried ad still names the place.
_FLAT_WORD = r"(?:byt\w*|gar[sz][oó]n\w*|apartm[aá]n\w*|\w*izb\w*|mezonet\w*)\s"
_DIRECTION_NA = (r"(?!" + _FLAT_WORD + r")[^\W\d_]+(?:\s+(?!" + _FLAT_WORD + r")[^\W\d_]+)?"
                 r"\s+na")
_NOT_HERE_BEFORE_RE = re.compile(
    r"(?:(?<!\w)(?:smer(?:om)?(?:\s+na)?|" + _DIRECTION_NA + r"|makl[eé]r(?:k[ay])?"
    r"|kontakt(?:ujte|n[aá]\s+osoba)?|volajte|p[aá]n)\s*[:\-–]?\s*"
    r"|(?<!\w)" + _TITLE_BEFORE_NAME + r")(?:" + _TITLE_BEFORE_NAME + r")*$",
    re.IGNORECASE)
_NOT_HERE_LOOKBACK = 60


def _words_pattern(words) -> str:
    """Words (each a tuple of alternative forms) joined by any whitespace, with
    "nad" allowed as "n." — "Nové Mesto n. Váhom" has to read as the town, or
    its "Nové Mesto" reads as Bratislava's."""
    parts = []
    for forms in words:
        alts = "|".join(re.escape(f) for f in forms)
        parts.append(f"(?:{alts})" if len(forms) > 1 else alts)
    body = r"\s+".join(parts)
    return body.replace(r"\s+nad\s+", r"\s+n(?:ad\s+|\.\s*)")


# Where a locative place name counts as the flat's location: after "v"/"vo"
# ("byt v Nitre"), or as the part after a declined city ("v Bratislave -
# Ružinove"). Without the preposition a declined name is usually where the
# flat is NOT ("20 min do Bratislavy", "pri Trnave") — see scraper/slovak_cases.
_LOCATIVE_LEAD = r"(?:vo?\s+|(?:bratislave|košiciach)\s*[-–]\s*)"


def _place_pattern(name: str) -> re.Pattern:
    """Whole-word, case-insensitive pattern for a place name: its nominative
    anywhere, or its locative after "v"/"vo". _place_span() gives the span of
    the name itself, without the preposition."""
    nominative = _words_pattern((w,) for w in name.split())
    loc = _words_pattern(locative_words(name))
    return re.compile(
        r"(?<!\w)(?:" + _LOCATIVE_LEAD + r"(?P<loc>" + loc + r")"
        r"|(?P<nom>" + nominative + r"))(?!\w)",
        re.IGNORECASE)


def _place_span(m: re.Match) -> tuple[int, int]:
    return m.span("loc") if m.group("loc") is not None else m.span("nom")


def _build_location_patterns() -> list[tuple[re.Pattern, str, str]]:
    suburb_to_city = {
        "Devínska Nová Ves": "Bratislava", "Podunajské Biskupice": "Bratislava",
        "Záhorská Bystrica": "Bratislava", "Karlova Ves": "Bratislava",
        "Staré Mesto": "Bratislava", "Nové Mesto": "Bratislava",
        "Petržalka": "Bratislava", "Ružinov": "Bratislava", "Dúbravka": "Bratislava",
        "Vrakuňa": "Bratislava", "Vajnory": "Bratislava", "Rusovce": "Bratislava",
        "Jarovce": "Bratislava", "Čunovo": "Bratislava", "Lamač": "Bratislava",
        "Rača": "Bratislava", "Ťahanovce": "Košice", "Barca": "Košice",
    }
    cities = [
        "Banská Bystrica", "Liptovský Mikuláš", "Spišská Nová Ves",
        "Považská Bystrica", "Rimavská Sobota", "Vranov nad Topľou",
        "Bánovce nad Bebravou", "Kysucké Nové Mesto", "Žiar nad Hronom",
        "Nové Mesto nad Váhom", "Slovenské Nové Mesto", "Slanské Nové Mesto",
        "Dunajská Streda", "Stará Ľubovňa",
        "Veľký Krtíš", "Zlaté Moravce", "Bratislava", "Košice", "Žilina",
        "Nitra", "Trnava", "Trenčín", "Prešov", "Poprad", "Martin",
        "Ružomberok", "Zvolen", "Trebišov", "Galanta", "Komárno", "Levice",
        "Nové Zámky", "Pezinok", "Senec", "Malacky", "Modra", "Piešťany",
        "Hlohovec", "Senica", "Skalica", "Púchov", "Partizánske",
        "Topoľčany", "Levoča", "Sabinov", "Bardejov", "Humenné", "Snina",
        "Kežmarok", "Stropkov", "Sobrance", "Michalovce", "Rožňava",
        "Detva", "Lučenec", "Brezno", "Námestovo", "Tvrdošín", "Dolný Kubín",
        "Bytča", "Čadca", "Revúca", "Krupina", "Hnúšťa", "Stupava", "Šaľa",
        # A town missing here read as the regional hub a site menu names.
        "Prievidza", "Handlová", "Sereď", "Šamorín", "Dubnica nad Váhom",
        "Nová Dubnica", "Myjava", "Ilava", "Banská Štiavnica", "Vrútky",
        "Gelnica", "Medzilaborce", "Svidník", "Poltár", "Žarnovica",
        "Turčianske Teplice", "Stará Turá", "Bojnice", "Nováky", "Holíč",
        "Štúrovo", "Kolárovo", "Hurbanovo", "Vráble", "Krompachy",
        "Kremnica", "Fiľakovo",
    ]
    pats: list[tuple[re.Pattern, str, str]] = []
    # Suburbs first (sorted by length desc so multi-word names win). Matched
    # case-insensitively — Bazos/topreality titles are routinely ALL-CAPS
    # ("PREDAM BYT BRATISLAVA") or all-lowercase, and a case-sensitive match
    # against the diacritic-correct name left those permanently blank.
    for suburb in sorted(suburb_to_city, key=len, reverse=True):
        pats.append((_place_pattern(suburb), suburb, suburb_to_city[suburb]))
    # Then cities (longest first so "Banská Bystrica" wins over "Bystrica")
    for city in sorted(cities, key=len, reverse=True):
        pats.append((_place_pattern(city), city, ""))
    return pats


_TEXT_LOCATION_PATTERNS = _build_location_patterns()


def _extract_location_from_text(text: str) -> str:
    """Find the known Slovak city/suburb in rendered detail-page text.

    Names match in the nominative and, after "v"/"vo", in the locative
    ("v Nitre", "v Košiciach" — see scraper/slovak_cases).

    A suburb wins over a city, but a name that only occurs inside a longer
    known name is part of that name, not a place of its own: the "Nové Mesto"
    in "Nové Mesto nad Váhom" or "Kysucké Nové Mesto" is not Bratislava's.
    Checking suburbs first used to send both towns to Bratislava's Nové Mesto
    and its 13 €/m² rent.

    Address is almost always near the top of the page; trim the search window
    to keep this O(1) per listing.
    """
    if not text:
        return ""
    snippet = text[:4000]
    hits = [
        (*_place_span(m), rank, m.group("loc") is None)
        for rank, (pattern, _, _) in enumerate(_TEXT_LOCATION_PATTERNS)
        for m in pattern.finditer(snippet)
    ]
    hits = [
        (start, end, rank) for start, end, rank, nominative in hits
        if not any(s <= start and end <= e and e - s > end - start
                   for s, e, _, _ in hits)
        and not (nominative and _NOT_HERE_BEFORE_RE.search(
            snippet[max(0, start - _NOT_HERE_LOOKBACK):start]))
    ]
    if not hits:
        return ""
    # The first place the text names, in text order — not the longest name
    # anywhere in it. A regional hub counts only when nothing else is named.
    in_order = [rank for _, _, rank in sorted(hits)]
    first = next((r for r in in_order
                  if _TEXT_LOCATION_PATTERNS[r][1] not in _HUB_CITIES), in_order[0])
    _, name, parent = _TEXT_LOCATION_PATTERNS[first]
    if not parent:
        return name
    if name in _GENERIC_CITY_PARTS and not _MENTIONS_BRATISLAVA.search(snippet):
        cities = [_TEXT_LOCATION_PATTERNS[r][1] for r in in_order
                  if not _TEXT_LOCATION_PATTERNS[r][2]]
        if cities:
            parent = cities[0]
    return f"{name}, {parent}"


@functools.lru_cache(maxsize=1)
def _municipality_names() -> frozenset:
    """Every Slovak municipality's name, lower-cased, diacritics kept."""
    from engine import regional_prices as rp
    try:
        with open(rp._MUNI_PATH, encoding="utf-8") as f:
            return frozenset(n.lower() for n in json.load(f)["municipalities"])
    except (OSError, ValueError, KeyError):
        return frozenset()        # regional_prices logs an unreadable list


def _municipality_in_title(title: str) -> str:
    """A municipality named as a segment of its own in a title ("2-izbový byt,
    Lužianky"), or "". Its diacritics have to match — Banská Bystrica's part
    Sásová is not the village of Sasová — and names of up to four letters are
    left out ("Lúky" is Petržalka's too)."""
    from engine.regional_prices import municipality_okres
    for part in re.split(r"[,|;:()]|\s[-–]\s", title or ""):
        part = part.strip()
        if len(part) > 4 and part.lower() in _municipality_names() and municipality_okres(part):
            return part
    return ""


def _location_on_page(title: str, description: str, text: str, slug_url: str = "") -> str:
    """Where a detail page without a structured address says the flat is: its
    title, its own slug, its description, and only then the whole page. Every
    page's menu names a regional hub ("Byty Bratislava"), so a hub that only
    the page as a whole names is no answer: the district stays blank for the
    address step."""
    found = (_extract_location_from_text(title) or _municipality_in_title(title)
             or _parse_slug(slug_url).get("address", "")
             or _extract_location_from_text(description))
    if not found:
        found = _extract_location_from_text(text)
        if found in _HUB_CITIES:
            return ""
    return found


_POSTCODE_RE = re.compile(r"\d{3}\s?\d{2}")
_KRAJ_RE = re.compile(r"(?<!\w)kraj(?!\w)", re.IGNORECASE)
_OKRES_PREFIX_RE = re.compile(r"^(?:okres(?!\w)|okr\.)\s*", re.IGNORECASE)


def _village_of(address: str) -> str:
    """The village an address names right before its okres ("Hlavná 5, Ivanka
    pri Nitre, okres Nitra" → "Ivanka pri Nitre"), when the okres's town has a
    price median of its own; "" otherwise.

    Cut down to "Nitra", the village was judged against the city's median and
    rented at the city's rent. By its own name the engine finds its kraj's
    figures. Bratislavský kraj's villages are judged by their okres town
    either way, and an okres whose town has no median gives the kraj's."""
    from engine.regional_prices import (
        CITY_MEDIAN_PRICE_PER_M2, _fold, _municipality_index,
    )
    parts = [re.sub(r"^\d{3}\s?\d{2}\s+", "", _OKRES_PREFIX_RE.sub("", p.strip()))
             for p in (address or "").split(",")]
    parts = [p for p in parts
             if p and not _POSTCODE_RE.fullmatch(p) and not _KRAJ_RE.search(p)]
    if len(parts) < 2 or parts[-1].lower() not in CITY_MEDIAN_PRICE_PER_M2:
        return ""
    idx = _municipality_index()
    okres, village = _fold(parts[-1]), parts[-2]
    if (idx["okres_kraj"].get(okres) in (None, "BA") or _fold(village) == okres
            or okres not in idx["names"].get(_fold(village), ())):
        return ""
    return village


def _name_villages(source: str) -> int:
    """Give stored rows of villages their name back: rows whose district was
    cut down to the okres town (_village_of). A district that is anything
    else is left alone."""
    from database import get_conn
    from database.scores import _drop_cashflow_score
    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT id, address_raw, district FROM listings "
            "WHERE source=? AND address_raw LIKE '%,%' AND district NOT LIKE '%,%'",
            (source,)).fetchall()
        n = 0
        for row_id, address, district in rows:
            village = _village_of(address)
            town = _OKRES_PREFIX_RE.sub("", next(
                (p.strip() for p in reversed((address or "").split(","))
                 if p.strip() and not _POSTCODE_RE.fullmatch(p.strip())
                 and not _KRAJ_RE.search(p)), ""))
            if village and (district or "").strip().lower() == town.lower():
                conn.execute("UPDATE listings SET district=? WHERE id=?", (village, row_id))
                _drop_cashflow_score(conn, row_id)
                n += 1
        conn.commit()
    finally:
        conn.close()
    if n:
        log.info(f"  ↳ {n} {source} rows named by their village, not its okres town")
    return n


def _detail_district(address: str) -> str:
    """The district a detail page's address names.

    A known city part keeps its city ("Petržalka, Bratislava"), as bazos,
    _parse_slug and the backfills store it, so engine.match_rent_key finds the
    part's rent and median: the last comma part alone was "Bratislava". A
    JSON-LD address ending in its region or postcode ("…, Košický kraj, 040
    01") gives the town named before them. The last part still wins when it
    is the found town with more detail ("Bratislava III", "Košice-Juh").

    The address's own last part (its okres, "okres " dropped) decides the
    town: a town named earlier in it — the first word of a village ("Martin
    nad Žitavou, okres Zlaté Moravce"), the city in an okres name ("Valaliky,
    okres Košice-okolie") — only refines it to a city part of that same town
    ("Petržalka, Bratislava"), or places the same city part ("Košice, Staré
    Mesto" is Košice's). A village in the okres of a town with a median of
    its own stays that village (_village_of).
    """
    address = address or ""
    village = _village_of(address)
    if village:
        return village
    parts = [_OKRES_PREFIX_RE.sub("", p.strip()) for p in address.split(",")]
    parts = [p for p in parts
             if p and not _POSTCODE_RE.fullmatch(p) and not _KRAJ_RE.search(p)]
    last = parts[-1] if parts else ""
    found = _extract_location_from_text(address)
    own = _extract_location_from_text(last)
    if (own and found != own and not found.endswith(", " + own)
            and found.split(", ")[0] != own.split(", ")[0]
            and not (", " not in found
                     and any(p.strip().lower() == found.lower()
                             for p in address.split(",")[:-1]))):
        found = own
    if not found:
        return last
    if last.lower().startswith(found.lower()) and len(last) > len(found):
        return last
    return found


def _apply_detail(listing: dict, detail: dict) -> None:
    """Overlay enrichment data onto a minimal listing record."""
    if detail.get("title") and not listing.get("title"):
        listing["title"] = detail["title"][:200]
    if detail.get("description") and not listing.get("description"):
        # Stored for modules/description_enrichment to parse later; capped so a
        # pathological listing can't bloat the row.
        listing["description"] = detail["description"][:8000]
    if detail.get("price"):
        listing["price_eur"] = detail["price"]
    if detail.get("size"):
        listing["size_m2"] = detail["size"]
    if detail.get("rooms"):
        listing["rooms"] = detail["rooms"]
    if detail.get("address"):
        listing["address_raw"] = detail["address"]
        listing["district"] = _detail_district(detail["address"])
    if detail.get("energy"):
        listing["energy_class"] = detail["energy"]
    if detail.get("image"):
        listing["primary_image_url"] = detail["image"]
        listing["image_urls"] = detail["image"]
    if detail.get("pin"):
        listing["lat"], listing["lng"] = detail["pin"]

    # Slug fallback — covers "PREMIUM"-titled paid listings and JSON-LD blobs
    # that omit address. Always runs but only fills empty fields. The stored
    # URL is canonical and carries no slug, so the page's own slugged address
    # is used when the read found one.
    slug_data = _parse_slug(detail.get("slug_url") or listing.get("url", ""))
    cur_title = (listing.get("title") or "").strip().lower()
    if slug_data.get("title") and cur_title in _GENERIC_TITLES:
        listing["title"] = slug_data["title"][:200]
    if slug_data.get("address") and not listing.get("address_raw"):
        listing["address_raw"] = slug_data["address"]
    if slug_data.get("district") and not listing.get("district"):
        listing["district"] = slug_data["district"]

    # Rooms fallback — JSON-LD often omits numberOfRooms, but the title/slug
    # nearly always states it ("3-izbový byt ..."), and rooms drive the ±15%
    # per-m² rent multiplier in engine/financial.
    if not listing.get("rooms"):
        from scraper.textparse import rooms_from_title
        listing["rooms"] = rooms_from_title(listing.get("title") or "")


class _ApiCapture:
    """Collects listing-shaped JSON from every API response the browser sees.

    One instance is attached to the page for the whole run. take() drains it,
    so each phase (loading a search page, then walking its detail pages) reads
    only the responses that arrived during that phase.
    """

    def __init__(self):
        self.items: list[dict] = []

    def __call__(self, response):
        if response.status != 200:
            return
        ctype = response.headers.get("content-type", "")
        if "json" not in ctype:
            return
        # Capture any JSON from endpoints that look like listing APIs
        if not any(sig in response.url for sig in API_SIGNALS):
            return
        try:
            data = response.json()
            items = _extract_items_from_json(data)
            if items and _looks_like_listings(items):
                self.items.extend(items)
                log.info(f"    ✅ API hit: {response.url[:80]} → {len(items)} items")
        except Exception as e:
            # Most responses that pass the URL filter aren't listing JSON (or
            # their body is gone by now); this sniffer runs on every one of
            # them, so it says so at debug level only.
            log.debug(f"    not listing JSON: {response.url[:80]} ({type(e).__name__})")

    def take(self) -> list[dict]:
        out, self.items = self.items, []
        return out


def _open_browser(pw):
    """Launch one Chromium session for the whole run and wire up API capture.

    Launching a browser per search page cost a fresh Imperva handshake every
    time; reusing one session also keeps its cookies, so later pages look like
    continued browsing rather than 10 unrelated first visits.
    """
    browser = pw.chromium.launch(
        headless=True,
        args=[
            "--disable-blink-features=AutomationControlled",
            "--disable-dev-shm-usage",
            "--no-sandbox",
        ],
    )
    ctx = browser.new_context(
        user_agent=(
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        ),
        locale="sk-SK",
        viewport={"width": 1280, "height": 900},
        ignore_https_errors=True,
    )
    # Patch navigator.webdriver before page JS runs
    ctx.add_init_script("""
        Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
        Object.defineProperty(navigator, 'plugins',  { get: () => [1,2,3,4,5] });
        window.chrome = { runtime: {}, loadTimes: ()=>({}), csi: ()=>({}) };
    """)
    page = ctx.new_page()
    capture = _ApiCapture()
    page.on("response", capture)
    return browser, page, capture


def _scrape_page_playwright(page, capture, page_num: int,
                            seen_urls: set[str], fresh_urls: set[str]
                            ) -> tuple[list[dict], list[str], list[str], list[str]]:
    """Scrape one search page.

    Returns (listings to upsert, ids whose detail page we read, urls to touch,
    urls whose detail page showed the listing is gone).

    `seen_urls` is the run-wide dedupe set (extended in place). `fresh_urls`
    holds listings the DB already has complete recent data for: those come back
    in the third slot for a last_seen_at touch rather than as listings, since
    the only record we could build for them without opening the detail page is
    a bare card-text one that would overwrite what we already hold.
    """
    url = SEARCH_PAGE.format(page=page_num)
    capture.take()  # drop anything left over from the previous page

    try:
        page.goto(url, wait_until="networkidle", timeout=60000)
    except Exception as e:
        log.warning(f"    ⚠️  goto error: {e}")

    # Extra wait for any deferred XHR
    page.wait_for_timeout(3000)

    # A page still navigating (a WAF redirect, a client-side route change)
    # refuses content() and the link query: both are asked twice.
    html = _safe_content(page)
    now = datetime.now(timezone.utc).isoformat()
    results: list[dict] = []
    off_market: list[str] = []

    # ── Strategy 1: API interception gave full structured items ────────────
    search_items = capture.take()
    if search_items:
        results = _harvest_api_listings(search_items, seen_urls, now)
    else:
        # ── Strategy 2: DOM link extraction with /detail/ selector ─────────
        log.info("    No API JSON captured — trying DOM extraction...")
        links = _detail_links(page)
        log.info(f"    /detail/ links in DOM: {len(links)}")

        # ── Strategy 3: RSC chunk parsing from HTML source ─────────────────
        rsc_items = _parse_rsc_chunks(html)
        log.info(f"    RSC /detail/ URLs found: {len(rsc_items)}")

        # Dedupe on the CANONICAL url, not the raw href: the same listing is
        # linked under several marketing slugs, which all reduce to one row.
        for l in links:
            href = l.get("href", "")
            if not href or "/detail/" not in href:
                continue
            canon = _canonical_url(href)
            if canon in seen_urls:
                continue
            seen_urls.add(canon)
            if is_excluded_listing(l.get("text", ""), href):
                if is_off_market(l.get("text", ""), href):
                    off_market.append(canon)
                continue
            results.append(_minimal_listing(href, l.get("text", ""), now))
        for item in rsc_items:
            canon = _canonical_url(item["_url"])
            if canon in seen_urls:
                continue
            seen_urls.add(canon)
            if is_excluded_listing("", item["_url"]):
                continue
            results.append(_minimal_listing(item.get("_href") or canon, "", now))

    # ── Skip: listings the DB already holds complete recent data for. Drop
    # them from the upsert list entirely — all we have without opening the
    # detail page is card text, which would overwrite better stored values.
    touch_urls = [r["url"] for r in results if r["url"] in fresh_urls]
    if touch_urls:
        log.info(f"    Skipping {len(touch_urls)} detail pages already scraped recently")
        results = [r for r in results if r["url"] not in fresh_urls]

    # ── Enrichment: open each listing's detail page in same browser ────────
    enriched_ids: list[str] = []
    # A card now titled "REZERVOVANÉ …" is off the market: a row stored from
    # it goes back for deactivation like a gone listing.
    gone_urls: list[str] = off_market
    to_enrich = [r for r in results if not r.get("price_eur")]
    if to_enrich:
        log.info(f"    Enriching {len(to_enrich)} listings (detail pages)...")
        success = 0
        for i, listing in enumerate(to_enrich, 1):
            try:
                detail = _scrape_detail_page(page, listing["url"])
                if detail.get("gone"):
                    gone_urls.append(listing["url"])
                elif detail:
                    _apply_detail(listing, detail)
                    enriched_ids.append(listing["id"])
                    if detail.get("price"):
                        success += 1
            except Exception as e:
                log.warning(f"      [{i}] enrich error: {e}")
            if i % 10 == 0 or i == len(to_enrich):
                log.info(f"      progress {i}/{len(to_enrich)} (with price: {success})")

    # ── Gone: the detail page showed similar listings instead of this one.
    # Upserting it would re-activate the row, so it goes back for deactivation.
    if gone_urls:
        log.info(f"    {len(gone_urls)} listings gone (similar-listings page instead)")
        gone = set(gone_urls)
        results = [r for r in results if r["url"] not in gone]

    # ── Harvest: detail pages fire their own API calls (dev-project unit
    # lists, "similar listings"), each returning fully structured records for
    # listings the search page never showed. They were being captured and
    # dropped; keep the ones carrying a real URL.
    extra = _harvest_api_listings(capture.take(), seen_urls, now,
                                  require_url_field=True)
    if extra:
        log.info(f"    + {len(extra)} listings harvested from detail-page APIs")
        results.extend(extra)

    return results, enriched_ids, touch_urls, gone_urls


def check_reachable() -> tuple[int, str]:
    try:
        import requests as _req
        r = _req.get(SEARCH_PAGE.format(page=1), timeout=10,
                     headers={"User-Agent": "Mozilla/5.0"})
        return r.status_code, ""
    except Exception as e:
        return 0, str(e)


def deactivate_excluded(conn, rows) -> int:
    """Deactivate the (id, title, url) rows is_excluded_listing drops; how
    many. The caller commits."""
    off = [(rid,) for rid, title, url in rows if is_non_apartment(title, url)]
    gone = [(rid,) for rid, title, url in rows
            if is_off_market(title, url) and not is_non_apartment(title, url)]
    conn.executemany(
        "UPDATE listings SET is_active=0, price_eur=0, classification='WHITE' WHERE id=?", off)
    conn.executemany("UPDATE listings SET is_active=0 WHERE id=?", gone)
    return len(off) + len(gone)


def _deactivate_non_apartments(source: str = "nehnutelnosti") -> int:
    """Mark a source's listings as inactive when the title or URL reveals a
    non-apartment (rental, house, land, non-residential/commercial space, etc.).

    The site's own "byty" (apartments) search category doesn't fully exclude
    these — e.g. a "nebytový priestor" (non-residential unit) in the same
    building as a dev-project's apartments rides along in that project's unit
    list. This is the retroactive cleanup for rows already scraped before
    exclusion filtering ran at harvest time (see is_excluded_listing above).
    Also zeroes the price and sets classification='WHITE' so they drop out of
    the GREEN/YELLOW lists. A flat now titled "REZERVOVANÉ" or "PREDANÉ" is
    deactivated too, but it is a flat and its price was real: both stay.

    The match runs in Python through is_excluded_listing rather than as SQL
    LIKE clauses built from EXCLUDE_KEYWORDS: the keywords are mostly ASCII
    while titles keep their diacritics ("Predaj garáže"), and SQLite's LOWER()
    only folds ASCII, so LIKE '%garaz%' never matched those titles.
    """
    from database import get_conn
    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT id, title, url FROM listings WHERE source=? AND is_active=1", (source,)
        ).fetchall()
        n = deactivate_excluded(conn, rows)
        conn.commit()
    finally:
        conn.close()
    if n:
        log.info(f"  ↳ deactivated {n} {source} listings that are no flat for sale "
                 f"(title/url match)")
    return n


def _zero_bogus_prices() -> int:
    """Reset prices below the plausible-apartment threshold (deposits, monthly
    rents, per-m² figures) on existing nehnutelnosti rows so they re-classify
    as PENDING and stop polluting the GREEN list."""
    from database import get_conn
    conn = get_conn()
    try:
        n = conn.execute(
            "UPDATE listings SET price_eur=0, classification='PENDING' "
            "WHERE source='nehnutelnosti' AND price_eur > 0 AND price_eur < ?",
            (_PRICE_MIN,),
        ).rowcount
        conn.commit()
    finally:
        conn.close()
    if n:
        log.info(f"  ↳ zeroed {n} nehnutelnosti listings with bogus prices (< €{_PRICE_MIN:,})")
    return n


def _dedupe_canonical_urls() -> int:
    """Collapse pre-existing nehnutelnosti rows whose URLs differ only by the
    trailing marketing slug (e.g. /detail/.../X/zelene-vlcince vs /detail/.../X/).
    Keeps the row with the most data (price>0, then size>0) and deletes the rest.
    """
    from database import get_conn
    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT id, url, price_eur, size_m2 FROM listings WHERE source='nehnutelnosti'"
        ).fetchall()
        groups: dict[str, list[tuple]] = {}
        for r in rows:
            canon = _canonical_url(r[1] or "")
            groups.setdefault(canon, []).append(r)
        removed = 0
        for canon, group in groups.items():
            if len(group) <= 1:
                continue
            # Pick winner: most data first (price>0 + size>0 > price>0 > anything).
            group.sort(key=lambda r: ((r[2] or 0) > 0, (r[3] or 0) > 0), reverse=True)
            winner = group[0]
            for loser in group[1:]:
                conn.execute("DELETE FROM listings WHERE id=?", (loser[0],))
                removed += 1
            # Make sure the winner stores the canonical URL.
            if winner[1] != canon:
                conn.execute(
                    "UPDATE listings SET url=? WHERE id=?", (canon, winner[0])
                )
        conn.commit()
    finally:
        conn.close()
    if removed:
        log.info(f"  ↳ removed {removed} nehnutelnosti duplicate-slug rows")
    return removed


def _backfill_blank_districts() -> int:
    """Resolve district for rows that still have none, trying every source we
    have — not just the URL slug.

    This used to try _parse_slug(url) alone, which only recognises the ~90
    towns in _SLUG_CITIES and only when the URL's own marketing slug happens
    to name one. By the time a row reaches this function with a blank
    district, _apply_detail() already tried that exact slug fallback at scrape
    time (see _apply_detail below) — so re-running only the slug parser here
    was close to a no-op and left a listing permanently stuck on the €6.50/m²
    rent default whenever its slug was a generic marketing name
    ("moderny-3-izbovy-byt") even though its title, description or
    address_raw plainly named the city. _extract_location_from_text scans
    those independently and catches many of those cases.

    A row filled here loses its cashflow score, which was worked out on the
    blank-district default rent (see database.fill_blank_district).
    """
    _name_villages("nehnutelnosti")
    from database import get_conn, fill_blank_district
    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT id, url, title, address_raw, description FROM listings "
            "WHERE source='nehnutelnosti' AND (district IS NULL OR district='')"
        ).fetchall()
        updated = 0
        for row_id, url, title, addr_raw, description in rows:
            slug_data = _parse_slug(url or "")
            district = slug_data.get("district", "")
            address = slug_data.get("address", "")
            if not district:
                for text in (addr_raw, description, title):
                    matched = _extract_location_from_text(text or "")
                    if matched:
                        district = matched
                        address = matched
                        break
            if not district:
                continue
            new_addr = addr_raw or address or district
            if not fill_blank_district(conn, row_id, district, new_addr):
                continue
            # Only overwrite title when the current one is a generic placeholder,
            # and only a slug-derived title (not a bare city/suburb match) is
            # worth using in its place.
            cur_title = (title or "").strip().lower()
            if slug_data.get("title") and cur_title in _GENERIC_TITLES:
                conn.execute(
                    "UPDATE listings SET title=? WHERE id=?",
                    (slug_data["title"][:200], row_id),
                )
            updated += 1
        conn.commit()
    finally:
        conn.close()
    if updated:
        log.info(f"  ↳ backfilled district on {updated} nehnutelnosti rows")
    return updated


def run(max_pages: int = 10) -> int:
    if not _check_playwright():
        raise RuntimeError(
            "Playwright is required for nehnutelnosti.sk (Imperva WAF bypass).\n"
            "Run:  pip install playwright && playwright install chromium"
        )

    from playwright.sync_api import sync_playwright

    log.info(f"🔍 Nehnutelnosti.sk ({max_pages} pages, Playwright)...")
    total = 0

    # Listings we already hold complete, recent data for — seen again below so
    # last_seen_at stays current, but their detail page is not re-opened.
    fresh_urls = get_fresh_detail_urls("nehnutelnosti", max_age_days=DETAIL_REFRESH_DAYS)
    if fresh_urls:
        log.info(f"  {len(fresh_urls)} listings already enriched in the last "
                 f"{DETAIL_REFRESH_DAYS} days — their detail pages will be skipped")
    seen_urls: set[str] = set()
    touched = 0
    gone = deactivated = 0
    failed: list[str] = []

    with sync_playwright() as pw:
        browser, page, capture = _open_browser(pw)
        try:
            for p in range(1, max_pages + 1):
                # One page that fails (a redirect, a lost connection) must not
                # take the remaining pages and the cleanup with it.
                try:
                    listings, enriched_ids, touch_urls, gone_urls = _scrape_page_playwright(
                        page, capture, p, seen_urls, fresh_urls
                    )
                except Exception as e:
                    failed.append(f"{type(e).__name__}: {str(e)[:200]}")
                    log.warning(f"  Page {p}: not read ({failed[-1]})")
                    time.sleep(SCRAPE_DELAY_SEC)
                    continue
                for l in listings:
                    # Detail-page enrichment (_apply_detail, above) can reveal a
                    # real title for the first time — e.g. a card that showed no
                    # text or a generic "PREMIUM" label turns out to be a
                    # "Nebytový priestor" — so exclusion is checked again here,
                    # after enrichment, not just at harvest time.
                    if is_excluded_listing(l.get("title", ""), l.get("url", "")):
                        if is_off_market(l.get("title", ""), l.get("url", "")):
                            gone_urls = gone_urls + [l["url"]]
                        continue
                    try:
                        upsert_listing(l)
                        total += 1
                    except Exception as e:
                        log.warning(f"    DB error: {e}")
                # Stamp only after the upsert, so a row always exists to stamp.
                mark_details_enriched(enriched_ids)
                touched += touch_listings(touch_urls)
                gone += len(gone_urls)
                deactivated += deactivate_listings(gone_urls)
                log.info(f"  Page {p}: {len(listings)} found")
                time.sleep(SCRAPE_DELAY_SEC)
        finally:
            browser.close()

    # A run where every listing was already fresh upserts nothing — that's the
    # skip working, not a broken scraper. Only a run that saw nothing at all
    # means the extraction strategies have stopped matching the site.
    if failed:
        log.warning(f"  {len(failed)} of {max_pages} search pages could not be read")
    if total == 0 and touched == 0 and gone == 0:
        if failed:
            raise RuntimeError(f"Nehnutelnosti: no listings, and {len(failed)} of {max_pages} "
                               f"search pages could not be read — {failed[-1]}")
        raise RuntimeError(
            "Nehnutelnosti: 0 listings after Playwright scrape.\n"
            "Run dev/debug_playwright.py (a visible browser) to inspect the live page."
        )
    _deactivate_non_apartments()
    _dedupe_canonical_urls()
    _zero_bogus_prices()
    _backfill_blank_districts()
    from engine.regional_prices import (
        zero_below_regional_floor, zero_above_regional_ceiling,
    )
    zero_below_regional_floor("nehnutelnosti")
    zero_above_regional_ceiling("nehnutelnosti")
    log.info(f"✅ Nehnutelnosti done. {total} upserted, "
             f"{deactivated} gone listings deactivated on sight.")
    return total


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    init_db()
    run(max_pages=2)
