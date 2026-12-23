"""
modules/lv_screen.py — find the encumbrances in an LV (list vlastníctva) text.

The old screen asked two document-wide questions: does any reject keyword
appear, and does any bank name appear. A bank name anywhere then cleared every
keyword, so a private lien next to a bank mortgage passed, an exekúcia next to
a bank mortgage passed, and inflected forms ("začatie exekúcie", "exekučný
príkaz", "záložným právom") were never seen at all.

This screen reads each encumbrance on its own:

  - Matching runs on diacritic-folded, lower-cased text with Slovak word stems,
    so every case form of a term is caught ("exekúcia", "exekúcie",
    "exekučný", "Exekucia" typed without diacritics, …).
  - A lien (záložné právo) is cleared only by ITS OWN creditor — the name after
    "v prospech" (or "oprávnený" / "veriteľ" / "pre") in the same entry. A bank
    named in some other entry clears nothing.
  - Distress entries (exekúcia, konkurz, súdny spor / žaloba, výkon záložného
    práva, dražba, predbežné opatrenie, zaistenie) are never cleared by
    anything, whoever the creditor is.
  - Easements and pre-emption rights are tiered. A lifetime right to use or
    live in the flat, a pre-emption right held by a person or a company, and
    any easement whose kind can't be read are hard stops. A technical easement
    (utility lines, access, right of way) and a pre-emption right held by the
    state or a municipality are soft flags: recorded and shown, not rejected
    — unless config.LV_SOFT_FLAGS_REJECT says otherwise. Which is which is a
    judgement call for you or your lawyer.

The text is the plain text of the portal's LV report (kataster_scraper
fetch_lv_text). Its entry layout could not be checked against live reports
while writing this, so the rules lean conservative: a lien whose creditor
cannot be read counts as blocking.
"""

import re
import unicodedata
from dataclasses import dataclass

import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from config import LV_BANK_NAMES, LV_SOFT_FLAGS_REJECT


def fold(text: str) -> str:
    """Lower-case and strip diacritics, keeping every character's position, so
    a match on the folded text indexes straight back into the original."""
    out = []
    for c in text or "":
        base = unicodedata.normalize("NFD", c)[0].lower()
        out.append(base[0] if base else c)
    return "".join(out)


# The determination of who owns the flat. In part B it may be how the owner
# acquired it ("Titul nadobudnutia: Rozsudok … o určení vlastníckeho práva"),
# which burdens nothing: on its own it counts from part C on, like an auction
# (SK_VOCABULARY.part_c_only holds this very pattern). Proceedings for it
# ("začatie konania o určenie vlastníckeho práva") block wherever they are
# noted.
_OWNERSHIP_RULING_RE = re.compile(r"urcen\w*\s+vlastnick\w*\s+prav\w*")

# kind:
#   lien         — a security right; ordinary when the creditor is a bank
#   encumbrance  — burdens the property whoever holds it
#   distress     — enforcement, insolvency or litigation; never cleared, not
#                  even by the Claude read in modules/debt_bot._decide_lv
_RULES = (
    ("exekúcia",       "distress",    r"exeku"),           # exekúcia, exekučný príkaz, exekútor
    ("konkurz",        "distress",    r"konkurz"),
    # A court case, a court's note that the owner's title is disputed
    # ("poznámka o spornosti"), or proceedings to determine who owns it.
    ("súdny spor",     "distress",    r"sudn\w*\s+(?:spor|konan)\w*|(?<!\w)zalob\w*|"
                                      r"(?<!\w)spornost\w*|"
                                      r"(?<!\w)(?:konan\w*|spor(?:u|y|e|om|ov|och)?(?!\w)|navrh\w*|zalob\w*)"
                                      r"\W+(?:\S+\s+){0,8}?"
                                      + _OWNERSHIP_RULING_RE.pattern + "|"
                                      + _OWNERSHIP_RULING_RE.pattern
                                      + r"\W+(?:\S+\s+){0,3}?konan\w*"),
    # The determination itself, from part C on (compiled already: re.compile
    # hands this same object to _COMPILED, which part_c_only names).
    ("súdny spor",     "distress",    _OWNERSHIP_RULING_RE),
    # A pledgee has started enforcing its lien: the bank's name on the note
    # clears nothing.
    ("výkon záložného práva", "distress",
     r"vykon\w*\s+zal(?:ozn\w*|\.)\s*pr(?:av\w*|\.)|(?<!\w)predaj\w*\s+zaloh\w*"),
    # An auction, a court's ban on disposing of the flat, a seizure in
    # criminal proceedings: a sale may be void, or the flat may go to someone
    # else. (An auction counts from part C on: SK_VOCABULARY.part_c_only.)
    ("dražba",         "distress",    r"(?<!\w)drazb\w*|(?<!\w)drazobn\w*"),
    ("predbežné opatrenie", "distress", r"predbezn\w*\s+opatren\w*|zakaz\w*\s+naklad\w*"),
    # What Slovak courts order since July 2016 (Civil Dispute Code) in place
    # of a predbežné opatrenie.
    ("neodkladné opatrenie", "distress", r"(?:neodkladn|zabezpecovac)\w*\s+opatren\w*"),
    ("výkon rozhodnutia", "distress", r"vykon\w*\s+rozhodnut\w*"),
    ("úpadok",         "distress",    r"(?<!\w)upad(?:ok|ku|kom|c\w*)(?!\w)"),
    ("zaistenie",      "distress",
     r"zaisten\w*\s+(?:\w+\s+)?(?:nehnutel\w*|majetk\w*|bytu|penazn\w*|prostriedk\w*|"
     r"narok\w*(?!\s+(?:bank|verite|zalozn)))|trestn\w*\s+poriad\w*"),
    ("vecné bremeno",  "encumbrance", r"vecn\w*\s+bremen\w*"),
    # A ban on selling or encumbering the flat ("zákaz scudzenia / prevodu /
    # zaťaženia", "obmedzenie prevodu"): the flat can't pass to you without
    # its holder's consent. Tiered in _tier: a bank's goes with its mortgage.
    ("zákaz prevodu",  "encumbrance", r"zakaz\w*\s+(?:scudz|prevod|zatazen)\w*|"
                                      r"obmedzen\w*\s+(?:prevod|scudz)\w*"),
    ("predkupné právo", "encumbrance", r"predkupn\w*\s+prav\w*"),
    # ── Entries the screen used to pass as clean (audit of 12 Nov 2026) ──
    # A plomba: the cadastre has a proposal on file that will change the
    # rights to the flat (a sale to someone else, a new lien). It is printed
    # with the property, so it is read in every part. A pending "návrh na
    # vklad" / "prebieha konanie" says the same in words (part C on).
    ("plomba",         "encumbrance", r"(?<!\w)plomb\w*"),
    ("prebiehajúce konanie", "encumbrance",
     r"navrh\w*\s+na\s+vklad\w*|prebieha\w*\s+konan\w*|"
     r"konan\w*\s+o\s+(?:povolen\w*\s+)?vklad\w*"),
    # A right to live in or use the flat for life, written without the words
    # "vecné bremeno" ("Právo doživotného bývania a užívania bytu …").
    ("doživotné užívanie", "encumbrance",
     r"dozivotn\w*\s+(?:\w+\s+){0,2}?(?:byvan|uzivan|prav)\w*|prav\w*\s+dozivotn\w*"),
    ("právo spätnej kúpy", "encumbrance", r"spatn\w*\s+(?:kup|odkup)\w*"),
    ("nájomné právo",  "encumbrance",
     r"najomn\w*\s+(?:prav|zmluv|vztah)\w*|(?<!\w)najomc\w*"),
    ("zádržné právo",  "encumbrance", r"zadrzn\w*\s+prav\w*"),
    # The title itself is in doubt, or the owner can't dispose of the flat.
    ("duplicitné vlastníctvo", "distress", r"duplicit\w*\s+vlastn\w*"),
    ("spochybnená hodnovernosť", "distress",
     r"hodnovernost\w*[^.]{0,80}?spochybn\w*|spochybn\w*[^.]{0,80}?hodnovernost\w*"),
    ("obmedzenie nakladania", "distress",
     r"obmedzen\w*\s+(?:naklad|dispozic)\w*|obmedzen\w*\s+vlastnick\w*\s+prav\w*"),
    ("nútená správa",  "distress",    r"nuten\w*\s+sprav\w*"),
    ("vyvlastnenie",   "distress",    r"(?<!\w)vyvlast\w*"),
    # Restructuring, debt relief, protection from creditors: insolvency by
    # another name ("konkurz" has its own rule).
    ("reštrukturalizácia", "distress",
     r"restrukturaliz\w*|(?<!\w)oddlzen\w*|splatkov\w*\s+kalendar\w*|"
     r"ochran\w*\s+pred\s+veritel\w*"),
    ("zabezpečovacie prevodné právo", "lien",
     r"zabezpecovac\w*\s+prevodn\w*\s+prav\w*"),
    ("záložné právo",  "lien",        r"zalozn\w*\s+prav\w*"),
)
_COMPILED = [(label, kind, re.compile(pat)) for label, kind, pat in _RULES]

# Raised whenever a change to the rules could turn a stored PASS into a
# REJECT: init_db sends the Slovak PASS verdicts made under an older version
# back to the LV check (database.schema._rescreen_lv_passes).
# 2: transfer bans ("zákaz prevodu / scudzenia", "obmedzenie prevodu").
# 3: the owners' statutory lien (§ 15 of Act 182/1993) is a soft flag — this
#    one can turn a stored REJECT into a PASS, so lien rejections are checked
#    again too.
# 4: twelve more kinds of entry (plomba, lifetime use without "vecné bremeno",
#    restrictions on disposal, …), a part C entry no rule names no longer
#    passes (unrecognised_entries), and one-word bank names ("Privatbanka",
#    "SLSP") are banks: PASS verdicts and lien rejections are checked again.
# 5: court orders since 2016 (neodkladné / zabezpečovacie opatrenie), úpadok,
#    výkon rozhodnutia; every entry of part C and every note under an owner in
#    part B must be one a rule names; a second easement is read on its own; a
#    bank named beside a private creditor clears nothing: PASS verdicts are
#    checked again.
RULES_VERSION = 5

# Who a lien is in favour of. "v prospech" is the register's standard wording;
# the others turn up in older entries.
_CREDITOR_MARKERS = (
    re.compile(r"v\s+prospech\s*:?\s*"),
    re.compile(r"opravnen\w*\s*:?\s*"),
    re.compile(r"(?<!\w)verite\w*\s*:?\s*"),
    re.compile(r"(?<!\w)pre\s+"),
)
# A lien phrase that only refers back to the lien its entry already named
# ("… podľa zmluvy o zriadení záložného práva č. …") is not a second lien.
_REFERENCE_BEFORE = re.compile(r"zmluv|zriaden|zanik|vymaz|zrus")

