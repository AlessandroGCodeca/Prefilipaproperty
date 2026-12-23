"""The title-deed check: entries it must notice, and ordinary deeds that must
stay clean. A false "clean title" is the most expensive mistake the app can
make; a clean deed called unknown costs a look at part C."""

import pytest

HEAD = ("VÝPIS Z LISTU VLASTNÍCTVA č. 4521 Okres: Bratislava V Obec: BA-m.č. PETRŽALKA "
        "Katastrálne územie: Petržalka ČASŤ A: MAJETKOVÁ PODSTATA Byty a nebytové priestory "
        "Vchod: Hálova 12 Byt č. 23 ČASŤ B: VLASTNÍCI A INÉ OPRÁVNENÉ OSOBY 1 Novák Ján, "
        "Hálova 12, Bratislava Spoluvlastnícky podiel: 1/1 "
        "Titul nadobudnutia: Kúpna zmluva V 12345/2015 ")
BANK = ("1 V 100/2015 - Záložné právo v prospech Tatra banka, a.s., Hodžovo námestie 3, "
        "811 06 Bratislava, IČO: 00686930 na byt č. 23 ")
WATER = "1 Vecné bremeno - právo uloženia inžinierskych sietí v prospech ZSE a.s. - č.z. 23/05 "


def sk(part_c="Bez zápisu.", note=""):
    return f"{HEAD}{note}ČASŤ C: ŤARCHY {part_c}"


@pytest.fixture
def verdict(monkeypatch):
    """The Slovak check's verdict on a deed, without Claude and the network."""
    from modules import debt_bot

    def check(text):
        monkeypatch.setattr(debt_bot, "enrich_lv", lambda *a, **k: {
            "status": "OK", "detail": "", "lv_text": text})
        return debt_bot.check_flat_lv("Petržalka", "4521")
    return check


# ── An entry in part C that no rule names is never a clean title ─────────────
NOT_CLEAN = [
    "P 123/2022 - Uznesenie Okresného súdu o nariadení neodkladného opatrenia",
    "Uznesenie Okresného súdu Nitra 12C/4/2024 o nariadení zabezpečovacieho opatrenia",
    "P 5/2024 - Uznesenie OS Nitra, ktorým sa vlastníkovi ukladá zdržať sa scudzenia",
    "Uznesenie o vyhlásení úpadku dlžníka",
    "Vlastník je v úpadku",
    "Príkaz na zaistenie nároku poškodeného",
    "Uznesenie prokurátora o zaistení peňažných prostriedkov a nehnuteľností",
    "Upovedomenie o začatí vymáhania daňového nedoplatku",
    "Výkon rozhodnutia predajom nehnuteľnosti",
    "Oznámenie o predaji zálohu",
    "Podaný návrh na vyslovenie neplatnosti kúpnej zmluvy",
    "Prebieha konanie o vydržaní",
    "Prebieha konanie o dedičstve po nebohom vlastníkovi",
    "Vlastník nesmie nehnuteľnosť scudziť ani zaťažiť",
    "Blokácia nehnuteľnosti",
    "Blokácia, P 5/2020",
    "Stavebná uzávera",
    "Zmluva o budúcej kúpnej zmluve v prospech Peter Malý",
    "Zmluva o nájme bytu s Peter Malý",
    "Záložná zmluva v prospech Kováč Peter",
    "Rozhodnutie daňového úradu Bratislava č. 55/2024",
    "P 5/2024 lustrácia",
    "Právo užívania bytu v prospech Mária Nová",
    "Ťarcha v prospech Kováč Peter",
    "Vlastník zomrel 1.2.2024",
    "Zápis žiadosti Kováč Peter o vrátenie bytu",
]
AROUND = [
    "{}",
    "1 {}",
    "1 {}. Iné údaje: Bez zápisu. Poznámka: Bez zápisu.",
    BANK + "2 {}",
    BANK + "1 P 77/2024 - {}",
    BANK + "Poznámka: {}",
    BANK + "Iné údaje: {}",
    BANK + "Zapísané 5.5.2015. {}",
    "{} 2 V 100/2015 - Záložné právo v prospech Tatra banka, a.s.",
    "1 Vecné bremeno - právo prechodu a prejazdu cez pozemok parc. č. 55/2 v prospech "
    "vlastníka pozemku parc. č. 55/3 - Z 44/2010 2 {}",
]


@pytest.mark.parametrize("around", AROUND)
@pytest.mark.parametrize("entry", NOT_CLEAN)
def test_an_entry_worded_in_no_known_way_is_not_clean(entry, around, verdict):
    assert verdict(sk(around.format(entry)))["status"] != "PASS"


@pytest.mark.parametrize("entry", NOT_CLEAN)
def test_nor_in_a_report_printed_in_capitals(entry, verdict):
    assert verdict(sk(BANK + "2 " + entry).upper())["status"] != "PASS"


@pytest.mark.parametrize("entry,flag", [
    (NOT_CLEAN[0], "neodkladné opatrenie"), (NOT_CLEAN[1], "neodkladné opatrenie"),
    (NOT_CLEAN[3], "úpadok"), (NOT_CLEAN[5], "zaistenie"), (NOT_CLEAN[8], "výkon rozhodnutia"),
    (NOT_CLEAN[9], "výkon záložného práva"),
])
def test_a_court_order_or_insolvency_blocks_whoever_reads_it(entry, flag, verdict):
    res = verdict(sk(BANK + "2 " + entry))
    assert res["status"] == "REJECT" and not res["claude_may_clear"]
    assert flag in [e["flag"] for e in res["entries"]]


def test_a_bare_part_c_heading_is_read_for_unknown_entries_too(verdict):
    text = sk("Blokácia nehnuteľnosti").replace("ČASŤ C: ŤARCHY", "ČASŤ C")
    assert verdict(text)["status"] == "UNVERIFIED"


