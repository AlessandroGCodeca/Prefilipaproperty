"""
modules/debt_bot.py — MFC PROPERTY
Module D: LV (List Vlastníctva) Debt-Bot

Hard stop: any non-bank lien, execution, or lawsuit = instant REJECTED; so
is a lifetime right to use the flat, a private pre-emption right, or an
easement of unknown kind. A utility / access easement and a municipality's
pre-emption right are soft flags: stored and shown, not rejected
(config.LV_SOFT_FLAGS_REJECT).

Three verdicts, and only one of them says the title is clean:
  PASS        the flat's OWN LV was read and nothing on it blocks.
  REJECTED    the flat's own LV carries a blocking encumbrance.
  UNVERIFIED  no LV of this flat was read. The detail says how far the check
              got — often to the building plot under the listing's map pin.

Why a plot is never enough: identify_parcels() resolves a map pin to the land
parcel, and that parcel's LV is the plot's. A flat in a bytový dom is
registered with its own entry, usually on a different LV, sometimes on one LV
shared by the whole building — so a clean plot LV says nothing about the flat,
and a lien on it may be a neighbour's. A flat is verified through its own LV
number (set on the dashboard card from the seller's papers or the agent).

Markets: a Czech listing (listings.market = "cz") is checked against the
Czech cadastre (ČÚZK) with the Czech vocabulary — modules/lv_cz — under the
same three verdicts. Everything here is the Slovak check, unchanged.

Decision layers on an LV that IS the flat's (most reliable first):
  1. Claude analyze_lv() — schema-validated risk read when ANTHROPIC_API_KEY is
     set. It can reject what the screen missed and clear a lien the screen
     couldn't attribute, but never an exekúcia / konkurz / súdny spor hit.
  2. modules/lv_screen — the always-on, entry-by-entry screen.
"""

import logging
import re

import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from config import LV_RECHECK_DAYS, LV_PASS_RECHECK_DAYS, LV_PASS_RECHECK_DEAL_DAYS
from database import (
    get_pending_lv, get_lv_row, set_lv_status, set_lv_analysis,
    set_parcel_data, set_flat_lv, reset_demo_rejections, init_db,
    queue_lv_check,
)
from kataster_scraper import enrich_parcel, enrich_lv, parcel_at, fold
from modules.lv_screen import (
    screen_lv, describe, has_part_c, lists_no_flat, says_cooperative, unrecognised_entries,
)
from engine.regional_prices import kraj_for_district
from modules.llm_enrichment import (
    is_enabled as claude_enabled, analyze_lv as claude_analyze_lv,
    ask_json_many, lv_request, lv_text_for_claude,
)

log = logging.getLogger(__name__)

_VERIFY_HINT = "Enter the flat's own LV number on its card to verify it."


def _unverified(detail: str, **extra) -> dict:
    return {"status": "UNVERIFIED", "detail": detail, "raw": {}, **extra}


# ── The screen ────────────────────────────────────────────────────────────────
def _parse_lv(lv_text, screen=screen_lv) -> dict:
    """Screen one LV text entry by entry (modules/lv_screen — or a Czech LV
    with modules/lv_screen_cz, `screen`). REJECT when any entry blocks; `raw`
    carries the text through to _decide_lv for Claude."""
    entries = screen(lv_text)
    blocking = [e for e in entries if e["blocking"]]
    soft = [describe(e) for e in entries if e.get("tier") == "soft" and not e["blocking"]]
    if blocking:
        return {
            "status": "REJECT", "flag": blocking[0]["flag"],
            "detail": "LV encumbrance: " + "; ".join(describe(e) for e in blocking[:3]),
            "raw": lv_text, "entries": entries, "soft_flags": soft,
            # Claude may overrule a lien it can attribute to a bank, never
            # distress (exekúcia / konkurz / súdny spor).
            "claude_may_clear": all(e["kind"] != "distress" for e in blocking),
        }
    banks = [e for e in entries if e["kind"] == "lien" and e.get("tier") != "soft"]
    detail = "Clean title — no blocking encumbrances"
    if banks:
        detail += f" ({len(banks)} bank lien(s): " \
                  + "; ".join(e["creditor"] or "?" for e in banks[:3]) + ")"
    if soft:
        detail += f" · ⚑ {len(soft)} soft flag(s): " + "; ".join(soft[:3])
    return {"status": "PASS", "detail": detail, "raw": lv_text, "entries": entries,
            "soft_flags": soft}


