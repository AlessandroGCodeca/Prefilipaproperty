"""
scraper/textparse.py — tiny shared text-parsing helpers for the scrapers.

rooms_from_title() exists because the rooms-aware rent multiplier in
engine/financial (1-izb 1.15×, 3-izb 0.92×, …) only fires when a listing has a
rooms count — but bazos/topreality never provide one structurally, and
nehnutelnosti only sometimes ships it in JSON-LD. The count is almost always
sitting in the title ("3-izbový byt", "2-izb. byt", "garsónka"), so parse it
from there as a fallback.

EXCLUDE_KEYWORDS is shared for the same reason: each site's search page mixes
apartments-for-sale with rentals, houses, land, garages and non-residential
space, and a keyword added to catch one of those on one site needs to catch it
on every site — otherwise the list quietly drifts out of sync per scraper.
"""

import re
import unicodedata

# Skip these — a site's "apartments for sale" search/category still mixes in
# rentals, houses, land, garages, and non-residential/commercial space. Each
# entry is a word stem matched at the start of a word in a listing's title and
# URL, so a single entry catches every Slovak grammatical declension of the
# word (e.g. "nebytov" catches nebytový/nebytové/nebytovej/nebytových
# priestor(y)). See matches_keywords for when a match counts.
EXCLUDE_KEYWORDS = (
    "prenajom",   # rental
    "prenajm",    # "prenajmem byt"
    "podnaj",     # sublet (podnájom, do podnájmu)
    "rodinn",     # rodinný dom = house
    "pozem",      # pozemok/pozemku/pozemky — land plot in any declension
    "zahrad",     # garden / land plot (záhrada)
    "garaz",      # garage
    "kancelar",   # office
    "chal", "chat",  # cottages
    "obchodn",    # commercial
    "sklado",     # storage
    "administr",  # administrative space
    "statie",     # parking spot
    "vikend",     # weekend cottage
    "budov",      # building (budova)
    "kaviar",     # café (kaviareň)
    "reštaur",    # restaurant
    "hotel",      # hotel
    "penzion",    # guesthouse
    "zrub",       # log cabin / chalet (zrub, zrubu)
    "zastavan",   # "v zastavanom území" — construction-zone/built-up-area plots
    "dražb",      # dražba — auction (often non-apartment property)
    "viacúčelov", "viacucelov",  # multi-purpose building, not apartment
    "nebytov",    # nebytový priestor / nebytové priestory — non-residential unit
)

# The keywords that exclude wherever they stand. They say what kind of deal or
# what legal kind of unit this is, and that stays true when the title also
# says "byt": "Byt v dražbe" is an auction, "Prenájom bytu" a rental, an
# "apartmán" in a hotel or an administrative building a non-residential unit.
# Every other keyword names a kind of property, and those also turn up in a
# flat's own listing — as what comes with it ("byt s garážou", "so záhradou")
# or as its street (Obchodná, Záhradnícka, Skladová).
ALWAYS_EXCLUDE_KEYWORDS = (
    "prenajom", "prenajm", "podnaj", "dražb", "nebytov", "zastavan", "hotel", "penzion",
    "administr", "viacúčelov", "viacucelov",
)


def strip_diacritics(text: str) -> str:
    """Fold Slovak diacritics away so "Voľný"/"Volny" and "izbový"/"izbovy"
    match the same pattern."""
    return "".join(
        c for c in unicodedata.normalize("NFD", text)
        if unicodedata.category(c) != "Mn"
    )


# Kept for callers that used the private name before it was made public.
_strip_diacritics = strip_diacritics


def _fold(text: str) -> str:
    return strip_diacritics((text or "").lower())


_ALWAYS_STEMS = frozenset(_fold(k) for k in ALWAYS_EXCLUDE_KEYWORDS)

# The words for a rental. scraper/rentals.py reads the ads they name.
RENTAL_KEYWORDS = ("prenajom", "prenajm", "podnaj")
# A flat for sale that can be let, or is let already, is what a buy-to-let
# buyer looks for: "vhodný na prenájom", "s možnosťou prenájmu", "predaj bytu
# s prenájomníkom". The word is then no kind of deal.
_LET_LATER_RE = re.compile(
    r"(?<![^\W\d_])(?:predaj|predam)[^\W\d_]*(?![^\W\d_]).*$"
    r"|(?<![^\W\d_])(?:vhodn|idealn|urcen|moznost|vyborn|skvel|vynos)[^\W\d_]*"
    r"(?:[\s\-–]+[^\W\d_]+){0,3}[\s\-–]+$"
    r"|(?<![^\W\d_])(?:s|so)[\s\-–]+$", re.S)