# Slovak law reserves the word "banka" for licensed banks, so the word itself
# identifies one; the config list adds names and abbreviations that don't
# contain it (VÚB, ČSOB, Oberbank, mBank, …) — as whole words. A non-bank
# company of a banking group (leasing, insurance, factoring, an investment
# firm) or a credit union is no bank, whatever its name shares with one.
# A bank is an akciová spoločnosť / akciová společnost by law (SK zákon
# 483/2001 § 2, CZ zákon 21/1992 § 1): a limited company is none, whatever
# its name says ("BANKA PLUS s.r.o.").
_LIMITED_COMPANY = r"(?<!\w)s\.?\s?r\.?\s?o(?!\w)|(?<!\w)spol\.?\s+s\s+r\.?\s?o"
_NON_BANK = r"leasing|poistov|fa[ck]toring|invest(?!ic)|druzstv|" + _LIMITED_COMPANY
_BANK_RE = re.compile(
    rf"^(?!.*(?:{_NON_BANK})).*?(?:"
    # "banka" / "bank" as a word or a word's ending: Privatbanka, and the
    # names old liens still carry (Istrobanka, Volksbank, Sberbank, Citibank).
    r"(?<!\w)\w*bank(?:a|y|e|u|ou|ovi|ami)?(?!\w)|sporiteln|"
    + "|".join(rf"(?<!\w){re.escape(fold(b))}(?!\w)" for b in LV_BANK_NAMES)
    + ")", re.S)

# The statutory lien of § 15 of Act 182/1993 (o vlastníctve bytov): it arises
# by law on every flat in a building, in favour of the owners' association
# (spoločenstvo vlastníkov) or, without one, the other owners, and secures
# what the flat owes the building (fond opráv, services). It is on a great
# many LVs and is no private debt — but it does follow the flat, so the card
# flags it: ask the správca for a potvrdenie o bezdlžnosti. Recognised by the
# act it cites, or by whom it is in favour of. Owners enforcing it ("výkon
# záložného práva") is distress and blocks as ever.
_STATUTORY_ACT_RE = re.compile(r"182\s*/\s*(?:19)?93(?!\d)")
_STATUTORY_PAR_RE = re.compile(r"§\s*15(?!\d)")
_OWNERS_RE = re.compile(r"(?<!\w)(?:ostatn\w*\s+)?vlastnik\w*\s+bytov|"
                        r"(?<!\w)spolocenstv\w*\s+vlastnik\w*")
STATUTORY_LIEN_NOTE = ("statutory lien of the building's owners (§ 15 of Act 182/1993) — "
                       "on most flats; ask the správca to confirm the flat owes nothing")


def _statutory_owners_lien(entry_text: str, creditor: str) -> bool:
    """The lien entry (folded text, from its phrase to the entry's end) is the
    owners' statutory one."""
    return bool((_STATUTORY_ACT_RE.search(entry_text) and _STATUTORY_PAR_RE.search(entry_text))
                or _OWNERS_RE.search(fold(creditor or "")))


_CREDITOR_SPAN = 60    # longest creditor name read after the marker
_MARKER_SPAN   = 120   # how far after a lien phrase its creditor may start
_ENTRY_SPAN    = 400   # a back-reference must sit this close to its lien

# ── Tiers for vecné bremeno / predkupné právo (folded text) ──────────────────
# A right for someone to use or live in the flat for life: whoever buys it,
# buys a sitting occupant. Always a hard stop, even beside a technical word.
# The noun ("doživotného užívania bytu", "bývania") or the verb ("právo
# užívať byt", "bývať v byte", "do smrti"). The flat or a room may come a
# word or two after it ("užívať celý byt", "užívania jednej izby", "užívania
# kuchyne v byte"); a building or a part of the land may not, as a utility's
# "užívania elektroenergetickej stavby" or "užívania časti nehnuteľnosti" is
# no one's home.
_PERSONAL_USE_RE = re.compile(
    r"doziv|dozit|byvan|(?<!\w)byvat(?!\w)|(?<!\w)do\s+smrti(?!\w)|"
    r"uzivan\w*\s+(?:bytu|bytom|nehnutel|stavb|domu|miestnost)|"
    r"(?<!\w)uzivat\s+(?:(?:byt|dom)(?:u|om|e)?(?!\w)|nehnutel|stavb|miestnost)|"
    r"(?<!\w)uziva(?:n\w*|t)\s+(?:\w+\s+){0,2}(?:byt(?:u|om|e|y)?(?!\w)|izb\w*)")
# Lines, pipes and access across the land: common, and no bar to letting.
_TECHNICAL_RE = re.compile(
    r"inzinier|siet|vedeni|elektr|plyn|vodovod|vodn\w*\s+stavb|kanaliz|rozvod|"
    r"energet|distribuc|telekom|trafostanic|teplovod|potrub|pripojk|kabel|"
    r"ochrann\w*\s+pasm|prechod|prejazd|pristup|chodz|udrzb")
# A pre-emption right of the state or a municipality (common on flats first
# sold off by the city) needs its waiver, not a different flat.
_PUBLIC_HOLDER_RE = re.compile(
    r"(?<!\w)(?:obec|obce|mesto|mesta|mestsk\w*\s+cast\w*|slovensk\w*\s+republik\w*|"
    r"statn\w*|samospravn\w*\s+kraj\w*|vyssi\w*\s+uzemn\w*)(?!\w)")


# An entry's register number opens the next entry: "V 512/2019", "Z 55/2021".
_ENTRY_NO_RE = re.compile(r"(?<!\w)[vzp]\s*-?\s*\d{1,6}/\d{2,4}")
# A new entry's heading: its ordinal, register number and dash ("2 V 200/2021
# - "). A register number inside an entry ("podľa V 100/2015 zmluvy", "byt č.
# 12 V …", "IČO … V …", a date before it) has no ordinal of its own.
_SK_ENTRY_HEAD_RE = re.compile(
    r"(?<![\w./])(?<!c\.\s)\d{1,3}\.?\s+[vzp]\s*-?\s*\d{1,6}/\d{2,4}\s*[-–]\s")
# Where a new Slovak entry starts: a register number, its heading's dash and
# a type line in capitals ("P 55/2022 - Poznámka …" — a contract's own
# "V 100/2015 - zmluva o …" is part of its entry), or a line opened by an
# ordinal and then a register number or a capital ("2 V 200/2021 Zmluva …",
# "2 Zmluva …"). A lien's creditor, or its back-reference, never reaches
# past one.
_SK_NEW_ENTRY_RE = re.compile(
    r"(?<!\w)(?<![Pp]odľa )(?<![Pp]odla )"     # "podľa V 2797/2013 - Zmluva …" cites
    r"[VZPvzp]\s*-?\s*\d{1,6}/\d{2,4}\s*[-–]\s*(?=[A-ZÁÄČĎÉÍĹĽŇÓÔŔŠŤÚÝŽ])")
_SK_LINE_ENTRY_RE = re.compile(
    r"^[ \t]*\d{1,3}\.?[ \t]+(?:[VZP][ \t]*-?[ \t]*\d{1,6}/\d{2,4}[ \t]*[-–]?[ \t]*)?"
    r"(?=[A-ZÁÄČĎÉÍĹĽŇÓÔŔŠŤÚÝŽ])", re.M)


_SK_INLINE_ENTRY_RE = re.compile(
    r"(?<![\w./])(?<!č\.\s)(?<!č\.)\d{1,3}\.?\s+(?:[VZP]\s*-?\s*\d{1,6}/\d{2,4}\s*[-–]?\s*)?"
    r"(?=(?:Z(?i:áložn|mluv|riaden|abezpečovac)|V(?i:ecn)|P(?i:redkupn|oznámk)|E(?i:xeku))\w*)")
# The ordinal right before a lien phrase (folded): "1 V 2797/2013 - ", "1 ".
_SK_ORDINAL_BEFORE_RE = re.compile(
    r"(?<![\w./])(\d{1,3})\.?\s+(?:[vzp]\s*-?\s*\d{1,6}/\d{2,4}\s*[-–]?\s*)?$")


def _opens_between(text: str, a: int, b: int) -> bool:
    """A new Slovak entry's ordinal and type stand in text[a:b + 1]."""
    return bool(_SK_INLINE_ENTRY_RE.search(text, a, b)
                or re.search(r"(?<![\w./])\d{1,3}\.?\s+$", text[a:b]))


def _sk_next_entry(text: str, low: str, pos: int, endpos: int,
                   next_no: str | None = None) -> int:
    """Where the next Slovak entry starts in [pos, endpos), else endpos. With
    `next_no` (the entry after this lien's own), an ordinal inside a line
    opens it only when it is that number: "vchod 1 Zmluva …", "Bratislava 1
    Zmluva …" are part of the entry."""
    inline = next((m for m in _SK_INLINE_ENTRY_RE.finditer(text, pos, endpos)
                   if next_no is None
                   or re.match(r"\s*(\d{1,3})", m.group()).group(1) == next_no), None)
    found = [m.start() for m in (_SK_NEW_ENTRY_RE.search(text, pos, endpos),
                                 _SK_LINE_ENTRY_RE.search(text, pos, endpos), inline) if m]
    return min(found, default=endpos)


# A contract's register number right after the lien phrase that names the
# contract ("zmluvy o zriadení záložného práva V 2797/2013"), not followed by
# an entry's dash.
_CONTRACT_NO_RE = re.compile(
    r"[\s,]*(?:c\.\s*)?[vzp]\s*-?\s*\d{1,6}/\d{2,4}(?!\d)(?!\s*[-–]\s)")


# The holder's name and address ("v prospech Jana Nováková, Plynárenská 7, …"),
# up to the right's own description ("- právo …", "spočívajúce v …", "podľa
# …", "v zmysle zák. …", "na uloženie …"): a street or a surname is no
# utility line.
_HOLDER_BLOCK_RE = re.compile(
    r"v\s+prospech[\s\S]*?(?=\s[-–—]\s|§|(?<!\w)(?:prav[oae]|spociva\w*|podla|v\s+rozsahu|"
    r"v\s+zmysle|zak(?:on\w*|\.)|na\s+(?:ulozen|umiestnen|zriaden|vedeni)\w*)(?!\w)|$)")