_FLAT_NO_RE = re.compile(r"(?<!\w)byt\w*\s+c\.?\s*(\d+)")


def _flat_numbers(lv_text) -> set:
    """Flat numbers ("byt č. 12") an LV lists. More than one means the LV is
    shared by several flats, and its encumbrances may be another flat's."""
    return set(_FLAT_NO_RE.findall(fold(str(lv_text or ""))))


# ── Cadastre lookups (unofficial scraper — no API/key exists) ────────────────
def check_flat_lv(area, lv_no, refresh: bool = False) -> dict:
    """Screen the flat's OWN LV — the only check that can PASS or REJECT.
    refresh=True reads the cadastre now instead of a cached copy (up to
    kataster_scraper.CACHE_TTL_DAYS old): a re-check must see a lien entered,
    or struck off, since."""
    result = (enrich_lv(str(area), str(lv_no), refresh=True) if refresh
              else enrich_lv(str(area), str(lv_no)))
    if result["status"] != "OK" or not result.get("lv_text"):
        return _unverified(f"LV {lv_no} lookup {result['status'].lower()}: "
                           f"{result['detail']}", lookup_failed=result["status"] == "ERROR")
    text = result["lv_text"]
    decision = _parse_lv(text)
    if decision["status"] == "PASS":
        # A clean title needs part C read whole: a report cut at the cap may
        # have lost it (it comes last), and an error, maintenance or blocked
        # page relayed with HTTP 200 has none.
        from kataster_scraper import LV_TEXT_MAX_CHARS
        if len(text) >= LV_TEXT_MAX_CHARS:
            return _unverified(
                f"LV {lv_no}: the cadastre report is longer than {LV_TEXT_MAX_CHARS:,} "
                f"characters and was cut — part C (ťarchy) may be missing. Read the full "
                f"LV on the cadastre before relying on it.")
        if not has_part_c(text):
            return _unverified(
                f"LV {lv_no}: the cadastre's answer has no part C ('ČASŤ C: ŤARCHY') — "
                f"not a readable LV (an error or maintenance page?), so its "
                f"encumbrances weren't read.")
        if lists_no_flat(text):
            # The land's or the building's LV, sent or typed for the flat's:
            # clean or not, it says nothing about the flat.
            return _unverified(
                f"LV {lv_no}: part A lists no flat, so this is the land's or the building's "
                f"LV, not the flat's own. {_VERIFY_HINT}")
        # Nothing the rules know blocks — but part C, or a note under an owner
        # in part B, may hold an entry worded
        # in a way no rule names. The screen can't call that clean: Claude
        # reads it when a key is set (_decide_lv), otherwise you do.
        unknown = unrecognised_entries(text)
        if unknown:
            shown = "; ".join(f"“{u[:70]}”" for u in unknown[:3])
            return _unverified(
                f"LV {lv_no}: nothing the screen knows blocks, but part C (or a note under "
                f"an owner in part B) holds "
                f"{len(unknown)} entr{'y' if len(unknown) == 1 else 'ies'} it has no rule "
                f"for ({shown}) — read part C before relying on this title.",
                raw=text, unknown_entries=unknown,
                soft_flags=decision.get("soft_flags") or [])
    flats = _flat_numbers(text)
    if decision["status"] == "REJECT" and len(flats) > 1:
        # A shared LV: a lien on it may sit on another flat's share.
        return _unverified(
            f"LV {lv_no} is shared by {len(flats)} flats and lists "
            f"{decision['detail'].removeprefix('LV encumbrance: ')} — check "
            f"part C for this flat's number before ruling it out.")
    decision["detail"] = f"LV {lv_no}: {decision['detail']}"
    return decision