_TENANT_RE = re.compile(r"(?:pre|pod)najom(?:nik|c)")
# "pri hoteli", "oproti obchodnému centru", "v novej budove": where the flat
# is, not what it is.
_NEXT_TO_RE = re.compile(
    r"(?<![^\W\d_])(?:pri|oproti|vedla|blizko|nedaleko|nad|pod|za|od|k|ku)"
    r"(?:[\s\-–]+[^\W\d_]+)?[\s\-–]+$")
_IN_OR_NEXT_TO_RE = re.compile(
    r"(?<![^\W\d_])(?:v|vo|pri|oproti|vedla|blizko|nedaleko|nad|pod|za|od|k|ku)"
    r"(?:[\s\-–]+[^\W\d_]+)?[\s\-–]+$")
_HOTEL_STREET_RE = re.compile(r"(?:hotel|penzion)ov(?:a|ej)(?![^\W\d_])")
_GARDEN_CITY_RE = re.compile(r"zahradn[^\W\d_]*[\s\-–]+mest")

# The flat itself, as a noun: byt in every case (bytu, byte, bytom, byty,
# bytov, bytmi, bytoch) and bytík, garsónka/garzónka/garsoniéra, apartmán,
# mezonet, loft, penthouse. Whole words only, so the adjective "bytový" (as in
# "bytový dom", a block of flats) and "nebytový" are not the noun.
_APARTMENT_NOUN_RE = re.compile(
    r"(?<![^\W\d_])(?:"
    r"byt(?:u|e|om|y|ov|mi|och|ik|ika|iku|iky|ikom|ikov)?"
    r"|gar[sz]on(?:k|ier)[^\W\d_]*"
    r"|apartman(?:u|e|om|y|ov|mi|och)?"
    r"|mezonet[^\W\d_]*|loft[^\W\d_]*|penthouse[^\W\d_]*"
    r")(?![^\W\d_])")

_WORD_REST_RE = re.compile(r"[^\W\d_]*")
# A street name is followed by "ulica"/"ul." or by a house number that ends the
# phrase ("Záhradnícka 45, Ružinov" — not "Garáž 18 m2"), or comes after
# "ul."/"ulica"/"na ulici".
_STREET_AFTER_RE = re.compile(
    r"[\s\-–]+(?:ul|ulic[^\W\d_]*)(?![^\W\d_])"
    r"|\s+\d{1,4}[a-z]?(?:/(?:\d{1,4}[a-z]?|[a-z]))?\s*(?:[,;)]|$)",
    re.M)
_STREET_BEFORE_RE = re.compile(r"(?<![^\W\d_])(?:ul|ulic[^\W\d_]*)[\s.\-–]*$")


def keyword_pattern(keywords) -> "re.Pattern[str]":
    """One regex for a list of word stems, matched against diacritic-folded
    lowercase text. A stem may carry any ending (that is how a single entry
    catches every declension) but must START a word: matched anywhere, "chal"
    excluded every flat in Michalovce and on Michalská, and "budov" every
    "novovybudovaný" new build. A digit or punctuation before the stem still
    counts as a boundary, so URL slugs ("predaj-garaz") match."""
    stems = sorted({_fold(k) for k in keywords}, key=len, reverse=True)
    return re.compile(r"(?<![^\W\d_])(?:" + "|".join(map(re.escape, stems)) + ")")


def _is_street_name(text: str, start: int) -> bool:
    end = _WORD_REST_RE.match(text, start).end()
    return bool(_STREET_AFTER_RE.match(text, end)
                or _STREET_BEFORE_RE.search(text, 0, start))


# "záhradný byt" — a garden flat, an ordinary flat for sale: the adjective
# followed by the flat's own noun, with at most a few room/layout tokens in
# between ("Záhradný 2-izbový byt", "3i záhradný byt", "záhradného bytu").
_FLAT_NOUN_AHEAD = (r"[^\W\d_]*[\s\-–]+(?:[^\s\-–]*(?:\d|izb)[^\s\-–]*[\s\-–]+){0,3}"
                    r"(?=" + _APARTMENT_NOUN_RE.pattern + r")")
_GARDEN_FLAT_RE = re.compile(r"zahradn" + _FLAT_NOUN_AHEAD)

# A free-text title (Bazoš) often names the flat by its room count alone:
# "Predám 3-izbový s garážou", "2i so záhradkou", "2,5 izbový + parkovacie
# státie". A room count before a garage, garden, parking space or plot names
# the flat as "byt" does — unless a house or cottage is named before the
# accessory ("4-izbový dom s garážou", "5i RD so záhradou").
_ACCESSORY_STEMS = frozenset({"garaz", "zahrad", "statie", "pozem"})
_ROOM_COUNT_RE = re.compile(
    r"(?<![\w.,])[1-6](?:[.,]5)?(?:\s*[-–]?\s*izb[^\W\d_]*|[-–]?i)(?![^\W\d_])"
    # "4-izbová drevostavba / novostavba / radovka / usadlosť / kúria", "4-izbový
    # murovaný objekt" is a house; "3-izbový v novostavbe" is a flat in one.
    r"(?![\s\-–.]*(?:(?!(?:v|vo|na|s|so|a|po|pri|pred|za)[\s\-–.])[^\W\d_]+[\s\-–.]+)?"
    r"(?:drevostavb|novostavb|stavb|radovk|usadlost|kuri|objekt|nehnutel|dvojgener))")