# A company's legal form, in the holder's own name or right after it
# ("Západoslovenská energetika, a.s.", "Slovak Telekom, a.s."): then that name
# says what the easement serves. A person's surname ("Kabelková") says
# nothing, nor does a form or an IČO further on in the holder's block — a
# co-holder's, an address's, a sole trader's IČO.
_LEGAL_FORM_RE = re.compile(r"(?<!\w)(?:a\.\s?s\.?|s\.\s?r\.\s?o|s\.\s?p\.|akciov\w*\s+spolocnost\w*|"
                            r"spolocnost\w*\s+s\s+rucen\w*\s+obmedzen\w*|statn\w*\s+podnik\w*)(?!\w)")


def _holder_is_company(entry_text: str) -> bool:
    """The holder's name (folded entry text, after "v prospech") carries a
    company's legal form, in it or directly after it."""
    m = _CREDITOR_MARKERS[0].search(entry_text)
    if not m:
        return False
    rest = entry_text[m.end():]
    cut = _NAME_END.search(rest)
    name = rest[:cut.start()] if cut else rest
    return bool(_LEGAL_FORM_RE.search(name)
                or _LEGAL_FORM_RE.match(rest[len(name):].lstrip(" \t\r\n,")))


# Kinds of entry whose tier doesn't depend on who holds them.
_FIXED_TIERS = {
    "doživotné užívanie": ("hard", "lifetime right to use or live in it"),
    "právo spätnej kúpy": ("hard", "someone holds a right to buy it back"),
    "nájomné právo":      ("hard", "a lease is registered on it — it binds a new owner"),
    "zádržné právo":      ("hard", "a creditor's right to retain it"),
    "plomba":             ("soft", "a change of rights is pending at the cadastre (plomba) — "
                                   "find out what it is before an offer"),
    "prebiehajúce konanie": ("soft", "proceedings on it are pending at the cadastre — "
                                     "find out what they are before an offer"),
}


def _tier(label: str, entry_text: str, holder: str) -> tuple[str, str]:
    """("hard" | "soft", why) for an easement or a pre-emption right, from its
    own entry's text (folded) and the holder's name."""
    if label == "vecné bremeno":
        if _PERSONAL_USE_RE.search(entry_text):
            return "hard", "lifetime right to use or live in it"
        if _TECHNICAL_RE.search(_HOLDER_BLOCK_RE.sub(" ", entry_text)) or (
                _holder_is_company(entry_text) and _TECHNICAL_RE.search(fold(holder))):
            return "soft", "utility / access easement"
        return "hard", "kind of easement not recognised"
    if label in _FIXED_TIERS:
        return _FIXED_TIERS[label]
    if label == "zákaz prevodu":
        # A bank registers one with its mortgage, and it is lifted when the
        # loan is repaid from the price. Anyone else's — a town's or ŠFRB's on
        # a subsidised flat, a person's — needs their consent to sell.
        h = fold(holder)
        if h and is_bank(holder) and not re.search(r"sfrb|statn\w*\s+fond", h):
            return "soft", "bank's ban that goes with its mortgage — lifted when it is repaid"
        return "hard", "ban on transfer: the holder must consent to the sale"
    if _PUBLIC_HOLDER_RE.search(fold(holder)):
        return "soft", "pre-emption right of the state or a municipality"
    return "hard", "pre-emption right of a person or company"


# Where a creditor's name ends: its address / IČO / "na byt č. …" follow a
# comma or a keyword, and a sentence ends at a period after a full word ("a.s."
# and initials don't end one). Only the name may clear a lien — read further
# and a bank mentioned in the next sentence would clear a private creditor's.
_NAME_END = re.compile(
    r"[,;(]|\s[-–]\s|(?<!\w)ico(?!\w)|(?<!\w)nar\.|"
    r"(?<=\w{3})(?<!ing)(?<!mgr)(?<!dr)\.(?:\s|$)|"
    r"(?<!\w)na\s+(?:byt|nebyt|nehnut|parc|pozem|stavb|podiel)|"
    # In what capacity: "Kováč Peter ako postupník Slovenskej sporiteľne" is
    # Kováč Peter's lien, not the bank's.
    r"(?<!\w)ako(?!\w)|(?<!\w)(?:postupn|postupc|postupit)|(?<!\w)(?:pravn\w*\s+)?nastupc|"
    r"(?<!\w)nastupnic"
)


def _creditor_name(span: str, name_end: re.Pattern = _NAME_END) -> str:
    cut = name_end.search(fold(span))
    name = span[:cut.start()] if cut else span
    return re.sub(r"\s+", " ", name).strip(" :.-")


# " a " inside one bank's own name, not between two creditors.
_BANK_NAME_AND_RE = re.compile(
    r"(zarucn\w*|cesk\w*|slovensk\w*)\s+a(?=\s+(?:rozvojov|slovensk|moravsk|cesk)\w*)")
_CO_HOLDER_RE = re.compile(r"\s+(?:a|spolu\s+s)\s+|\s+/\s+")


def is_bank(creditor: str, bank_re: re.Pattern = _BANK_RE) -> bool:
    """The creditor is a bank — each of them, when the name joins two ("Kováč
    Peter a Tatra banka": the private one's half is no bank lien). Whatever
    follows " a " in lower case goes on with the same name."""
    low = fold(creditor)
    if not bank_re.search(low):
        return False
    kept = _BANK_NAME_AND_RE.sub(lambda m: m.group(1) + " " * (len(m.group()) - len(m.group(1))),
                                 low)
    parts, pos = [], 0
    for m in _CO_HOLDER_RE.finditer(kept):
        if creditor[m.end():m.end() + 1].isupper():
            parts.append(low[pos:m.start()])
            pos = m.end()
    parts.append(low[pos:])
    return all(bank_re.search(p) for p in parts if p.strip())


# A second creditor after the first one's name ends: ", a.s. a Kováč Peter",
# or further on, given away by a birth date ("… Bratislava a Kováč Peter, nar.").
_NEXT_HOLDER_RE = re.compile(
    r"[\s,]*(?:a\.\s?s\.|akciov\w*\s+spolocnost\w*)?[\s,]*(?<!\w)(?:a|spolu\s+s)\s+")
_BORN_HOLDER_RE = re.compile(r"(?<!\w)(?:a|spolu\s+s)\s+((?:\w+\.?\s+){1,4}\w+)\s*,?\s*nar\.")
# The claim passed on: "pohľadávka postúpená na EOS KSI Slovensko, s.r.o.".
_ASSIGNED_RE = re.compile(r"(?<!\w)posto?up(?:en|il)\w*\s+(?:na|ve?\s+prospech|spolo?e?cnosti)\s+")


def _other_holder(rest: str, bank_re: re.Pattern, name_end: re.Pattern) -> str:
    """After a bank's name in its lien entry (`rest`, original text): the
    co-creditor or the assignee named there who is no bank, or ""."""
    low = fold(rest)
    found = []
    m = _NEXT_HOLDER_RE.match(low)
    if m and rest[m.end():m.end() + 1].isupper():
        found.append(m.end())
    found += [m.start(1) for m in _BORN_HOLDER_RE.finditer(low)
              if rest[m.start(1):m.start(1) + 1].isupper()]
    found += [m.end() for m in _ASSIGNED_RE.finditer(low)]
    for at in found:
        name = _creditor_name(rest[at:at + _CREDITOR_SPAN], name_end)
        if name and not is_bank(name, bank_re):
            return name
    return ""


def _excerpt(text: str, start: int, length: int = 160) -> str:
    return re.sub(r"\s+", " ", text[start:start + length]).strip()


@dataclass(frozen=True)
class Vocabulary:
    """One register's words for the screen below: the Slovak one here, the
    Czech one in modules/lv_screen_cz. The reading is the same for both."""
    rules: tuple                 # (label, kind, compiled pattern) on folded text
    creditor_markers: tuple      # what precedes a lien's creditor, most usual first
    holder_markers: tuple        # what precedes an easement's / a right's holder
    reference_before: re.Pattern  # a lien phrase after this only refers back
    bank_re: re.Pattern
    name_end: re.Pattern
    tier: object                 # (label, folded entry text, holder) -> (tier, why)
    entry_no_re: re.Pattern
    distress_lien_prefix: str    # "exekučné záložné právo": the distress's own lien
    # A back-reference stays in its own entry: a lien phrase with an entry
    # separator (entry_no_re) since the last lien is a new lien (Czech).
    reference_needs_same_entry: bool = False
    # Rules read only from part C's heading on, when part_c_at finds one — by
    # label, or one compiled pattern of a label: their words may also name,
    # in part B, how the owner acquired the flat (bought at an auction,
    # awarded by a court's ruling on ownership), which burdens nothing.
    part_c_only: frozenset = frozenset()
    part_c_at: object = None     # (text) -> index of part C's heading, or None
    # (folded entry text, creditor) -> a non-bank lien that is flagged, not
    # blocking (Slovakia's § 15 owners' lien); None: every non-bank lien blocks.
    statutory_lien: object = None
    # {label: label}: a hit of the first is part of the second's entry when
    # that one came just before it ("Vecné bremeno - právo doživotného
    # užívania" is one easement, not an easement and a lifetime right).
    absorbed_by: tuple = ()
    # Distress words that may also tell, in part B, how the owner acquired the
    # flat ("Titul nadobudnutia: … výkon rozhodnutia"): no hit there.
    not_in_title: frozenset = frozenset()
    # Liens' side pledges, which may name no creditor of their own.
    pledge_labels: frozenset = frozenset()


# Where part C (ťarchy — the encumbrances) starts in the report's text:
# "ČASŤ C: ŤARCHY", "Časť C - Ťarchy", "C. ŤARCHY".
_PART_C_RE = re.compile(r"cast\s*c\s*[:.\-–]?\s*tarch\w*|(?<!\w)c\s*[.:]\s*tarch\w*")


# Before part C, proceedings on who owns the flat named in the owner's title
# ("Titul nadobudnutia: Rozsudok … v spore o určenie vlastníckeho práva") are
# the case the owner won; after a note ("Poznámka", "Iné údaje") a pending one.
_TITLE_OR_NOTE_RE = re.compile(r"titul\w*\s+nadobud\w*|(?<!\w)poznamk\w*|ine\s+udaj\w*")


# Part B's heading, and where a note under an owner ends: the next title, the
# next share, or the next owner ("2 Nová Mária, …", "2 [OSOBA2]").
_PART_B_RE = re.compile(r"cast\s*b(?!\w)|(?<!\w)b\s*[.:]\s*vlastni")
_NOTE_LABEL_RE = re.compile(r"(?<!\w)(?:poznamk\w*|ine\s+udaj\w*)(?!\w)\s*:?")
_NOTE_END_RE = re.compile(r"titul\w*\s+nadobud|(?<!\w)spoluvlastnick\w*\s+podiel")
_CAP = "A-ZÁÄČĎÉÍĹĽŇÓÔŔŠŤÚÝŽ"
_NEXT_OWNER_RE = re.compile(
    rf"(?<![\w./])\d{{1,3}}\.?\s+(?:\[|(?:[{_CAP}][\w'’-]*\.?\s+){{1,4}}[{_CAP}][\w'’-]*\.?\s*[,(])")