def _pin_matches_listing(parcel: dict, district: str) -> bool:
    """A pin in the wrong town (a portal's default pin, a mistyped address)
    must not hand this listing another town's parcel. The listing's district
    words have to appear in the parcel's municipality or cadastral unit."""
    words = {w for w in re.findall(r"[a-z]{4,}", fold(district or ""))
             if w not in ("okres", "mesto", "nove", "stare", "okolie")}
    if not words:
        return True
    ku = parcel.get("cadastral_unit") or {}
    place = fold(f"{parcel.get('municipality') or ''} {ku.get('name') or ''}")
    if any(w in place for w in words):
        return True
    # "Bratislava" / "Košice II" with the pin in a city part whose cadastral
    # unit is named for the part alone ("Petržalka", "Západ").
    if words <= {"bratislava", "kosice"}:
        kraj = kraj_for_district(place)
        return kraj is None or kraj == kraj_for_district(" ".join(words))
    return False


def check_plot(row: dict) -> dict:
    """How far a listing without its flat's LV number gets: the building plot
    under its map pin, and that plot's LV. Always UNVERIFIED — see the module
    docstring — but the plot data is captured (`parcel`) and what the plot LV
    shows is spelled out, so the manual check starts from the right parcel."""
    area, parcel_no = row.get("cadastral_area"), row.get("cadastral_number")
    ku_code, plot_lv = row.get("cadastral_unit_code"), row.get("plot_lv_number")
    captured = None
    if not (area and parcel_no):
        if row.get("coords_source") != "listing" or row.get("lat") is None:
            return _unverified(
                "No title deed read — the listing has no map pin of its own "
                f"to find its building by. {_VERIFY_HINT}", no_pin=True)
        found = parcel_at(row["lat"], row["lng"])
        if found["status"] != "OK":
            return _unverified(
                f"No title deed read — building lookup "
                f"{found['status'].lower()}: {found['detail']}. {_VERIFY_HINT}",
                lookup_failed=found["status"] == "ERROR")
        parcel = found["parcel"]
        ku = parcel.get("cadastral_unit") or {}
        if not _pin_matches_listing(parcel, row.get("district") or ""):
            return _unverified(
                f"No title deed read — the map pin is in "
                f"{parcel.get('municipality') or ku.get('name')}, not "
                f"{row.get('district')}. {_VERIFY_HINT}")
        area, parcel_no = ku.get("name") or "", parcel["no"]
        ku_code, plot_lv = ku.get("code"), parcel.get("lv_no")
        captured = {"cadastral_area": area, "parcel_no": parcel_no,
                    "ku_code": ku_code, "plot_lv": plot_lv}

    where = f"parcel {parcel_no} (k.ú. {area})"
    plot = enrich_parcel(str(ku_code or area), parcel_no, register="C")
    if plot["status"] != "OK":
        return _unverified(f"Building plot {where}; its LV lookup "
                           f"{plot['status'].lower()}: {plot['detail']}. "
                           f"{_VERIFY_HINT}", parcel=captured)
    plot_lv = (plot.get("lv") or {}).get("no", plot_lv)
    if captured and plot_lv is not None:
        captured["plot_lv"] = plot_lv
    note = f"Building plot {where}, plot LV {plot_lv}"
    if plot.get("lv_text"):
        found = [e for e in screen_lv(plot["lv_text"]) if e["blocking"]]
        if found:
            note += (" lists " + "; ".join(describe(e) for e in found[:2])
                     + " — it may concern another flat or the land")
    return _unverified(f"{note}. A flat's own LV differs from its plot's. "
                       f"{_VERIFY_HINT}", parcel=captured)