_HOUSE_NOUN_RE = re.compile(
    r"(?<![^\W\d_])(?:dom|domu|domom|domcek[^\W\d_]*|dvojdom[^\W\d_]*|rd"
    r"|bungalov[^\W\d_]*|chat[^\W\d_]*|chal[^\W\d_]*|vil[^\W\d_]*"
    r"|rodinn[^\W\d_]*)(?![^\W\d_])")


def _excludes(text: str, m: "re.Match[str]") -> bool:
    """Whether one keyword hit in `text` (folded) makes it a non-apartment.

    A property keyword after the flat's own noun describes the flat — "3-izbový
    byt s garážou", "byt so záhradou", "2-izb. byt, Obchodná" — while one before
    it is what the listing is: "Garáž pri byte", "Rodinný dom s 2 bytmi". A
    room count names the flat too when a garage, garden, parking space or plot
    follows it ("Predám 3-izbový s garážou"), but not a house ("4-izbový dom s
    garážou"). A street name ("Obchodná ulica", "ul. Skladová", "Záhradnícka
    45") is never the property, nor is "záhradný" when it describes the flat
    ("Záhradný 2-izbový byt"). ALWAYS_EXCLUDE_KEYWORDS count wherever they are,
    but for a flat for sale that can be let ("vhodný na prenájom") and a flat
    next to a hotel or on Hotelová street."""
    stem, start = m.group(0), m.start()
    if stem in RENTAL_KEYWORDS:
        return not (_TENANT_RE.match(text, start)
                    or _LET_LATER_RE.search(text[:start]))
    if stem in ("hotel", "penzion"):
        names_flat = (_APARTMENT_NOUN_RE.search(text, 0, start)
                      or _ROOM_COUNT_RE.search(text, 0, start))
        return not (names_flat and (_NEXT_TO_RE.search(text[:start])
                                    or _HOTEL_STREET_RE.match(text, start))
                    or _is_street_name(text, start))
    if stem in _ALWAYS_STEMS:
        return True
    if stem == "zahrad" and (_GARDEN_FLAT_RE.match(text, start)
                             or _GARDEN_CITY_RE.match(text, start)):
        return False
    if _APARTMENT_NOUN_RE.search(text, 0, m.start()):
        return False
    if ((stem in _ACCESSORY_STEMS or _IN_OR_NEXT_TO_RE.search(text[:start]))
            and _ROOM_COUNT_RE.search(text, 0, m.start())
            and not _HOUSE_NOUN_RE.search(text, 0, m.start())):
        return False
    return not _is_street_name(text, m.start())


def matches_keywords(pattern: "re.Pattern[str]", *texts: str) -> bool:
    """True when `pattern` (from keyword_pattern) names any of the texts as a
    non-apartment listing — see _excludes for when a hit counts.

    Text and keywords are both diacritic-folded: most keywords are ASCII
    ("garaz", "kancelar") while titles keep their diacritics ("Predaj garáže",
    "Kancelárske priestory"), and a nehnutelnosti URL (/detail/{id}) carries no
    ASCII slug to fall back on. Folding the keywords too keeps the diacritic
    ones ("reštaur", "dražb") matching, with or without the accents."""
    for t in texts:
        folded = _fold(t)
        if any(_excludes(folded, m) for m in pattern.finditer(folded)):
            return True
    return False


_EXCLUDE_RE = keyword_pattern(EXCLUDE_KEYWORDS)

