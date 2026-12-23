"""
dashboard/sidebar.py — the sidebar: each market's last pipeline run, the job
a button started, ▶ RUN EVERYTHING and one button per pipeline step — grouped
under DAILY RUN (the steps the 06:00 run makes, in its order), REPAIR DATA
and DIAGNOSTICS — the filters, and the scoring settings in force.
"""

from types import SimpleNamespace

import streamlit as st

import markets

from dashboard import access
from dashboard.fmt import _SHOW, esc


@st.cache_data(ttl=3600, show_spinner=False)
def _fx_refresh_if_due() -> bool:
    # The ČNB EUR/CZK rate (modules/fx_rate) when the saved one is over 6 h
    # old — at most once an hour across reruns, with a short timeout so a
    # slow bank site can't hold the page.
    from modules import fx_rate
    try:
        return fx_rate.refresh_if_due(timeout=5)
    except Exception:
        return False


_FLAG = {"sk": "🇸🇰", "cz": "🇨🇿"}


def portal_label(market: str, name: str) -> str:
    """A portal's sidebar button: its full name with its country's flag
    ("🇸🇰 Bazos.sk", "🇨🇿 Bazos.cz")."""
    return f"{_FLAG.get(market, market.upper())} {name}"


STRUCTURES = {"Recommended": "best", "Personal": "personal", "s.r.o.": "sro"}


def _situation_panel(busy: bool, member: bool = False) -> bool:
    """YOUR SITUATION: the model inputs that are yours (modules/settings),
    typed here instead of in .env. True when a change was saved — the stored
    scores are then stale and the page re-scores. Everyone's scores use
    them, so with accounts only the admin changes them (dashboard/access.py)."""
    from modules import settings
    now = settings.current()
    typed = {}
    with st.expander("YOUR SITUATION", icon=":material/person:", expanded=False):
        st.markdown('<div class="muted">Your own figures, used by every score. Saved to '
                    'data/settings.json; they outrank .env.</div>', unsafe_allow_html=True)
        if member:
            st.caption("The admin's figures: every score, yours included, uses them. "
                       "Only the admin changes them.")
        shown_cz = False
        for f in settings.FIELDS:
            if f.market == "cz" and not shown_cz:
                st.markdown('<div class="muted" style="margin-top:8px">🇨🇿 Czechia</div>',
                            unsafe_allow_html=True)
                shown_cz = True
            v = now[f.key]
            if f.kind == "pct":
                typed[f.key] = st.number_input(
                    f.label, min_value=f.low * 100, max_value=f.high * 100,
                    value=float(round(v * 100, 3)), step=0.05, format="%.2f", help=f.help, disabled=member) / 100
                market = {"MORTGAGE_RATE_PA": "sk", "CZ_MORTGAGE_RATE_PA": "cz"}.get(f.key)
                if market:
                    from modules import market_rates
                    st.caption(market_rates.describe(market))
            elif f.kind == "money":
                typed[f.key] = float(st.number_input(
                    f.label, min_value=int(f.low), max_value=int(f.high),
                    value=int(round(v)), step=1000, help=f.help, disabled=member))
            else:
                typed[f.key] = int(st.number_input(
                    f.label, min_value=int(f.low), max_value=int(f.high),
                    value=int(v), step=1, help=f.help, disabled=member))
        if st.button("SAVE AND RE-SCORE", icon=":material/save:", width="stretch",
                     disabled=busy or member,
                     help="Saves what changed and re-scores every listing with it "
                          "(the same job as ♻️ RESCORE ALL)."):
            from dashboard import access
            if access.refuse():
                return False
            changed = {k: v for k, v in typed.items() if abs(float(v) - float(now[k])) > 1e-9}
            if not changed:
                st.caption("Nothing changed.")
                return False
            settings.save(changed)
            st.caption("Saved: " + ", ".join(changed) + ". Re-scoring…")
            return True
    return False


LANG_NAMES = {"auto": "By the flat's country", "en": "English on every card"}
THEME_NAMES = {"dark": "Dark", "light": "Light", "auto": "Like this device"}


