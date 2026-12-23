"""
dashboard/tabs/snag_list.py — ACTIVE SNAG LIST: a card per listing, GREEN
then YELLOW then WHITE, and the listings still waiting to be scored.
"""

import streamlit as st

from dashboard.cards import render_cards
from dashboard.fmt import amt, esc


def render_white_table(whites, v) -> None:
    """WHITE listings as one table, not cards. They are most of the listings
    and none is a deal, and a card each made every click slower; the triage
    table, WHAT-IF and DEAL PIPELINE still reach every one of them."""
    import pandas as pd
    rows = []
    for l in whites:
        surplus = v.surplus(l)
        disc = l.get("market_discount")
        rows.append({
            "Title":    (l.get("title") or l.get("district") or "—")[:60],
            "District": l.get("district") or "—",
            "Mkt":      "🇨🇿 CZ" if l.get("_market") == "cz" else "🇸🇰 SK",
            "Price":    v.in_view_cur(l, l.get("price_eur") or 0),
            "Size":     l.get("size_m2") or 0,
            # Blank without a benchmark: 0% would read as "at market".
            "Below%":   disc * 100 if disc is not None else None,
            "Surplus":  v.in_view_cur(l, surplus),
            "Stage":    (l.get("_stage") or {}).get("stage", ""),
            "URL":      l.get("url") or "",
        })
    df = pd.DataFrame(rows)
    # No WHITE listing has a benchmark: drop the column rather than fill it
    # with "None".
    if df["Below%"].isna().all():
        df = df.drop(columns="Below%")
    st.dataframe(
        df, width="stretch", hide_index=True,
        height=min(420, 40 + 35 * len(rows)),
        column_config={
            "Price":   v.money_col("Price"),
            "Size":    st.column_config.NumberColumn(format="%d m²"),
            "Below%":  st.column_config.NumberColumn(
                format="%.0f%%", help="Asking price per m² below the regional median "
                                      "(negative = above it; blank = no benchmark)"),
            "Surplus": v.money_col("Surplus"),
            "URL":     st.column_config.LinkColumn(display_text="open ↗"),
        })
    st.caption("WHITE listings have no cards. Run one through ANALYSIS → WHAT-IF / TAX for "
               "the full breakdown, or track it from WORKFLOW → DEAL PIPELINE.")


QUICK_FILTERS = ("Starred", "Cash-flow positive", "Price cut", "Grade A–B", "LV clean")
SORTS = ("Best value", "Biggest discount", "Highest surplus", "Lowest price", "Newest")


def quick_filter(listings, picked, v, starred=frozenset()):
    """The chips above the list (D5), on top of the sidebar's filters: each
    one picked narrows the list."""
    from engine.financial import compute_deal_score
    out = []
    for l in listings:
        if "Starred" in picked and l.get("id") not in starred:
            continue
        if "Cash-flow positive" in picked and (v.surplus(l) is None or v.cf_negative(l)):
            continue
        if "Price cut" in picked and not (((l.get("_ph") or {}).get("change_pct") or 0) < 0):
            continue
        if "Grade A–B" in picked and compute_deal_score(l)[1] not in ("A", "B"):
            continue
        if "LV clean" in picked and (l.get("lv_status") or "").upper() not in ("PASS", "CLEAN"):
            continue
        out.append(l)
    return out


def sort_listings(listings, how, v):
    """The list in the order picked; "Best value" keeps the page's own order
    (deepest sensible discount first)."""
    if how == "Biggest discount":
        return sorted(listings, reverse=True, key=lambda l: -9 if l.get("market_discount") is None
                      else l["market_discount"])
    if how == "Highest surplus":
        return sorted(listings, key=lambda l: v.surplus(l) if v.surplus(l) is not None
                      else -1e12, reverse=True)
    if how == "Lowest price":
        return sorted(listings, key=lambda l: l.get("_price_eur") or l.get("price_eur") or 9e12)
    if how == "Newest":
        return sorted(listings, key=lambda l: l.get("scraped_at") or "",
                      reverse=True)
    return listings