# A share of a flat, not the flat (the Slovak twin of cz_common._SHARE_RE):
# "Predaj spoluvlastníckeho podielu 1/2 na byte", "Predám podiel na byte",
# "Predaj 2/3 podielu bytu", "Predám 1/2 bytu", "id. 1/2". The price is for
# part of the flat while its size is the whole flat's, so €/m² reads cheap.
# A flat's share of the land, of the common parts or of an accessory ("s
# podielom na pozemku", "spoluvlastnícky podiel na spoločných častiach domu",
# "s 1/2 podielom na garáži", "1/4 podielom na záhrade", "1/6 podielu na
# dvore", "1/8 podiel na parkovacom státí", "1/2 podiel na pivnici") is no
# sale of a share of the flat — unless the word describes the flat itself
# ("1/2 podielu záhradného bytu"). A floor ("1/2 poschodia", "2/2 podlažie")
# is no fraction of the flat. Words may be joined by hyphens, as in a URL slug
# ("predaj-podielu-na-byte").
_SEP = r"[\s\-–]+"
_NOT_LAND_OR_COMMON = (r"(?!\w)(?!" + _SEP + r"(?:\d{1,2}\s*/\s*\d{1,2}" + _SEP + r")?"
                       r"(?:na" + _SEP + r")?"
                       r"(?:pozem|spolocn|garaz|zahrad|dvor|parkov|stati|pivnic)"
                       r"(?!" + _FLAT_NOUN_AHEAD + r")"
                       # "… na parkovacom státí a byte" is a share of the flat too.
                       r"(?![^\W\d_]*(?:[\s,]+[^\W\d_]+){0,2}[\s,]+(?:a|aj|i)[\s,]+"
                       r"(?:na[\s,]+)?byt(?:e|u|om)?(?![^\W\d_])"
                       # "… na pozemku a byt je / má …" starts a new sentence.
                       r"(?![\s,]+(?:je|ma|bol|bola|bude|sa|presiel)(?![^\W\d_]))))")
_SHARE_RE = re.compile(
    r"(?<![^\W\d_])(?:predaj\w*|preda[mv]\w*|ponuk\w*)" + _SEP +
    r"(?:(?:id\.?|idealn\w*|spoluvlastn\w*)" + _SEP + r")?"
    r"(?:(?P<n1>\d{1,2})\s*/\s*(?P<d1>\d{1,2})" + _SEP + r")?"
    r"podiel\w*" + _NOT_LAND_OR_COMMON +
    r"|(?<![^\W\d_])(?:id\.|idealn\w*)\s*(?P<n2>\d{1,2})\s*/\s*(?P<d2>\d{1,2})(?!\d)"
    r"|(?<![\w/])(?P<n3>\d{1,2})\s*/\s*(?P<d3>\d{1,2})" + _SEP +
    r"(?:podiel\w*" + _NOT_LAND_OR_COMMON +
    r"|(?:(?:z|na)" + _SEP + r")?byt(?:u|e)?(?!\w))"
    r"|(?<![^\W\d_])spoluvlastnick\w*" + _SEP + r"podiel\w*" + _NOT_LAND_OR_COMMON +
    r"|(?<![^\W\d_])podiel\w*" + _NOT_LAND_OR_COMMON + _SEP + r"(?:na|z)" + _SEP +
    r"(?:[\w.]+" + _SEP + r"){0,2}byt(?:u|e|om)?(?!\w)")


_FRACTION_AFTER_RE = re.compile(r"\s*(\d{1,2})\s*/\s*(\d{1,2})(?!\d)")


_NARROW_NOT_LAND = (r"(?!\w)(?!" + _SEP + r"(?:\d{1,2}\s*/\s*\d{1,2}" + _SEP + r")?"
                    r"(?:na" + _SEP + r")?(?:pozem|spolocn))")
_NARROW_SHARE_RE = re.compile(_SHARE_RE.pattern.replace(_NOT_LAND_OR_COMMON, _NARROW_NOT_LAND))


def _is_share(folded: str) -> bool:
    if (not _APARTMENT_NOUN_RE.search(folded) and not _ROOM_COUNT_RE.search(folded)
            and _narrow_is_share(folded)):
        return True
    return _broad_is_share(folded)


def _narrow_is_share(folded):
    return _is_share_with(_NARROW_SHARE_RE, folded)


def _broad_is_share(folded):
    return _is_share_with(_SHARE_RE, folded)


def _is_share_with(rx, folded: str) -> bool:
    """True when the folded text sells a share of a flat. A fraction n/n
    ("podiel 1/1") is the whole flat, not a share of it."""
    for m in rx.finditer(folded):
        fractions = [(m.group(f"n{i}"), m.group(f"d{i}")) for i in (1, 2, 3)]
        after = _FRACTION_AFTER_RE.match(folded, m.end())
        if after:
            fractions.append(after.groups())
        if any(n and d and int(n) >= int(d) for n, d in fractions):
            continue
        return True
    return False


# Ads that sell nothing (any more). Agencies leave a sold or reserved flat's ad
# up and put the word at the front or the end of the title; private buyers and
# swappers post in the sale section, where "Kúpim … 110 000 €" is a budget and
# not an asking price. A reserved parking space is no reserved flat.
_STATUS = (r"(?:predan[yeai]|rezervovan[yeai]|rezervacia)(?![^\W\d_])"
           r"(?!\W+(?:parkov|garaz|stati|miest|mozn))")
_SLUG_END = r"(?:-r\d+)?(?:\.html|\.php|/|$)"
_OFF_MARKET_RE = re.compile(
    r"^\W*" + _STATUS + r"|[|:!(\[,*]\s*" + _STATUS + r"\s*(?:[|:!)\],*]|$)"
    r"|\s[-–]\s*" + _STATUS + r"|" + _STATUS + r"\W*$"
    r"|/" + _STATUS + r"|(?<=-)" + _STATUS + r"(?=" + _SLUG_END + r")")
