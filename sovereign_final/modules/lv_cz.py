"""
modules/lv_cz.py — the title-deed (LV, list vlastnictví) check for a Czech
listing, under modules/debt_bot's three verdicts:

  PASS        the flat's own výpis z LV was read — its part C there, every
              entry of parts C–D one the screen knows — and nothing blocks.
  REJECTED    the flat's own výpis z LV carries a blocking encumbrance.
  UNVERIFIED  no výpis of this flat was read — the detail says how far the
              check got (the building under the map pin, its LV, pending
              proceedings).

Where an LV's contents come from: ČÚZK's free services tell a program which
LV a building or unit is on and whether a change of rights is pending (API KN,
modules/cuzk_cz), not what the LV carries. Nahlížení do katastru shows part C
one query at a time behind a CAPTCHA, and is not to be read by programs. The
výpis z LV itself is sold by CzechPOINT and ČÚZK's dálkový přístup. So a
Czech flat is verified by pasting its výpis on the dashboard card
(database.set_lv_document); the screen is modules/lv_screen_cz, Claude's read
(when enabled) the Czech prompt — the same decision path as a Slovak LV.

A cooperative flat (družstevní byt) has no LV of its own: the cooperative owns
the building and the buyer takes over a membership share. It is never PASS —
the cooperative's LV and the share-transfer terms are for a lawyer to read.
"""

from __future__ import annotations

import re
from datetime import date

import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from modules import cuzk_cz
from modules.lv_screen import fold, says_cooperative

NAHLIZENI_URL = "https://nahlizenidokn.cuzk.gov.cz/"
_HINT = ("Paste the flat's výpis z LV (CzechPOINT or ČÚZK dálkový přístup) on its "
         "card to verify it.")
# How old a výpis may be and still clear a title: anything entered since its
# date (an exekuce, an insolvency) is not on it. The Slovak cadastre copy is
# kept as long (kataster_scraper.CACHE_TTL_DAYS).
MAX_VYPIS_AGE_DAYS = int(os.getenv("CZ_LV_MAX_VYPIS_AGE_DAYS", "30") or 30)
# "Vlastnictví: družstevní", "družstevní byt", "(družstevní)", "členský podíl /
# členská práva", "podíl v (bytovém) družstvu" — not "dříve družstevní", "z
# družstevního do osobního", "není družstevní", nor a building an "bytové
# družstvo" merely manages.
_COOP_RE = re.compile(
    r"vlastnictvi\s*:?\s*druzstev|"
    r"(?<!\w)(druzstevn\w*)(?!\w)(?!\s+ochoz)(?!\s*\d)|"      # denied: says_cooperative
    r"(?<!\w)clensk\w*\s+(?:prav|podil)\w*|podil\w*\s+v\s+(?:bytov\w*\s+)?druzstv")
# The portals' own ownership field ("Vlastnictví: osobní"), which the
# scrapers put first in the description, outranks the ad's free text — where
# "Družstevní" may be the street.
_OWNERSHIP_RE = re.compile(r"vlastnictvi\s*:\s*([a-z]+)")


def _unverified(detail: str, **extra) -> dict:
    return {"status": "UNVERIFIED", "detail": detail, "raw": {}, "market": "cz", **extra}


def is_cooperative(description: str) -> bool:
    """True when the listing says the flat is held in a cooperative."""
    text = fold(description or "")
    m = _OWNERSHIP_RE.search(text)
    if m:
        return m.group(1).startswith("druzstev")
    return says_cooperative(text, _COOP_RE)


def _ku_differs(stated: tuple[str, str] | None, card: str) -> bool:
    """True when the výpis's k.ú. (code, folded name) is plainly not the
    card's k.ú. ("727440", "Žižkov" or "k.ú. Žižkov [727440]")."""
    if not stated or not (card or "").strip():
        return False
    code, name = stated
    card_code = re.search(r"(?<!\d)\d{6}(?!\d)", card)
    if code and card_code:
        return card_code.group() != code
    card_name = re.sub(r"\bk\.?\s*u\.?\s|\[?\d+\]?|katastraln\w*\s+uzemi", " ", fold(card))
    card_name = re.sub(r"\s+", " ", card_name).strip(" :.,")
    if not card_name or not name:
        return False
    return card_name not in name and name not in card_name