# A Slovak cooperative flat (družstevný byt): the cooperative owns it, the
# buyer takes over a membership share (prevod členských práv). It has no LV
# of its own, a bank rarely lends on it, and it sells below a flat in
# personal ownership — so it can look like a bargain. Folded text: "družstevný
# byt", "vlastníctvo: družstevné", "členský podiel", "prevod členských práv",
# "v družstevnom vlastníctve" — not "pôvodne / bývalý družstevný", "z
# družstevného do osobného", "nie je družstevný", nor Družstevná ulica.
_COOP_SK_RE = re.compile(
    r"vlastnictv\w*\s*:?\s*druzstev|"
    r"(?<!\w)(druzstevn\w*)(?!\w)(?!\s+ulic)(?!\s*\d)|"      # denied: says_cooperative
    r"(?<!\w)clensk\w*\s+(?:prav|podiel)\w*|podiel\w*\s+v\s+(?:bytov\w*\s+)?druzstv")
_OWNERSHIP_SK_RE = re.compile(r"vlastnictv\w*\s*:\s*([a-z]+)")


def is_cooperative_sk(text: str) -> bool:
    """True when a Slovak ad says the flat is held in a cooperative."""
    folded = fold(text or "")
    m = _OWNERSHIP_SK_RE.search(folded)
    if m:
        return m.group(1).startswith("druzstev")
    return says_cooperative(folded, _COOP_SK_RE)


COOP_SK_NOTE = ("Cooperative flat (družstevný byt): no LV of its own — the cooperative owns "
                "it and you take over a membership share (prevod členských práv). Banks "
                "rarely lend on one. The cooperative's statutes, its debts and the transfer "
                "terms are for a lawyer to check.")


def _description(row: dict) -> str:
    """The ad's text, for the cooperative check; "" when it can't be read
    (a row checked outside the database)."""
    if row.get("description") is not None:
        return row["description"] or ""
    try:
        from database import get_listing_description
        return get_listing_description(row["id"]) if row.get("id") else ""
    except Exception:
        return ""


def check_listing(row: dict, refresh: bool = False) -> dict:
    """LV verdict for one listing row (a get_pending_lv() row). refresh=True
    reads the flat's own Slovak LV from the cadastre, not the cache."""
    if (row.get("market") or "sk") != "sk":
        from modules import lv_cz
        return lv_cz.check_listing(row)
    if is_cooperative_sk(f"{row.get('title') or ''}\n{_description(row)}"):
        return _unverified(COOP_SK_NOTE, cooperative=True)
    area = row.get("cadastral_unit_code") or row.get("cadastral_area")
    if row.get("lv_number"):
        if not area:
            return _unverified(f"Flat LV {row['lv_number']} is set but its "
                               f"katastrálne územie is unknown — add it on the card.")
        result = (check_flat_lv(area, row["lv_number"], refresh=True) if refresh
                  else check_flat_lv(area, row["lv_number"]))
        if (str(row["lv_number"]).strip() == str(row.get("plot_lv_number") or "").strip()
                and lists_no_flat(result.get("raw"))):
            # The plot's own number, which the card shows beside the box: a
            # lien on the land rejects no flat either.
            return _unverified(
                f"LV {row['lv_number']} is the building plot's LV (part A lists no flat), "
                f"not the flat's own. {_VERIFY_HINT}")
        return result
    return check_plot(row)


# ── Unified LV decision (Claude-authoritative, screen fallback) ──────────────
# Shown wherever LV verdicts are read while no ANTHROPIC_API_KEY is set: the
# keyword screen is then the only judge — it can miss an entry worded in a way
# its rules don't know, and it rejects some entries a reader would clear.
KEYWORD_ONLY_NOTE = ("LV checks use keyword rules only — no ANTHROPIC_API_KEY is set, so "
                     "Claude's second reading of each title deed is off. Read the LV "
                     "yourself before an offer, or set the key (README \"API Keys\").")