_WANTED_RE = re.compile(r"(?:^\W*|/)(?:kupim|kupime|hladam|hladame|vymenim|vymenime|zamenim|zamena)(?![^\W\d_])")
_FOR_SALE_RE = re.compile(r"(?<![^\W\d_])(?:predam|predame|predaj|na predaj)(?![^\W\d_])")


def is_off_market(*texts: str) -> bool:
    """True when a title or URL says the flat is sold or reserved, or that the
    ad looks for a flat ("Kúpim", "Hľadám", "Vymením" without "predám")."""
    for t in texts:
        folded = _fold(t)
        if _OFF_MARKET_RE.search(folded):
            return True
        if _WANTED_RE.search(folded) and not _FOR_SALE_RE.search(folded):
            return True
    return False


# A house sold by its room count, or a whole block of flats, with none of the
# EXCLUDE_KEYWORDS in the title: "4-izbová drevostavba", "Predám dom,
# 4-izbový", "Bytový dom na predaj". "3-izbová novostavba" may well be a flat,
# and "2-izbový, dom po rekonštrukcii" is one.
_ROOMS_HOUSE_RE = re.compile(
    r"(?<![\w.,])[1-9][\s\-–.]*izb[^\W\d_]*[\s\-–.]+(?:[^\W\d_]+[\s\-–.]+)?"
    r"(?:drevostavb|radovk|usadlost|bungalov|dvojdom|(?:dom(?:u|cek)?|vil[auy])(?![^\W\d_]))")
_ROOMS_IN_HOUSE_RE = re.compile(r"[\s\-–.](?:v|vo|na|s|so|a|po|pri|pred|za)[\s\-–.]")
_HOUSE_SALE_RE = re.compile(
    r"^\W*(?:(?:(?:na[\s\-–]+)?preda[jm][^\W\d_]*|ponuk[^\W\d_]*)[\s\-–]+){1,2}"
    r"(?:[^\W\d_]+[\s\-–]+)?(?:dom|domu|vil[auy]|domcek[^\W\d_]*|dvojdom[^\W\d_]*|radovk[^\W\d_]*"
    r"|drevostavb[^\W\d_]*|bungalov[^\W\d_]*|usadlost[^\W\d_]*)(?![^\W\d_])"
    r"|^\W*(?:dom|radovka|drevostavba|bungalov|usadlost)\s*(?:[,;:|–-]|$)")
_BLOCK_OF_FLATS_RE = re.compile(r"(?<![^\W\d_])bytov(?:y|eho)[\s\-–]+dom(?:u)?(?![^\W\d_])")
_IN_THE_BLOCK_RE = re.compile(r"(?<![^\W\d_])(?:v|vo|pri|na|do|za)[\s\-–]+(?:[^\W\d_]+[\s\-–]+)?$")
_FLAT_COUNT_RE = re.compile(r"\d+[\s\-–]+bytov(?![^\W\d_])")


def _is_house(title: str) -> bool:
    """A house or a whole block named without an EXCLUDE_KEYWORDS word. For
    titles only: a project's URL slug ("dom-nad-jazerom") names its flats."""
    folded = _fold(title).strip()
    if folded.startswith(("http", "/")):
        return False
    block = _BLOCK_OF_FLATS_RE.search(folded)
    if block and not _IN_THE_BLOCK_RE.search(folded[:block.start()]):
        rest = _FLAT_COUNT_RE.sub(" ", folded)
        if not _APARTMENT_NOUN_RE.search(rest) and not _ROOM_COUNT_RE.search(rest):
            return True
    if _APARTMENT_NOUN_RE.search(folded):
        return False
    m = _ROOMS_HOUSE_RE.search(folded)
    if m and not _ROOMS_IN_HOUSE_RE.search(m.group(0)):
        return True
    return bool(_HOUSE_SALE_RE.search(folded))


def is_excluded_listing(*texts: str) -> bool:
    """True when any of the given strings (title, URL, …) names a
    non-apartment listing per EXCLUDE_KEYWORDS (see matches_keywords), a
    house (_is_house), the sale of a share of a flat (_SHARE_RE), or an ad
    with no flat for sale in it (is_off_market)."""
    return is_off_market(*texts) or is_non_apartment(*texts)


def is_non_apartment(*texts: str) -> bool:
    """is_excluded_listing without the sold, reserved and wanted ads."""
    if any(_is_share(_fold(t)) for t in texts):
        return True
    return any(_is_house(t or "") for t in texts) or matches_keywords(_EXCLUDE_RE, *texts)