# ── … and an ordinary deed stays clean ───────────────────────────────────────
CLEAN = [
    "Bez zápisu.",
    "Bez zápisu. Iné údaje: Bez zápisu. Poznámka: Bez zápisu.",
    "Bez tiarch.",
    "Žiadne.",
    "Žiadne ťarchy. Iné údaje: žiadne",
    "Nie sú evidované žiadne ťarchy.",
    "Por.č.: 1 Bez zápisu. Informatívny výpis Údaje platné k: 10.11.2026 Vytvorené cez "
    "katastrálny portál Strana 1 z 2",
    BANK,
    BANK + "Iné údaje: Bez zápisu. Poznámka: Bez zápisu. Výpis je nepoužiteľný na právne úkony",
    BANK.upper() + "INÉ ÚDAJE: BEZ ZÁPISU. POZNÁMKA: BEZ ZÁPISU.",
    BANK + "podľa zmluvy o zriadení záložného práva V 100/2015 zo dňa 5.5.2015, vklad povolený "
    "dňa 20.5.2015",
    BANK + "na zabezpečenie pohľadávky z úverovej zmluvy č. 123/2015 vo výške 85 000 EUR s "
    "príslušenstvom",
    "1 Záložné právo v prospech Slovenská sporiteľňa, a.s., Tomášikova 48 Bratislava, IČO: "
    "00151653, zapísaná v Obchodnom registri Mestského súdu Bratislava III, oddiel Sa, vložka "
    "č. 601/B, na zabezpečenie pohľadávky podľa Zmluvy o úvere č. 5012345 - V 4455/2018",
    "1 Záložné právo v prospech Prima banka Slovensko, a.s., Hodžova 11 Žilina, IČO 31575951 - "
    "V 88/2019 Zmluva o zriadení záložného práva zo dňa 1.2.2019",
    BANK + "2 Záložné právo v zmysle § 15 zákona č. 182/1993 Z.z. v prospech ostatných "
    "vlastníkov bytov a nebytových priestorov v dome",
    "Záložné právo v prospech Spoločenstvo vlastníkov bytov Hálova 12, IČO 12345678 podľa § 15 "
    "zák. č. 182/1993 Z.z.",
    WATER,
    WATER + "2 Vecné bremeno - právo prechodu a prejazdu v prospech vlastníka pozemku parc. č. "
    "55/3 - č.z. 24/05",
    "1 Vecné bremeno in personam v prospech Západoslovenská distribučná, a.s., Čulenova 6 "
    "Bratislava, IČO 36361518, spočívajúce v práve uloženia elektrického vedenia podľa V 512/2019",
    "1 V 512/2019 - Vecné bremeno in personam v prospech Západoslovenská distribučná, a.s., "
    "Čulenova 6 Bratislava, IČO 36361518 - právo uloženia elektrického vedenia a povinnosť "
    "strpieť prístup k nemu",
    "1 Predkupné právo v prospech Mesto Nitra podľa V 300/1996 o prevode vlastníctva bytu",
    "1 Záložné právo v prospech VÚB, a.s., Mlynské nivy 1 Bratislava podľa V 55/2020 na "
    "zabezpečenie dlhu a všetkých záväzkov z úveru",
    "1 Vecné bremeno spočívajúce v povinnosti vlastníka strpieť uloženie kanalizačnej prípojky "
    "podľa zmluvy o zriadení vecného bremena V 77/2011 zo dňa 3.3.2011",
    "1 Predkupné právo v prospech Mestská časť Bratislava-Petržalka podľa zmluvy o prevode "
    "vlastníctva bytu V 300/1996",
    BANK + "2 Zákaz scudzenia a zaťaženia v prospech Tatra banka, a.s. - V 100/2015",
    "Iné údaje: 1 Žiadosť o zápis zmeny priezviska R 1234/2018 Poznámka: Bez zápisu.",
    BANK + "Iné údaje: R 55/2020 - Zmena trvalého pobytu vlastníka",
    BANK + "Iné údaje: Zápis geometrického plánu č. 45/2012, Z 991/2012",
    BANK + "Iné údaje: Oznámenie o určení súpisného čísla Z 12/2003",
    BANK + "Iné údaje: Kolaudačné rozhodnutie č. 55/1998 Z 12/1999",
    BANK + "Iné údaje: Zmena priezviska z Nová na Malá - sobášny list R 9/2020",
]


@pytest.mark.parametrize("part_c", CLEAN)
def test_an_ordinary_deed_stays_clean(part_c, verdict):
    res = verdict(sk(part_c))
    assert res["status"] == "PASS", res["detail"]


# ── The second easement, pre-emption right or ban is an entry of its own ─────
@pytest.mark.parametrize("second", [
    "2 Vecné bremeno - právo doživotného užívania bytu v prospech Mária Nová - č.z. 55/05",
    "Vecné bremeno - právo doživotného užívania bytu v prospech Mária Nová",
    "2 Právo doživotného bývania v byte v prospech Mária Nová",
    "2 Zmluva o zriadení vecného bremena - doživotné užívanie bytu v prospech Mária Nová",
    "VZ 55/05 Vecné bremeno v prospech Mária Nová",
    "a vecné bremeno spočívajúce v doživotnom užívaní bytu v prospech Mária Nová",
])
def test_a_lifetime_right_behind_a_utility_easement_blocks(second, verdict):
    res = verdict(sk(WATER + second))
    assert res["status"] == "REJECT"
    assert "Mária" in res["detail"] or "lifetime" in res["detail"]


@pytest.mark.parametrize("first,second", [
    ("1 Predkupné právo v prospech Mesto Nitra - č.z. 12/98",
     "2 Predkupné právo v prospech Peter Malý - č.z. 13/05"),
    ("1 Zákaz prevodu v prospech Tatra banka, a.s. - č.z. 12/98",
     "2 Zákaz prevodu v prospech Peter Malý - č.z. 13/05"),
])
def test_a_private_right_beside_a_public_one_blocks_either_way_round(first, second, verdict):
    for part_c in (f"{first} {second}", f"{second} {first}"):
        res = verdict(sk(part_c))
        assert res["status"] == "REJECT" and "Peter Malý" in res["detail"]