def render(v) -> None:
    """The ACTIVE SNAG LIST tab."""
    _cf_negative = v.cf_negative
    greens = v.greens
    hidden_note = v.hidden_note
    n_hidden = v.n_hidden
    n_scored_loaded = v.n_scored_loaded
    pending = v.pending
    unscored_note = v.unscored_note
    whites = v.whites
    yellows = v.yellows
    if not greens and not yellows and not whites and not pending:
        st.info(hidden_note() if n_hidden else
                "No listings in DB yet — click ▶ RUN EVERYTHING (or a portal under "
                "📅 DAILY RUN) in the sidebar to scrape.")
    else:
        if not greens and not yellows and not whites and pending:
            st.info(hidden_note("scored listings") if n_scored_loaded else unscored_note())
        def _neg_note(group):
            # The class is price vs market; say how many still lose money.
            n = sum(1 for l in group if _cf_negative(l))
            return f" · ⛔ {n} CASH-FLOW NEGATIVE" if n else ""
        # For a phone: each deal as its title, price, class, surplus and one
        # button, instead of the full card.
        compact = (greens or yellows) and st.toggle(
            "📱 Compact cards", key="compact_cards",
            help="For a phone: each deal as its title, price, class and monthly surplus, "
                 "with one button that opens the listing. Switch it off for the full cards.")
        # D5: filters and the order right above the cards, not only in the
        # sidebar (hidden on a phone).
        f1, f2 = st.columns([3, 1])
        with f1:
            picked = st.pills("Show only", QUICK_FILTERS, selection_mode="multi",
                              key="quick_filters", label_visibility="collapsed") or []
        with f2:
            how = st.selectbox("Order", SORTS, key="list_order", label_visibility="collapsed")
        if picked or how != SORTS[0]:
            starred = frozenset()
            if "Starred" in picked and not v.using_demo:
                from database import get_starred
                starred = frozenset(get_starred())
            before = len(greens) + len(yellows)
            greens = sort_listings(quick_filter(greens, picked, v, starred), how, v)
            yellows = sort_listings(quick_filter(yellows, picked, v, starred), how, v)
            if picked:
                whites = quick_filter(whites, picked, v, starred)
                shown = len(greens) + len(yellows)
                st.caption(f"{shown} of {before} green and yellow deals match "
                           f"{', '.join(picked).lower()}.")
        # A card opened from TODAY comes first in its section.
        pin = st.session_state.get("_pin")
        if pin:
            greens = sorted(greens, key=lambda l: l.get("id") != pin)
            yellows = sorted(yellows, key=lambda l: l.get("id") != pin)
        if greens:
            st.markdown(f'<div class="muted" style="margin:14px 0 8px">🟢 GREEN — ≥20% BELOW MARKET ({len(greens)}){_neg_note(greens)}</div>', unsafe_allow_html=True)
            render_cards(greens, "green", v, compact)
        if yellows:
            st.markdown(f'<div class="muted" style="margin:18px 0 8px">🟡 YELLOW — 10–20% BELOW MARKET ({len(yellows)}){_neg_note(yellows)}</div>', unsafe_allow_html=True)
            render_cards(yellows, "yellow", v, compact)
        if whites:
            st.markdown(f'<div class="muted" style="margin:18px 0 8px">⚪ WHITE — AT MARKET OR NO BENCHMARK ({len(whites)})</div>', unsafe_allow_html=True)
            render_white_table(whites, v)
        if pending:
            pend = st.expander(f"⏳ PENDING SCORING ({len(pending)} listings scraped, not yet classified)",
                               key="pending_list", on_change="rerun")
            if pend.open:
                rows = ""
                for l in pending:
                    title = l.get("title") or l.get("address_raw") or l.get("district") or "—"
                    price = l.get("price_eur") or 0
                    size  = l.get("size_m2") or 0
                    src   = (l.get("source") or "").upper()
                    rows += f'<div class="brow"><span class="l">{esc(title[:60])}</span><span class="v">{amt(l, price)} · {size:.0f}m² · {esc(src)}</span></div>'
                pend.markdown(rows, unsafe_allow_html=True)