# "3-izbový", "3 izbový", "3-izb.", "3izb", "3 - izbovy" … (diacritics stripped
# before matching, so izbový/izbovy both hit).
# "1,5-izbový" is a room and a half — never 5 rooms. A half room counts as a
# room (the conservative side of both the rent and the median multipliers).
# Also "3. izbový" (not "na poschodí 3. Izby …"), "3i" / "3-i", and the count
# as a word: "dvojizbový", "troj-izbový".
_IZB_RE = re.compile(
    r"(?<![\d.,])([1-6])(?:\s*[.,]\s*(5))?"
    r"(?:\s*[-–]?\s*izb|\s*\.\s*izb(?:ov|ak|\.|\b)|[-–]?i(?![^\W\d_]))"
    r"|(?<![^\W\d_])(jedno|dvoj|troj|stvor|pat|sest)[\s\-–]*izb", re.I)
_ROOM_WORDS = {"jedno": 1, "dvoj": 2, "troj": 3, "stvor": 4, "pat": 5, "sest": 6}
# Garsónka / garzónka / garsoniéra == studio == 1 room.
_GARSONKA_RE = re.compile(r"\bgar[sz]on(?:k|ier)", re.I)


# Plausible apartment floor area. Anything outside this is some other number
# that happens to be followed by "m" — a balcony, a cellar, a distance.
APARTMENT_MIN_M2 = 15.0
APARTMENT_MAX_M2 = 500.0

# A number as an ad writes an area: "58", "46,41", and "1 250" with its
# thousands set apart — read as "250", a plot became a 250 m² flat. The "01"
# of a postcode ("851 01 120 m2") is no thousand.
AREA_NUMBER = r"(?<!\d)(?<!\d[.,])((?:[1-9]\d{0,2}(?:[ \xa0\u202f]\d{3})+|\d{1,4})(?:[.,]\d+)?)"
# "58 m²", "58m2". The unit is explicit, so this is the trustworthy form.
_AREA_M2_RE = re.compile(AREA_NUMBER + r"\s*m(?:²|2)(?!\w)", re.I)
# "58 m" with no superscript. Also matches "s 6m logiou" — a 6 m² loggia, not
# a 6 m² flat — so this form is only consulted after the one above fails.
# A distance in metres is no area: "300 m od zastávky", "200 m k lesu",
# "100 m do centra", "150 m pešo", "200 m za rohom". But "za" before a price
# is "for": "byt 58 m za 129 000 €", "2+kk 54 m za 15 000 Kč".
_PRICE_AHEAD = (r"\s*(?:cenu\s*)?\d[\d\s\xa0.,]*(?:(?:tis|mil)[^\W\d_]*\.?\s*)?"
                r"(?:€|eur|kč|czk|,-)")
_AREA_BARE_M_RE = re.compile(
    AREA_NUMBER + r"\s*m\b"
    r"(?!\s*(?:od|k|ku|do|pred|chodze|chôdze|pesi|peši|peso|pešo)\b)"
    r"(?!\s*za\b(?!" + _PRICE_AHEAD + r"))", re.I)


# A bare "N m" right after a parking space, garage, stop, shop, garden or
# terrace named on its own is its size or a distance ("Parkovanie 100 m za
# 30 €", "Terasa 40 m"), not the flat's — "byt so záhradou 72 m" (with a
# garden) still gives the flat's.
_NOT_FLAT_AREA_BEFORE_RE = re.compile(
    r"(?<![^\W\d_])(?:garaz|parkovanie|parkovani|parkovisko|statie|stani|mhd|zastavka"
    r"|obchod|zahrada|zahradka|pivnica|sklep|pozemok|pozemek|terasa)[\s:-]*$")


def _not_flat_area_before(text: str) -> bool:
    return bool(_NOT_FLAT_AREA_BEFORE_RE.search(_fold(text)))


# What "N m2" measures when one of these is right before it: a garden, terrace
# or plot, a small space that comes with the flat, or one of its rooms.
_BIG_ACCESSORY = r"(?:pred)?zahrad(?!nic)|teras|pozem|dvor"
_SMALL_ACCESSORY = (r"balk|logg|lodz|pivnic|sklep|komor|garaz|stati[ea]|statim|stani|parkov"
                    r"|obyvac|kuchyn|spaln|loznic|kupeln|koupeln|chodb|predsien")
_ACCESSORY_BEFORE_RE = re.compile(
    r"(?P<link>(?<!\w)(?:s|so|se|vratane|vcetne|bez)\s+(?:[^\W\d_]+\s+)?)?"
    r"(?<!\w)(?:(?P<big>" + _BIG_ACCESSORY + r")|(?:" + _SMALL_ACCESSORY + r"))[^\W\d_]*"
    r"(?:[\s:(\-–]+(?:s|so|o|vo|je|ma|cca|velk[^\W\d_]*|vymer[^\W\d_]*|rozloh[^\W\d_]*"
    r"|ploch[^\W\d_]*))*[\s:(\-–]*$")
