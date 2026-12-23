"""Places, rents, portal copies and re-scoring: a town is judged against its
own okres, a village is not the town its name contains, two flats are not one
because a portal printed only town and postcode, and a score follows its
rent. Nothing here reads the network."""

from datetime import datetime, timedelta, timezone

import pytest

from engine import duplicates as dup
from engine import regional_prices as rp
from engine import regional_prices_cz as rpcz
from engine.financial import match_rent_key
from tests.conftest import make_listing
import tests.test_alerts as ta

db, tg, every_deal_pays = ta.db, ta.tg, ta.every_deal_pays


def _iso(days_ago=0):
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat()


def _cz_key(district):
    return match_rent_key(district, market="cz")


# ── Czech towns and their okres ───────────────────────────────────────────────
@pytest.mark.parametrize("district,okres", [
    ("Litvínov", "Most"), ("Havířov", "Karviná"), ("Třinec", "Frýdek-Místek"),
    ("Otrokovice", "Zlín"), ("Orlová", "Karviná"), ("Kralupy nad Vltavou", "Mělník"),
    ("havirov", "Karviná"), ("Havířov - Šumbark", "Karviná"),
    ("Brandýs nad Labem-Stará Boleslav", "Praha-východ")])
def test_a_czech_town_that_is_no_okres_town_has_a_benchmark(district, okres):
    assert rpcz.okres_for_district(district) == okres
    median, where = rp.median_source(district, market="cz")
    assert median == rpcz.OKRES_MEDIAN[okres] and where == f"okres {okres}"


@pytest.mark.parametrize("district,okres", [
    ("Horní Benešov", "Bruntál"), ("Dolní Benešov", "Opava"), ("Starý Jičín", "Nový Jičín"),
    ("Uhelná Příbram", "Havlíčkův Brod"), ("Výškov", "Louny"),
    ("Vyškov", "Vyškov"), ("Vyskov", "Vyškov"), ("Benešov", "Benešov"),
    ("Benešov u Prahy", "Benešov"), ("Zlín - Malenovice", "Zlín")])
def test_a_longer_name_is_not_the_okres_town_inside_it(district, okres):
    assert rpcz.okres_for_district(district) == okres


@pytest.mark.parametrize("form", [
    "{}, okres {}", "{} (okres {})", "{}, okr. {}", "{} (okr. {})", "{} okres {}"])
def test_a_stated_okres_is_used_and_the_town_keeps_its_own_rent(form):
    for town, okres, key in (("Litvínov - Janov", "Most", "litvínov"),
                             ("Otrokovice", "Zlín", "otrokovice"),
                             ("Litovel", "Olomouc", "litovel"),
                             ("Nová Ves", "Praha-východ", "nová ves"),
                             ("Janov", "Děčín", "janov")):
        district = form.format(town, okres)
        assert rpcz.okres_for_district(district) == okres, district
        assert _cz_key(district) == key, district


def test_a_shared_name_without_its_okres_stays_unresolved():
    for shared in ("Nová Ves", "Janov", "Lhota"):
        assert rpcz.okres_for_district(shared) is None
        assert rp.median_source(shared, market="cz") == (None, "")


def test_a_town_beside_a_big_city_does_not_take_the_citys_rent():
    assert _cz_key("Otrokovice, Zlín") == "otrokovice"
    assert _cz_key("Litovel, Olomouc") == "litovel"
    # A part of the city named first is still the city's.
    assert _cz_key("Malenovice, Zlín") == "zlín"
    assert _cz_key("Nová Ves, Ostrava") == "ostrava"
    assert _cz_key("Praha 7 - Holešovice") == "praha 7"


def test_a_village_in_brno_venkov_is_not_brnos_district_of_that_name():
    assert rpcz.brno_district("Slatina, okres Brno-venkov") is None
    assert rpcz.brno_district("Brno - Slatina") == "Slatina"
    assert rpcz.brno_district("Slatina, okres Brno-město") == "Slatina"
