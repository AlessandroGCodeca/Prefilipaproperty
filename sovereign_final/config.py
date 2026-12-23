"""
config.py — MFC PROPERTY
All tunable constants. Review every January.
"""

import os
from datetime import date
from dotenv import load_dotenv
load_dotenv()


# ── Settings saved from the dashboard ("Your situation", modules/settings) ────
# A small JSON file beside the database, shared by the dashboard and the
# scheduler. A value in it outranks the same key in .env: it is what you last
# typed. Only the keys modules/settings.FIELDS lists are ever written to it.
SETTINGS_PATH = (os.getenv("SOVEREIGN_SETTINGS_PATH")
                 or os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "settings.json"))


def saved_settings() -> dict:
    """What the dashboard's panel saved ({} when nothing, or unreadable)."""
    import json
    try:
        with open(SETTINGS_PATH, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


_SAVED = saved_settings()


def _setting(name: str) -> str:
    """A setting's raw text: the dashboard's saved value, else the
    environment / .env, else ""."""
    saved = _SAVED.get(name)
    return str(saved).strip() if saved is not None else (os.getenv(name) or "").strip()


def _env_float(name: str, default: float) -> float:
    """A numeric setting from the dashboard's saved settings or the
    environment / .env. A key left blank ("KEY=", which load_dotenv and
    docker-compose's env_file both pass on as an empty string) means the
    default, exactly as an unset key does — it used to mean 0 for some
    settings. Any other value is read as it is (an explicit 0 stays 0); a
    value that is not a number still stops the app."""
    raw = _setting(name)
    return float(raw) if raw else float(default)


def _env_int(name: str, default: int) -> int:
    """_env_float for a whole-number setting."""
    raw = _setting(name)
    return int(float(raw)) if raw else int(default)


# ── Market rates read from the central banks (modules/market_rates) ───────────
# The average rate on new housing loans, kept beside the database. It is the
# model's mortgage rate wherever you set none (YOUR SITUATION or .env).
MARKET_RATES_PATH = (os.getenv("SOVEREIGN_MARKET_RATES_PATH")
                     or os.path.join(os.path.dirname(os.path.abspath(__file__)), "data",
                                     "market_rates.json"))


def market_rates() -> dict:
    """The stored readings ({} when none, or unreadable)."""
    import json
    try:
        with open(MARKET_RATES_PATH, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def market_rate(market: str) -> float | None:
    """The stored average rate for `market` as a fraction, or None."""
    try:
        rate = float((market_rates().get(market) or {}).get("rate"))
    except (TypeError, ValueError):
        return None
    return rate if 0 < rate < 0.25 else None


# ── Database ──────────────────────────────────────────────────────────────────
# SQLite only — see SQLITE_PATH below. DATABASE_URL is ignored: the old
# PostgreSQL mode never worked (see the database package docstring).

# ── 2026 Slovak Financial Rates ───────────────────────────────────────────────
# Mortgage: NBS new-housing-loan average sat ~3.5% in 2026, bank offers ~3.4–4.0%
# (sources: NBS avg lending rates; financnykompas.sk; finsider.sk). 3.8% is a
# representative mid-market figure for a well-qualified borrower at ≤80% LTV.
# Your own bank's offer goes in .env (MORTGAGE_RATE_PA=0.041, LOAN_TERM_YEARS=30,
# LTV_RATIO=0.8) or the dashboard's "Your situation" panel; then ♻️ RESCORE ALL.
# With no rate of yours, the ECB's latest Slovak average (modules/market_rates);
# 3.8 % until it has been read once.
MORTGAGE_RATE_PA       = _env_float("MORTGAGE_RATE_PA", market_rate("sk") or 0.038)
LOAN_TERM_YEARS        = _env_int("LOAN_TERM_YEARS", 25)   # conservative; 30y is the more common max (NBS cap)
LTV_RATIO              = _env_float("LTV_RATIO", 0.80)     # 80% standard NBS cap for owner-occupied/1st-2nd
# From 1 Oct 2026 NBS tightens the LTV cap to 70% for a 3rd-and-subsequent
# residential property (i.e. most pure investors). Use this when modelling an
# investor who already owns ≥2 properties.
LTV_RATIO_INVESTOR     = 0.70
INVESTOR_LTV_FROM      = "2026-10-01"   # date the 70% cap takes effect
                                        # (entered May 2026 — verify against the
                                        # NBS housing-loan measure in force)
# How many residential properties you already own. At 2 or more, the next
# purchase is your 3rd+, so scoring uses LTV_RATIO_INVESTOR instead of
# LTV_RATIO (see engine.financial.default_ltv). Set in .env.
PROPERTIES_OWNED       = _env_int("PROPERTIES_OWNED", 0)
# Your yearly personal tax base from everything else (salary after your
# employee contributions, other income), in EUR. The rental's tax is the tax
# it adds on top of it, at the bands it lands in: with €50,000 of salary the
# rental is taxed at 25 %, not 19 %. 0 taxes the rental as your only income.
# Set in .env; Czechia has its own (CZ_OTHER_ANNUAL_INCOME, in Kč).
OTHER_ANNUAL_INCOME    = _env_float("OTHER_ANNUAL_INCOME", 0)
# Whether a person renting out a flat (§ 6 ods. 3 ZDP) may deduct the interest
# on the mortgage that bought it. Slovak guidance says yes, as a provable
# expense (§ 19 ods. 3 písm. t); the engine has always left it out, which
# overstates the personal tax by 19–35 % of a year's interest and so favours
# the s.r.o. Off until your účtovník confirms it for your case: set 1 in .env,
# then ♻️ RESCORE ALL. (Czechia already deducts it: § 9 ZDP.)
PERSONAL_INTEREST_DEDUCTIBLE = (os.getenv("PERSONAL_INTEREST_DEDUCTIBLE") or "0"
                                ).strip().lower() in ("1", "true", "yes")

# Rate-shock stress test. NBS makes banks test affordability (DSTI) at the
# offered rate + 2 percentage points; a fixation ending in a higher-rate market
# does the same thing to a rental's cashflow. The engine re-runs each deal at
# MORTGAGE_RATE_PA + RATE_SHOCK_PP and reports whether it still pays for itself.
RATE_SHOCK_PP          = 0.02

# ── Hold-period IRR (engine.financial.project_irr) ───────────────────────────
# Assumptions for the multi-year return, including selling at the end. All
# conservative and editable. Appreciation and rent growth are nominal.
HOLD_YEARS             = 10
APPRECIATION_RATE      = 0.03   # price growth p.a. (SK long-run nominal ~4–6%)
RENT_GROWTH_RATE       = 0.025  # rent growth p.a.
COST_INFLATION_RATE    = 0.025  # HOA / fond opráv growth p.a.
# Selling costs as a fraction of the sale price: agent commission (~3%, paid by
# the seller when you are the seller) plus legal/cadastre.
EXIT_COST_RATE         = 0.035

# ── Tax rules by tax year ─────────────────────────────────────────────────────
# Every tax figure the engine uses, one table per tax year, each with where it
# came from and when it was last checked. engine.financial scores a listing
# with tax_rules() and stores the year it used, so a score worked out
# under last year's table is redone once this year's is added (database.
# requeue_scores_from_older_model). A year with no table of its own falls back
# to the latest earlier one and the dashboard says so — that is the January
# reminder to add the new year here.
#
# Have an účtovník confirm the personal model before relying on it: whether
# your other income pushes the rental into the 25% band, whether mortgage
# interest and depreciation are deductible for you, and any minimum tax the
# s.r.o. owes for the year.
TAX_YEAR_RULES = {
    2026: {
        # Fyzická osoba (personal), passive rental under §6 ods. 3 ZDP.
        # §15: from 2026 four bands, each a multiple of the životné minimum
        # in force on 1 January (€284.13 a month): 19 % up to 154.8×, 25 % up
        # to 212.4×, 30 % up to 264×, 35 % above. (Until 2025: 19 % up to
        # 176.8×, 25 % above.) Each rate applies only to the part of the tax
        # base inside its band. The rental is taxed on top of your other
        # income (OTHER_ANNUAL_INCOME below), at the bands it lands in.
        "personal_bands": (
            (43_983.32, 0.19),        # 154.8 × 284.13
            (60_349.21, 0.25),        # 212.4 × 284.13
            (75_010.32, 0.30),        # 264.0 × 284.13
            (None,      0.35),
        ),
        # The first two bands under their old names, for code that reads them.
        "personal_rate_low":   0.19,
        "personal_rate_high":  0.25,
        "personal_threshold":  43_983.32,
        # §9 ods. 1 písm. g): the first €500 of rental income is exempt;
        # expenses are reduced proportionally. Modelled as a flat €500
        # deduction from the base.
        "rental_exemption":    500,
        # Passive rental income under §6 ods. 3 is NOT subject to health or
        # social contributions for an individual without a živnosť, so the
        # personal levy is 0, not 16%. The old 16% figure structurally
        # over-recommended the s.r.o. route.
        "health_levy_personal": 0.00,
        # §9 ods. 1 písm. b): an individual's gain on a flat held ≥5 years is
        # exempt; sold sooner it is taxed at the personal rate. An s.r.o. pays
        # corporate + dividend tax on the gain whenever it sells.
        "personal_cgt_exempt_years": 5,
        # s.r.o.: 21% standard corporate rate; the reduced rate applies while
        # taxable revenue stays under the limit (a single rental's gross rent
        # is far below it). Rates shifted under the consolidation package.
        "sro_rate":            0.21,
        "sro_rate_reduced":    0.10,
        "sro_reduced_revenue_limit": 100_000,
        # Withholding tax on dividends paid out to the owner — the second half
        # of s.r.o. double taxation (corporate tax + dividend tax). 7 % on
        # the profit of tax periods from 1 January 2025; the 10 % in between
        # applied to 2024's profit only.
        "dividend_tax":        0.07,
        # Minimum tax (§ 46b ZDP, the "daňová licencia" back since 2024): the
        # least a company pays for a year, whatever its profit — a loss year
        # too — by its taxable income: (income up to, tax). A one-flat s.r.o.
        # is in the first band.
        "sro_minimum_tax": ((50_000, 340), (250_000, 960), (500_000, 1_920),
                            (5_000_000, 3_840), (None, 11_520)),
        # Depreciation: a flat is in group 6 (40 years, straight-line), and
        # the depreciation of a let asset counts only up to the rent it
        # earned that year (§ 19 ods. 3 písm. a). The whole price is
        # depreciated here; the land's share (not depreciable) is small for a
        # flat. SRO_DEPRECIATION=0 in .env leaves it out.
        "sro_depreciation_years": 40,
        "source": ("Zákon 595/2003 (ZDP) after the 2026 consolidation package. "
                   "Personal bands 2026 (154.8× / 212.4× / 264× the životné minimum "
                   "of €284.13) from PwC Worldwide Tax Summaries, Forvis Mazars CEE "
                   "tax guide 2026 and Slovak tax advisers' 2026 tables. s.r.o.: 7 % "
                   "dividend tax, the minimum tax and group-6 depreciation from "
                   "podnikajte.sk's 2025–2026 guides and Finančná správa's pages on "
                   "the minimum tax (read 12 Nov 2026). Have an účtovník confirm all "
                   "of it against the act; the rest as entered in May 2026"),
        "checked": "2026-11-16",
    },
}
# The tax year scoring uses. Defaults to the calendar year; set TAX_YEAR in .env
# to model another year (e.g. next year's, once its table is added above).
# 0 = the calendar year: ask tax_year(), never this name.
TAX_YEAR = _env_int("TAX_YEAR", 0)


def tax_year() -> int:
    """The tax year in use now. Worked out on each call: the dashboard and the
    scheduler run for weeks, and one started in December must charge the new
    year's rates from 1 January without a restart."""
    return int(TAX_YEAR) or date.today().year


def tax_rules(year: int | None = None) -> dict:
    """The tax table for `year` (default tax_year()): that year's own, or the
    latest earlier one. Carries "year" (the table used), "requested" and
    "stale" (True when the requested year has no table of its own)."""
    requested = int(year or tax_year())
    known = sorted(TAX_YEAR_RULES)
    usable = [y for y in known if y <= requested] or known[:1]
    used = usable[-1]
    return {**TAX_YEAR_RULES[used], "year": used, "requested": requested,
            "stale": used != requested}


# The current year's figures under their old names, for code that reads one
# directly. The engine itself goes through tax_rules().
_RULES = tax_rules()
PERSONAL_CGT_EXEMPT_YEARS = _RULES["personal_cgt_exempt_years"]
TAX_RATE_PERSONAL_LOW  = _RULES["personal_rate_low"]
TAX_RATE_PERSONAL_HIGH = _RULES["personal_rate_high"]
TAX_THRESHOLD_PERSONAL = _RULES["personal_threshold"]
RENTAL_INCOME_EXEMPTION = _RULES["rental_exemption"]
TAX_RATE_SRO           = _RULES["sro_rate"]
TAX_RATE_SRO_REDUCED       = _RULES["sro_rate_reduced"]
SRO_REDUCED_REVENUE_LIMIT  = _RULES["sro_reduced_revenue_limit"]
DIVIDEND_TAX_RATE      = _RULES["dividend_tax"]
HEALTH_LEVY_PERSONAL   = _RULES["health_levy_personal"]
HEALTH_LEVY_SRO        = 0.00   # company exempt

# Property tax: daň z bytov per m², by municipality — engine/property_tax_sk.py.

# Operating cost estimates.
# HOA = správa + fond opráv. By Act 182/1993 §10 the fond opráv already funds
# the building shell (roof, facade, elevator, risers, renovation), so we do NOT
# also charge a value-based building-maintenance reserve on top (that would
# double-count). Instead OWNER_RESERVE_RATE covers only the owner's in-flat
# capex (appliances, interior fittings, flooring, paint).
HOA_SMALL              = 35     # < 40 m²
HOA_MEDIUM             = 60     # 40–70 m²
HOA_LARGE              = 90     # > 70 m²
HOA_PREMIUM            = 130    # > 120 m²
VACANCY_RATE           = 0.05   # 5% (≈18 days/yr; conservative — BA runs 2–4%)
OWNER_RESERVE_RATE     = 0.05   # 5% of rent — in-flat capex/appliance reserve
# Property management fee if the unit is NOT self-managed (~8–10% of rent in SK,
# plus a ~1-month finder fee). Default 0 = self-managed.
PROPERTY_MGMT_RATE     = 0.00
# One-off buyer acquisition costs as a fraction of price, added to the cash
# invested for an honest cash-on-cash. Slovakia has NO transfer tax; buyer pays
# cadastre (€50–100), legal/contract (€150–400), valuation (€150–300) and any
# mortgage fee → ~1% all-in. Agent commission (~2–5%) is normally seller-paid/
# embedded in the price, so it is not added here by default.
ACQUISITION_COST_RATE  = 0.01

# ── Classification Thresholds ─────────────────────────────────────────────────
# Classes measure how far the asking €/m² sits below the region's median
# (engine/regional_prices — Realitná únia / NBS). They used to be the s.r.o.
# self-funding ratio: GREEN at rent ≥ 115% of all costs including the
# mortgage, YELLOW at ≥ 105%. At 3.8% over 25 years and 80% LTV that needs a
# ~7% gross yield, which no region reaches below ~50% of its median price —
# exactly where the sanity floor (REGIONAL_PRICE_FLOOR_RATIO) zeroes prices as
# data errors. At the median the ratio is 0.60–0.75 everywhere. So GREEN was
# unreachable for any real listing, and YELLOW only reachable at the floor.
# These thresholds sit well clear of it: GREEN is 20–50% below the median.
GREEN_DISCOUNT         = 0.20   # asking €/m² ≥ 20% below the regional median
YELLOW_DISCOUNT        = 0.10   # ≥ 10% below
# A GREEN this close to the floor (≥ 40% below the median) gets a warning: the
# price may be a deposit, an "od €X" starting price, or another listing's.
NEAR_FLOOR_DISCOUNT    = 0.40

# ── Location Scoring ──────────────────────────────────────────────────────────
TRANSIT_WALK_METERS    = 560    # 7 min walk at 80m/min
AMENITY_RADIUS_METERS  = 800
NOISE_LIMIT_DB         = 65
CONSTRUCTION_RADIUS_M  = 300

POINTS_TRANSIT         = 30
POINTS_AMENITIES       = 20
POINTS_CONSTRUCTION    = 20
POINTS_NOISE           = 20
POINTS_ENERGY          = 10

PRIME_THRESHOLD        = 75
SOLID_THRESHOLD        = 45

# ── Location risk data (modules/risk_data.py) ─────────────────────────────────
# Open data, no keys. OpenStreetMap via Overpass for construction sites, noise
# sources, transit and amenities; Nominatim geocodes when there is no Google
# key; SVP's flood-hazard map service for the Q100 flood area.
# Overpass: one or more servers, comma-separated, tried in turn when one is
# busy or refuses (modules/risk_data.fetch_osm). Both are public instances
# listed on the OSM wiki's Overpass page whose terms allow use by apps:
# dresel.systems covers Europe (data a day old, 4 queries at a time),
# Private.coffee the world (it was overpass.kumi.systems before). The main
# server, overpass-api.de, is not among them: it refuses this app (406), and
# its operators ask apps to use another instance.
OVERPASS_URL      = os.getenv("OVERPASS_URL",
                              "https://ovp.dresel.systems/api/interpreter,"
                              "https://overpass.private.coffee/api/interpreter")
NOMINATIM_URL     = os.getenv("NOMINATIM_URL", "https://nominatim.openstreetmap.org/search")
# Nominatim's usage policy asks for a contact address in the request.
NOMINATIM_EMAIL   = os.getenv("NOMINATIM_EMAIL", "")
# Mapy.com (Seznam) REST API: its geocoder knows Czech addresses to the house
# number (RUIAN) and Slovak ones too. A free key from developer.mapy.com.
MAPY_API_KEY      = os.getenv("MAPY_API_KEY", "")
# SVP (Slovenský vodohospodársky podnik) flood hazard maps, cycle II —
# "Hranica záplavy Q100" (the 100-year flood extent). An ArcGIS MapServer
# identify endpoint plus the layer id(s) to test. Override if SVP moves it.
FLOOD_IDENTIFY_URL = os.getenv(
    "FLOOD_IDENTIFY_URL",
    "https://mpt.svp.sk/server/rest/services/MPOMPR_II/Op_Ohrozenie_Q/MapServer/identify",
)
FLOOD_LAYER_IDS   = os.getenv("FLOOD_LAYER_IDS", "24")
# Noise proxy: EU strategic noise maps put ≥65 dB Lden (NOISE_LIMIT_DB) along
# exactly these sources. Within these distances of one, flag the flat.
NOISE_MAJOR_ROAD_M = 150   # motorway / trunk (diaľnica, rýchlostná cesta)
NOISE_PRIMARY_M    = 30    # primary road (cesta I. triedy, city arterial)
NOISE_RAIL_M       = 80    # main-line railway (not sidings, not trams)
NOISE_AIRPORT_M    = 1500  # an airport with an IATA code

# ── Industrial Zones (worker demand premium) ──────────────────────────────────
# Only smaller towns built around a single large employer go here. The big
# cities (Žilina, Nitra, Trnava, Košice, Prešov) were removed: their RENT_PER_M2
# base rates already reflect local industrial demand, so applying the premium on
# top double-counted it.
INDUSTRIAL_ZONES = [
    "voderady", "šurany", "bytča",
    "kysucké nové mesto", "nové mesto nad váhom",
]
INDUSTRIAL_RENT_PREMIUM = 1.12  # 12% above base comps

# ── Description-derived rent premiums ─────────────────────────────────────────
# Features parsed out of the free-text listing description by
# modules/llm_enrichment.parse_description() that materially raise achievable
# rent. Conservative, multiplicative on top of the base €/m² rate, and applied
# only when the description was actually parsed (otherwise neutral). Sources:
# Bencont/Deloitte rent splits showing dedicated parking and furnished units
# rent at a premium across Slovak cities.
PARKING_RENT_PREMIUM    = 1.05   # garage / dedicated parking spot: +5%
FURNISHED_RENT_PREMIUM  = 1.10   # fully furnished: +10%
SEMI_FURNISHED_PREMIUM  = 1.05   # partially furnished: +5%
BALCONY_RENT_PREMIUM    = 1.03   # balcony / loggia / terrace: +3% (common, modest)

# ── Dashboard login ───────────────────────────────────────────────────────────
# Blank = no login (safe only while the port is bound to 127.0.0.1, as
# docker-compose.yml does). Set it in .env before opening the dashboard to a
# network.
DASHBOARD_PASSWORD = os.getenv("DASHBOARD_PASSWORD", "")
# Accounts (dashboard/login.py): set, the login page asks each person for
# their own username and password, and "Create an account" makes one for
# whoever knows this password (the first account is the admin). Remove it
# once everyone has an account: sign-up closes, the accounts keep working,
# and DASHBOARD_PASSWORD is no longer used.
SIGNUP_PASSWORD = os.getenv("SIGNUP_PASSWORD", "")

# ── Telegram alerts (modules/alerts.py) ───────────────────────────────────────
# After each full run the pipeline messages you new deals, price cuts on the
# deals you track, and runs or portals that failed. Both blank = no alerts.
# The token is from @BotFather; the chat id is yours (README "Telegram
# alerts"). Keep the token in .env only: it lets anyone post as your bot.
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID   = os.getenv("TELEGRAM_CHAT_ID", "").strip()
# What counts as a deal worth a message, until you save your own rules in the
# dashboard's ALERTS tab (they replace these): its class, and optionally its
# grade and the least monthly surplus (€, under the recommended structure)
# it must reach. No surplus rule by default: at ordinary financing a flat
# breaks even only about 50 % below the median, where a price is taken for a
# misread — so asking for break-even silenced the alerts altogether.
# ALERT_MIN_SURPLUS=-150 would ask for a flat that costs at most €150 a month.
ALERT_CLASSES = [c.strip().upper() for c in
                 (os.getenv("ALERT_CLASSES") or "GREEN,YELLOW").split(",") if c.strip()]
ALERT_GRADES = [g.strip().upper() for g in (os.getenv("ALERT_GRADES") or "").split(",")
                if g.strip()]
ALERT_MIN_SURPLUS = (float(os.getenv("ALERT_MIN_SURPLUS").strip())
                     if (os.getenv("ALERT_MIN_SURPLUS") or "").strip() else None)
# Also message a run that failed for good, and a portal gone quiet.
ALERT_FAILURES = (os.getenv("ALERT_FAILURES") or "1").strip().lower() in ("1", "true", "yes")
# A weekly digest on Telegram (S14): what is on the dashboard, what came and
# went that week, the portals. Sent with the first daily run on or after
# ALERT_DIGEST_DAY (0 = Monday … 6 = Sunday), once a week. ALERT_DIGEST=0
# turns it off.
ALERT_DIGEST = (os.getenv("ALERT_DIGEST") or "1").strip().lower() in ("1", "true", "yes")
ALERT_DIGEST_DAY = min(max(_env_int("ALERT_DIGEST_DAY", 0), 0), 6)

# ── APIs ──────────────────────────────────────────────────────────────────────
GOOGLE_API_KEY    = os.getenv("GOOGLE_PLACES_API_KEY", "")
# NOTE: there is no CADASTRAL_API_KEY — ÚGKK SR has no public API or keys.
# LV checks scrape kataster.skgeodesy.sk directly via kataster_scraper.py.
# ScraperAPI key — bypasses IP blocks on nehnutelnosti/bazos when running
# from a server/cloud environment. Free tier: https://www.scraperapi.com
SCRAPER_API_KEY   = os.getenv("SCRAPER_API_KEY", "")
# fallback (direct first, ScraperAPI for a site that refuses it), always, off.
SCRAPER_API_MODE  = os.getenv("SCRAPER_API_MODE", "fallback")
# EF2: a market's portals are read at the same time (each keeps its own
# pauses); 0 reads them one after another.
PORTALS_SIDE_BY_SIDE = os.getenv("PORTALS_SIDE_BY_SIDE", "1").strip() != "0"

# Anthropic Claude — optional cloud LLM for listing enrichment (parsing Slovak
# free-text descriptions, normalising blank districts, structured LV analysis).
# NEVER hard-code the key here. It is read from the .env file (gitignored), so
# the secret never lands in the repository. Leave blank to disable — every
# enrichment helper degrades gracefully when no key is set.
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")
# One model per kind of task. Parsing descriptions and normalising addresses
# runs on every new listing and is plain extraction, so it uses the small,
# fast model. The LV read can reject a flat or clear a lien, and runs only on
# flats whose own LV number was entered, so it uses the most capable one.
# Override either in .env. (The old single ANTHROPIC_MODEL setting is no
# longer read: copied from .env.example it pinned every task to one model.)
ANTHROPIC_MODEL_BULK = os.getenv("ANTHROPIC_MODEL_BULK") or "claude-haiku-5-5"
ANTHROPIC_MODEL_LV   = os.getenv("ANTHROPIC_MODEL_LV") or "claude-opus-5-5"
# UX7: a question you ask about one flat on its card, answered from its figures.
ANTHROPIC_MODEL_ASK  = os.getenv("ANTHROPIC_MODEL_ASK") or "claude-opus-5-5"
# EF3: the daily run sends its Claude reads (ads, addresses, title deeds) as one
# Message Batch per step, at half the price, and waits at most this many
# minutes for it; what it hasn't answered by then is asked one by one. The
# dashboard's buttons always ask straight away. ANTHROPIC_BATCH=0: never batch.
ANTHROPIC_BATCH          = os.getenv("ANTHROPIC_BATCH", "1").strip() != "0"
ANTHROPIC_BATCH_WAIT_MIN = _env_float("ANTHROPIC_BATCH_WAIT_MIN", 20)
ANTHROPIC_BATCH_MIN      = _env_int("ANTHROPIC_BATCH_MIN", 2)

# ── Scraper ───────────────────────────────────────────────────────────────────
SCRAPE_DELAY_SEC       = 2.5
# How long a listing's detail-page scrape stays good for. Opening a detail page
# is the most expensive step in a run (one navigation/fetch each), so a listing
# already scraped within this window — and already holding a price and size —
# is skipped and only has its last_seen_at touched. Listings do get price cuts,
# so anything older than this is re-read. Lower it to catch price moves sooner
# at the cost of a slower run.
DETAIL_REFRESH_DAYS    = 7
CADASTRAL_DELAY_SEC    = 1.5
CADASTRAL_BACKOFF_MAX  = 60
# An UNVERIFIED LV check that has something to check with (a portal map pin or
# the flat's LV number) is retried after this many days — portal outages and
# approximate pins shouldn't park a listing for good.
LV_RECHECK_DAYS        = 7
# A PASS says the deed was clean on the day it was read. The daily LV step
# reads a PASS again once it is this old, and weekly for a deal you have in
# OFFER or later (DEAL PIPELINE): an exekúcia entered since then must not hide
# behind an old tick. The card shows the date of the check. 0 never re-reads.
LV_PASS_RECHECK_DAYS      = _env_int("LV_PASS_RECHECK_DAYS", 30)
LV_PASS_RECHECK_DEAL_DAYS = _env_int("LV_PASS_RECHECK_DEAL_DAYS", 7)
# Title-deed texts name owners, their addresses and their creditors. The daily
# housekeeping deletes the cadastre's cached LV texts fetched longer ago than
# this, and the LV texts of listings off the market that long (a deal you
# still track keeps its own). Each listing keeps its verdict and the reason.
# 0 keeps them for ever.
LV_TEXT_RETENTION_DAYS = _env_int("LV_TEXT_RETENTION_DAYS", 180)

# ── LV screening ──────────────────────────────────────────────────────────────
# The encumbrances the LV debt filter rejects on (záložné právo, exekúcia,
# konkurz, súdny spor, vecné bremeno, predkupné právo, zabezpečovacie prevodné
# právo) and how each is matched live in modules/lv_screen.py.
#
# A lien is ordinary housing finance — and doesn't reject — only when ITS OWN
# creditor is one of these. Any creditor whose name contains "banka"/"bank" or
# "sporiteľňa" already counts (Slovak law reserves "banka" for licensed banks);
# this list adds names and abbreviations that don't. ŠFRB (the state housing
# fund) lends against flats the way a bank does.
LV_BANK_NAMES = [
    "vúb", "čsob", "unicredit", "oberbank", "mbank", "365.bank",
    "štátny fond rozvoja bývania", "šfrb",
    # Abbreviations banks are entered under: Slovenská sporiteľňa, Prvá
    # stavebná sporiteľňa (since 2021 "PSS, a. s."), Slovenská záručná a
    # rozvojová banka.
    "slsp", "pss", "szrb",
]

# Easements and pre-emption rights come in two tiers (modules/lv_screen):
#   hard stop — a lifetime right to use or live in the flat, a pre-emption
#               right of a person or company, an easement of unknown kind;
#   soft flag — a utility or access easement (lines, pipes, right of way), a
#               pre-emption right of the state or a municipality (its waiver
#               is needed). Shown on the card, not rejected.
# Set LV_SOFT_FLAGS_REJECT=1 in .env to reject the soft ones too, as every
# vecné bremeno and predkupné právo used to be. A judgement call for you or
# your lawyer.
LV_SOFT_FLAGS_REJECT = os.getenv("LV_SOFT_FLAGS_REJECT", "0").strip().lower() in ("1", "true", "yes")

# ── Rent Comps: €/m²/month by district (2026 baseline) ───────────────────────
# Sources (updated April–May 2026):
#   - Deloitte Rent Index Q4 2025 (via SME/Pravda) — city-level + BA districts
#   - Bencont Group Q1 2026 — Bratislava 17.26 €/m²/mo incl. energies
#   - Pravda Realitný report Feb 2026 — BA city-parts breakdown
#   - Government ASPNB 2026 — regulated rent ceilings per kraj (lower bound check)
#   - trh.sk + nehnutelnosti.sk inzertné štatistiky
#
# Values represent BARE rent (without energies) — what the landlord actually
# receives as income. Lower bound of published ranges to stay conservative for
# cashflow analysis. With-energies figures run ~3–5 €/m²/mo higher.
#
# engine/financial.py uses fuzzy substring matching so partial names resolve:
# "Bratislava - Rača" → "bratislava iv", "okres Žilina" → "žilina" etc.
RENT_PER_M2 = {
    # Bratislava — city-only fallback (used when no district number is known)
    "bratislava":           12.5,   # weighted average across BA I–V
    # Bratislava — administrative districts (override city-only above via exact match)
    "bratislava i":         14.5,   # Staré Mesto
    "bratislava ii":        12.0,   # Ružinov, Vrakuňa, Podunajské Biskupice
    "bratislava iii":       12.0,   # Nové Mesto, Rača, Vajnory
    "bratislava iv":        11.0,   # Karlova Ves, Dúbravka, Devínska, Lamač
    "bratislava v":         11.5,   # Petržalka, Rusovce, Jarovce, Čunovo
    # Bratislava — city parts / suburbs (Q2 2026 lower-bound rates)
    "staré mesto":          14.5,   # BA I — 15–19 €/m² range
    "ružinov":              13.5,   # BA II — 14–17 €/m² range
    "vrakuňa":              10.0,   # BA II — 10–12 €/m² range
    "podunajské":           10.0,   # BA II — 10–12 €/m² range
    "vajnory":              10.0,   # BA III
    "nové mesto":           13.0,   # BA III — 13–16 €/m² range
    "rača":                 11.0,   # BA III — 11–13 €/m² range
    "dúbravka":             11.5,   # BA IV — 11–14 €/m² range
    "karlova ves":          12.0,   # BA IV — 12–14 €/m² range
    "lamač":                10.5,   # BA IV
    "záhorská":             10.0,   # BA IV
    "devínska":             10.0,   # BA IV — 10–12 €/m² range
    "petržalka":            12.0,   # BA V — 12–15 €/m² range
    "rusovce":              10.0,   # BA V
    "jarovce":              10.0,   # BA V
    "čunovo":                9.5,   # BA V
    # Bratislava-okolie (suburbs)
    "senec":                 9.5,   # Top-10 growth city
    "pezinok":               9.5,   # Top-10 growth city
    "malacky":               7.5,
    "stupava":               8.5,
    "modra":                 8.0,
    # Trnava region — Q2 2026: 9–11 €/m²
    "trnava":               10.0,
    "dunajská streda":       7.5,
    "galanta":               7.0,
    "hlohovec":              7.0,
    "piešťany":              8.0,
    "senica":                6.5,
    "skalica":               6.5,
    # Trenčín region — Q2 2026: 7–9 €/m²
    "trenčín":               8.0,
    "bánovce":               6.0,
    "ilava":                 6.2,
    "myjava":                5.8,
    "nové mesto nad váhom":  6.8,
    "partizánske":           6.0,
    "považská bystrica":     6.8,
    "púchov":                6.8,
    # Nitra region — Q2 2026: 8–10 €/m², Jaguar Land Rover demand
    "nitra":                 8.5,
    "komárno":               6.5,
    "levice":                6.2,
    "nové zámky":            6.5,
    "šaľa":                  6.5,
    "topoľčany":             6.0,
    "zlaté moravce":         6.0,
    "vráble":                5.8,
    # Žilina region — Q2 2026: 9–12 €/m², strongest yield-per-cost in SR
    "žilina":               10.0,
    "bytča":                 7.0,
    "čadca":                 6.5,
    "kysucké nové mesto":    7.0,
    "liptovský mikuláš":     8.0,   # Top-10 growth city
    "námestovo":             6.0,
    "ružomberok":            7.0,
    "turčianske teplice":    6.0,
    "tvrdošín":              6.0,
    # Banská Bystrica region — Q2 2026: 8–10 €/m²
    "banská bystrica":       8.5,
    "brezno":                6.0,
    "detva":                 5.5,
    "lučenec":               6.0,
    "revúca":                5.5,
    "rimavská sobota":       5.5,
    "veľký krtíš":           5.5,
    "zvolen":                7.0,
    "žiar nad hronom":       6.5,
    "zvolenská":             6.2,
    # Prešov region — Q2 2026: 8–10 €/m², +12% YoY rent growth (highest in SR)
    "prešov":                8.5,
    "bardejov":              6.0,
    "humenné":               6.0,
    "kežmarok":              6.5,
    "levoča":                6.0,
    "medzilaborce":          5.0,
    "poprad":                9.5,   # Top-10 growth city, Tatry Airbnb premium
    "sabinov":               6.0,
    "snina":                 5.5,
    "stará ľubovňa":         6.0,
    "stropkov":              5.5,
    "vranov nad topľou":     6.0,
    # Košice — Q2 2026: 10–13 €/m² (#2 market after BA, +7% YoY)
    "košice":               10.5,
    # Košice — mestské obvody (data: Košice I 13.5–15, II 12–13, III 10.5–11.8, IV 11.5–12.8)
    "košice i":             13.5,   # Staré Mesto, Sever
    "košice ii":            12.0,   # Terasa, Juh, Západ
    "košice iii":           10.5,   # Dargovských hrdinov, Nad Jazerom
    "košice iv":            11.5,   # Vyšné Opátske, Barca
    "košice-okolie":         7.5,
    "gelnica":               5.5,
    "michalovce":            6.5,
    "rožňava":               6.0,
    "sobrance":              5.2,
    "spišská nová ves":      6.5,
    "trebišov":              5.8,
    # Martin area
    "martin":                7.5,
    "turčianske":            6.5,
    # Default — smaller towns not listed above
    "default":               6.5,
}

# ── Live rent comps (engine/rent_comps.py) ────────────────────────────────────
# The table above is a published-report baseline. scraper/rentals.py reads real
# "prenájom" listings and engine/rent_comps.py turns them into a live €/m² per
# RENT_PER_M2 key, which then replaces the baseline for that key.
#
# Asking rents run above what a flat actually lets for; this haircut brings a
# live median back towards achieved rent (and towards the table's conservative
# lower-bound convention).
RENT_COMP_ASKING_HAIRCUT = 0.95
# A district needs this many rentals before its live figure is used at all...
RENT_COMP_MIN_SAMPLE     = 5
# ...and even then it is blended with the baseline, which counts as this many
# comps: rate = (n·live + k·baseline) / (n + k). Five rentals move the rate a
# third of the way; forty move it 80%.
RENT_COMP_PRIOR_WEIGHT   = 10
# Rentals not seen for this long drop out of the comps.
RENT_COMP_MAX_AGE_DAYS   = 60
# Plausible long-term monthly rent for a flat. Outside it is a sale price, a
# per-night rate or a typo.
RENT_MIN_EUR             = 150
RENT_MAX_EUR             = 6_000

# ── s.r.o. costs and financing ────────────────────────────────────────────────
SRO_SETUP_COST = 2_500  # Notary + registry + first year accounting
# What the company costs every year it exists, whatever the flat earns:
# bookkeeping and the annual accounts/tax return, the registered office, the
# business bank account. Charged to the s.r.o. scenario each month and
# deductible from its taxable profit. An estimate — use your účtovník's quote
# (a one-flat s.r.o. typically runs €50–100/month), and add any minimum tax
# the company owes for the year.
SRO_ANNUAL_RUNNING_COST = _env_float("SRO_ANNUAL_RUNNING_COST", 1200)
# A company borrows on commercial terms, not a hypotéka: banks usually price
# an s.r.o.'s property loan above the retail mortgage rate and lend a lower
# share of the price. The s.r.o. scenario uses the personal rate + this
# premium, and at most this LTV. Estimates — replace both with a bank's quote.
SRO_RATE_PREMIUM_PP = _env_float("SRO_RATE_PREMIUM_PP", 0.01)
SRO_LTV_RATIO       = _env_float("SRO_LTV_RATIO", 0.70)
# Whether the company depreciates the flat (the tax table's
# sro_depreciation_years). On by default: a company that lets a flat does.
SRO_DEPRECIATION = (os.getenv("SRO_DEPRECIATION") or "1").strip().lower() in ("1", "true", "yes")

# ── Cash-flow flag ────────────────────────────────────────────────────────────
# The class (GREEN / YELLOW / WHITE) is price against the regional median, not
# income: at the median the rent covers only 60–75% of all costs, so most
# GREEN flats still cost money every month. A listing whose monthly surplus is
# below this (€/mo, after the mortgage and tax) is flagged as cash-flow
# negative next to its class, and the "cash-flow positive only" filter hides it.
CASHFLOW_MIN_SURPLUS = _env_float("CASHFLOW_MIN_SURPLUS", 0)

# ── Scraper sale-price floor ──────────────────────────────────────────────────
# A € figure on a listing page below this is a deposit, a fee or a monthly
# rent, never the flat's price, and the scrapers ignore it. Only a backstop:
# the real per-region check is the regional floor (engine/regional_prices,
# REGIONAL_PRICE_FLOOR_RATIO × the region's median €/m²), which the cleanup
# pass applies after every scrape. €30,000 used to be hard-coded here, which
# dropped genuine small flats in eastern and southern towns before that check
# ever saw them.
SALE_PRICE_MIN_EUR = int(_env_float("SALE_PRICE_MIN_EUR", 15000))

# ── Markets and currency ──────────────────────────────────────────────────────
# Slovakia ("sk") and Czechia ("cz") run side by side; every figure above that
# is Slovak-specific is gathered, with Czechia's counterpart, in markets.py.
# Czech listings keep their CZK prices. For ranking and the "All markets"
# view they are converted to EUR with this one rate — the ČNB fixing for the
# date below. These are only the fallback: modules/fx_rate fetches the ČNB
# rate before each scheduled run (and hourly from the dashboard), saves it to
# data/fx_rate.json and uses it, and the dashboard warns when the rate in use
# is more than a week old. Setting CZK_PER_EUR in .env pins the rate by hand
# (nothing is fetched); set FX_RATE_DATE with it.
CZK_PER_EUR    = _env_float("CZK_PER_EUR", 24.290)
FX_RATE_DATE   = os.getenv("FX_RATE_DATE", "2026-11-05")
FX_RATE_SOURCE = os.getenv("FX_RATE_SOURCE", "ČNB kurzy devizového trhu")

# ── Paths ─────────────────────────────────────────────────────────────────────
# Anchored to this folder, not the working directory: started from anywhere
# else (`python sovereign_final/scheduler.py`, a shortcut, a scheduled task),
# a relative "data/sovereign.db" quietly created a second, empty database
# there instead of opening the real one.
BASE_DIR       = os.path.dirname(os.path.abspath(__file__))
DATA_DIR       = os.path.join(BASE_DIR, "data")
SQLITE_PATH    = os.path.join(DATA_DIR, "sovereign.db")
LOGS_DIR       = os.path.join(BASE_DIR, "logs")
# Daily database copies and data exports (modules/backup). In Docker this is
# a folder on the host (docker-compose.yml), outside the sovereign_data volume.
BACKUP_DIR     = os.path.join(BASE_DIR, "backups")
# Database copies and data exports kept (modules/backup.keep_days): the newest
# DAILY days, then the newest of each of the last WEEKLY weeks and MONTHLY
# months. An older .env's BACKUP_KEEP still sets the daily count; it also caps
# the copies saved before a restore.
BACKUP_KEEP         = _env_int("BACKUP_KEEP", 14)
BACKUP_KEEP_DAILY   = _env_int("BACKUP_KEEP_DAILY", _env_int("BACKUP_KEEP", 7))
BACKUP_KEEP_WEEKLY  = _env_int("BACKUP_KEEP_WEEKLY", 4)
BACKUP_KEEP_MONTHLY = _env_int("BACKUP_KEEP_MONTHLY", 6)