# … or right after it, "s 40 m2 terasou".
_ACCESSORY_AFTER_RE = re.compile(
    r"\s*(?:velk[^\W\d_]*\s+)?(?:" + _BIG_ACCESSORY + r"|" + _SMALL_ACCESSORY + r")")
_WITH_BEFORE_RE = re.compile(r"(?:(?<!\w)(?:s|so|se|vratane|vcetne|plus|a)|\+)\s*$")
# The flat's own: "úžitková plocha bytu 64 m2", "byt má 58 m2", "3-izbový 74
# m2", "2+kk 54 m2".
_OWN_AREA_BEFORE_RE = re.compile(
    r"(?<!\w)(?:"
    r"(?:uzitkov|podlahov|celkov|obytn)[^\W\d_]*\s+(?:ploch|vymer|rozloh)[^\W\d_]*(?:\s+byt[^\W\d_]*)?"
    r"|(?:ploch|vymer|rozloh)[^\W\d_]*\s+byt[^\W\d_]*"
    r"|(?:byt(?:u|e|om)?|gar[sz]on[^\W\d_]*|apartman[^\W\d_]*|mezonet[^\W\d_]*"
    r"|[1-6][\s\-–.]*izb[^\W\d_]*\.?|[1-6][\s-]?i|\d\s*\+\s*(?:kk|\d))"
    r"(?:\s+[^\W\d_]+\.?){0,2}"
    r")[\s:\-–(]*$")


def _area_value(number: str) -> float:
    return float(re.sub(r"[ \xa0\u202f]", "", number).replace(",", "."))


def _is_accessory_area(text: str, m: "re.Match[str]", value: float) -> str:
    """Whose the area at `m` is. Empty: it may be the flat's. "with": the size
    of a space that comes with the flat, or of the flat that has it ("byt so
    záhradou 72 m2" — read as the flat's when the ad states no other).
    "other": only the garden's, terrace's or plot's ("záhrada 120 m2")."""
    before = _fold(text[max(0, m.start() - 60):m.start()])
    hit = _ACCESSORY_BEFORE_RE.search(before)
    if hit:
        link = (hit.group("link") or "").split(" ")[0]
        if link in ("vratane", "vcetne", "bez"):
            return ""                    # "úžitková plocha vrátane terasy 90 m2"
        if hit.group("big"):
            return "with" if link else "other"
        # No balcony or cellar is this big: "byt s balkónom 64 m2" is the flat.
        return "" if link and value >= 30 else "with"
    if (_ACCESSORY_AFTER_RE.match(_fold(text[m.end():m.end() + 40]))
            and _WITH_BEFORE_RE.search(before)):
        return "with"
    return ""


def area_from_text(text: str, min_m2: float = APARTMENT_MIN_M2,
                   max_m2: float = APARTMENT_MAX_M2, prefer_own: bool = True,
                   bare_m: bool = True) -> float:
    """The flat's area in `text`, or 0.0.

    Every match is checked against the plausible range rather than just the
    first one, because listings routinely state a balcony or cellar area
    before the flat's own ("1,5-izb. byt s 6m logiou" put a 6 m² flat, priced
    at €182,000, into the database). A garden, terrace, garage or plot can be
    in that range, so of the "N m2" the first one stated as the flat's wins
    ("úžitková plocha bytu 64 m2"), then the first that is not an accessory's.
    `prefer_own=False` skips the first rule: on a whole page the flat's own
    size comes first and other flats follow. `bare_m=False` reads no "N m",
    which on a whole page is mostly a distance.
    """
    if not text:
        return 0.0
    neutral = accessory = 0.0
    for m in _AREA_M2_RE.finditer(text):
        v = _area_value(m.group(1))
        if not min_m2 <= v <= max_m2:
            continue
        kind = _is_accessory_area(text, m, v)
        if kind:
            if kind == "with":
                accessory = accessory or v
        elif not prefer_own or _OWN_AREA_BEFORE_RE.search(
                _fold(text[max(0, m.start() - 60):m.start()])):
            return v
        else:
            neutral = neutral or v
    if neutral or accessory:
        return neutral or accessory
    for m in _AREA_BARE_M_RE.finditer(text) if bare_m else ():
        if _not_flat_area_before(text[max(0, m.start() - 30):m.start()]):
            continue
        v = _area_value(m.group(1))
        if min_m2 <= v <= max_m2:
            return v
    return 0.0