def _part_b_notes(text: str, low: str, c_at: int) -> list[tuple[int, int]]:
    """Where each note under an owner ("Poznámka", "Iné údaje") lies in part
    B, its label included. [] without a part B heading before `c_at`."""
    b = _PART_B_RE.search(low, 0, c_at)
    if not b:
        return []
    out, pos = [], b.end()
    while True:
        label = _NOTE_LABEL_RE.search(low, pos, c_at)
        if not label:
            return out
        end = min([c_at] + [m.start() for m in (
            _NOTE_END_RE.search(low, label.end(), c_at),
            _NOTE_LABEL_RE.search(low, label.end(), c_at)) if m])
        for owner in _NEXT_OWNER_RE.finditer(text, label.end(), end):
            # "1 Uznesenie Okresného Súdu, …" is the note, not an owner.
            if not _SUSPECT_RE.search(fold(owner.group())):
                end = owner.start()
                break
        out.append((label.start(), end))
        pos = max(end, label.end())


def has_part_c(lv_text) -> bool:
    """The text has a part C heading: one part_c_start knows ("C. ŤARCHY"
    too), or a bare "ČASŤ C". An error or maintenance page has none."""
    return part_c_start(lv_text) is not None or bool(
        _PART_C_BARE_RE.search(fold(str(lv_text or ""))))


_PART_A_RE = re.compile(r"cast\s*a(?!\w)|(?<!\w)a\s*[.:]\s*majetkov")


def lists_no_flat(lv_text) -> bool:
    """Part A names no flat: the deed of the land or the building, not of a
    flat. False when the text has no parts A and B to tell by."""
    low = fold(str(lv_text or ""))
    a = _PART_A_RE.search(low)
    b = _PART_B_RE.search(low, a.end()) if a else None
    if not b:
        return False
    # An empty section's heading ("Byty a nebytové priestory: Bez zápisu").
    part = re.sub(r"byt\w*\s+a\s+nebytov\w*\s+priestor\w*\s*[:\-–]?\s*(?:bez\s+zapis|ziadn|nie\s+su)\w*",
                  " ", low[a.end():b.start()])
    return not re.search(r"(?<!\w)byt(?:y|u|ov|e|om)?(?!\w)|(?<!\w)apartman|"
                         r"(?<!\w)nebytov\w*\s+priestor\w*\s+c", part)


# Words before "družstevný / družstevní" that say the flat is not held in a
# cooperative ("nejde o družstevný byt", "nie v družstevnom", "není to
# družstevní byt", "v bývalém družstevním domě", "postavený ako družstevný"),
# or that it is a street's name.
_NOT_COOP_BEFORE_RE = re.compile(
    r"(?<!\w)(?:nie|nejde|nejedna|neni|nikoliv?|ne|povodn[eay]|puvodn[eai]|drive|byval\w*|postaven\w*|"
    r"zo?|ulic[aei]|ul\.?)"
    r"(?:\s+(?:je|to|sa|se|jde|o|vo?|ve|ako|jako|uz|ziadny|zadny)){0,3}\s*$")


def says_cooperative(folded: str, coop_re: re.Pattern) -> bool:
    """One of the ad's cooperative words is not denied right before it. The
    adjective is `coop_re`'s group 1; its other wordings stand on their own."""
    return any(m.group(1) is None
               or not _NOT_COOP_BEFORE_RE.search(folded[max(0, m.start() - 40):m.start()])
               for m in coop_re.finditer(folded))


def _in_title_of_acquisition(low: str, at: int) -> bool:
    last = None
    for last in _TITLE_OR_NOTE_RE.finditer(low, 0, at):  # noqa: B007 (keeps the last match)
        pass
    return bool(last and last.group().startswith("titul"))


def part_c_start(lv_text) -> int | None:
    """Index of part C's heading in an LV text, or None when there is none to
    recognise. Part C runs to the end of the report (notes and "Iné údaje"
    follow the ťarchy), so everything from here on is what can block."""
    m = _PART_C_RE.search(fold(str(lv_text or "")))
    return m.start() if m else None


SK_VOCABULARY = Vocabulary(
    rules=tuple(_COMPILED), creditor_markers=_CREDITOR_MARKERS,
    holder_markers=_CREDITOR_MARKERS[:1], reference_before=_REFERENCE_BEFORE,
    bank_re=_BANK_RE, name_end=_NAME_END, tier=_tier, entry_no_re=_ENTRY_NO_RE,
    distress_lien_prefix="exeku",
    part_c_only=frozenset({"dražba", "prebiehajúce konanie", _OWNERSHIP_RULING_RE}),
    part_c_at=part_c_start,
    statutory_lien=_statutory_owners_lien,
    absorbed_by=(("doživotné užívanie", "vecné bremeno"),),
    not_in_title=frozenset({"neodkladné opatrenie", "výkon rozhodnutia", "úpadok"}),
)

# Kinds of right a flat may carry several of, each with a tier of its own.
_TIERED = frozenset({"vecné bremeno", "predkupné právo", "zákaz prevodu",
                     "věcné břemeno", "předkupní právo"})


def _new_right(text: str, low: str, v: "Vocabulary", last: tuple[int, int], start: int) -> bool:
    """A right named again at `start`, after the same kind at `last`: another
    entry's ("… sietí v prospech ZSE - č.z. 23/05 2 Vecné bremeno - právo
    doživotného užívania …"), not the entry's own back-reference ("… podľa
    zmluvy o zriadení vecného bremena")."""
    if v.entry_no_re.search(low, last[0], start):
        return True
    between = low[last[1]:start]
    if len(re.findall(r"[^\W\d_]{3,}", between)) == 0:
        return False                      # "Vecné bremeno: Vecné bremeno - …"
    refers = bool(v.reference_before.search(low[max(last[1], start - 40):start])
                  or re.search(r"zodpoved\w*\s+$", between))
    if not refers:
        return text[start].isupper()
    if v.reference_needs_same_entry:
        return False
    # "2 Zmluva o zriadení vecného bremena - …" opens an entry; "Hlavná 7
    # Zmluva …" does not: its ordinal is the entry's own or the next one.
    own = _SK_ORDINAL_BEFORE_RE.search(low, max(0, last[0] - 30), last[0])
    for rx, src in ((_SK_LINE_ENTRY_RE, text), (_SK_INLINE_ENTRY_RE, text)):
        for m in rx.finditer(src, last[1], start):
            k = int(re.match(r"\s*(\d{1,3})", m.group()).group(1))
            if own is None or k in (int(own.group(1)), int(own.group(1)) + 1):
                return True
    return False


