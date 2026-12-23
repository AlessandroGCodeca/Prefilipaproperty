"""
engine/regional_prices_cz.py — Czech sale-price medians (Kč/m²): the
benchmark a Czech listing's price is judged against.

engine.regional_prices delegates here for market="cz". The lookup runs
most specific first, as the Slovak one does:

  1. a Prague district ("Praha 1" … "Praha 22")
  2. a Brno city district (one of its 29 městské části)
  3. an okres (one of the 76, recognised by its name, its town, or any
     municipality in it — the list in engine/property_tax_cz_data.json)
  4. a kraj (one of the 14)

The kraj and okres figures ship in engine/cz_regional_prices.csv, built by
dev/build_cz_regional_prices.py from ČSÚ's open dataset CEN0402 ("Průměrné
kupní ceny nemovitostí – zdroj dat ČÚZK"): the average purchase price per m²
of flats in 2025, from the cadastre's record of every transfer with a stated
price (ČSÚ drops improbable extremes and takes the mean of the rest). It is
a contract price; a listing's asking price is usually above the price it
sells for, so judging an ask against it errs on the cautious side: a flat
must be priced well under what flats there sold for to come out GREEN.
ČSÚ's latest year is 2025 and prices have risen since — the cautious side
again.

ČSÚ has no figure for Prague's or Brno's own districts. A Prague or Brno
district takes its city's figure scaled by how its listings' asking prices
compare with the whole city's (engine/price_comps_cz), once there are
enough of them; until then the city's figure, which the note says.

A user's own data/cz_regional_prices.csv, when it exists, is read after the
shipped one; its rows replace the shipped rows they name:

    level,name,median_czk_m2,period,source
    kraj,Jihomoravský kraj,117223,2026-09,<where the figure comes from>
    okres,Sokolov,27862,2022-2024,ČSÚ Ceny nemovitostí 2022–2024
    praha,Praha 7,…,…,…
    brno,Brno-střed,…,…,…

`level` is kraj / okres / praha / brno; `name` as in the tables below. Take
every row from one source and period, so a listing is never judged against
two different measures. A figure is never invented: a district that
resolves to no okres has no benchmark and is WHITE — never a guessed GREEN.
"""

from __future__ import annotations

import csv
import functools
import json
import logging
import os
import re
import unicodedata

log = logging.getLogger(__name__)

# The fourteen kraje (zákon 129/2000 Sb. o krajích), under short codes of
# this app's own.
KRAJ_NAMES: dict[str, str] = {
    "PHA": "Hlavní město Praha",
    "STC": "Středočeský kraj",
    "JHC": "Jihočeský kraj",
    "PLK": "Plzeňský kraj",
    "KVK": "Karlovarský kraj",
    "ULK": "Ústecký kraj",
    "LBK": "Liberecký kraj",
    "HKK": "Královéhradecký kraj",
    "PAK": "Pardubický kraj",
    "VYS": "Kraj Vysočina",
    "JHM": "Jihomoravský kraj",
    "OLK": "Olomoucký kraj",
    "ZLK": "Zlínský kraj",
    "MSK": "Moravskoslezský kraj",
}