# A detail page's labels for the flat's area, in order of preference.
_AREA_LABELS = (
    r"úžitkov[áa]\s+plocha", r"podlahov[áa]\s+plocha",
    r"celkov[áa]\s+plocha", r"obytn[áa]\s+plocha",
    r"plocha\s+bytu", r"plocha\s+úžitkov[áa]",
    r"výmera", r"rozloha", r"\bplocha\b",
)
# Rendered pages split a label from its value across several lines, hence the
# wide gap.
_AREA_LABEL_RES = tuple(
    re.compile(lbl + r"[^\d]{0,120}" + AREA_NUMBER + r"\s*(?:m²|m2|m\b)", re.I)
    for lbl in _AREA_LABELS)


def area_from_page(text: str) -> float:
    """The flat's area on a rendered detail page: the first labelled one, then
    the first "N m²" that is not a garden's, terrace's or plot's."""
    for rx in _AREA_LABEL_RES:
        for m in rx.finditer(text or ""):
            v = _area_value(m.group(1))
            number = re.compile(re.escape(m.group(1))).search(text, m.start(1))
            if 15 < v < 500 and not _is_accessory_area(text, number, v):
                return v
    return area_from_text(text, min_m2=20.0, max_m2=300.0, prefer_own=False, bare_m=False)


# ── What a € figure is not ───────────────────────────────────────────────────
# A parking space or cellar priced next to the flat ("garážové státie za 18 000
# €", not "byt s garážou 139 000 €"), the price before a cut, a project's
# starting price.
_EXTRA_PRICE_BEFORE_RE = re.compile(
    r"(?P<link>(?<!\w)(?:s|so|vratane|aj s)\s+(?:[^\W\d_]+\s+)?)?"
    r"(?<!\w)(?:garaz|stati|parkov|pivnic)[^\W\d_]*"
    r"(?:[\s:,(\-–]+(?:statie|miesto|v|cene|cena|za|od|je|cca))*[\s:,(\-–]*$")
_EXTRA_PRICE_MAX = 60_000
_OLD_PRICE_BEFORE_RE = re.compile(
    r"(?<!\w)(?:povodn[^\W\d_]*|predtym|znizen[^\W\d_]*(?:\s+[^\W\d_]+){0,2}\s+z(?:o)?)"
    r"(?:\s+cen[^\W\d_]*)?\W*$")
_STARTING_PRICE_BEFORE_RE = re.compile(r"(?<!\w)(?:od|uz od)\s*$")


def is_other_price(text: str, start: int, value: float) -> bool:
    """Whether the € figure at `start` is plainly not this flat's asking
    price: an accessory's, a former one, or a project's "od …"."""
    before = _fold(text[max(0, start - 60):start])
    extra = _EXTRA_PRICE_BEFORE_RE.search(before)
    return bool((extra and not extra.group("link") and value < _EXTRA_PRICE_MAX)
                or _OLD_PRICE_BEFORE_RE.search(before)
                or _STARTING_PRICE_BEFORE_RE.search(before))


# What a listing says where its price would be (folded text).
PRICE_ON_REQUEST = (r"(?:dohodou|(?:na\s+)?vyziadani[ea]|(?:info(?:rmacie)?\s+)?v\s+(?:rk|kancelarii)"
                    r"|v\s+texte)")
_PRICE_ON_REQUEST_RE = re.compile(r"\s*(?:cena\s*:?\s*)?" + PRICE_ON_REQUEST + r"\W*")


def is_price_on_request(heading: str) -> bool:
    """True when a heading's whole text says the price is on request."""
    return _PRICE_ON_REQUEST_RE.fullmatch(_fold(heading)) is not None


def says_price_on_request(text: str) -> bool:
    """True when `text` has a "Cena" label followed by such words."""
    return re.search(r"(?<!\w)cena\s*:?\s*" + PRICE_ON_REQUEST + r"(?!\w)",
                     _fold(text)) is not None


def rooms_from_title(title: str) -> int | None:
    """Extract a room count from a Slovak listing title.

    Returns 1–6, or None when the title doesn't state one. Intended as a
    fallback for listings whose structured data carries no rooms count — pass
    the result only where rooms would otherwise be None.
    """
    if not title:
        return None
    text = _strip_diacritics(title)
    m = _IZB_RE.search(text)
    if m and m.group(3):
        return _ROOM_WORDS[m.group(3).lower()]
    if m:
        return min(int(m.group(1)) + (1 if m.group(2) else 0), 6)
    if _GARSONKA_RE.search(text):
        return 1
    return None


def bazos_title_link(card):
    """A Bazoš result card's title link. The card's first link is its photo
    (`<a><img class="obrazek"></a>`, no text), so the h2/h3 title link comes
    first, then any listing link with text, the photo link only as a last
    resort."""
    return (card.select_one("h2.nadpis a, h2 a, h3 a")
            or next((a for a in card.select("div.inzeratynadpis a, a[href*='/inzerat/']")
                     if a.get_text(strip=True)), None)
            or card.select_one("a[href*='/inzerat/']"))