# ── Notes under an owner, part B ─────────────────────────────────────────────
@pytest.mark.parametrize("label", ["Poznámka: ", "Poznámka ", "Iné údaje: ", "Poznámky: 1 "])
@pytest.mark.parametrize("entry", NOT_CLEAN[:-1] + [
    "P 9/2024 - Podaná žaloba o určenie neplatnosti kúpnej zmluvy",
    "Oznámenie o dražbe č. 5/2024",
])
def test_a_note_under_an_owner_is_read(entry, label, verdict):
    res = verdict(sk(note=label + entry + " "))
    assert res["status"] != "PASS"


@pytest.mark.parametrize("note", [
    "Poznámka: Bez zápisu. ", "Poznámka Bez zápisu. Iné údaje Bez zápisu. ",
    "Iné údaje: Bez zápisu. Poznámka: Bez zápisu. 2 Nováková Mária, r. Malá, Hálova 12, "
    "Bratislava Spoluvlastnícky podiel: 1/2 Titul nadobudnutia: Uznesenie o dedičstve "
    "12D/55/2010 Poznámka: Bez zápisu. ",
    "Poznámka: Bez zápisu. 2 Malý Peter, Hálova 12 Titul nadobudnutia: Zápisnica o dražbe, "
    "výkon rozhodnutia Z 12/2011 ",
    "Iné údaje: Zmena priezviska R 12/2019 ",
])
def test_an_empty_or_tidy_note_under_an_owner_stays_clean(note, verdict):
    res = verdict(sk(note=note))
    assert res["status"] == "PASS", res["detail"]


@pytest.mark.parametrize("title", [
    "Uznesenie Okresného súdu Nitra o dedičstve 12D/55/2010",
    "Rozsudok Okresného súdu Nitra o vydržaní 5C/1/2009",
    "Kúpna zmluva s správcom v konaní o úpadku",
    "Uznesenie o udelení príklepu, výkon rozhodnutia predajom",
    "Osvedčenie o vydržaní N 12/2004",
])
def test_how_the_owner_acquired_it_burdens_nothing(title, verdict):
    text = sk().replace("Kúpna zmluva V 12345/2015", title)
    assert verdict(text)["status"] == "PASS"


def test_an_unlabelled_ban_under_an_owner_is_read(verdict):
    text = sk().replace("Titul nadobudnutia",
                        "Vlastník nesmie nehnuteľnosť scudziť ani zaťažiť Titul nadobudnutia")
    assert verdict(text)["status"] == "UNVERIFIED"


def test_read_part_c_shows_the_note_under_an_owner_first():
    from dashboard.lv_view import part_c_html
    html = part_c_html(sk(note="Poznámka: Blokácia nehnuteľnosti "))
    assert '<span class="lvu">Blokácia' in html and "ČASŤ C" in html
    assert "Novák" not in html
    assert "Blokácia" not in part_c_html(sk())


def test_claudes_safe_clears_no_note_it_was_not_sent(monkeypatch, verdict):
    from modules import debt_bot
    monkeypatch.setattr(debt_bot, "claude_enabled", lambda: True)
    safe = {"risk_level": "LOW", "is_safe_to_proceed": True, "flags": [], "summary": "Clean."}
    note = "Poznámka: Blokácia nehnuteľnosti "
    owners = "".join(f"{i} Novák Ján, Hálova {i}, Bratislava " for i in range(2, 150))
    long = verdict(sk(note=owners + note))
    assert debt_bot._decide_lv(long, safe)["status"] == "UNVERIFIED"
    short = verdict(sk(note=note))
    assert debt_bot._decide_lv(short, safe)["status"] == "PASS"