# The 76 okresy and Prague, each with its kraj. An okres is named for its
# town ("Plzeň-jih" and "Plzeň-sever" around Plzeň-město), so a listing in
# the town matches its okres.
OKRES_KRAJ: dict[str, str] = {
    "Hlavní město Praha": "PHA",
    "Benešov": "STC", "Beroun": "STC", "Kladno": "STC", "Kolín": "STC",
    "Kutná Hora": "STC", "Mělník": "STC", "Mladá Boleslav": "STC", "Nymburk": "STC",
    "Praha-východ": "STC", "Praha-západ": "STC", "Příbram": "STC", "Rakovník": "STC",
    "České Budějovice": "JHC", "Český Krumlov": "JHC", "Jindřichův Hradec": "JHC",
    "Písek": "JHC", "Prachatice": "JHC", "Strakonice": "JHC", "Tábor": "JHC",
    "Domažlice": "PLK", "Klatovy": "PLK", "Plzeň-město": "PLK", "Plzeň-jih": "PLK",
    "Plzeň-sever": "PLK", "Rokycany": "PLK", "Tachov": "PLK",
    "Cheb": "KVK", "Karlovy Vary": "KVK", "Sokolov": "KVK",
    "Děčín": "ULK", "Chomutov": "ULK", "Litoměřice": "ULK", "Louny": "ULK",
    "Most": "ULK", "Teplice": "ULK", "Ústí nad Labem": "ULK",
    "Česká Lípa": "LBK", "Jablonec nad Nisou": "LBK", "Liberec": "LBK", "Semily": "LBK",
    "Hradec Králové": "HKK", "Jičín": "HKK", "Náchod": "HKK",
    "Rychnov nad Kněžnou": "HKK", "Trutnov": "HKK",
    "Chrudim": "PAK", "Pardubice": "PAK", "Svitavy": "PAK", "Ústí nad Orlicí": "PAK",
    "Havlíčkův Brod": "VYS", "Jihlava": "VYS", "Pelhřimov": "VYS", "Třebíč": "VYS",
    "Žďár nad Sázavou": "VYS",
    "Blansko": "JHM", "Brno-město": "JHM", "Brno-venkov": "JHM", "Břeclav": "JHM",
    "Hodonín": "JHM", "Vyškov": "JHM", "Znojmo": "JHM",
    "Jeseník": "OLK", "Olomouc": "OLK", "Prostějov": "OLK", "Přerov": "OLK",
    "Šumperk": "OLK",
    "Kroměříž": "ZLK", "Uherské Hradiště": "ZLK", "Vsetín": "ZLK", "Zlín": "ZLK",
    "Bruntál": "MSK", "Frýdek-Místek": "MSK", "Karviná": "MSK", "Nový Jičín": "MSK",
    "Opava": "MSK", "Ostrava-město": "MSK",
}

# Brno's 29 městské části (statutory city districts).
BRNO_DISTRICTS = (
    "Brno-střed", "Brno-sever", "Brno-jih", "Bohunice", "Bosonohy", "Bystrc",
    "Černovice", "Chrlice", "Ivanovice", "Jehnice", "Jundrov", "Kníničky",
    "Kohoutovice", "Komín", "Královo Pole", "Líšeň", "Maloměřice a Obřany",
    "Medlánky", "Nový Lískovec", "Ořešín", "Řečkovice a Mokrá Hora", "Slatina",
    "Starý Lískovec", "Tuřany", "Útěchov", "Vinohrady", "Žabovřesky", "Žebětín",
    "Židenice",
)

# Kč/m² medians, filled from data/cz_regional_prices.csv (see the docstring).
PRAHA_DISTRICT_MEDIAN: dict[str, float] = {}
BRNO_DISTRICT_MEDIAN: dict[str, float] = {}
OKRES_MEDIAN: dict[str, float] = {}
KRAJ_MEDIAN: dict[str, float] = {}
MEDIAN_SOURCE: dict[tuple[str, str], str] = {}

SOURCE = {
    "source": ("none loaded — engine/cz_regional_prices.csv (ČSÚ CEN0402) or "
               "data/cz_regional_prices.csv supplies the figures"),
    "checked": None,
}
_DEFAULT_SOURCE = dict(SOURCE)          # before any CSV is read (the tests' baseline)

# A median's room basis and the adjustment for other room counts: no source
# states the Czech spread, so 1.0 for every count (UNVERIFIED).
ROOMS_MULTIPLIER = {1: 1.0, 2: 1.0, 3: 1.0, 4: 1.0}


def _fold(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", text or "")
                   if unicodedata.category(c) != "Mn").lower()


def _words(text: str) -> str:
    """Folded, with hyphens and punctuation as spaces: "Brno-střed" and
    "Brno - Střed" read the same."""
    return " ".join(re.findall(r"\w+", _fold(text)))


def _pattern(name: str) -> re.Pattern:
    return re.compile(rf"(?<!\w){re.escape(_words(name))}(?!\w)")


_TOWN_U_NAMES = {"Benešov u Prahy": "Benešov"}


def _town_pattern(name: str) -> re.Pattern:
    """An okres town's name, not the start of another town's: "Benešov nad
    Ploučnicí" (okres Děčín) is not Benešov, "Teplice nad Metují" not Teplice
    (the town's own "Benešov u Prahy" is listed in _TOWN_U_NAMES)."""
    return re.compile(rf"(?<!\w){re.escape(_words(name))}(?!\w)(?!\s+(?:nad|pod|u|ve?|na)\s+\w)")