def check_text(lv_text: str, lv_number=None, cadastral_area: str = "",
               building_lv=None, added_at=None) -> dict:
    """The verdict on a pasted výpis z LV — modules/debt_bot._parse_lv with
    the Czech screen. A clean result needs part C to have been read whole: a
    text with no part C heading (page 1 of 2, or not a výpis at all), or one
    whose parts C–D hold an entry the screen does not know, is UNVERIFIED —
    a blocking entry still REJECTs. `added_at`: when the text was pasted — a
    výpis whose date line is missing is at least that old."""
    from modules.debt_bot import _parse_lv
    from modules.lv_screen_cz import (
        screen_lv_cz, lv_number_in, unit_numbers, part_c_start, parts_c_d_whole,
        unrecognised_entries, ku_in, vypis_date, _norm,
    )
    lv_text = _norm(lv_text)
    stated = lv_number_in(lv_text)
    wanted = str(lv_number or "").strip()
    if wanted and stated and stated != wanted:
        return _unverified(f"The pasted výpis is LV {stated}; the card says the flat is "
                           f"on LV {wanted}. {_HINT}")
    # LV numbers start again in every k.ú.: the same number in the next
    # k.ú. is another property.
    ku = ku_in(lv_text)
    if _ku_differs(ku, cadastral_area):
        return _unverified(f"The pasted výpis is for k.ú. {ku[1] or ku[0]}; the card says "
                           f"k.ú. {cadastral_area.strip()}. {_HINT}")
    decision = _parse_lv(lv_text, screen=screen_lv_cz)
    units = unit_numbers(lv_text)
    label = f"LV {stated or wanted}" if (stated or wanted) else "The pasted LV"
    # The building's (and its land's) LV, which the card names from the map
    # pin, lists no unit: it never speaks for the flat, clean or not.
    no = stated or wanted
    if not units and no and building_lv and str(no) == str(building_lv).strip():
        return _unverified(f"LV {no} is the building's and land's LV (part B lists no "
                           f"Jednotka), not the flat's — a flat's own LV is its unit's. "
                           f"{_HINT}")
    if decision["status"] == "PASS":
        if part_c_start(lv_text) is None:
            return _unverified(
                f"{label}: the pasted text has no part C ('C Věcná práva zatěžující "
                f"nemovitosti…'), so its encumbrances weren't read — paste the whole "
                f"výpis, parts A to E. {_HINT}")
        if not parts_c_d_whole(lv_text):
            return _unverified(
                f"{label}: the pasted text stops before part E ('E Nabývací tituly…'), "
                f"so parts C–D may go on on a page that wasn't pasted — paste the whole "
                f"výpis, parts A to E. {_HINT}")
        if not units:
            return _unverified(
                f"{label}: part B lists no Jednotka, so this is not a flat's výpis (the "
                f"building's or the land's LV?). {_HINT}")
        as_of = vypis_date(lv_text)
        if as_of and (date.today() - as_of).days > MAX_VYPIS_AGE_DAYS:
            return _unverified(
                f"{label}: the výpis shows the register as of {as_of:%d.%m.%Y} — anything "
                f"entered since (an exekuce, an insolvency) is not on it. Paste a výpis no "
                f"older than {MAX_VYPIS_AGE_DAYS} days. {_HINT}")
        if not as_of and added_at and (
                date.today() - date.fromisoformat(str(added_at)[:10])).days > MAX_VYPIS_AGE_DAYS:
            return _unverified(
                f"{label}: the pasted text states no date ('stav evidovaný k datu') and was "
                f"added on {date.fromisoformat(str(added_at)[:10]):%d.%m.%Y} — anything entered "
                f"since isn't on it. Paste a výpis no older than {MAX_VYPIS_AGE_DAYS} days. "
                f"{_HINT}")
        unknown = unrecognised_entries(lv_text)
        if unknown:
            return _unverified(
                f"{label}: nothing blocking was recognised, but parts C–D hold "
                f"{len(unknown)} entr{'y' if len(unknown) == 1 else 'ies'} the screen "
                f"does not know ({'; '.join(unknown[:3])}) — read "
                f"{'it' if len(unknown) == 1 else 'them'} before relying on this title.")
    # Several units on one Czech LV are one owner's: a private lien may be
    # another unit's, but distress (exekuce, insolvence, a court's ban) binds
    # every unit the owner has.
    if decision["status"] == "REJECT" and decision.get("claude_may_clear") \
            and len(units) > 1:
        return _unverified(
            f"{label} lists {len(units)} units and "
            f"{decision['detail'].removeprefix('LV encumbrance: ')} — check part C "
            f"for this flat's unit before ruling it out.")
    decision["detail"] = f"{label}: {decision['detail']}"
    as_of = vypis_date(lv_text)
    if as_of:
        decision["detail"] += f" (výpis as of {as_of:%d.%m.%Y})"
    elif decision["status"] == "PASS":
        decision["detail"] += " (the pasted text states no date — check how old the výpis is)"
    decision["market"] = "cz"
    return decision