def _display_panel() -> None:
    """DISPLAY: the cards' language (D7) and the theme (D14), kept in the
    database (dashboard/prefs.py)."""
    from dashboard import prefs
    with st.expander("DISPLAY", icon=":material/tune:", expanded=False):
        prefs.get("card_lang")
        st.radio("Card language", tuple(LANG_NAMES), key="card_lang",
                 format_func=LANG_NAMES.get, on_change=prefs.save, args=("card_lang",),
                 help="By the flat's country: a Czech flat's card in Czech, a Slovak one's "
                      "in English. The listing's own text stays as written, and amounts "
                      "stay in the flat's currency.")
        prefs.get("theme")
        st.radio("Theme", tuple(THEME_NAMES), key="theme", horizontal=True,
                 format_func=THEME_NAMES.get, on_change=prefs.save, args=("theme",),
                 help="Light is easier to read in daylight and on a projector. "
                      "Like this device follows your phone's or computer's setting. "
                      "The page reloads once to switch.")


def render() -> SimpleNamespace:
    """Draw the sidebar: the pipeline status and buttons, the filters and
    the scoring settings. Returns what the rest of the page reads from it:
    the buttons clicked on this run and the filter values."""
    # ── Pipeline status ───────────────────────────────────────────────────────────
    # The scheduler's last run (modules/pipeline_state), and the job a sidebar
    # button started (modules/jobs). Buttons run their step in the background, so
    # the page stays usable and the result stays on screen until the next one.
    from modules import jobs
    from modules.pipeline_state import read_status as _read_run_status, summarize as _summarize_run
    from database import get_pipeline_lock
    import scheduler as _scheduler

    _lock_now = get_pipeline_lock()
    _run_status = _read_run_status()
    _run_level, _run_text = _summarize_run(_run_status, _lock_now)
    from modules.pipeline_state import overdue as _overdue
    _run_overdue = _overdue(_run_status)
    # Every other market with portals (or a run on record) gets its own line.
    _OTHER_RUNS = {}
    for _m in markets.MARKET_CODES:
        if _m == "sk":
            continue
        _st_m = _read_run_status(_m)
        if _scheduler.SCRAPERS.get(_m) or _st_m:
            _OTHER_RUNS[_m] = _summarize_run(_st_m, _lock_now)
    _RUN_ICON = {"ok": "✅", "running": "⏳", "warning": "⚠️", "error": "❌", "none": "ℹ️"}

    # Decorated on every run, as it was at the top of app.py: run_every
    # follows whether a job is running now.
    @st.fragment(run_every=2 if jobs.running() else None)
    def _job_panel():
        job = jobs.current()
        if job is None:
            return
        if job.running:
            st.session_state["_job_watch"] = job.id
            st.progress(job.progress or 0.0,
                        text=f"⏳ {job.label} · {job.elapsed()}" + (f" · {job.note}" if job.note else ""))
            return
        _SHOW.get(job.level, st.info)(job.message)
        if st.session_state.get("_job_watch") == job.id:
            # This page watched the job run: redraw all of it on the new data,
            # and toast the result for a page scrolled away from the sidebar.
            del st.session_state["_job_watch"]
            st.session_state["_job_toast"] = job.message
            st.rerun()
        if "_job_toast" in st.session_state:
            st.toast(st.session_state.pop("_job_toast"), duration="long")

    # ── Sidebar ───────────────────────────────────────────────────────────────────
    with st.sidebar:
        st.markdown('<div class="wordmark">MFC PROPERTY</div>', unsafe_allow_html=True)
        st.markdown('<div class="sub">Investor Dashboard · Slovakia · Czechia 2026</div>',
                    unsafe_allow_html=True)
        st.markdown("---")

        st.markdown("#### PIPELINE")
        # One status line per market: Slovakia's as it always read (tagged only
        # when another market has a line of its own), then the others'.
        st.caption(_RUN_ICON[_run_level] + " " + _run_text
                   + (" · SK" if _OTHER_RUNS else ""))
        for _m, (_lvl, _txt) in _OTHER_RUNS.items():
            st.caption(f"{_RUN_ICON[_lvl]} {_m.upper()} · {_txt}")
        _job_panel()
        _busy = jobs.running()
        # A member (accounts, dashboard/access.py) sees the steps but can't
        # start them: they spend paid API credits. actions.dispatch checks again.
        _member = access.member()
        _off = _busy or _member
        if _member:
            st.caption("Running these steps is the admin's: they spend paid API credits. "
                       "The 06:00 run keeps the deals up to date.")
        do_all   = st.button("RUN EVERYTHING", icon=":material/play_arrow:", type="primary", width="stretch", disabled=_off,
                             help="Every step under DAILY RUN, in order: each market's portals, "
                                  "missing details, rent comps, LV check, scoring, location, "
                                  "risk, portal copies — what the 06:00 scheduler runs. Takes "
                                  "a while (up to an hour); the page stays usable.")

        # The steps the daily run makes, one button each, in its order.
        with st.expander("DAILY RUN — step by step", icon=":material/event:", expanded=False):
            st.markdown('<div class="muted">Portals</div>', unsafe_allow_html=True)
            # One full-width button per portal, named in full with its country:
            # three abbreviations in a row were cut off ("NEH…"), and the Slovak
            # and Czech Bazoš looked the same.
            _sk_clicks = {_module: st.button(portal_label("sk", _name), key=f"sk_{_module}",
                                             width="stretch", disabled=_off)
                          for _name, _module in _scheduler.SCRAPERS["sk"]}
            do_nehnut  = _sk_clicks.get("scraper.nehnutelnosti", False)
            do_bazos   = _sk_clicks.get("scraper.bazos", False)
            do_topreal = _sk_clicks.get("scraper.topreality", False)
            # Czech portals (scheduler.SCRAPERS["cz"]), one button each.
            _cz_clicks = []
            _cz_portals = _scheduler.SCRAPERS.get("cz") or ()
            for _name, _module in _cz_portals:
                _label = portal_label("cz", _name)
                _cz_clicks.append((st.button(_label, key=f"cz_{_module}", width="stretch",
                                             disabled=_off), _label, _name, _module))
            st.markdown('<div class="muted">Then</div>', unsafe_allow_html=True)
            do_fill  = st.button("FILL MISSING DETAILS", icon=":material/search:", width="stretch", disabled=_off,
                                 help="Re-read nehnutelnosti listings saved without a price, "
                                      "size or district (one with no price or size can't be "
                                      "scored), retire the ones taken down, then score what "
                                      "it filled in. Bazos / Topreality listings aren't re-read.")
            do_rent  = st.button("RENT COMPS", icon=":material/apartment:", width="stretch", disabled=_off,
                                 help="Scrape Slovak (prenájom) and Czech (pronájem) rentals, "
                                      "rebuild the live rents per district / town and re-score "
                                      "the listings whose rate moved — and the Czech ones that "
                                      "waited for a rent figure.")
            do_lv    = st.button("LV DEBT FILTER", icon=":material/lock:", width="stretch", disabled=_off)
            do_addr  = st.button("NORMALIZE ADDRESSES", icon=":material/map:", width="stretch", disabled=_off,
                                 help="Run Claude on listings with a blank district to "
                                      "resolve city/district from the raw address, so rent "
                                      "stops defaulting to €6.50/m². Needs ANTHROPIC_API_KEY. "
                                      "Re-score afterwards to apply.")
            do_desc  = st.button("PARSE DESCRIPTIONS", icon=":material/description:", width="stretch", disabled=_off,
                                 help="Run Claude on un-parsed listing descriptions to "
                                      "extract parking / furnished / condition. Needs "
                                      "ANTHROPIC_API_KEY. Re-score afterwards to apply the "
                                      "parking & furnished rent premiums.")
            do_cf    = st.button("CASHFLOW SCORE", icon=":material/payments:", width="stretch", disabled=_off)
            do_loc   = st.button("LOCATION IQ", icon=":material/location_on:",    width="stretch", disabled=_off,
                                 help="Geocode + transit/amenities + real noise/flood/"
                                      "construction flags. Google when GOOGLE_PLACES_API_KEY "
                                      "is set, OpenStreetMap otherwise.")
            do_risk  = st.button("RISK BACKFILL", icon=":material/flood:", width="stretch", disabled=_off,
                                 help="Give listings located before the real risk data "
                                      "existed their noise / flood / construction answers.")
            do_dupes = st.button("MERGE PORTAL COPIES", icon=":material/merge:", width="stretch", disabled=_off,
                                 help="Group the same flat listed on several portals.")

        # Redoing work the daily run already did, after a rule or a table changed.
        with st.expander("REPAIR DATA", icon=":material/build:", expanded=False):
            do_rescore = st.button("RESCORE ALL", icon=":material/refresh:",  width="stretch", disabled=_off,
                                   help="Clear all cashflow scores and re-run scoring from "
                                        "scratch. Use after updating rent/tax assumptions.")
            do_reparse = st.button("RE-PARSE (new fields)", icon=":material/description:", width="stretch", disabled=_off,
                                   help="Re-run description parsing on listings parsed before "
                                        "floor / elevator / cellar / terrace were kept. Needs "
                                        "ANTHROPIC_API_KEY.")
            do_tax   = st.button("UPDATE TAX RATES", icon=":material/account_balance:", width="stretch", disabled=_off,
                                 help="Read each Slovak town's flat property-tax rate (daň z "
                                      "bytov) from its own site, apply the new ones, hold "
                                      "anything doubtful for review in the TAX RATES tab, and "
                                      "re-score the listings whose tax moved. Once a year is "
                                      "enough (most ordinances take effect on 1 January).")
            do_stale = st.button("CLEAN STALE (21d)", icon=":material/cleaning_services:", width="stretch", disabled=_off,
                                 help="Retire listings not seen for 21 days — but not those "
                                      "of a portal that has returned nothing on its last runs.")

        with st.expander("DIAGNOSTICS", icon=":material/monitor_heart:", expanded=False):
            do_test  = st.button("TEST SITES", icon=":material/link:",      width="stretch", disabled=_member,
                                 help="robots.txt and HTTP status of each Slovak portal.")
            do_test_cz = (st.button("TEST CZ SITES", icon=":material/link:", width="stretch", disabled=_member,
                                    help="robots.txt and HTTP status of each Czech portal — "
                                         "the ones read and the ones left out.")
                          if _cz_portals or _scheduler.BLOCKED.get("cz") else False)
            do_test_tg = st.button("TEST TELEGRAM", icon=":material/send:", width="stretch", disabled=_member,
                                   help="Send a test message to your Telegram chat "
                                        "(TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in .env).")

        # Your own figures; a change re-scores like ♻️ RESCORE ALL.
        do_rescore = _situation_panel(_busy, _member) or do_rescore

        st.markdown("---")
        st.markdown("#### FILTERS")
        # The portals, plus any other source in the database — 'sample' for the
        # rows seed_market_data.py writes. A fixed list hid those rows behind a
        # filter that had no option to show them.
        from database import get_active_sources
        from dashboard import filters as _fl
        _portals = (["nehnutelnosti", "bazos", "topreality"]
                    + [mod.split(".", 1)[1] for _, mod in _cz_portals])
        _source_opts = _portals + [s for s in get_active_sources() if s not in _portals]
        # UX1: the filters as you left them (kept in the database), and saved searches.
        _fl.init(_source_opts, list(STRUCTURES))
        _remember = dict(on_change=_fl.save_last)
        with st.expander("Saved searches", icon=":material/bookmark:"):
            _names = _fl.saved_names()
            if st.session_state.get("fl_saved_pick") not in _names:
                st.session_state["fl_saved_pick"] = None
            st.selectbox("Saved search", _names, key="fl_saved_pick", index=None,
                         placeholder="None saved yet" if not _names else "Pick one",
                         label_visibility="collapsed")
            _none = not st.session_state.get("fl_saved_pick")
            _a, _b, _c = st.columns(3)
            _a.button("Apply", key="fl_apply", on_click=_fl.apply_saved,
                      args=(_source_opts, list(STRUCTURES)), disabled=_none, width="stretch")
            _b.button("Alert rule", key="fl_rule", on_click=_fl.alert_rule_from_saved,
                      disabled=_none or _member, width="stretch",
                      help=access.help_for(
                          "Adds a rule to WORKFLOW → ALERTS from this search: its classes "
                          "(GREEN, YELLOW), district, size, price and cash-flow filter."))
            _c.button("Delete", key="fl_delete", on_click=_fl.delete_saved,
                      disabled=_none, width="stretch")
            st.text_input("Save these filters as", key="fl_save_name", max_chars=60,
                          placeholder="e.g. Bratislava 2-room ≤ €200k")
            st.button("Save", key="fl_save", on_click=_fl.save_as, width="stretch")
        max_price  = st.slider("Max Price €", *_fl.PRICE_RANGE, step=_fl.PRICE_STEP,
                               key="fl_max_price", **_remember)
        min_size   = st.slider("Min Size m²", *_fl.SIZE_RANGE, step=_fl.SIZE_STEP,
                               key="fl_min_size", **_remember)
        classes    = st.multiselect("Classification", _fl.CLASSES, key="fl_classes", **_remember)
        sources    = st.multiselect("Source", _source_opts, key="fl_sources", **_remember)
        district_q = st.text_input(
            "District contains", key="fl_district", **_remember,
            placeholder="e.g. Bratislava, Petržalka, Košice",
            help="Case-insensitive substring match. Leave blank to show all.",
        )
        cond_filter = st.multiselect(
            "Condition", _fl.CONDITIONS, key="fl_cond", **_remember,
            help="Renovation state parsed from the description. "
                 "Empty = show all (including unparsed/unknown).",
        )
        req_parking = st.toggle(
            "🅿️ Parking only", key="fl_parking", **_remember,
            help="Show only listings with a garage or parking spot "
                 "(parsed from the description).",
        )
        req_furnished = st.toggle(
            "🛋️ Furnished only", key="fl_furnished", **_remember,
            help="Show only fully or semi-furnished listings.",
        )
        req_elevator = st.toggle(
            "🛗 Elevator only", key="fl_elevator", **_remember,
            help="Show only listings whose description mentions an elevator.",
        )
        drops_only = st.toggle(
            "🔻 Price cuts only", key="fl_drops", **_remember,
            help="Show only listings whose asking price has been cut.",
        )
        cf_positive_only = st.toggle(
            "💶 Cash-flow positive only", key="fl_cf", **_remember,
            help="Show only scored listings whose monthly surplus (after the mortgage "
                 "and tax, for the structure shown) clears CASHFLOW_MIN_SURPLUS. "
                 "GREEN and YELLOW are price vs the market, not income: most "
                 "of them cost money every month.",
        )
        hide_dev   = st.toggle(
            "Hide dev projects", key="fl_hide_dev", **_remember,
            help='Dev-project listings (novostavba/developersky-projekt/etc.) quote "od €X" '
                 'starting prices for the cheapest unit and distort cashflow scoring.',
        )
        hide_dups  = st.toggle(
            "Hide portal copies", key="fl_hide_dups", **_remember,
            help="Show the same flat once even when it is listed on several portals "
                 "(the copy with a verified LV is kept, else the cheapest; the others "
                 "are linked from its card). It picks among the copies the other "
                 "filters let through, so a flat stays while any copy matches them.",
        )
        structure  = STRUCTURES[st.radio(
            "Figures shown", list(STRUCTURES), horizontal=True, key="structure", **_remember,
            help="Which ownership structure's surplus, costs, IRR and stress test the "
                 "page shows. Recommended: for each flat, the structure the engine "
                 "recommends for it (personal for most). The cash-flow flag, the "
                 "cash-flow filter and the Telegram alerts follow the same choice.")]
        show_demo  = st.toggle("Demo data (no DB)",   value=False)

        from engine.financial import default_ltv as _default_ltv
        from config import LTV_RATIO as _LTV, PROPERTIES_OWNED as _OWNED, tax_rules as _tax_rules
        st.markdown(
            f'<div class="muted">Scoring LTV {_default_ltv()*100:.0f}% · '
            f'PROPERTIES_OWNED={_OWNED}'
            f'{" (3rd+ property → 70% cap)" if _default_ltv() < _LTV else ""}</div>',
            unsafe_allow_html=True)
        _tr = _tax_rules()
        st.markdown(f'<div class="muted">Tax rules {_tr["year"]} · checked '
                    f'{esc(_tr["checked"])}</div>', unsafe_allow_html=True)
        if _tr["stale"]:
            st.warning(f"No tax table for {_tr['requested']} yet — scoring uses the "
                       f"{_tr['year']} rules. Add {_tr['requested']} to TAX_YEAR_RULES "
                       f"in config.py.")
        # Each other market's financing and tax table, the same way.
        for _m in markets.MARKET_CODES:
            if _m == "sk":
                continue
            _p = markets.get(_m)
            try:
                _trm = markets.tax_rules(market=_m)
            except LookupError:
                continue
            _reg = _p.lending_rules.get("regulator", "")
            st.markdown(f'<div class="muted">{_m.upper()} · scoring LTV '
                        f'{_default_ltv(market=_m)*100:.0f}% ({esc(_reg)} investment mortgage) · '
                        f'rate {_p.mortgage_rate_pa*100:.2f}% · tax rules {_trm["year"]} · '
                        f'checked {esc(_trm["checked"])}</div>', unsafe_allow_html=True)
            if _trm["stale"]:
                st.warning(f"No {_p.name} tax table for {_trm['requested']} yet — scoring uses "
                           f"the {_trm['year']} rules. Add {_trm['requested']} to "
                           f"{_m.upper()}_TAX_YEAR_RULES in markets.py.")
        # The EUR/CZK rate the combined ranking converts with (modules/fx_rate):
        # fetched from the ČNB when the saved one is over 6 h old, at most hourly.
        # It is shown, and its age warned about, where Czech listings are.
        _fx_refresh_if_due()

        _display_panel()

        st.markdown("---")
        st.markdown('<div class="muted">Private use. Verify all data.<br>Notárska úschova always.</div>', unsafe_allow_html=True)

    return SimpleNamespace(
        other_runs=_OTHER_RUNS,
        busy=_busy,
        cz_clicks=_cz_clicks,
        run_level=_run_level,
        run_overdue=_run_overdue,
        run_text=_run_text,
        cf_positive_only=cf_positive_only,
        classes=classes,
        cond_filter=cond_filter,
        district_q=district_q,
        do_addr=do_addr,
        do_all=do_all,
        do_bazos=do_bazos,
        do_cf=do_cf,
        do_desc=do_desc,
        do_dupes=do_dupes,
        do_fill=do_fill,
        do_loc=do_loc,
        do_lv=do_lv,
        do_nehnut=do_nehnut,
        do_rent=do_rent,
        do_reparse=do_reparse,
        do_rescore=do_rescore,
        do_risk=do_risk,
        do_stale=do_stale,
        do_tax=do_tax,
        do_test=do_test,
        do_test_cz=do_test_cz,
        do_test_tg=do_test_tg,
        do_topreal=do_topreal,
        drops_only=drops_only,
        hide_dev=hide_dev,
        hide_dups=hide_dups,
        max_price=max_price,
        min_size=min_size,
        req_elevator=req_elevator,
        req_furnished=req_furnished,
        req_parking=req_parking,
        show_demo=show_demo,
        structure=structure,
        sources=sources,
    )