def screen_lv(lv_text, vocabulary: Vocabulary | None = None) -> list[dict]:
    """Every encumbrance in the LV text, in document order — read with the
    Slovak register's words unless `vocabulary` gives another's.

    Each entry: {flag, kind, blocking, creditor, excerpt}. `blocking` is False
    only for a lien whose own creditor is a bank; `creditor` is the text read
    after the creditor marker (None when no lien creditor applies).
    """
    v = vocabulary or SK_VOCABULARY
    text = str(lv_text or "")
    low = fold(text)

    c_at = v.part_c_at(text) if v.part_c_only and v.part_c_at else None
    # A note under an owner in part B burdens the flat as part C does.
    notes = _part_b_notes(text, low, c_at) if c_at else []
    hits = sorted(
        (m.start(), m.end(), label, kind)
        for label, kind, rx in v.rules
        for m in rx.finditer(low)
        if c_at is None or m.start() >= c_at
        or any(a <= m.start() < b for a, b in notes)
        or (label not in v.part_c_only and rx not in v.part_c_only
            and not ((label in v.not_in_title or _OWNERSHIP_RULING_RE.search(m.group()))
                     and _in_title_of_acquisition(low, m.start())))
    )
    entries: list[dict] = []
    last_lien_at = None
    last_lien_end = 0
    last_seen: dict[str, int] = {}
    last_end = 0
    tier_of: dict[str, str] = {}
    for i, (start, end, label, kind) in enumerate(hits):
        if kind != "lien":
            # "Exekúcia EX 55/2021, exekučné záložné právo …" is one entry,
            # not two exekúcie; "Vecné bremeno … podľa zmluvy o zriadení
            # vecného bremena" is one easement. Two easements are two
            # entries, each with its own number ("V 512/2019") in between.
            again = label in last_seen
            if again:
                gap = start - last_seen[label][0]
                if kind == "distress" and gap <= 120:
                    continue
                again = (kind != "distress" and gap <= _ENTRY_SPAN
                         and not (_new_right(text, low, v, last_seen[label], start)
                                  if label in _TIERED else
                                  v.entry_no_re.search(low, last_seen[label][0], start)))
            absorber = dict(v.absorbed_by).get(label)
            # Part of the easement before it — only if that one was read as
            # the lifetime right it is.
            if (absorber in last_seen and start - last_seen[absorber][0] <= _ENTRY_SPAN
                    and tier_of.get(absorber) == "hard"
                    and not v.entry_no_re.search(low, last_seen[absorber][0], start)):
                continue
            entry = {"flag": label, "kind": kind, "blocking": True, "tier": "hard",
                     "creditor": None, "note": None, "excerpt": _excerpt(text, start),
                     "at": start}
            if kind == "encumbrance":
                # The entry runs to the next entry's number or another kind
                # of hit, so another entry's wording can't soften this one.
                nxt = next((h[0] for h in hits[i + 1:] if h[2] != label
                            or (label in _TIERED and h[0] - start <= _ENTRY_SPAN
                                and _new_right(text, low, v, (start, end), h[0]))), len(low))
                absorbed = dict(v.absorbed_by)
                first = next((h for h in hits[i + 1:] if h[0] == nxt), None)
                if first and absorbed.get(first[2]) == label and not v.entry_no_re.search(
                        low, end, first[0]) and not _opens_between(text, end, first[0]):
                    # "Vecné bremeno - právo doživotného užívania": its own words.
                    nxt = first[1]
                entry_end = min(nxt, end + _ENTRY_SPAN)
                nxt_entry = v.entry_no_re.search(low, end, entry_end)
                if nxt_entry:
                    entry_end = nxt_entry.start()
                own_text = low[start:entry_end]
                holder = _holder(text, low, end, entry_end, v)
                entry["tier"], entry["note"] = v.tier(label, own_text, holder)
                entry["creditor"] = holder or None
                entry["blocking"] = entry["tier"] == "hard" or LV_SOFT_FLAGS_REJECT
                if again and not (
                        # Named again in the same entry: nothing new, unless
                        # it says what the first mention did not — a lifetime
                        # right, or a holder of its own that makes it hard.
                        label in _TIERED and entry["tier"] == "hard"
                        and tier_of.get(label) == "soft"
                        and (_PERSONAL_USE_RE.search(own_text)
                             or (holder and not v.reference_before.search(
                                 low[max(last_end, start - 40):start])))):
                    continue
            last_seen[label] = (start, end)
            last_end = end
            tier_of[label] = entry["tier"]
            entries.append(entry)
            continue
        # "exekučné záložné právo" is the exekúcia's own lien — the distress
        # hit right before it already blocks. So does the Czech "výkon
        # zástavního práva", whose lien is no second entry.
        if (v.distress_lien_prefix in low[max(0, start - 25):start]
                or (v.reference_needs_same_entry
                    and re.search(r"(?<!\w)vykon\w*\s+$", low[max(0, start - 15):start]))):
            continue
        # Inside the entry type just read ("Závazek neumožnit zápis nového
        # zástavního práva").
        if start < last_lien_end:
            continue
        nxt = hits[i + 1][0] if i + 1 < len(hits) else len(low)
        window_end = min(nxt, end + _MARKER_SPAN)
        own_no = _SK_ORDINAL_BEFORE_RE.search(low, max(0, start - 30), start)
        next_no = str(int(own_no.group(1)) + 1) if own_no else None
        if not v.reference_needs_same_entry:
            # Slovak: the next entry's "… v prospech Tatra banka" is not this
            # lien's creditor.
            window_end = _sk_next_entry(text, low, end, window_end, next_no)
        window = low[end:window_end]
        ref_from = max(0, start - 40)
        if not v.reference_needs_same_entry:
            # "… podľa zmluvy V 2797/2013  2 V 512/2019 - Záložné právo pre …":
            # a contract word before the next entry's register number belongs
            # to the entry before; it makes this entry's lien no reference.
            for sp in v.entry_no_re.finditer(low, ref_from, start):
                ref_from = sp.end()
        is_reference = bool(v.reference_before.search(low[ref_from:start]))
        # A reference reads only a creditor it names itself ("v prospech", or
        # in Slovak the older "oprávnený" / "veriteľ" — not a bare "pre",
        # as in "zmluvy … pre zabezpečenie").
        markers = (v.creditor_markers[:1 if v.reference_needs_same_entry else 3]
                   if is_reference else v.creditor_markers)
        marker = None
        entry_stop = None
        if v.reference_needs_same_entry and not is_reference:
            # A Czech entry names its creditor ("Oprávnění pro" / "ve
            # prospěch") anywhere before the next entry — after a long claim
            # line ("… a budoucí pohledávky do výše …") or a page break.
            sep = v.entry_no_re.search(low, end, nxt)
            entry_window = low[end:sep.start() if sep else nxt]
            for rx in v.creditor_markers[:2]:
                marker = rx.search(entry_window)
                if marker:
                    break
        for rx in ([] if marker else markers):
            marker = rx.search(window)
            if marker:
                break
        if marker is None and v.reference_needs_same_entry and not is_reference:
            # Czech, no creditor before the next hit: that hit may be the
            # entry's own claim line naming the lien again, in lower case
            # ("zástavní právo k zajištění pohledávky …"), so read on to the
            # entry's end — its register number or bullet, or a hit written
            # with a capital ("Zástavní právo smluvní"): the next entry's type
            # line, its bullet lost.
            sep = v.entry_no_re.search(low, end)
            entry_stop = sep.start() if sep else len(low)
            entry_stop = next((h[0] for h in hits[i + 1:]
                               if end <= h[0] < entry_stop and text[h[0]].isupper()),
                              entry_stop)
            for rx in v.creditor_markers[:2]:
                marker = rx.search(low[end:entry_stop])
                if marker:
                    break
        if marker is None and is_reference and last_lien_at is not None:
            if v.reference_needs_same_entry:
                # Czech: the same entry runs on to the next bullet. A register
                # number ends a "Listina" line, and another "Listina …
                # zástavního práva" (an amendment) may follow it in the same
                # entry: the reference word must come after the last number.
                seps = list(v.entry_no_re.finditer(low, last_lien_at, start))
                after = seps[-1].end() if seps else last_lien_at
                same = all(sp.group() != "•" for sp in seps) and bool(
                    v.reference_before.search(low[max(after, start - 40):start]))
            else:
                # Slovak: close to the lien, and no new entry's heading
                # ("2 V 200/2021 - Zmluva o zriadení záložného práva pre …")
                # in between — that is a lien of its own.
                own = {re.sub(r"\W", "", n.group()) for n in
                       v.entry_no_re.finditer(low, max(0, last_lien_at - 60), last_lien_at)}
                # The lien's own entry's ordinal ("1 V 2797/2013 - Záložné
                # právo"): the next entry's is the next number.
                o = _SK_ORDINAL_BEFORE_RE.search(low, max(0, last_lien_at - 30), last_lien_at)
                next_no = str(int(o.group(1)) + 1) if o else None

                def _opens(m, rx, own=own, next_no=next_no):
                    n = v.entry_no_re.search(low, m.start(), m.end())
                    if n and re.sub(r"\W", "", n.group()) not in own:
                        return True
                    k = re.match(r"\s*(\d{1,3})", low[m.start():m.end()])
                    if n:
                        # Its own contract cited ("… 25 V 2797/2013 - zmluva
                        # …"), unless the next ordinal opens it with a capital:
                        # a new entry under the same number.
                        return bool(k and k.group(1) == next_no
                                    and text[m.end():m.end() + 1].isupper())
                    # An ordinal alone ("2 Zmluva …") is the next entry's only
                    # when it is the next number: "Bratislava 1", "Hodžovo
                    # námestie 3", an IČO's "930" are an address.
                    return (rx is _SK_LINE_ENTRY_RE or next_no is None or not k
                            or k.group(1) == next_no)
                heads = [(m, rx) for rx, s in ((_SK_ENTRY_HEAD_RE, low), (_SK_NEW_ENTRY_RE, text),
                                               (_SK_LINE_ENTRY_RE, text), (_SK_INLINE_ENTRY_RE, text))
                         for m in rx.finditer(s, last_lien_at, start)]
                same = (start - last_lien_at <= _ENTRY_SPAN
                        and not any(_opens(m, rx) for m, rx in heads))
            if same:
                continue
        sk_stop = None
        if marker is None and not v.reference_needs_same_entry:
            # Slovak, no creditor within reach: a long claim line ("na
            # zabezpečenie pohľadávky … zo zmluvy o úvere …") or the contract
            # it names ("podľa zmluvy o zriadení záložného práva V 2797/2013")
            # may come before "v prospech". Read on for "v prospech" alone —
            # never a "pre" or "veriteľ" of the claim's history — past such
            # contract references and their numbers, to the entry's end: the
            # next other hit or register number, or a lien phrase written
            # with a capital (the next entry's type line, "Záložné právo"),
            # at most _ENTRY_SPAN on.
            stop, at = min(len(low), end + _ENTRY_SPAN), end
            for h in hits[i + 1:]:
                if h[0] >= stop or v.entry_no_re.search(low, at, h[0]):
                    break
                if not (h[3] == "lien" and not text[h[0]].isupper()
                        and v.reference_before.search(low[max(0, h[0] - 40):h[0]])):
                    stop = h[0]
                    break
                num = _CONTRACT_NO_RE.match(low, h[1])
                at = num.end() if num else h[1]
            sep = v.entry_no_re.search(low, at, stop)
            if sep:
                stop = sep.start()
            stop = _sk_next_entry(text, low, end, stop, next_no)
            marker = v.creditor_markers[0].search(low[end:stop])
            if marker is not None:
                sk_stop = stop
        if marker is None and label in v.pledge_labels and last_lien_at is not None:
            # A pledge printed under the mortgage it came with, naming no one:
            # the mortgage's creditor is its creditor.
            continue
        if marker is not None:
            c_start = end + marker.end()
            c_stop = nxt if sk_stop is None else sk_stop
            if entry_stop is not None and c_start >= nxt:
                # Czech: the creditor follows another hit of its own entry —
                # read the name up to the next hit after it, in this entry.
                c_stop = min(entry_stop, next(
                    (h[0] for h in hits[i + 1:] if h[0] >= c_start), len(low)))
            creditor = text[c_start:min(c_stop, c_start + _CREDITOR_SPAN)]
        else:
            # No marker: the name may simply follow ("Záložné právo: Tatra
            # banka, a.s."). Anything else is a lien we can't attribute.
            creditor = text[end:window_end]
        creditor = _creditor_name(creditor, v.name_end)
        bank = is_bank(creditor, v.bank_re)
        if bank and marker is not None:
            # A co-creditor or an assignee named after the bank, in this entry.
            name_at = text.find(creditor.split()[0], c_start) if creditor else c_start
            stop = min(nxt if nxt > c_start else len(low), c_start + _ENTRY_SPAN)
            sep = (v.entry_no_re.search(low, c_start, stop))
            if sep:
                stop = sep.start()
            rest = text[c_start:stop]
            cut = v.name_end.search(fold(rest[max(0, name_at - c_start):]))
            other = (_other_holder(rest[max(0, name_at - c_start) + cut.start():], v.bank_re,
                                   v.name_end) if cut else "")
            if other:
                bank, creditor = False, f"{creditor} / {other}"
        last_lien_at = start
        last_lien_end = end
        entry = {"flag": label, "kind": kind, "blocking": not bank,
                 "tier": "hard" if not bank else None,
                 "creditor": creditor or None, "note": None,
                 "excerpt": _excerpt(text, start), "at": start}
        if not bank and v.statutory_lien is not None:
            # This entry only: to the next hit or register number.
            entry_end = min(nxt, end + _ENTRY_SPAN)
            sep = v.entry_no_re.search(low, end, entry_end)
            if sep:
                entry_end = sep.start()
            if v.statutory_lien(low[start:entry_end], creditor):
                entry.update(tier="soft", note=STATUTORY_LIEN_NOTE,
                             blocking=LV_SOFT_FLAGS_REJECT)
        entries.append(entry)
    return entries


def _holder(text: str, low: str, end: int, entry_end: int,
            vocabulary: Vocabulary | None = None) -> str:
    """Whom an easement or a pre-emption right is in favour of, read like a
    lien's creditor: the name after "v prospech" in the same entry."""
    v = vocabulary or SK_VOCABULARY
    m = None
    for rx in v.holder_markers:
        m = rx.search(low[end:entry_end])
        if m:
            break
    if not m:
        return ""
    start = end + m.end()
    return _creditor_name(text[start:min(entry_end, start + _CREDITOR_SPAN)], v.name_end)