def _place_matches(building: dict, district: str) -> bool:
    """The building found under the pin is in the listing's town."""
    words = {w for w in re.findall(r"[a-z]{4,}", fold(district or ""))
             if w not in ("okres", "mesto", "obec", "kraj")}
    if not words:
        return True
    place = fold(" ".join(str(building.get(k) or "") for k in
                          ("municipality", "part_of_town", "ku_name")))
    return any(w in place for w in words)


def check_building(row: dict) -> dict:
    """How far a listing gets without its výpis: the building under its map
    pin (RÚIAN → API KN), the building's LV and pending proceedings. Always
    UNVERIFIED; what was found is captured for the card and the LV to-do."""
    if row.get("lv_number"):
        ku = row.get("cadastral_area") or "k.ú. unknown"
        return _unverified(f"Flat LV {row['lv_number']} ({ku}) is set, but its contents "
                           f"weren't read. {_HINT}")
    if not cuzk_cz.enabled():
        return _unverified(f"No title deed read. {_HINT} With CZ_CUZK_API_KEY set (free, "
                           f"registrace.cuzk.gov.cz) the building and its LV are found "
                           f"from the map pin.")
    if row.get("coords_source") != "listing" or row.get("lat") is None:
        return _unverified("No title deed read — the listing has no map pin of its own "
                           f"to find its building by. {_HINT}")
    found = cuzk_cz.building_at_pin(row["lat"], row["lng"])
    if found["status"] != "OK":
        return _unverified(f"No title deed read — building lookup "
                           f"{found['status'].lower()}: {found['detail']}. {_HINT}")
    b = found["building"]
    if not _place_matches(b, row.get("district") or ""):
        return _unverified(f"No title deed read — the map pin is in "
                           f"{b.get('municipality') or b.get('ku_name')}, not "
                           f"{row.get('district')}. {_HINT}")
    captured = {"cadastral_area": b.get("ku_name") or "", "parcel_no": b.get("parcel_no"),
                "ku_code": b.get("ku_code"), "plot_lv": b.get("lv_no")}
    house = "/".join(b.get("house_numbers") or []) or "?"
    note = (f"Building č.p. {house} (k.ú. {b.get('ku_name') or '?'}), building LV "
            f"{b.get('lv_no') or '?'}, {len(b.get('units') or [])} unit(s)")
    if b.get("pending"):
        note += (f"; pending proceedings {', '.join(b['pending'][:3])} — a change of "
                 f"rights is under way")
    return _unverified(f"{note}. A flat's own LV is its unit's, and only the výpis shows "
                       f"what it carries. {_HINT}", parcel=captured)


def check_listing(row: dict) -> dict:
    """LV verdict for one Czech listing row (a get_pending_lv() row)."""
    from database import get_lv_document, get_lv_document_date, get_listing_description
    from modules.lv_screen_cz import owner_is_cooperative
    doc = get_lv_document(row["id"])
    coop = is_cooperative(get_listing_description(row["id"])) or \
        bool(doc and owner_is_cooperative(doc))
    if doc:
        result = check_text(doc, row.get("lv_number"), row.get("cadastral_area") or "",
                            building_lv=row.get("plot_lv_number"),
                            added_at=get_lv_document_date(row["id"]))
        if coop:
            return _unverified(
                "Cooperative flat (družstevní byt): no LV of its own — the pasted LV is "
                f"the cooperative's ({result['detail']}). The share transfer and the "
                "cooperative's debts are for a lawyer to check.")
        return result
    if coop:
        return _unverified("Cooperative flat (družstevní byt): no LV of its own — the "
                           "cooperative owns the building. Its LV, the share transfer and "
                           "the cooperative's debts are for a lawyer to check.")
    return check_building(row)


def lv_link(listing: dict) -> str:
    """Where to read the flat's LV by hand: ČÚZK's nahlížení do katastru."""
    return NAHLIZENI_URL


def quick_requests():
    return cuzk_cz.quick_requests()