# An okres matches by its own name or its town's ("Plzeň-jih" → "plzen jih";
# "Brno-město" also by "brno"). Longest first, so "Nový Jičín" beats "Jičín"
# and "Praha-východ" beats Prague itself.
def _okres_needles() -> list[tuple[re.Pattern, str]]:
    needles: dict[str, str] = {}
    for okres in OKRES_KRAJ:
        needles[_words(okres)] = okres
        town = re.sub(r"-(?:město|jih|sever|venkov)$", "", okres)
        if town != okres and okres.endswith("-město"):
            needles.setdefault(_words(town), okres)
    needles["praha"] = "Hlavní město Praha"
    needles["prague"] = "Hlavní město Praha"
    # An okres town's own "u" name: Benešov's post office is "Benešov u Prahy",
    # which a Bazoš card's place keeps. Other "<town> u X" names stay villages.
    for town, okres in _TOWN_U_NAMES.items():
        needles.setdefault(_words(town), okres)
    return [(_pattern(n) if n in ("praha", "prague") else _town_pattern(n), okres)
            for n, okres in sorted(needles.items(), key=lambda kv: len(kv[0]), reverse=True)]


_OKRES_NEEDLES = _okres_needles()
_PRAHA_RE = re.compile(r"(?<!\w)praha\s*[-–]?\s*(\d{1,2})(?!\d)")
_BRNO_NEEDLES = sorted(((_pattern(d), d) for d in BRNO_DISTRICTS),
                       key=lambda pd: len(pd[0].pattern), reverse=True)


# ── Every Czech municipality and its okres ────────────────────────────────────
# From RÚIAN, shipped with the property-tax tables. Two thirds of the people
# outside Prague live in a municipality that isn't its okres's town: without
# the list a flat in Havířov or Litvínov has no benchmark and is WHITE at any
# price.
_MUNI_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "property_tax_cz_data.json")
_NAME_TAIL = {"nad", "pod", "u", "v", "ve", "na"}


def _spelled(text: str) -> str:
    """_words with the diacritics kept."""
    return " ".join(re.findall(r"\w+", unicodedata.normalize("NFC", text or "").lower()))


@functools.lru_cache(maxsize=1)
def _municipalities() -> tuple[dict[str, list[tuple[str, str]]], int]:
    """({folded name: [(name with diacritics, okres), …]}, most words in a name)."""
    try:
        with open(_MUNI_PATH, encoding="utf-8") as f:
            rows = json.load(f)["municipalities"]
    except (OSError, ValueError, KeyError) as e:
        log.warning(f"Czech municipality list not read ({e}): only okres towns are known")
        rows = []
    names: dict[str, list[tuple[str, str]]] = {}
    for name, okres, _ in rows:
        names.setdefault(_words(name), []).append((_spelled(name), okres))
    return names, max((len(n.split()) for n in names), default=0)


def _municipality_at(words: list[str], i: int) -> tuple[int, list[tuple[str, str]]] | None:
    """(words in it, [(name, okres), …]) of the longest municipality name
    starting at word `i` of _spelled words, or None. Written with diacritics
    it is that municipality alone: "Výškov" (okres Louny) is not Vyškov. Not
    the start of a longer name the list doesn't hold ("Lhota pod …")."""
    names, longest = _municipalities()
    for n in range(min(longest, len(words) - i), 0, -1):
        spelled = " ".join(words[i:i + n])
        rows = names.get(_fold(spelled))
        if rows:
            if len(words) > i + n + 1 and words[i + n] in _NAME_TAIL:
                return None
            return n, [r for r in rows if r[0] == spelled] or rows
    return None


def _another_place(words: list[str], start: int, end: int, okres: str) -> bool:
    """True when words[start:end], an okres town's name, is part of a longer
    municipality name ("Benešov" in "Horní Benešov") or, spelled with its
    diacritics, another municipality."""
    for i in range(start + 1):
        hit = _municipality_at(words, i)
        if hit and i + hit[0] >= end:
            if i < start or i + hit[0] > end:
                return True
            return okres not in {o for _, o in hit[1]}
    return False


def municipality_okresy(name: str) -> set[str]:
    """Every okres with a municipality of the name `name` starts with."""
    words = _spelled(name).split()
    hit = _municipality_at(words, 0) if words else None
    return {okres for _, okres in hit[1]} if hit else set()