def keyword_only() -> bool:
    """No Claude reading: the keyword screen alone decides each LV."""
    return not claude_enabled()


def _wants_claude(api_result: dict) -> bool:
    """Whether _decide_lv would ask Claude to read this result's deed."""
    if not claude_enabled():
        return False
    unknown = api_result.get("unknown_entries") or []
    return bool(api_result.get("raw")) and not (
        api_result.get("status") == "UNVERIFIED" and not unknown)


def _not_sent(entries: list, raw: str, market: str) -> bool:
    """One of the deed's unknown entries is missing from the text Claude was
    sent (parts A and B of a long deed are shortened)."""
    def flat(t):
        return re.sub(r"\s+", " ", t)
    whole = flat(raw)
    sent = flat(lv_text_for_claude(raw, market=market)[0])
    return any(e in whole and e not in sent for e in entries)


_ASK = object()          # _decide_lv: no read given, ask Claude now


def _decide_lv(api_result: dict, analysis=_ASK) -> dict:
    """Refine a screened LV result with Claude's structured LV analysis.

    Runs only on LV text that is the flat's own (`raw`); an UNVERIFIED result
    carries none. When Claude is enabled its read is authoritative in both
    directions — it can REJECT what the screen missed and PASS a lien the
    screen couldn't attribute to a bank — with two exceptions: a distress hit
    (exekúcia, konkurz, súdny spor) stays REJECTED whatever Claude says, and so
    does any hit on an LV whose part C Claude may not have seen whole (see
    llm_enrichment.lv_text_for_claude). Claude can still REJECT in both cases.

    Degrades gracefully — returns the screen's decision untouched when Claude
    is disabled, there's no LV text, the call fails, or it returns an UNKNOWN
    risk level. So the hard-stop safety net is never weaker than the screen.

    `analysis` is Claude's read when it was asked already (the daily run asks
    for every deed at once, run_debt_filter); by default it is asked here.
    """
    # An UNVERIFIED result carries no deed to read — except one the screen
    # held back for an entry it has no rule for: Claude reads that deed.
    if not _wants_claude(api_result):
        return api_result
    raw = api_result.get("raw")
    unknown = api_result.get("unknown_entries") or []

    # A Czech LV (modules/lv_cz) is read with the Czech prompt; a Slovak one
    # exactly as before.
    cz = api_result.get("market") == "cz"
    if analysis is _ASK:
        analysis = (claude_analyze_lv(str(raw), market="cz") if cz
                    else claude_analyze_lv(str(raw)))
    if not analysis or analysis.get("risk_level") == "UNKNOWN":
        return api_result  # fall back to the screen's decision

    # Claude is sent parts A and B shortened and part C whole. When the text
    # may be missing some of part C (the cadastre report was cut at the
    # scraper's cap), its "safe" cannot overrule what the screen found.
    saw_whole_lv = (lv_text_for_claude(str(raw), market="cz") if cz
                    else lv_text_for_claude(str(raw)))[1]
    flags = analysis.get("flags") or []
    summary = (analysis.get("summary") or "").strip()
    level = analysis.get("risk_level")
    note = f"[Claude {level}] {summary}".strip()

    decided = {
        "raw": raw,
        "llm_risk_level": level,
        "llm_analysis": summary,
        "llm_flags": flags,
        "soft_flags": api_result.get("soft_flags") or [],
    }
    if not analysis.get("is_safe_to_proceed") or level == "HIGH":
        decided.update({
            "status": "REJECT",
            "flag": flags[0] if flags else "LV_RISK",
            "detail": note or api_result.get("detail", "LV risk flagged by Claude"),
        })
    elif (api_result.get("status") == "REJECT"
          and not (api_result.get("claude_may_clear", True) and saw_whole_lv)):
        why = (("exekuce / insolvence / soudní spor still blocks" if cz else
                "exekúcia / konkurz / súdny spor still blocks")
               if not api_result.get("claude_may_clear", True) else
               "the LV report was cut short before it reached Claude, so it "
               "may not have seen all of part C, where the encumbrances are")
        decided.update({
            "status": "REJECT",
            "flag": api_result.get("flag", "LV_RISK"),
            "detail": f"{api_result.get('detail', '')} (Claude read it as "
                      f"{level}; {why})",
        })
    elif unknown and not saw_whole_lv:
        # Claude may not have seen the entry the screen has no rule for.
        return api_result
    elif unknown and _not_sent(unknown, str(raw), "cz" if cz else "sk"):
        # A note under an owner, in the part B that a long deed is sent without.
        return api_result
    else:
        decided.update({
            "status": "PASS",
            "detail": note or api_result.get("detail", "Clean title"),
        })
        if unknown:
            # Claude read the entries the screen has no rule for and found
            # them harmless: said on the card, so you can read them too.
            decided["soft_flags"] = decided["soft_flags"] + [
                f"entry the keyword screen has no rule for, read by Claude as "
                f"{level}: “{u[:70]}”" for u in unknown[:3]]
    return decided