# ── The safety net: an entry no rule names ───────────────────────────────────
# Part C, and each note under an owner in part B, is cut into pieces — at a
# section label, a register number, an ordinal, a sentence — and every piece
# must hold an entry one of the rules names, go on with the one before it, or
# say nothing (its labels, "Bez zápisu", a report's footer, a name or address
# change). Anything else is a kind of entry this screen doesn't know, so the
# title can't be called clean on the screen's word alone
# (modules/debt_bot.check_flat_lv).
#
# Words that announce a right, a restriction or proceedings: in a recognised
# entry's own piece too, each must be near the words its rule knows.
_GENERIC_BURDEN_RE = re.compile(
    r"(?<!\w)prav[oa](?!\w)|(?<!\w)zakaz\w*|(?<!\w)obmedzen\w*|"
    r"(?<!\w)konan\w*|(?<!\w)spor(?:u|y|e|om|ov|och|n\w*)?(?!\w)|"
    r"(?<!\w)najom\w*|(?<!\w)bremen\w*")
# The ones that only label or describe an entry ("právo zodpovedajúce vecnému
# bremenu") may come just before the words a rule knows. A ban, a restriction,
# a lease, a dispute or proceedings must be named by a rule itself, or follow
# one in its entry.
_LABEL_WORD_RE = re.compile(r"prav[oa]|bremen\w*")
# "Poznámka: Bez zápisu", "Poznámky: žiadne" — the section is empty.
_NO_ENTRY_AFTER_RE = re.compile(
    r"\w*\s*[:\-–]?\s*(?:bez\s+(?:zapisu|zapisov|tiarch|poznam\w*|udajov)|ziadn\w*)")
# "… prevod vlastníckeho práva …" names the ownership itself, not a burden.
_OWNERSHIP_BEFORE_RE = re.compile(r"vlastnick\w*\s+$")
_EXPLAINED_BEFORE = 80     # a rule's entry may open this far before its words
_EXPLAINED_AFTER = 300     # … and run this far after them, or to the next entry
# Where the entry after a recognised one starts, when it has no register
# number of its own: the report's next section ("Iné údaje:", "Poznámka:"),
# or an ordinal and a capitalised word ("6 Právo stavby …").
_SECTION_RE = re.compile(r"(?<!\w)(?:ine\s+udaje|poznamk\w*)\s*:")
_ORDINAL_ENTRY_RE = re.compile(r"(?<![\w./,])\d{1,3}\.?\s+(?=[A-ZÁÄČĎÉÍĹĽŇÓÔŔŠŤÚÝŽ][a-záäčďéíĺľňóôŕšťúýž])")

# A bare "ČASŤ C" opens it too (debt_bot takes such a text for an LV).
_PART_C_BARE_RE = re.compile(r"(?<!\w)cast\s*c(?!\w)")

# Words of a court order, a dispute, a seizure: never part of an ordinary lien
# or easement, so an entry holding one is unknown even beside words a rule
# knows — unless a distress rule already blocks on it.
_COURT_WORDS = (r"uznesen|neplatn|nesmie(?!\w)|zdrzat|vydrzan|napadnut|zadrzan|neopravnen|"
                r"nariaden\w*(?!\s+vlad)|vyzv\w*\s+sud|rozsud|zalobc|trestn|konfisk|prepadnut|"
                # What happened to the owner, the sale or the debt.
                r"dedic|zomrel|zosnul|porucitel|sposobilost|opatrovni|nedoplat|vyporiad|odstupen|"
                r"rezervac|buduc\w*\s+(?:\w+\s+)?zmluv|kupn\w*\s+cen|(?:ne|nie\s+je\s+|nebol\w*\s+)zaplat|"
                r"neplati(?!\w)|zmenk|uzavrel|"
                r"hypotek(?!arn)\w*\s+v\s+prospech|"
                r"(?<!zabezpecenie )(?<!zabezpeceniu )(?<!zabezpecenia )dlh(?:u|om)?\s+(?:\d|voci)")
_COURT_RE = re.compile(rf"(?<!\w)(?:{_COURT_WORDS})")
# … and words that make a piece no continuation of the entry before it.
_SUSPECT_RE = re.compile(
    rf"(?<!\w)(?:{_COURT_WORDS}|sud(?!\w)|sud(?:u|om|e|n\w*)(?!\w)|rozhodnut|prikaz|upovedomen|"
    r"oznamen|zaist|blok|zabran|nemoze|nemozno|povinny(?!\w)|dedic|poruc|likvid|"
    r"vymah|vymoz|danov|coln|sankc|pokut|suhlas|vyhrad|stavebn\w*\s+uzaver|"
    r"zakaz|obmedz|konan|spor(?!iteln)|najom|najm|predaj|prevod(?!\w*\s+vlastnict)|scudz|zatazen|"
    r"drzb|hrozb|odporuj|zruseni|odstupen|vypoved|vratk|naruse|podozr|policaj|prokurat|"
    r"spravc|exek|insolv|konkurz|zaloz|zaloh|plomb)")

# What a piece may hold and still say nothing. Folded text.
_SILENT_RES = tuple(re.compile(p) for p in (
    # A lender's or a utility's own register entry, not a court's order.
    r"(?:zapisan\w*\s+)?(?:v\s+)?(?<!\w)(?:obchodn\w*\s+registr\w*|or)\s+(?:(?:okresn|mestsk|krajsk)\w*\s+)?"
    r"sud\w*(?:\s+[a-z]+(?:\s+i{1,3}v?)?)?(?:\s*,?\s*oddiel\w*\s*:?\s*\w+)?(?:\s*,?\s*vlozk\w*\s*(?:c\.|cislo)?\s*:?\s*[\d/a-z]+)?",
    r"bez\s+(?:zapis\w*|tiarch|tarch|poznam\w*|udajov|obmedzen\w*)|(?<!\w)ziadn\w*(?:\s+(?:tarch|zapis|poznam|udaj)\w*)?|"
    r"(?:nie\s+su|neevid\w*|neviazn\w*|nie\s+je)\s+(?:(?:evidovan|zapisan|na\s+nehnutel)\w*\s*)*"
    r"(?:(?:ziadn|tarch|zapis|poznam)\w*\s*)+(?:(?:evidovan|zapisan)\w*)?|(?<!\w)neviazn\w*",
    r"(?<!\w)(?:ine\s+udaj\w*|poznamk\w*|tarch\w*|obsah(?!\w)|por\w*\.?\s*c(?:\.|is\w*)|cast\s*[a-e](?!\w))",
    r"ucastnik\w*\s+pravn\w*\s+vztah\w*|(?:k\s+)?vlastnik\w*\s*(?:por\w*\.?\s*)?(?:c\.|cislo)?\s*:?\s*\d+(?!\w)",
    r"(?<!\w)(?:(?:k|ku|na|pre)\s+)?(?:nehnutelnost\w*|byt(?:u|y|om|ov)?(?!\w)|nebytov\w*\s+priestor\w*|garaz\w*|pivnic\w*)",
    r"spoluvlastnick\w*\s+podiel\w*|podiel\w*|spolocn\w*\s+(?:cast|zariaden)\w*|prislusenstv\w*|pozemk\w*|"
    r"parc\w*|(?<!\w)dom(?:u|e|och)?(?!\w)|bytov\w*\s+dom\w*|supisn\w*\s+cisl\w*|vchod\w*|poschod\w*|registr\w*\s+[\"„]?c",
    # Its deed and its dates.
    r"zmluv\w*\s+o\s+(?:\w+\s+){0,2}?(?:uver|hypotek|pozick)\w*|(?:uverov|hypotekarn)\w*\s+zmluv\w*|"
    r"(?<!\w)zmluv\w*(?=\s*(?:[,.;]|c\.|cislo|zo\s+dna|\d|$))|zo\s+dna|dna(?!\w)|"
    r"vklad\w*\s+(?:povolen\w*|vlozen\w*)|povolen\w*(?=\s+(?:dna|\d))|pravn\w*\s+ucink\w*|zapisan\w*|cisl\w*\s+zmen\w*|"
    r"(?<!\w)cisl\w*|(?<!\w)c\.\s*z\.|pod(?!\w)|sp\.\s*zn\.|ico(?!\w)|psc(?!\w)",
    # The report's own footer and header.
    r"udaj\w*\s+(?:su\s+)?(?:platn|aktualn)\w*\s+k(?:u)?(?!\w)(?:\s+dnu)?|informativn\w*\s+vypis\w*|"
    r"vypis\w*\s+z\s+list\w*\s+vlastnict\w*|vypis\w*\s+(?:je\s+)?(?:nie\s+je\s+pouziteln|nepouziteln|ne?pouziteln)\w*"
    r"(?:\s+na\s+pravn\w*\s+ukon\w*)?|(?:vytvoren\w*\s+cez\s+)?katastraln\w*\s+portal\w*|"
    r"(?:datum\w*|cas\w*)\s+(?:a\s+(?:cas|hodina)\s+)?(?:vyhotoven|aktualizac|tlac)\w*|aktualizac\w*(?=\s+katastraln)|"
    r"stran[ay](?=\s*\d)|koniec\s+(?:vypisu|listu\s+vlastnictva)|vyhotoven\w*|"
    r"(?:okresn\w*\s+urad\w*|sprav[ay]\s+katastra)(?:\s+[a-z]+){0,3}?(?:\s*,?\s*katastraln\w*\s+odbor\w*)|"
    r"urad\w*\s+geodezie\s*,?\s*kartografie\s+a\s+katastra(?:\s+slovenskej\s+republiky)?|"
    r"list\w*\s+vlastnictva(?=\s*(?:c\.|\d|$))",
))
# Notes that only keep the register tidy: a name, an address, a survey, a
# house number. The rest of such a note may be names and these fillers.
_TIDY_RE = re.compile(
    r"zmen\w*\s+(?:udajov\s+o\s+)?(?:priezvisk|mena|men(?!\w)|adres|(?:trval\w*\s+)?(?:pobyt|bydlisk)|"
    r"nazv|obchodn\w*\s+(?:mena|nazv)|sidl|rodinn\w*\s+stav|druhu\s+pozemk|vymer|supisn)\w*|"
    r"oprav\w*\s+(?:vymer|priezvisk|mena|adres|rodn\w*\s+cisl|datumu\s+narod|supisn\w*\s+cisl|parceln\w*\s+cisl|"
    r"pisarsk\w*\s+chyb)\w*|"
    r"(?:zapis\w*\s+)?geometrick\w*\s+plan\w*|(?<!\w)g\.?\s?p\.?(?=\s*c?\.?\s*\d)|"
    r"(?:zapis\w*\s+)?kolaudacn\w*\s+rozhodnut\w*|(?:rozhodnut\w*|oznamen\w*|potvrden\w*|zapis\w*)\s+o\s+"
    r"(?:urcen|pridelen|zmen)\w*\s+supisn\w*\s+cisl\w*|premenovan\w*\s+ulic\w*")