def municipality_okres(district: str) -> str | None:
    """The okres of the municipality a district string starts with ("Litvínov
    - Janov"), or None: a name municipalities of several okresy share has
    none, nor has a string whose comma-separated parts lie in two."""
    found = set()
    for part in (district or "").split(","):
        okresy = municipality_okresy(part)
        if len(okresy) > 1:
            return None
        found |= okresy
    return found.pop() if len(found) == 1 else None


_OKRES_WORD_RE = re.compile(r"(?<!\w)okr(?:es)?\s+")


def stated_okres(district: str) -> str | None:
    """The okres a district string names outright: "Litvínov, okres Most",
    "Litvínov (okres Most)", "Litvínov, okr. Most"."""
    text = _words(district)
    for m in _OKRES_WORD_RE.finditer(text):
        tail = text[m.end():]
        for rx, okres in _OKRES_NEEDLES:
            if rx.match(tail):
                return okres
    return None


@functools.lru_cache(maxsize=8192)
def okres_for_district(district: str) -> str | None:
    """The okres a Czech district string names, or None: the one it states,
    else its okres town's, else its municipality's."""
    text = _words(district)
    if not text:
        return None
    okres = stated_okres(district)
    if okres:
        return okres
    words = _spelled(district).split()
    for rx, okres in _OKRES_NEEDLES:
        for m in rx.finditer(text):
            start = len(text[:m.start()].split())
            if not _another_place(words, start, start + len(m.group().split()), okres):
                return okres
    return municipality_okres(district)


def kraj_for_district(district: str) -> str | None:
    """The kraj code (PHA, STC, …) for a Czech district string, or None."""
    okres = okres_for_district(district)
    return OKRES_KRAJ[okres] if okres else None


def praha_district(district: str) -> str | None:
    """"Praha 7" for "Praha 7 - Holešovice", else None (Praha 1–22)."""
    m = _PRAHA_RE.search(_fold(district or ""))
    if m and 1 <= int(m.group(1)) <= 22:
        return f"Praha {int(m.group(1))}"
    return None


def brno_district(district: str) -> str | None:
    """Brno's městská část a district string names, or None. Only within
    Brno: "Vinohrady" alone is Prague's Vinohrady as often as Brno's."""
    text = _words(district)
    # "Slatina, okres Brno-venkov" is a village, not Brno's Slatina.
    if "brno" not in text or (stated_okres(district) or "Brno-město") != "Brno-město":
        return None
    for rx, name in _BRNO_NEEDLES:
        if rx.search(text):
            return name
    return None


def median_source(district: str) -> tuple[float | None, str]:
    """(Kč/m² median for the district's region, what it is the median of),
    or (None, "") when no median is known — Prague district, Brno district,
    okres, kraj, most specific first."""
    if not district:
        return None, ""
    p = praha_district(district)
    if p and p in PRAHA_DISTRICT_MEDIAN:
        return PRAHA_DISTRICT_MEDIAN[p], p
    if p:
        scaled = _scaled_district(p, p, "Hlavní město Praha", "Prague")
        if scaled:
            return scaled
    b = brno_district(district)
    if b and b in BRNO_DISTRICT_MEDIAN:
        return BRNO_DISTRICT_MEDIAN[b], f"{b}, Brno"
    if b:
        scaled = _scaled_district(b, f"{b}, Brno", "Brno-město", "Brno")
        if scaled:
            return scaled
    okres = okres_for_district(district)
    if okres and okres in OKRES_MEDIAN:
        return OKRES_MEDIAN[okres], f"okres {okres}"
    if okres and KRAJ_NAMES[OKRES_KRAJ[okres]] in KRAJ_MEDIAN:
        name = KRAJ_NAMES[OKRES_KRAJ[okres]]
        return KRAJ_MEDIAN[name], f"{name} (no median for the okres itself)"
    return None, ""


SCALED_MARK = " × "        # in a scaled district's "where": "Praha 14: Prague × 0.84 (…)"


def _scaled_district(district: str, label: str, okres: str,
                     city: str) -> tuple[float, str] | None:
    """A Prague or Brno district's benchmark: its city's figure × how its
    listings' asking prices compare with the whole city's
    (engine.price_comps_cz.district_factor), or None until there are
    enough listings."""
    base = OKRES_MEDIAN.get(okres)
    if not base:
        return None
    from engine.price_comps_cz import district_factor
    found = district_factor(district)
    if not found:
        return None
    factor, n = found
    return (round(base * factor, 2),
            f"{label}: {city}{SCALED_MARK}{factor:.2f} (the asking prices of {n} "
            f"listings there against all of {city})")