# ── Main Runner ───────────────────────────────────────────────────────────────
_DB_STATUS = {"PASS": "PASS", "REJECT": "REJECTED", "UNVERIFIED": "UNVERIFIED"}


def _check(row: dict, refresh: bool = False) -> dict:
    """Read a listing's LV (check_listing) and store the plot it found."""
    result = check_listing(row, refresh=True) if refresh else check_listing(row)
    parcel = result.get("parcel")
    if parcel:
        set_parcel_data(row["id"], parcel["cadastral_area"], parcel["parcel_no"],
                        parcel["ku_code"], parcel["plot_lv"])
    return result


def _stays_rejected(row: dict, result: dict) -> bool:
    """The cadastre couldn't be read, and the flat was REJECTED on this very
    LV: nothing new was learned, so what was found there still stands."""
    said = re.match(r"LV (\S+?):", row.get("lv_detail") or "")
    return bool(result.get("lookup_failed") and row.get("lv_status") == "REJECTED"
                and row.get("lv_number")
                and (not said or said.group(1) == str(row["lv_number"])))


def _check_and_store(row: dict, module: str = "debt_bot", refresh: bool = False,
                     checked: dict | None = None, analysis=_ASK) -> dict:
    """Check a listing's LV, let Claude decide, store the verdict. `checked`
    and `analysis`: the check and Claude's read, when done already."""
    result = checked if checked is not None else _check(row, refresh)
    if _stays_rejected(row, result):
        return {**result, "status": "REJECT",
                "detail": f"couldn't be re-checked now ({result['detail']}) — the rejection "
                          f"stays: {row.get('lv_detail') or 'see the REJECTED tab'}"}
    # Claude-authoritative refinement (no-op when disabled / not the flat's LV).
    result = _decide_lv(result, analysis)
    # Every check replaces the last one's Claude read: one that Claude did not
    # decide (UNVERIFIED, Claude off, the call failed) stores none, so an
    # earlier "LOW … clean" never sits beside a new REJECTED or UNVERIFIED.
    set_lv_analysis(row["id"], result.get("llm_risk_level"), result.get("llm_analysis", ""))
    # Soft flags are the flat's own only when its own LV was read; an
    # UNVERIFIED check carries none (a plot LV's are not the flat's).
    soft = ("; ".join(result.get("soft_flags") or [])
            if result["status"] != "UNVERIFIED" else "")
    set_lv_status(row["id"], _DB_STATUS[result["status"]],
                  result.get("flag", "DEBT_FLAG"), result.get("detail", ""),
                  module=module, soft_flags=soft or None)
    return result