_TIDY_FILLER_RE = re.compile(
    r"(?<!\w)(?:ziadost\w*|zapis\w*|oznamen\w*|na(?!\w)|podla|vlastnik\w*|ulic\w*|sobasn\w*|rodn\w*|matri\w*|"
    r"list\w*|obec\w*|obce|mest\w*|povodn\w*|nov\w*|cisl\w*|bytov\w*|dom\w*|supisn\w*)")
# How the words after a register number or an address go on with their entry,
# in a report printed in capitals too.
_GOES_ON_RE = re.compile(
    r"\W*(?:na\s+zabezpecen|na\s+zaklade|na\s+byt|na\s+nehnutel|na\s+pozem|na\s+parc|podla|v\s+zmysle|zo\s+dna|"
    r"v\s+prospech|pre(?!\w)|vo?\s+vysk|v\s+sum|spolu\s+s|zriaden|uzavret|uzatvoren|k\s+byt|k\s+nehnutel|"
    r"s\s+prislusen|pravoplatn|vklad|zapisan|a\s)")
_LETTERS_RE = re.compile(r"[^\W\d_]{3,}")
_SMALL_WORDS = frozenset("dna pod pre zak zakona ust par rok roku sro spol slovensko slovenska republika "
                         "podla prospech".split())

# Where a piece ends: after a register number ("V 12346/2015", "č.z. 23/05"),
# at an ordinal and a capital, after a sentence, at a line that opens with a
# capital.
_REG_NO_RE = re.compile(
    r"(?<!\w)(?:[VZPR]{1,3}\s*(?:č\.)?\s*[-:]?\s*|č\.\s?z\.\s*:?\s*)\d{1,6}/\d{2,4}(?![\d/])")
_PIECE_ORDINAL_RE = re.compile(rf"(?<![\w./])\d{{1,3}}\.?\s+(?=[{_CAP}])(?!(?:EUR|SKK|S[Kk])(?!\w))")
# A short word before a full stop may be an abbreviation ("spol. Slovnaft"),
# unless it ends in a vowel ("v dome. Vlastník").
_SENTENCE_RE = re.compile(rf"(?:(?<=\w{{5}})|(?<=\w{{3}}[aeiouyáéíóúýäô])|(?<=\d{{4}})|(?<=\)))[.;]\s+(?=[{_CAP}])")
_NEW_LINE_RE = re.compile(rf"(?<![,:\-–])[ \t]*\n\s*(?=[{_CAP}\d])")


_TOWNS: frozenset | None = None


def _towns() -> frozenset:
    """Every Slovak municipality, and the seats of the foreign banks: an
    address runs on over its house number ("Hodžovo námestie 3 Bratislava")."""
    global _TOWNS
    if _TOWNS is None:
        from engine.regional_prices import _municipality_index
        _TOWNS = frozenset(_municipality_index()["names"]) | {
            "bratislava", "kosice", "praha", "brno", "wien", "vieden", "london",
            "dublin", "luxembourg", "luxemburg", "amsterdam", "frankfurt", "budapest"}
    return _TOWNS


def _after_town(low: str) -> int:
    """Where the text goes on after the town it opens with; 0 when it opens
    with none ("Zálohy na …" is no town although a village is called so)."""
    lead = re.match(r"\W*", low).end()
    words = list(re.finditer(r"[^\W\d_]+", low[lead:lead + 60]))[:4]
    towns = _towns()
    for n in range(len(words), 0, -1):
        end = lead + words[n - 1].end()
        if re.sub(r"\s+", " ", low[lead:end]) in towns:
            m = re.match(r"(?:\s*[-–]\s*[a-z]+(?:\s+[a-z]+)?|\s+(?:i{1,3}v?|iv|v)(?!\w)|\s*\d{1,2}(?!\w))?"
                         r"(?=\s*(?:[,.;()\-–]|$|ico(?!\w)|sr(?!\w)|slovensk|psc(?!\w)|\d))", low[end:])
            if m:
                end += m.end()
                return end + re.match(r"(?:[\s,:;.\-–\d]|(?:ico|psc|sr|slovensko|slovensk\w*\s+republik\w*)"
                                      r"(?!\w))*", low[end:]).end()
            if _GOES_ON_RE.match(low, end):
                return end
    return 0


def opens_with_town(text: str) -> bool:
    """The text opens with a town, as an address goes on after its house number."""
    return bool(_after_town(fold(text)))


def _silent(text: str, low: str) -> bool:
    """A piece's text says nothing about a burden."""
    def blank(rx, t):
        return rx.sub(lambda m: " " * len(m.group()), t)
    rest = blank(_TIDY_RE, low)
    tidy = rest != low
    for rx in _SILENT_RES + ((_TIDY_FILLER_RE,) if tidy else ()):
        rest = blank(rx, rest)
    left = [m for m in _LETTERS_RE.finditer(rest) if m.group() not in _SMALL_WORDS]
    if tidy:
        # What is left of a name or address change may be names and places.
        return not _SUSPECT_RE.search(rest) and all(text[m.start()].isupper() for m in left)
    return not left


def _pieces(text: str, low: str, start: int, stop: int) -> list[tuple[int, int, bool, bool]]:
    """(from, to, opens a section, follows a register number) of each piece
    of text[start:stop]."""
    cuts = {start: (False, False)}
    for m in _NOTE_LABEL_RE.finditer(low, start, stop):
        # The section's label, not "poznámka" in a sentence.
        if text[m.start()].isupper() or m.group().endswith(":"):
            cuts[m.start()] = (True, False)
    for m in _REG_NO_RE.finditer(text, start, stop):
        cuts.setdefault(m.end(), (False, True))
    for rx in (_PIECE_ORDINAL_RE, _SENTENCE_RE, _NEW_LINE_RE):
        for m in rx.finditer(text, start, stop):
            cuts.setdefault(m.end(), (False, False))
    at = sorted(cuts)
    return [(a, b, *cuts[a]) for a, b in zip(at, at[1:] + [stop]) if a < b]


# The words an ordinary lien's or easement's entry is written in, by how they
# begin (folded). Names and places are capitalised; any other word in lower
# case ("…, vlastník bol …", "…, zmenka na …") tells of something else.
_ORDINARY_WORD_RE = re.compile(
    r"zalozn|zalozc|zalozen|prav[oaeu]|prosp|podla|zakon|zmluv|uver|hypotek|pohladav|zabezpec|prislus|"
    r"vysk|vyske|suma|sumy|sume|istin|byt(?:u|y|e|om|ov|och|ove\w*)?$|nebyt|priestor|podiel|spoloc|spolu|"
    r"cast|zariad|dom(?:u|e|om|ov)?$|pozem|parc|stavb|stavebn|supis|vchod|poschod|podlaz|cisl|znen|"
    r"dodat|doplnk|zriad|zarucn|nastupc|postup|pravn|zavaz|vklad|vlozen|vlozk|povol|ucink|uzavr|uzatv|zmysl|ustanov|neskor|predpis|"
    r"vlastnik(?:a|ov)$|vlastnict|ostatn|garaz|pivnic|loggi|balkon|\w*bank(?!rot)|sporitel|pobock|zahranic|konaj|"
    r"prostrednic|skraten|nazov|sidl|ulic|namest|nabrez|cest[aye]|tried|akci|rucen|registr|okresn|"
    r"mestsk|krajsk|oddiel|zapis|vratan|vsetk|buduc|sucasn|vznik|ktor|bude|budu|alebo|vlastn[eyu]$|"
    r"kontokorent|splat|urok|poplat|slovensk|cesk|republik|nehnut|evidov|veden|katast|uzem|obec|obce|"
    r"okres|medzi|dlznik|dlhu$|veritel|uveden|list(?:e|u|om|iny|ina)?$|porad|prvom|druhom|zmen(?!k)|prevod|"
    r"fond|rozvoj|byvani|statn|euro?v?$|tis|korun|slov|maxim|hodnot|najviac|ako$|jeho|jej$|nemu$|nich$|nimi$|ich$|tejto|"
    r"tohto|dalsi|vyplyv|vzniknut|poskyt|menom|zaist|drzitel|organiz|zloz|druh|obchod|spravc|predmet|"
    r"narok(?:y|ov)$|penazn|existuj|zostat|riadn|mimoriad|kredit|refinanc|bezucel|spotreb|investic|"
    r"dlhodob|nadobud|osobitn|klient|sadzb|"
    # An easement's.
    r"bremen|vecn|spociv|umiest|prevadzk|uziv|udrz|oprav|rekon|moder|uloz|vstup|vjazd|prech|prejaz|"
    r"prist|peso|pesi|motor|vozid|siet|siete|sieti|energ|elektr|plyn|vod[aoyneu]|kanal|tepl|potrub|"
    r"pripoj|transf|trafo|rozvod|telek|optic|kabl|kabel|ochran|pasm|rozsah|geometr|plan|vyznac|povinn|"
    r"strp|trpiet|inzin|techn|verejn|distrib|sustav|zriaden|cinnost|neobmedz|bezodplat|odplat|"
    r"casovo|dobu|ziaden|zelen|vykon|instal|vybudov|vystavb|odstran|kontrol|zodpoved|vyhrad|stredn|"
    r"nizk|vysok|napat|vzdus|podzem|nadzem|osob(?:y|a|am|ami)?$|chodz|chodn|komunik|stoj|miest")


# "Suché mýto 4,": a street's second word, with its house number.
_STREET_END_RE = re.compile(rf"[{_CAP}][^\W\d_]*\.?\s+[^\W\d_]+\s+\d{{1,4}}(?:/\d+)?\w?(?:\s*,|\s*$|\s+[{_CAP}])")


def _odd_word(piece: str, plow: str) -> bool:
    """A word in lower case that an ordinary entry isn't written in."""
    return any(piece[m.start()].islower() and not _ORDINARY_WORD_RE.match(m.group())
               and not _STREET_END_RE.match(piece, piece.rfind(" ", 0, max(m.start() - 1, 0)) + 1)
               for m in re.finditer(r"(?<![\w.])[^\W\d_]{4,}(?![\w.])", _SILENT_RES[0].sub(
                   lambda m: " " * len(m.group()), plow)))