def rooms_multiplier(rooms: int) -> float:
    return ROOMS_MULTIPLIER.get(min(int(rooms), 4), 1.0)


def benchmark_note(district: str, rooms=None) -> str:
    median, where = median_source(district)
    if median is None:
        return "No regional median for this district."
    key = where
    if SCALED_MARK in where:                # scaled from its city's okres figure
        key = "okres " + ("Brno-město" if brno_district(district) else "Hlavní město Praha")
    period = MEDIAN_SOURCE.get(("where", key), "")
    what = "average purchase price" if "CEN0402" in period else "median"
    note = f"{what} of {where}: {median:,.0f} Kč/m²".replace(",", " ")
    if where == "okres Hlavní město Praha" and praha_district(district):
        note += " (Prague as a whole: this district's own level isn't known yet)"
    elif where == "okres Brno-město" and brno_district(district):
        note += " (Brno as a whole: this district's own level isn't known yet)"
    return note + (f" ({period})" if period else "")


# ── Loading the medians ───────────────────────────────────────────────────────
_TABLES = {"kraj": KRAJ_MEDIAN, "okres": OKRES_MEDIAN,
           "praha": PRAHA_DISTRICT_MEDIAN, "brno": BRNO_DISTRICT_MEDIAN}
# A median outside the market's own backstops is a typo, not a price
# (markets.CZ.blank_district_floor_m2 / blank_district_ceiling_m2).
_MEDIAN_MIN, _MEDIAN_MAX = 13_900.0, 600_000.0


def load_medians(path: str) -> int:
    """Read medians from a CSV (see the module docstring) into the tables.
    Returns the number of rows taken; a row naming no known place, or with
    no positive median, is skipped with a warning."""
    known = {"kraj": set(KRAJ_NAMES.values()), "okres": set(OKRES_KRAJ),
             "praha": {f"Praha {i}" for i in range(1, 23)}, "brno": set(BRNO_DISTRICTS)}
    taken = 0
    with open(path, encoding="utf-8") as f:
        for row in csv.DictReader(f):
            level = (row.get("level") or "").strip().lower()
            name = (row.get("name") or "").strip()
            # "117 223" (any space as the thousands mark) or "70 000,5" (a
            # decimal comma). "62,500" — an English thousands comma — is no
            # Czech number: skipped, never read as 62.5 Kč/m².
            raw = re.sub(r"\s", "", row.get("median_czk_m2") or "")
            median = float(raw.replace(",", ".")) if re.fullmatch(r"\d+(?:[,.]\d{1,2})?", raw) \
                else 0.0
            if level not in _TABLES or name not in known[level] \
                    or not _MEDIAN_MIN <= median <= _MEDIAN_MAX:
                log.warning(f"cz_regional_prices.csv: skipped {row}")
                continue
            _TABLES[level][name] = median
            where = (name if level == "praha" else f"{name}, Brno" if level == "brno"
                     else f"okres {name}" if level == "okres"
                     else f"{name} (no median for the okres itself)")
            MEDIAN_SOURCE[("where", where)] = " · ".join(
                x for x in ((row.get("period") or "").strip(),
                            (row.get("source") or "").strip()) if x)
            taken += 1
    if taken:
        loaded = [] if SOURCE.get("checked") is None and SOURCE["source"].startswith("none") \
            else [SOURCE["source"]]
        shown = ("engine/cz_regional_prices.csv (ČSÚ CEN0402, average purchase price of "
                 "flats, data ČÚZK)" if os.path.abspath(path) == SHIPPED_CSV else path)
        SOURCE.update(source=" + ".join(loaded + [f"{shown}: {taken} rows"]), checked=None)
    return taken


# The table that ships with the app (dev/build_cz_regional_prices.py).
SHIPPED_CSV = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cz_regional_prices.csv")


def _default_csv() -> str:
    from config import DATA_DIR
    return os.path.join(DATA_DIR, "cz_regional_prices.csv")


def load_all() -> int:
    """The shipped ČSÚ table, then a user's own CSV over it. Returns the
    rows taken."""
    taken = 0
    for path in (SHIPPED_CSV, _default_csv()):
        if os.path.exists(path):
            try:
                taken += load_medians(path)
            except (OSError, csv.Error) as e:
                log.warning(f"{path} not read: {e}")
    return taken


load_all()