def _as_it_is_now(row: dict) -> dict | None:
    """The row as stored now — an LV number typed in since the run began — or
    None when someone checked it since (RE-VERIFY LV on its card)."""
    now = get_lv_row(row["id"]) if "lv_checked_at" in row else None
    if not now:
        return row
    if now["lv_checked_at"] and now["lv_checked_at"] != row["lv_checked_at"]:
        return None
    return now


def _inputs(row: dict | None) -> tuple:
    """What a stored verdict rests on: a change means the check is stale."""
    if not row:
        return ()
    pasted = None
    if row.get("market") == "cz":
        from database import get_lv_document_date
        pasted = get_lv_document_date(row["id"])
    return (row.get("lv_checked_at"), row.get("lv_number"), row.get("cadastral_area"), pasted)


def run_debt_filter(progress_callback=None, market: str | None = None,
                    batch: bool = False) -> tuple[int, int, int]:
    """Check every pending listing — `market`'s only, or every market's
    (None), each against its own cadastre. Returns (passed, rejected,
    unverified) — `passed` counts only flats whose own LV was read and found
    clean.

    batch=True (the daily run): every deed is read from the cadastre first,
    then Claude reads all that need it in one Message Batch at half the price
    (a read the batch refuses is asked again with its fallback, as one by
    one), and only then is each verdict decided and stored."""
    # Heal rows the old demo mode fabricated: "[DEMO]" rejections hid real
    # listings behind invented liens. Reset them to PENDING so they get an
    # honest re-check below. Idempotent — a clean DB is a no-op.
    healed = reset_demo_rejections()
    if healed:
        log.info(f"♻️  Reset {healed} fabricated [DEMO] rejections back to PENDING.")

    pending = get_pending_lv(recheck_days=LV_RECHECK_DAYS, market=market,
                             pass_days=LV_PASS_RECHECK_DAYS,
                             deal_days=LV_PASS_RECHECK_DEAL_DAYS)
    if not pending:
        log.info("✅ No pending LV checks.")
        return 0, 0, 0

    log.info(f"🔒 Running LV debt filter on {len(pending)} listings...")
    passed = rejected = unverified = plots = no_pin = failed = 0

    checks, reads = [None] * len(pending), [_ASK] * len(pending)
    skip, basis = set(), [()] * len(pending)
    if batch and claude_enabled():
        for i, row in enumerate(pending):
            if progress_callback:
                progress_callback(i + 1, len(pending), (row.get("address_raw") or "")[:55])
            row = _as_it_is_now(row)
            if row is None:
                skip.add(i)
                continue
            pending[i] = row
            again = (row.get("lv_status") or "") in ("PASS", "CLEAN")
            try:
                checks[i] = _check(row, refresh=again)
            except Exception as e:
                # The loop below takes this one by itself: raised here, it lost
                # every verdict already read.
                log.warning(f"  ⚠️  LV check of {row['id']}: {type(e).__name__}: {str(e)[:120]}")
                continue
            found = checks[i].get("parcel")
            basis[i] = _inputs({**row, "cadastral_area": found["cadastral_area"]} if found else row)
        need = [i for i, c in enumerate(checks) if c is not None and _wants_claude(c)]
        asks = [lv_request(str(checks[i]["raw"]),
                           "cz" if checks[i].get("market") == "cz" else "sk") for i in need]
        for i, read in zip(need, ask_json_many(asks)):
            reads[i] = read

    for i, row in enumerate(pending):
        addr = (row.get("address_raw") or "")[:55]
        if progress_callback and checks[i] is None and i not in skip:
            progress_callback(i + 1, len(pending), addr)
        # The batch may take 20 minutes, a long run hours: a verdict the owner
        # got meanwhile, or a number typed in, is newer than this one.
        if checks[i] is None and i not in skip:
            row = _as_it_is_now(row)
        elif i not in skip and basis[i]:
            stored = get_lv_row(row["id"]) if "lv_checked_at" in row else None
            if stored and _inputs(stored) != basis[i]:
                row = None
        if row is None or i in skip:
            log.info(f"  ↷ {addr} — checked or changed on its card meanwhile; left as it is")
            continue

        # A PASS due again is read from the cadastre itself: the cached copy
        # is the deed as it was when the tick was given.
        again = (row.get("lv_status") or "") in ("PASS", "CLEAN")
        result = (_check_and_store(row, checked=checks[i], analysis=reads[i])
                  if checks[i] is not None else
                  _check_and_store(row, refresh=True) if again else _check_and_store(row))
        if result["status"] == "REJECT":
            rejected += 1
            log.warning(f"  ❌ {addr} — {result['detail']}")
        elif result["status"] == "PASS":
            passed += 1
            log.info(f"  ✅ {addr} — {result['detail']}")
        else:
            unverified += 1
            if result.get("parcel"):
                plots += 1
            no_pin += bool(result.get("no_pin"))
            failed += bool(result.get("lookup_failed"))

        # No pause needed here — kataster_scraper throttles its own requests
        # (CADASTRAL_DELAY_SEC) and cache hits shouldn't wait at all.

    if unverified:
        log.warning(f"  ⚠️  {unverified} UNVERIFIED — no LV of the flat itself was read "
                    f"({plots} building plot(s) found from map pins; {no_pin} without a map "
                    f"pin from the portal, so no building looked up; {failed} lookup(s) "
                    f"failed). Enter a flat's "
                    f"LV number on its card to verify it.")
    log.info(f"✅ LV filter complete. Clean: {passed} | Rejected: {rejected} | "
             f"Unverified: {unverified}")
    return passed, rejected, unverified