def _someone_lives_there(plow: str) -> bool:
    """The Štátny fond rozvoja bývania is a lender, not someone's home."""
    return bool(_PERSONAL_USE_RE.search(re.sub(r"rozvoj\w*\s+byvan\w*", " ", plow)))


_CLAIM_OF_RE = re.compile(r"pohladav\w*\s+(?:spolocnosti|firmy|veritela)\s+")


def _others_claim(piece: str, plow: str, v: Vocabulary) -> bool:
    """"pohľadávka spoločnosti Pohotovosť": a claim of someone who is no bank."""
    return any(not is_bank(_creditor_name(piece[m.end():m.end() + _CREDITOR_SPAN], v.name_end),
                           v.bank_re) for m in _CLAIM_OF_RE.finditer(plow))


def _someone_else(piece: str, plow: str, v: Vocabulary, skip: int) -> bool:
    """A bank lien's text goes on to someone's use of the flat, or to a holder
    who is no bank — past its own creditor, the first `skip`."""
    return _someone_lives_there(plow) or _others_claim(piece, plow, v) or any(
        not is_bank(_creditor_name(piece[m.end():m.end() + _CREDITOR_SPAN], v.name_end), v.bank_re)
        for m in list(_CREDITOR_MARKERS[0].finditer(plow))[skip:])


def _unknown_pieces(text: str, low: str, start: int, stop: int,
                    v: Vocabulary) -> list[tuple[int, int]]:
    """(where its words start, where it ends) of each piece no rule names."""
    hits = sorted((m.start(), m.end(), label, kind) for label, kind, rx in v.rules
                  for m in rx.finditer(low, start, stop))
    # known: an entry already dealt with goes on; lien: it is a lien's.
    out, known, lien = [], False, False
    for a, b, section, after_no in _pieces(text, low, start, stop):
        if section:
            known = False
        piece, plow = text[a:b], low[a:b]
        letter = re.search(r"[^\W\d_]", re.sub(r"^\W*(?:poznamk\w*|ine\s+udaj\w*)", lambda m: " " * len(m.group()),
                                             plow))
        inside = [h for h in hits if a <= h[0] < b]
        if inside:
            known = True
            if any(h[3] == "distress" for h in inside):
                continue
            rest = _SILENT_RES[0].sub(" ", plow)
            # Proceedings with nothing of the cadastre's own (a návrh na
            # vklad, a V number) are some court's or office's.
            pending = (all(h[2] == "prebiehajúce konanie" for h in inside)
                       and not re.search(r"vklad|katastr|(?<!\w)v\s*-?\s*\d+/\d{2,4}",
                                         plow))
            lien = all(h[3] == "lien" for h in inside)
            beside = lien and _someone_else(piece, plow, v, 1)
            if _COURT_RE.search(rest) or pending or beside or (lien and _odd_word(piece, plow)):
                out.append((a + (letter.start() if letter else 0), b))
            continue
        if letter is None or _silent(piece, plow):
            continue
        suspect = _SUSPECT_RE.search(_SILENT_RES[0].sub(" ", plow))
        if (known and not suspect and not _someone_lives_there(plow)
                and not _odd_word(piece, plow) and not _others_claim(piece, plow, v)
                and not (lien and _someone_else(piece, plow, v, 0))):
            town = _after_town(plow)
            rest = re.search(r"[^\W\d_]", piece[town:]) if town else None
            # A "P 5/2024" is a poznámka's own number: its words are a note.
            note = after_no and re.search(r"(?<!\w)P\s*-?\s*\d+/\d+$", text[max(start, a - 16):a])
            if ((piece[letter.start()].islower() and not note) or _GOES_ON_RE.match(plow)
                    or (town and (rest is None or rest.group().islower()
                                  or _silent(piece[town:], plow[town:])))
                    or (after_no and (is_bank(_creditor_name(piece[:_CREDITOR_SPAN], v.name_end),
                                              v.bank_re)))):
                continue
        known, lien = True, False
        out.append((a + letter.start(), b))
    return out


def _unknown_at(text: str, low: str, v: Vocabulary) -> tuple[int | None, list[int]]:
    """(where part C's text starts, where each unrecognised entry's text is,
    part B's notes included) — (None, []) without a part C heading."""
    heading = _PART_C_RE.search(low) or _PART_C_BARE_RE.search(low)
    if not heading:
        return None, []
    start = heading.end()
    out = []
    for a, b in _part_b_notes(text, low, heading.start()) + [(start, len(text))]:
        out += _unknown_in(text, low, a, b, v)
    # "Vlastník nesmie nehnuteľnosť scudziť" with no label in front of it.
    b_at = _PART_B_RE.search(low, 0, heading.start())
    for m in _BAN_ON_OWNER_RE.finditer(low, b_at.end(), heading.start()) if b_at else ():
        if not _in_title_of_acquisition(low, m.start()) \
                and not any(a <= m.start() < a + _UNKNOWN_SPAN for a in out):
            out.append(m.start())
    return start, sorted(out)


_BAN_ON_OWNER_RE = re.compile(r"(?<!\w)(?:vlastnik\w*\s+(?:nesmie|nemoze|je\s+povinn)|zdrzat\s+sa)(?!\w)")


def _unknown_in(text: str, low: str, start: int, stop: int, v: Vocabulary) -> list[int]:
    # Where each recognised entry's own text may lie: from a little before
    # the rule's words (never past the entry number that opens it) to the
    # next entry's heading.
    zones, before = [], []
    for _label, _kind, rx in v.rules:
        for m in rx.finditer(low, start, stop):
            # The words just before a rule's own may label its entry — never
            # past the start of that entry (a register number, an ordinal and
            # a capital, a new section).
            a = max(start, m.start() - _EXPLAINED_BEFORE)
            for n in v.entry_no_re.finditer(low, a, m.start()):
                a = n.end()
            opens = [h.start() for rx_h, src in ((_SK_ENTRY_HEAD_RE, low), (_SECTION_RE, low),
                                                  (_ORDINAL_ENTRY_RE, text))
                     for h in rx_h.finditer(src, a, m.end()) if h.start() <= m.start()
                     and not (rx_h is _ORDINAL_ENTRY_RE and _after_town(low[h.end():h.end() + 90]))]
            a = max(opens, default=a)
            before.append((a, m.start()))
            a = m.start()
            b = min(stop, m.end() + _EXPLAINED_AFTER)
            heads = [h.start() for h in (_SK_ENTRY_HEAD_RE.search(low, m.end(), b),
                                         _SK_NEW_ENTRY_RE.search(text, m.end(), b),
                                         _SECTION_RE.search(low, m.end(), b),
                                         # "Čulenova 6 Bratislava" is an address.
                                         next((h for h in _ORDINAL_ENTRY_RE.finditer(text, m.end(), b)
                                               if not _after_town(low[h.end():h.end() + 90])), None)) if h]
            zones.append((a, min(heads, default=b)))
    pieces = _unknown_pieces(text, low, start, stop, v)
    out, reported_to = [a for a, _ in pieces], -1
    for g in _GENERIC_BURDEN_RE.finditer(low, start, stop):
        at = g.start()
        if (at < reported_to or any(a <= at < b for a, b in zones)
                or any(a <= at < max(b, a + _UNKNOWN_SPAN) for a, b in pieces)):
            continue
        if _LABEL_WORD_RE.fullmatch(g.group()) and any(a <= at < b for a, b in before):
            continue
        if _NO_ENTRY_AFTER_RE.match(low, g.end()) or _OWNERSHIP_BEFORE_RE.search(low[max(0, at - 16):at]):
            continue
        reported_to = at + _UNKNOWN_SPAN
        out.append(at)
    return sorted(out)


_UNKNOWN_SPAN = 90      # how much of an unrecognised entry is quoted


def unrecognised_entries(lv_text, vocabulary: Vocabulary | None = None) -> list[str]:
    """Excerpts of the entries of part C, and of the notes under an owner in
    part B, that none of the rules names — kinds of entry this screen doesn't
    know. Empty when every entry is recognised, and when the text has no part
    C heading to read from (check_flat_lv handles that case itself)."""
    text = str(lv_text or "")
    _, found = _unknown_at(text, fold(text), vocabulary or SK_VOCABULARY)
    return [re.sub(r"\s+", " ", text[at:at + _UNKNOWN_SPAN]).strip(" .:-–")
            for at in found]


def part_c_marks(lv_text, vocabulary: Vocabulary | None = None) -> list[tuple[str, str]]:
    """Part C of an LV as (text, mark) pieces for the dashboard's "Read part
    C": mark is "hard" (blocks), "soft" (flagged), "bank" (an ordinary bank
    lien), "unknown" (an entry no rule names) or "" (plain text). A note under
    an owner in part B that holds any of these comes first. [] when the text
    has no part C heading."""
    v = vocabulary or SK_VOCABULARY
    text = str(lv_text or "")
    low = fold(text)
    start = part_c_start(text)
    if start is None:
        return []
    spans = []
    for e in screen_lv(text, v):
        if e.get("at") is None:
            continue
        mark = ("hard" if e["blocking"] else "soft" if e.get("tier") == "soft" else "bank")
        spans.append((e["at"], e["at"] + 60, mark))
    spans += [(at, at + _UNKNOWN_SPAN, "unknown") for at in _unknown_at(text, low, v)[1]]
    spans.sort()
    pieces = []
    for a, b in _part_b_notes(text, low, start):
        inside = [s for s in spans if a <= s[0] < b]
        if inside:
            pieces += _marked(text, a, b, inside) + [("\n", "")]
    return pieces + _marked(text, start, len(text), [s for s in spans if s[0] >= start])


def _marked(text: str, start: int, stop: int, spans: list) -> list[tuple[str, str]]:
    pieces, pos = [], start
    for i, (a, b, mark) in enumerate(spans):
        if a < pos:
            continue
        # A mark never runs into the next entry's.
        b = min(b, stop, *(n[0] for n in spans[i + 1:i + 2]))
        if a > pos:
            pieces.append((text[pos:a], ""))
        pieces.append((text[a:b], mark))
        pos = b
    if pos < stop:
        pieces.append((text[pos:stop], ""))
    return pieces


def describe(entry: dict) -> str:
    """One line for a dashboard detail / log: what was found and in whose favour."""
    if entry["kind"] == "lien" and entry.get("tier") == "soft":
        return f"{entry['flag']} — {entry['note']}"
    if entry["kind"] == "lien":
        who = entry.get("creditor") or "unreadable creditor"
        state = "bank" if not entry["blocking"] else "NOT a bank"
        return f"{entry['flag']} in favour of {who[:60]} ({state})"
    if entry.get("note"):
        return f"{entry['flag']} — {entry['note']}: {entry['excerpt'][:90]}"
    return f"{entry['flag']}: {entry['excerpt'][:90]}"