def test_passes_made_under_the_older_rules_are_read_again(full_db):
    import database
    from database.schema import _rescreen_lv_passes
    from tests.conftest import make_listing
    for lid, st in (("p", "PASS"), ("r", "REJECTED")):
        database.upsert_listing(make_listing(lid))
        database.set_lv_status(lid, st, "záložné právo", "d")
    conn = database.get_conn()
    conn.execute("CREATE TABLE IF NOT EXISTS app_state (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("INSERT OR REPLACE INTO app_state (key, value) VALUES ('lv_rules_sk', '4')")
    _rescreen_lv_passes(conn)
    conn.commit()
    got = dict(conn.execute("SELECT id, lv_status FROM listings").fetchall())
    conn.close()
    assert got == {"p": "PENDING", "r": "REJECTED"}


# ── A bank's name beside a private creditor clears nothing ───────────────────
@pytest.mark.parametrize("creditor", [
    "Kováč Peter ako postupník Slovenskej sporiteľne",
    "Kováč Peter, nar. 1.1.1970, ako postupník Slovenskej sporiteľne, a.s.",
    "Kováč Peter a Tatra banka a.s.",
    "Tatra banka, a.s. a Kováč Peter, nar. 1.1.1970",
    "Tatra banka a Kováč Peter",
    "Tatra banka, a.s., Hodžovo námestie 3, Bratislava a Kováč Peter, nar. 1.1.1970",
    "EOS KSI Slovensko, s.r.o. právny nástupca Tatra banka, a.s.",
    "EOS KSI Slovensko právny nástupca Volksbank Slovensko",
    "Slovenská sporiteľňa, a.s., pohľadávka postúpená na EOS KSI Slovensko, s.r.o.",
])
def test_a_private_creditor_beside_a_bank_blocks(creditor, verdict):
    assert verdict(sk(f"1 V 10/2019 - Záložné právo v prospech {creditor}"))["status"] == "REJECT"


@pytest.mark.parametrize("creditor", [
    "Tatra banka, a.s. a Slovenská sporiteľňa, a.s.",
    "Slovenská záručná a rozvojová banka, a.s.", "SLOVENSKÁ ZÁRUČNÁ A ROZVOJOVÁ BANKA, A.S.",
    "UniCredit Bank Czech Republic and Slovakia, a.s.",
    "Všeobecná úverová banka, a.s., ako záložný veriteľ",
    "Tatra banka, a.s. (právny nástupca Raiffeisen banka)",
    "Volksbank Slovensko, a.s., pohľadávka postúpená na Prima banka Slovensko, a.s.",
])
def test_banks_together_or_with_a_long_name_are_banks(creditor, verdict):
    res = verdict(sk(f"1 V 10/2019 - Záložné právo v prospech {creditor}"))
    assert res["status"] == "PASS", res["detail"]


# ── Czech výpis ──────────────────────────────────────────────────────────────
def cz(part_c="  Bez zápisu\n", part_d="  Bez zápisu\n"):
    from modules import lv_cz
    from tests.test_lv_cz import lv
    return lv_cz.check_text(lv(part_c, part_d))


CZ_BANK = ("  o Zástavní právo smluvní\n      Oprávnění pro Komerční banka, a.s., Na Příkopě 33, "
           "Praha 1, RČ/IČO: 45317054\n      Povinnost k Jednotka: č. 101/5\n      Listina Smlouva o "
           "zřízení zástavního práva podle obč.z. ze dne 01.02.2020. V-1234/2020-101\n")


@pytest.mark.parametrize("entry", [
    "Zahájení výkonu zástavního práva", "Zahájení výkonu zást. práva",
    "Oznámení o zahájení výkonu zástavního práva",
])
def test_a_bank_selling_the_flat_is_distress(entry):
    res = cz(CZ_BANK, f"  o {entry}\n      Oprávnění pro Komerční banka, a.s.\n"
                      "      Povinnost k Jednotka: č. 101/5\n")
    assert res["status"] == "REJECT" and not res["claude_may_clear"]
    assert res["flag"] == "výkon zástavního práva"
    assert "2 bank" not in res["detail"]
    assert cz(CZ_BANK)["status"] == "PASS"


@pytest.mark.parametrize("entry", [
    "Závazek nezajistit zást. pr. ve výhodnějším pořadí nový dluh",
    "Závazek neumožnit zápis nového zást. práva namísto starého",
    "Závazek neumožnit zápis nového zástavního práva namísto starého",
])
@pytest.mark.parametrize("oneline", [False, True])
def test_a_banks_negative_pledge_goes_with_its_mortgage(entry, oneline):
    body = ("  o {}\n      Oprávnění pro {}, RČ/IČO: 45317054\n      Povinnost k Jednotka: č. "
            "101/5\n      Listina Smlouva o zřízení zástavního práva podle obč.z. ze dne "
            "01.02.2020. V-1234/2020-101\n")

    def read(holder):
        part_c = CZ_BANK + body.format(entry, holder)
        return cz(" ".join(part_c.split()) + "\n" if oneline else part_c)
    res = read("Komerční banka, a.s.")
    assert res["status"] == "PASS", res["detail"]
    assert read("Osoba Testovací")["status"] == "REJECT"


@pytest.mark.parametrize("creditor,want", [
    ("Novák Petr jako postupník České spořitelny", "REJECT"),
    ("Novák Petr a Česká spořitelna, a.s.", "REJECT"),
    ("Česká spořitelna, a.s. a Novák Petr", "REJECT"),
    ("Česká spořitelna, a.s.", "PASS"),
    ("Českomoravská záruční a rozvojová banka, a.s.", "PASS"),
    ("Wüstenrot - stavební spořitelna a.s.", "PASS"),
])
def test_a_czech_private_creditor_beside_a_bank_blocks(creditor, want):
    assert cz(f"  o Zástavní právo smluvní\n      Oprávnění pro {creditor}, RČ/IČO: 0\n"
              "      Povinnost k Jednotka: č. 101/5\n")["status"] == want


def test_stored_czech_verdicts_are_read_again_once(full_db):
    import database
    from database.schema import _rescreen_lv_cz
    from tests.conftest import make_listing
    for lid, st, reason in (("p", "PASS", ""), ("r", "REJECTED", "zástavní právo"),
                            ("x", "REJECTED", "exekuce"), ("n", "PASS", "")):
        database.upsert_listing(make_listing(lid, market="cz"))
        database.set_lv_status(lid, st, reason, "d")
        if lid != "n":                       # no výpis on file: nothing to read again
            database.set_lv_document(lid, "výpis")
    conn = database.get_conn()
    conn.execute("CREATE TABLE IF NOT EXISTS app_state (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("DELETE FROM app_state WHERE key = 'lv_rules_cz'")
    assert _rescreen_lv_cz(conn) == 2
    assert _rescreen_lv_cz(conn) == 0
    conn.commit()
    got = dict(conn.execute("SELECT id, lv_status FROM listings").fetchall())
    conn.close()
    assert got == {"p": "PENDING", "r": "PENDING", "x": "REJECTED", "n": "PASS"}


# ── Erasing the owners' data of a Slovak flat ────────────────────────────────
def _database_text(database):
    conn = database.get_conn()
    try:
        return "\n".join(conn.iterdump())
    finally:
        conn.close()


@pytest.mark.parametrize("claude", [False, True])
@pytest.mark.parametrize("part_c,status", [
    ("1 V 1/2019 - Záložné právo v prospech Dlžoš Peter, nar. 1.1.1960", "REJECTED"),
    ("1 Vecné bremeno - právo prechodu v prospech Dlžoš Peter, prístup k pozemku", "PASS"),
    ("Žiadosť Dlžoš Peter o vrátenie", "UNVERIFIED"),
])
def test_erasing_a_slovak_flat_leaves_no_name(full_db, monkeypatch, part_c, status, claude):
    import database
    import kataster_scraper as ks
    from modules import debt_bot
    from tests.conftest import make_listing
    deed = sk(part_c)
    for lid, area in (("e1", "Petržalka"), ("e2", "Nitra")):
        database.upsert_listing(make_listing(lid))
        database.set_flat_lv(lid, "4521", area)
    # The cadastre answers with the unit's code and name, however it was asked.
    codes = {"Petržalka": 804959, "804959": 804959, "Nitra": 840459}
    monkeypatch.setattr(ks, "resolve_cadastral_unit", lambda a: {
        "code": codes[a], "name": "Petržalka" if codes[a] == 804959 else "Nitra"})
    monkeypatch.setattr(ks, "fetch_lv_text", lambda no, code: (
        deed if code == 804959 else sk().replace("Novák Ján", "Cudzí Karol")))
    monkeypatch.setattr(debt_bot, "claude_enabled", lambda: claude)
    monkeypatch.setattr(debt_bot, "claude_analyze_lv", lambda text, **k: None if "Cudzí" in text else {
        "risk_level": "HIGH" if status == "REJECTED" else "LOW",
        "is_safe_to_proceed": status != "REJECTED",
        "flags": ["Lien of Dlžoš Peter"], "summary": "Novák Ján owes Dlžoš Peter."})
    ks.enrich_lv("804959", "4521")          # asked by the unit's code before
    debt_bot.reverify("e1")
    debt_bot.reverify("e2")
    want = "PASS" if claude and status == "UNVERIFIED" else status
    assert database.get_lv_row("e1")["lv_status"] == want
    assert "Dlžoš" in _database_text(database) and "Novák" in _database_text(database)

    got = database.erase_owner_data("e1")
    left = _database_text(database)
    assert "Dlžoš" not in left and "Novák" not in left
    assert "Cudzí Karol" in left                     # the other flat's deed stays
    assert got["cadastre_cache"] == 2 and got["listings"] == 1
    assert database.get_lv_row("e1")["lv_status"] == want
    if status == "REJECTED" and not claude:
        assert "záložné právo" in left               # what it rests on still reads
    assert sum(database.erase_owner_data("e1").values()) == 0


def test_erasing_keeps_a_reason_that_quotes_no_deed(full_db):
    import database
    from tests.conftest import make_listing
    database.upsert_listing(make_listing("e1"))
    why = "No title deed read — the listing has no map pin of its own to find its building by."
    database.set_lv_status("e1", "UNVERIFIED", "", why)
    database.erase_owner_data("e1")
    assert why in _database_text(database)


def test_erasing_removes_the_building_plots_owners(full_db):
    import database
    import kataster_scraper as ks
    from tests.conftest import make_listing
    database.upsert_listing(make_listing("e1"))
    database.set_parcel_data("e1", "Petržalka", "1234/5", 804959, 900)
    r = ks._new_result({"cadastral_area": "804959", "parcel_no": "1234/5", "register": "C"})
    r.update(status="OK", owners=[{"name": "Novák Ján"}],
             cadastral_unit={"code": 804959, "name": "Petržalka"})
    ks._cache_put("804959|1234/5|C", r)
    assert database.erase_owner_data("e1")["cadastre_cache"] == 1
    assert "Novák" not in _database_text(database)


# ── A re-check that read nothing removes no rejection ────────────────────────
@pytest.fixture
def cadastre(full_db, monkeypatch):
    """A listing "f1" on LV 4521 and a cadastre whose answer the test sets:
    a deed's HTML, or None while the portal is down. Claude is off."""
    import database
    import kataster_scraper as ks
    from modules import debt_bot
    from tests.conftest import make_listing
    database.upsert_listing(make_listing("f1"))
    database.set_flat_lv("f1", "4521", "Petržalka")
    portal = {"answer": None}

    def get(url, accept=""):
        if portal["answer"] is None:
            raise ks.CadastreError("skgeodesy.sk unreachable")
        return portal["answer"]
    monkeypatch.setattr(ks, "resolve_cadastral_unit", lambda a: {"code": 804959, "name": a})
    monkeypatch.setattr(ks, "_cadastral_get", get)
    monkeypatch.setattr(debt_bot, "claude_enabled", lambda: False)
    return portal


def _status(lid="f1"):
    import database
    return database.get_lv_row(lid)["lv_status"]


EXEKUCIA = "1 Exekučný príkaz EX 55/2021 v prospech Peter Malý"
MAINTENANCE = "<html><body>" + "Služba je dočasne nedostupná z dôvodu údržby. " * 5 + "</body></html>"


@pytest.mark.parametrize("down", [None, MAINTENANCE])
def test_a_rejection_stays_while_the_cadastre_cannot_be_read(cadastre, down):
    import database
    from modules import debt_bot
    cadastre["answer"] = sk(EXEKUCIA)
    assert debt_bot.reverify("f1")["status"] == "REJECT"
    was = database.get_lv_row("f1")
    cadastre["answer"] = down
    res = debt_bot.reverify("f1")
    assert res["status"] == "REJECT" and "couldn't be re-checked" in res["detail"]
    assert database.get_lv_row("f1") == was               # reason and date too
    cadastre["answer"] = sk()                             # read again: struck off
    assert debt_bot.reverify("f1")["status"] == "PASS"


@pytest.mark.parametrize("lv,area", [("9999", "Petržalka"), ("4521", "Nitra")])
def test_a_rejection_does_not_speak_for_another_deed(cadastre, lv, area):
    from modules import debt_bot
    cadastre["answer"] = sk(EXEKUCIA)
    debt_bot.reverify("f1")
    cadastre["answer"] = None
    assert debt_bot.reverify("f1", lv_number=lv, cadastral_area=area)["status"] == "UNVERIFIED"
    assert _status() == "UNVERIFIED"


# ── An error page is no deed ─────────────────────────────────────────────────
def test_a_maintenance_page_is_not_kept_as_the_deed(cadastre):
    import kataster_scraper as ks
    cadastre["answer"] = sk(EXEKUCIA)
    ks.enrich_lv("Petržalka", "4521")
    cadastre["answer"] = MAINTENANCE
    assert ks.enrich_lv("Petržalka", "4521", refresh=True)["status"] == "ERROR"
    assert "EX 55/2021" in ks.cached_lv_text("Petržalka", "4521")[0]    # the good copy stays


def test_an_error_page_kept_by_an_older_version_is_read_again(cadastre):
    import kataster_scraper as ks
    r = ks._new_result({"cadastral_area": "Petržalka", "lv_no": "4521", "register": "LV"})
    r.update(status="OK", lv={"no": "4521"}, lv_text="Služba je dočasne nedostupná. " * 5)
    ks._cache_put("lv|petrzalka|4521", r)
    cadastre["answer"] = sk(EXEKUCIA)
    assert "EX 55/2021" in ks.enrich_lv("Petržalka", "4521")["lv_text"]


# ── The land's LV is not the flat's ──────────────────────────────────────────
LAND = ("LIST VLASTNÍCTVA č. 900 ČASŤ A: MAJETKOVÁ PODSTATA Parcely registra \"C\" 1234/5 Zastavaná "
        "plocha a nádvorie Stavby Súpisné číslo 3456 bytový dom Byty a nebytové priestory: Bez "
        "zápisu. ČASŤ B: VLASTNÍCI 1 Novák Ján, Hálova 12, Bratislava ČASŤ C: ŤARCHY ")


@pytest.mark.parametrize("part_c", ["Bez zápisu.", "1 Záložné právo v prospech Peter Malý"])
def test_the_plots_lv_never_speaks_for_the_flat(cadastre, part_c):
    import database
    from modules import debt_bot
    database.set_parcel_data("f1", "Petržalka", "1234/5", 804959, 900)
    cadastre["answer"] = LAND + part_c
    res = debt_bot.reverify("f1", lv_number="900")
    assert res["status"] == "UNVERIFIED" and "lists no flat" in res["detail"]


def test_a_deed_without_a_flat_is_no_flats_deed(verdict):
    res = verdict(LAND + "Bez zápisu.")
    assert res["status"] == "UNVERIFIED" and "lists no flat" in res["detail"]


@pytest.mark.parametrize("flat", ["Byt č. 23", "Vchod: 2 Číslo bytu: 23", "Byty: 1 2 3",
                                  "Nebytový priestor č. 9-12", "Apartmán č. 4"])
def test_a_deed_that_lists_flats_passes(flat, verdict):
    text = LAND.replace("Byty a nebytové priestory: Bez zápisu.", flat) + "Bez zápisu."
    assert verdict(text)["status"] == "PASS"


# ── A verdict obtained during the daily run is newer than the run's ──────────
@pytest.mark.parametrize("when", ["during the batch", "before its turn"])
def test_the_daily_run_leaves_a_newer_verdict(cadastre, monkeypatch, when):
    import database
    from modules import debt_bot
    from tests.conftest import make_listing
    database.upsert_listing(make_listing("f0"))
    cadastre["answer"] = sk()
    real = debt_bot.check_listing

    def owner_acts():
        cadastre["answer"] = sk(EXEKUCIA)
        with monkeypatch.context() as m:
            m.setattr(debt_bot, "claude_enabled", lambda: False)
            m.setattr(debt_bot, "check_listing", real)
            assert debt_bot.reverify("f1")["status"] == "REJECT"
        cadastre["answer"] = sk()

    def check(row, **kw):
        if when == "before its turn" and row["id"] == "f0":
            owner_acts()
        return real(row, **kw)

    def batch(asks):
        if when == "during the batch":
            owner_acts()
        return [{"risk_level": "LOW", "is_safe_to_proceed": True, "flags": [],
                 "summary": "Clean."} for _ in asks]
    monkeypatch.setattr(debt_bot, "check_listing", check)
    monkeypatch.setattr(debt_bot, "claude_enabled", lambda: True)
    monkeypatch.setattr(debt_bot, "ask_json_many", batch)
    order = debt_bot.get_pending_lv
    monkeypatch.setattr(debt_bot, "get_pending_lv",
                        lambda **k: sorted(order(**k), key=lambda r: r["id"]))
    debt_bot.run_debt_filter(batch=True)
    assert _status() == "REJECTED"
    assert _status("f0") == "UNVERIFIED"


def test_the_daily_run_stores_what_nobody_touched(cadastre, monkeypatch):
    from modules import debt_bot
    cadastre["answer"] = sk()
    monkeypatch.setattr(debt_bot, "claude_enabled", lambda: True)
    monkeypatch.setattr(debt_bot, "ask_json_many", lambda asks: [None for _ in asks])
    monkeypatch.setattr(debt_bot, "claude_analyze_lv", lambda *a, **k: None)
    assert debt_bot.run_debt_filter(batch=True) == (1, 0, 0)
    assert _status() == "PASS"


def test_the_run_says_how_many_flats_had_no_pin(full_db, monkeypatch, caplog):
    import database
    from modules import debt_bot
    from tests.conftest import make_listing
    monkeypatch.setattr(debt_bot, "claude_enabled", lambda: False)
    database.upsert_listing(make_listing("n1"))
    with caplog.at_level("INFO"):
        assert debt_bot.run_debt_filter() == (0, 0, 1)
    assert "1 without a map pin" in caplog.text


# ── A Czech PASS is read again, and ages without a date line ─────────────────
def _days_ago(n):
    from datetime import datetime, timedelta, timezone
    return (datetime.now(timezone.utc) - timedelta(days=n)).isoformat()


def _cz_flat(pasted_days_ago):
    import database
    from tests.conftest import make_listing
    from tests.test_lv_cz import lv
    database.upsert_listing(make_listing("z1", market="cz"))
    database.set_lv_document("z1", lv())
    conn = database.get_conn()
    conn.execute("UPDATE lv_documents SET added_at = ?", (_days_ago(pasted_days_ago),))
    conn.commit()
    conn.close()


def test_a_czech_pass_without_an_lv_number_is_due_again(full_db):
    import database
    _cz_flat(40)
    database.set_lv_status("z1", "PASS", "", "clean")
    conn = database.get_conn()
    conn.execute("UPDATE listings SET lv_checked_at = ?", (_days_ago(9),))
    conn.commit()
    conn.close()
    assert database.get_pending_lv(pass_days=30, deal_days=7) == []
    database.set_deal_stage("z1", "OFFER")
    assert [r["id"] for r in database.get_pending_lv(pass_days=30, deal_days=7)] == ["z1"]
    assert [r["id"] for r in database.get_pending_lv(pass_days=8)] == ["z1"]


@pytest.mark.parametrize("days,want", [(2, "PASS"), (200, "UNVERIFIED")])
def test_an_undated_vypis_is_as_old_as_its_paste(full_db, monkeypatch, days, want):
    from modules import debt_bot
    monkeypatch.setattr(debt_bot, "claude_enabled", lambda: False)
    _cz_flat(days)
    res = debt_bot.reverify("z1")
    assert res["status"] == want and "no date" in res["detail"]


# ── Cooperative flats ────────────────────────────────────────────────────────
@pytest.mark.parametrize("text,coop", [
    ("Byt je v osobnom vlastníctve, nie v družstevnom.", False),
    ("Nejde o družstevný byt.", False), ("Nie je to družstevný byt", False),
    ("Byt v bývalom družstevnom dome, v osobnom vlastníctve", False),
    ("Postavený ako družstevný, dnes OV", False), ("Byt je na ulici Družstevná", False),
    ("Družstevný byt, nejde o osobné vlastníctvo", True),
    ("Nie je to osobné vlastníctvo, byt je družstevný", True),
    ("Nejde o družstevný byt z roku 1980? Áno, je to družstevný byt.", True),
    ("Predaj družstevného bytu", True),
])
def test_a_denied_slovak_cooperative_is_none(text, coop):
    from modules.debt_bot import is_cooperative_sk
    assert is_cooperative_sk(text) is coop


@pytest.mark.parametrize("text,coop", [
    ("Nejedná se o družstevní byt", False), ("Byt v OV, nikoliv v družstevním", False),
    ("Není to družstevní byt", False), ("Byt v bývalém družstevním domě, OV", False),
    ("Není to osobní vlastnictví, byt je družstevní", True), ("Prodej družstevního bytu", True),
])
def test_a_denied_czech_cooperative_is_none(text, coop):
    from modules.lv_cz import is_cooperative
    assert is_cooperative(text) is coop


# ── Who sells it ─────────────────────────────────────────────────────────────
def test_a_spaced_ico_and_a_house_number_open_no_owner():
    from modules.seller_check import owners
    text = ("ČASŤ B: VLASTNÍCI A INÉ OPRÁVNENÉ OSOBY 1 STAV PLUS s.r.o., Hlavná 12 Nitra, "
            "IČO: 36 123 456 Spoluvlastnícky podiel: 1/2 2 Nová Mária, Dlhá 7, Nitra "
            "Spoluvlastnícky podiel: 1/4 5 Malý Peter, Krátka 1 Žilina ČASŤ C: ŤARCHY")
    assert [(o["name"], o["ico"], o["company"]) for o in owners(text)] == [
        ("STAV PLUS s.r.o.", "36123456", True), ("Nová Mária", "", False),
        ("Malý Peter", "", False)]


@pytest.mark.parametrize("market", ["sk", "cz"])
def test_an_unreachable_register_is_not_ok(market):
    from modules.seller_check import check_company

    def down(*a, **k):
        raise OSError("no DNS")
    res = check_company("36123456", market, get=down)
    assert res["ok"] is False and "not reachable" in res["status"]


def test_the_card_shows_an_unreachable_register_as_a_warning(monkeypatch):
    from dashboard import due_diligence as dd
    from modules import seller_check
    shown = []

    class St:
        session_state = {"ddsc_res_x": [
            {"ico": "1", "name": "", "source": "R", "status": "register not reachable (OSError)",
             "warnings": [], "ok": False},
            {"ico": "2", "name": "", "source": "R", "status": "checked", "warnings": [], "ok": True}]}

        def __getattr__(self, name):
            return lambda *a, **k: shown.append((name, a[0] if a else ""))
    monkeypatch.setattr(dd, "st", St())
    monkeypatch.setattr(seller_check, "owners", lambda *a: [])
    dd._seller_checks({"id": "x"}, "x", False, False)
    assert [n for n, t in shown if "R:" in t] == ["warning", "success"]


# ── Ordinary liens stay clean; what is joined to one is still read ───────────
_DEED = ("ČASŤ A: MAJETKOVÁ PODSTATA Byty Vchod 3 2.p. Byt č. 23 ČASŤ B: VLASTNÍCI A INÉ "
         "OPRÁVNENÉ OSOBY 1 Novák Ján r. Novák, Hlavná 7, 811 01 Bratislava, SR "
         "Spoluvlastnícky podiel 1/1 Titul nadobudnutia: Kúpna zmluva V 100/2015 ČASŤ C: ŤARCHY ")
_BANK_ENTRY = ("1 Záložné právo v prospech Tatra banka, a.s., Hodžovo námestie 3, 811 06 "
               "Bratislava, IČO: 00686930, na byt č. 23, V 101/2015 zo dňa 4.4.2015 - č.z. 55/15")
_OWNERS_ENTRY = ("Zákonné záložné právo podľa § 15 zák. č. 182/1993 Z.z. v prospech ostatných "
                 "vlastníkov bytov a nebytových priestorov v dome")
_GRID_ENTRY = ("Vecné bremeno - právo umiestnenia a prevádzky elektroenergetických zariadení v "
               "prospech Západoslovenská distribučná, a.s., Čulenova 6, Bratislava, "
               "IČO 36361518, Z 3300/2012 - č.z. 88/12")


@pytest.mark.parametrize("entry", [
    # "Sporiteľňa" is no "spor", and the housing fund's "bývania" no one's home.
    "Záložné právo podľa V 2300/2018 v prospech Slovenskej sporiteľne, a.s., Tomášikova 48, "
    "832 37 Bratislava, IČO 00151653 na zabezpečenie pohľadávky vo výške 85 000 EUR - 410/18",
    "Záložné právo podľa V 900/2020 v prospech Prvá stavebná sporiteľňa, a.s., Bajkalská 30, "
    "829 48 Bratislava, IČO: 31335004 na zabezpečenie dlhu vo výške 40 000 EUR",
    "Záložné právo v prospech Štátny fond rozvoja bývania, Lamačská cesta 8, Bratislava, "
    "IČO 31749542 - V 77/2008",
    "Záložné právo v prospech mBank S.A., Prosta 18, Varšava, konajúca prostredníctvom mBank "
    "S.A., pobočka zahraničnej banky, Pribinova 10, Bratislava, IČO: 36819638, V 77/2020",
    "Záložné právo v prospech Slovenská sporiteľňa a.s. Suché mýto 4 Bratislava, V 300/2005",
    "Vklad záložného práva č. V 4521/2017 zo dňa 03.08.2017 v prospech ČSOB, a.s., Žižkova 11, "
    "811 02 Bratislava, IČO: 36854140 - č.z. 1200/17",
    _BANK_ENTRY, _OWNERS_ENTRY + ".", _GRID_ENTRY,
    _BANK_ENTRY + " " + _OWNERS_ENTRY + ". " + _GRID_ENTRY])
def test_an_ordinary_lien_or_easement_is_clean(entry):
    from modules.debt_bot import _parse_lv
    from modules.lv_screen import unrecognised_entries
    assert unrecognised_entries(_DEED + entry) == []
    assert _parse_lv(_DEED + entry)["status"] == "PASS"


@pytest.mark.parametrize("joined", [", ", "; ", " - ", " ", ". ", " 2 ", "\n"])
@pytest.mark.parametrize("tail", [
    "vlastník zomrel 1.2.2024", "dedičské konanie 5D/12/2024", "daňový nedoplatok voči mestu",
    "zmluva o budúcej kúpnej zmluve s Kováč Peter", "vlastník bol zbavený spôsobilosti na "
    "právne úkony", "rezervácia bytu pre Kováč Peter", "kúpna cena nebola zaplatená",
    "dohoda o vyporiadaní BSM nie je právoplatná", "odstúpenie od kúpnej zmluvy",
    "hypotéka v prospech Kováč Peter", "dlh 40 000 EUR voči Kováč Peter",
    "byt užíva Kováčová Mária do smrti", "v dome sa neplatí fond opráv",
    # None of these has a word a rule knows: only an ordinary entry's own
    # words may follow it.
    "právo prvokúpy pre Peter Malý", "nehnuteľnosť je predmetom reštitúcie",
    "pohľadávka spoločnosti Pohotovosť, s.r.o.", "príklep udelený dňa 3.3.2024",
    "osobný bankrot vlastníka", "zmenka na 20 000 EUR", "výzva Sociálnej poisťovne",
    "dom určený na asanáciu"])
def test_an_unknown_entry_joined_to_an_ordinary_one_is_never_clean(joined, tail):
    from modules.debt_bot import _parse_lv
    from modules.lv_screen import unrecognised_entries
    for before in (_BANK_ENTRY, _OWNERS_ENTRY, _GRID_ENTRY):
        for words in (tail, tail[0].upper() + tail[1:]):
            deed = _DEED + before + joined + words
            assert _parse_lv(deed)["status"] == "REJECT" or unrecognised_entries(deed), deed


def test_a_czech_banks_pledge_printed_under_its_mortgage_names_no_one(verdict):
    from modules.lv_screen_cz import screen_lv_cz
    lien = ("o Zástavní právo smluvní Oprávnění pro {} Povinnost k Jednotka: č. 101/5 Listina "
            "Smlouva V-101/2015-702 Související zápisy Závazek nezajistit zást. pr. ve "
            "výhodnějším pořadí nový dluh Listina Smlouva V-101/2015-702 Závazek neumožnit "
            "zápis nového zást. práva namísto starého Listina Smlouva V-101/2015-702")
    bank = screen_lv_cz(lien.format("Česká spořitelna, a.s., Praha, RČ/IČO: 45244782"))
    assert [e["blocking"] for e in bank] == [False]
    private = screen_lv_cz(lien.format("Malý Petr, Hlavní 1, Brno"))
    assert [e["blocking"] for e in private] == [True]


def test_one_flat_that_raises_costs_the_daily_run_no_other_verdict(cadastre, monkeypatch):
    import database
    from modules import debt_bot
    from tests.conftest import make_listing
    database.upsert_listing(make_listing("f2"))
    cadastre["answer"] = sk()
    real, order, tried = debt_bot.check_listing, debt_bot.get_pending_lv, []

    def check(row, **kw):
        if row["id"] == "f2":
            tried.append(1)
            if len(tried) == 1:
                raise RuntimeError("broken pin")
        return real(row, **kw)
    monkeypatch.setattr(debt_bot, "check_listing", check)
    monkeypatch.setattr(debt_bot, "get_pending_lv",
                        lambda **k: sorted(order(**k), key=lambda r: r["id"]))
    monkeypatch.setattr(debt_bot, "claude_enabled", lambda: True)
    monkeypatch.setattr(debt_bot, "ask_json_many", lambda asks: [None for _ in asks])
    monkeypatch.setattr(debt_bot, "claude_analyze_lv", lambda *a, **k: None)
    debt_bot.run_debt_filter(batch=True)
    assert _status() == "PASS" and _status("f2") == "UNVERIFIED"