def reverify(listing_id: str, lv_number: str | None = None,
             cadastral_area: str = "") -> dict:
    """Re-check one listing's LV now — before committing to a purchase, or
    after entering the flat's own LV number (and its katastrálne územie).
    lv_number=None keeps the stored one; "" clears it. The flat's own LV is
    read from the cadastre, not the cache (run_debt_filter keeps the cache)."""
    before = get_lv_row(listing_id)
    if lv_number is not None:
        set_flat_lv(listing_id, lv_number, cadastral_area)
    row = get_lv_row(listing_id)
    if not row:
        return {"status": "ERROR", "detail": "Not found"}
    if (before or {}).get("lv_number") != row["lv_number"] or \
            (before or {}).get("cadastral_area") != row["cadastral_area"]:
        # Another deed: a rejection made on the old one doesn't speak for it.
        row = {**row, "lv_status": None}
    return _check_and_store(row, module="debt_bot_reverify", refresh=True)


def save_flat_lvs(entries, verify: bool = False, progress_callback=None) -> dict:
    """Bulk entry from the LV to-do queue. `entries` is (listing_id, flat LV
    number, katastrálne územie) for each row whose numbers were typed in or
    changed. verify=True checks each one now (reverify); otherwise they are
    stored and queued for the next LV debt-filter run, so a list can be typed
    in without the cadastre being reachable.

    Returns {"saved": n, "PASS": n, "REJECT": n, "UNVERIFIED": n, "ERROR": n}
    (the verdict counts only when verify is set)."""
    entries = list(entries)
    out = {"saved": 0, "PASS": 0, "REJECT": 0, "UNVERIFIED": 0, "ERROR": 0}
    for i, (listing_id, lv_no, area) in enumerate(entries):
        if progress_callback:
            progress_callback(i + 1, len(entries), str(lv_no or ""))
        lv_no, area = (lv_no or "").strip(), (area or "").strip()
        if verify:
            try:
                res = reverify(listing_id, lv_number=lv_no, cadastral_area=area)
            except Exception as e:
                res = {"status": "ERROR", "detail": str(e)}
            out[res["status"] if res["status"] in out else "ERROR"] += 1
        else:
            set_flat_lv(listing_id, lv_no, area)
            queue_lv_check(listing_id)
        out["saved"] += 1
    return out


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    init_db()
    run_debt_filter()
