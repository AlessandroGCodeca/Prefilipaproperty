"""
modules/memo.py — one-listing PDF "investment memo".

Everything the dashboard knows about a deal on two or three printable pages:
verdict, price vs market and max offer, the cashflow under both ownership
structures, financing and the +2 pp stress test, the hold-period IRR with
exit costs, location risk, title deed, price history, notes and deal stage.

build_memo_pdf(listing) takes a row shaped like database.get_all_active()'s
and returns the PDF as bytes for st.download_button. It recomputes nothing
the score already holds; only the year-by-year IRR cash flows are rebuilt
(the score stores the IRR, not the flows) on the score's own rent and
financing. memo_fingerprint(listing) is a digest of what the memo prints:
the dashboard rebuilds a memo it has kept once that changes.

Slovak text needs a Unicode font. DejaVu Sans (Linux, the Docker image) or
Arial (Windows/macOS) is used when found; failing both, the memo falls back
to Helvetica with diacritics folded away rather than not printing.
"""

from __future__ import annotations

import hashlib
import os
from datetime import datetime

from fpdf import FPDF

# D21: the IBM Plex Sans the app ships (modules/fonts) first, so a printout
# looks like the dashboard on any computer; the system's own fonts only if
# those files are missing.
_FONTS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fonts")
_FONT_CANDIDATES = [
    (os.path.join(_FONTS_DIR, "IBMPlexSans-Regular.woff"),
     os.path.join(_FONTS_DIR, "IBMPlexSans-Bold.woff")),
    ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
     "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
    ("/usr/share/fonts/dejavu/DejaVuSans.ttf",
     "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf"),
    ("C:\\Windows\\Fonts\\arial.ttf", "C:\\Windows\\Fonts\\arialbd.ttf"),
    ("/System/Library/Fonts/Supplemental/Arial.ttf",
     "/System/Library/Fonts/Supplemental/Arial Bold.ttf"),
    ("/Library/Fonts/Arial.ttf", "/Library/Fonts/Arial Bold.ttf"),
]

_ASCII = str.maketrans({"€": "EUR", "—": "-", "−": "-", "–": "-", "·": "|", "≥": ">=",
                        "≤": "<=", "²": "2", "→": "->", "×": "x", "“": '"',
                        "”": '"', "„": '"', "’": "'"})


# The light palette (dashboard/style.py tokens): paper is light.
TEXT, BODY, MUTED = (0x14, 0x1A, 0x26), (0x2A, 0x33, 0x42), (0x56, 0x60, 0x75)
LINE, SHADE = (0xD5, 0xDA, 0xE3), (0xEE, 0xF0, 0xF4)
GOOD, CAUTION, BAD = (0x0A, 0x6B, 0x43), (0x7A, 0x4A, 0x00), (0xB3, 0x26, 0x1E)


class _Memo(FPDF):
    def __init__(self):
        super().__init__(format="A4")
        self.set_auto_page_break(True, margin=15)
        self.set_margins(15, 15, 15)
        self.memo_unicode = False
        for regular, bold in _FONT_CANDIDATES:
            if os.path.exists(regular):
                self.add_font("memo", "", regular)
                self.add_font("memo", "B", bold if os.path.exists(bold) else regular)
                self.memo_unicode = True
                break
        self.memo_font = "memo" if self.memo_unicode else "helvetica"

    def txt(self, s) -> str:
        s = "" if s is None else str(s)
        if self.memo_unicode:
            return s
        from scraper.textparse import strip_diacritics
        return strip_diacritics(s.translate(_ASCII)).encode("latin-1", "replace").decode("latin-1")

    def footer(self):
        self.set_y(-12)
        self.set_font(self.memo_font, "", 7)
        self.set_text_color(*MUTED)
        self.cell(0, 5, self.txt(f"MFC PROPERTY · investment memo · page {self.page_no()} · "
                                 "data scoring only, not investment advice"), align="C")

    def fit(self, text, width: float, size: float, style: str = "") -> str:
        """`text` set in the largest size from `size` down to 6.5 pt that fits
        `width`; still too long at 6.5 pt, it is cut with "…". Sets the font."""
        text = self.txt(text)
        while True:
            self.set_font(self.memo_font, style, size)
            if self.get_string_width(text) <= width or size <= 6.5:
                break
            size -= 0.5
        while text and self.get_string_width(text) > width:
            text = text[:-2] + ("…" if self.memo_unicode else ".")
        return text

    def h1(self, text):
        self.set_font(self.memo_font, "B", 15)
        self.set_text_color(*TEXT)
        self.multi_cell(0, 7, self.txt(text), new_x="LMARGIN", new_y="NEXT")
        self.ln(1)

    def h2(self, text):
        self.ln(3)
        self.set_font(self.memo_font, "B", 10.5)
        self.set_text_color(*TEXT)
        self.cell(0, 6, self.txt(text.upper()), new_x="LMARGIN", new_y="NEXT")
        self.set_draw_color(*LINE)
        self.line(self.l_margin, self.get_y(), self.w - self.r_margin, self.get_y())
        self.ln(1.5)

    def para(self, text, size=8.5, color=BODY):
        self.set_font(self.memo_font, "", size)
        self.set_text_color(*(color if isinstance(color, tuple) else (color,) * 3))
        self.multi_cell(0, 4.4, self.txt(text), new_x="LMARGIN", new_y="NEXT")

    def kv(self, rows, cols=2):
        """Label/value pairs laid out in `cols` columns."""
        width = (self.w - self.l_margin - self.r_margin) / cols
        for i in range(0, len(rows), cols):
            for label, value in rows[i:i + cols]:
                self.set_text_color(*MUTED)
                self.cell(width * 0.48, 5, self.fit(label, width * 0.48 - 1.5, 8))
                self.set_font(self.memo_font, "B", 8.5)
                self.set_text_color(*TEXT)
                self.cell(width * 0.52, 5, self.txt(value))
            self.ln(5)

    def table(self, header, rows, widths):
        self.set_font(self.memo_font, "B", 7.5)
        self.set_fill_color(*SHADE)
        self.set_text_color(*BODY)
        for h, w in zip(header, widths):
            self.cell(w, 5, self.txt(h), border=0, fill=True, align="R" if h != header[0] else "L")
        self.ln(5)
        self.set_font(self.memo_font, "", 7.5)
        for row in rows:
            for j, (v, w) in enumerate(zip(row, widths)):
                self.cell(w, 4.6, self.txt(v), align="L" if j == 0 else "R")
            self.ln(4.6)


def _eur(v, signed=False) -> str:
    if v is None:
        return "—"
    if signed:
        return f"{'+' if v >= 0 else '−'}€{abs(v):,.0f}"
    return f"€{v:,.0f}"


def _pct(v, digits=1) -> str:
    return "—" if v is None else f"{v * 100:.{digits}f}%"


def _flag(v, yes: str, no: str) -> str:
    return "unknown" if v is None else (yes if v else no)


def memo_fingerprint(l: dict) -> str:
    """A digest of everything build_memo_pdf prints for this card's row: the
    row's own fields (price, score, LV result, location…), its deal stage,
    price history and latest note with the note count (the "_stage", "_ph"
    and "_vibe" the dashboard adds), and its other portals' copies. The
    dashboard keeps a built memo only while this stays the same: a price
    change, a rescore, a new note or a stage change used to leave the first
    memo of the session on offer. The copies are summarised by what the memo
    shows of them — each copy row carries the others, this one included."""
    own = sorted((k, repr(v)) for k, v in l.items() if k != "_copies")
    copies = [(c.get("id"), c.get("source"), c.get("price_eur"), c.get("url"),
               c.get("scraped_at")) for c in (l.get("_copies") or [])]
    return hashlib.sha1(repr((own, copies)).encode("utf-8", "replace"), usedforsecurity=False).hexdigest()


def build_memo_pdf(l: dict, *, price_history: dict | None = None,
                   notes: list[dict] | None = None, stage: dict | None = None,
                   portals: list[dict] | None = None,
                   generated_at: datetime | None = None) -> bytes:
    """generated_at is the time printed on the memo (default: now); like the
    contract draft, it is shown in Bratislava time (modules.contract_draft)."""
    from engine.financial import compute_deal_score, project_irr, is_cashflow_negative
    from modules.contract_draft import doc_stamp, to_local
    from engine.regional_prices import benchmark_note
    from database import days_on_market
    import markets

    # A Czech listing's memo is in its crowns and its market's terms; a
    # Slovak one reads exactly as before.
    mkt = markets.of_row(l)
    cz = mkt != "sk"
    mk = {"market": mkt} if cz else {}

    def money(v, signed=False):
        if not cz:
            return _eur(v, signed)
        return "—" if v is None else markets.format_money(v, "CZK", signed=signed)

    pdf = _Memo()
    pdf.add_page()

    price = l.get("price_eur") or 0
    size = l.get("size_m2") or 0
    cls = (l.get("cf_class") or l.get("classification") or "PENDING").upper()
    score, grade = compute_deal_score(l)

    pdf.h1(l.get("title") or l.get("district") or "Listing")
    pdf.para(f"{l.get('address_raw') or l.get('district') or ''}\n"
             f"{(l.get('source') or '').upper()} · {l.get('url') or ''}\n"
             f"Memo generated {doc_stamp(generated_at)}", size=8, color=MUTED)

    pdf.h2("Verdict")
    verdict = (f"{cls} · deal grade {grade} ({score}/100) · best structure "
               f"{'s.r.o.' if l.get('optimal_structure') == 'SRO' else 'personal'}")
    pdf.set_font(pdf.memo_font, "B", 11)
    pdf.set_text_color(*TEXT)
    pdf.multi_cell(0, 6, pdf.txt(verdict), new_x="LMARGIN", new_y="NEXT")
    surpluses = [v for v in (l.get("surplus_personal"), l.get("surplus_sro")) if v is not None]
    if surpluses and is_cashflow_negative(max(surpluses), **mk):
        pdf.para(f"Cash-flow negative: {money(max(surpluses), True)}/mo under the better "
                 f"structure. {cls} is the price against the regional market, not income.")
    my, mg = l.get("max_price_yellow"), l.get("max_price_green")
    if my or mg:
        gap = ""
        if my and price:
            d = (price / my - 1) * 100
            gap = (f" — asking is {d:.1f}% above the YELLOW price" if d > 0
                   else f" — asking is already {-d:.1f}% under it")
        pdf.para(f"Max offer to stay YELLOW: {money(my)} · to make GREEN: {money(mg)}{gap}.")

    pdf.h2("Price & market")
    disc = l.get("market_discount")
    median_m2 = l.get("regional_median_m2")
    # As on the card: a flat is as old as its oldest copy on any portal.
    seen = [c.get("scraped_at") for c in (portals or []) + [l] if c.get("scraped_at")]
    first_seen = min(seen) if seen else None
    dom = days_on_market(first_seen)
    pdf.kv([
        ("Asking price", money(price)),
        ("Size", f"{size:.0f} m²" if size else "—"),
        ("Price / m²", money(price / size) if size else "—"),
        ("Regional median", f"{money(median_m2)}/m²" if median_m2 else "—"),
        ("Vs market", "—" if disc is None else
         (f"{disc * 100:.1f}% below" if disc >= 0 else f"{-disc * 100:.1f}% above")),
        ("Days tracked", "—" if dom is None else f"{dom} (first seen {str(first_seen)[:10]})"),
    ])
    if median_m2:
        pdf.para("Benchmark: " + benchmark_note(l.get("district") or "", l.get("rooms"), **mk)
                 + ". Days tracked count from this dashboard's first sight of the flat, "
                   "not the portal's posting date.", size=7.5, color=MUTED)
    ph = (price_history or {}).get(l.get("id"))
    if ph:
        steps = " → ".join(f"{money(p)} ({str(w)[:10]})" for w, p in ph["history"])
        pdf.para(f"Price history: {steps}  [{_pct(ph['change_pct'])} overall]")
    if portals and len(portals) > 1:
        pdf.para("Also listed: " + "; ".join(
            f"{(p.get('source') or '').upper()} {money(p.get('price_eur'))} {p.get('url')}"
            for p in portals))

    pdf.h2("Monthly cashflow")
    rent_src = l.get("rent_source")
    from engine.financial import rent_fallback_kind
    rent_key = l.get("rent_key")
    fallback = rent_fallback_kind(rent_key, **mk) if rent_key else None
    live_label, base_label = (("live pronájem comps", "Deloitte Rent Index baseline Kč/m²")
                              if cz else ("live prenájom comps", "published baseline €/m²"))
    pdf.para(f"Estimated rent {money(l.get('estimated_rent_eur'))}/mo "
             f"({live_label if rent_src == 'live' else base_label}"
             f"{f' for {rent_key}' if rent_key else ''})."
             + {"default": " Warning: national default rent — the town is in no rent table.",
                "kraj": " Warning: kraj-level rent — no figure for the town itself."}.get(fallback, ""))
    sro_mortgage = l.get("mortgage_monthly_sro")
    rows = [
        ("Mortgage", l.get("mortgage_monthly"),
         sro_mortgage if sro_mortgage is not None else l.get("mortgage_monthly")),
        ("SVJ (fond oprav + správa)" if cz else "HOA (incl. fond opráv)",
         l.get("hoa_monthly"), l.get("hoa_monthly")),
        ("Property tax", l.get("property_tax_monthly"), l.get("property_tax_monthly")),
        ("Vacancy", l.get("vacancy_cost"), l.get("vacancy_cost")),
        ("Owner reserve", l.get("maintenance_monthly"), l.get("maintenance_monthly")),
        ("Management", l.get("management_monthly"), l.get("management_monthly")),
        ("s.r.o. running cost", 0 if l.get("sro_running_cost_monthly") is not None else None,
         l.get("sro_running_cost_monthly")),
        ("Income tax", l.get("income_tax_personal"), l.get("income_tax_sro")),
        ("Total costs", l.get("total_costs_personal"), l.get("total_costs_sro")),
        ("Net surplus", l.get("surplus_personal"), l.get("surplus_sro")),
        ("Self-funding ratio", l.get("ratio_personal"), l.get("ratio_sro")),
    ]
    table_rows = []
    for label, p, s in rows:
        if label == "Self-funding ratio":
            table_rows.append((label, _pct(p), _pct(s)))
        else:
            signed = label == "Net surplus"
            table_rows.append((label, money(p, signed), money(s, signed)))
    pdf.table(["Kč / month" if cz else "€ / month", "Personal", "s.r.o."], table_rows,
              [80, 50, 50])
    pdf.ln(1)
    # Cash-on-cash, net yield and paydown are the recommended structure's.
    best = "s.r.o." if (l.get("optimal_structure") or "").upper() == "SRO" else "personal"
    # The stress test of that structure (a score from before both were stored
    # has the s.r.o.'s only).
    sk = "sro" if best == "s.r.o." or l.get("stress_surplus_personal") is None else "personal"
    pdf.kv([
        ("Cap rate (unlevered)", _pct(l.get("cap_rate"), 2)),
        (f"Cash-on-cash ({best})", _pct(l.get("cash_on_cash"), 2)),
        ("Gross yield", _pct(l.get("gross_yield"), 2)),
        (f"Net yield ({best})", _pct(l.get("net_rental_yield"), 2)),
    ])

    pdf.h2("Financing & stress test")
    ltv = l.get("ltv_used")
    rate = l.get("mortgage_rate_used")
    term = l.get("loan_term_years")
    pdf.kv([
        ("LTV (personal)", _pct(ltv, 0)),
        ("Rate / term", f"{_pct(rate, 2)} / {term or '—'} y"),
        ("Cash in (deposit + costs)", money(l.get("total_cash_invested"))),
        ("s.r.o. loan: LTV / rate", f"{_pct(l.get('sro_ltv_used'), 0)} / "
                                    f"{_pct(l.get('sro_rate_used'), 2)}"),
        ("s.r.o. cash in", money(l.get("total_cash_invested_sro"))),
        (f"Principal paydown ({best})", f"{money(l.get('principal_paydown_monthly'))}/mo"),
        (f"At rate +2 pp ({best}): surplus", f"{money(l.get(f'stress_surplus_{sk}'), True)}/mo"),
        (f"At rate +2 pp ({best}): self-funding", _pct(l.get(f"stress_ratio_{sk}"))),
    ])

    if price and size and l.get("estimated_rent_eur"):
        pdf.h2("Hold-period return (IRR)")
        kw = dict(rent=l.get("estimated_rent_eur"), ltv=ltv, rate=rate or None,
                  term_years=term or None, tax_year=l.get("tax_year"),
                  sro_ltv=l.get("sro_ltv_used"),
                  sro_rate_premium=(l["sro_rate_used"] - rate
                                    if l.get("sro_rate_used") is not None and rate else None),
                  sro_running_cost=(l["sro_running_cost_monthly"] * 12
                                    if l.get("sro_running_cost_monthly") is not None else None),
                  # The fee the score used: the building's real one once entered.
                  hoa_override=l.get("hoa_monthly"))
        kw = {k: v for k, v in kw.items() if v is not None}
        res = {s: project_irr(price, size, l.get("district") or "", structure=s, **kw, **mk)
               for s in ("PERSONAL", "SRO")}
        p, s = res["PERSONAL"], res["SRO"]
        if cz:
            prof = markets.get(mkt)
            APPRECIATION_RATE, RENT_GROWTH_RATE, EXIT_COST_RATE = (
                prof.appreciation_rate, prof.rent_growth_rate, prof.exit_cost_rate)
        else:
            from config import APPRECIATION_RATE, RENT_GROWTH_RATE, EXIT_COST_RATE
        pdf.para(f"Buy, hold {p.hold_years} years, sell. Assumes {_pct(APPRECIATION_RATE)} "
                 f"price growth, {_pct(RENT_GROWTH_RATE)} rent growth and "
                 f"{_pct(EXIT_COST_RATE)} selling costs.")
        pdf.table(["", "Personal", "s.r.o."], [
            ("IRR on equity", _pct(p.irr), _pct(s.irr)),
            ("Equity multiple", f"{p.equity_multiple or 0:.2f}×", f"{s.equity_multiple or 0:.2f}×"),
            ("Sale price", money(p.sale_price), money(s.sale_price)),
            ("Exit costs", money(p.exit_costs), money(s.exit_costs)),
            ("Loan repaid at exit", money(p.loan_balance_exit), money(s.loan_balance_exit)),
            ("Tax caused by the sale", money(p.exit_tax), money(s.exit_tax)),
            ("Total profit", money(p.total_profit, True), money(s.total_profit, True)),
        ], [80, 50, 50])
        pdf.ln(1)
        flows = "  ".join(f"y{t}: {money(c)}" for t, c in enumerate(s.cash_flows))
        pdf.para(f"s.r.o. cash flows — {flows}", size=7)

    pdf.h2("Location & risk")
    precision = l.get("geo_precision")
    pdf.kv([
        # As on the card: a real 0 is "0/100"; no score at all is "—".
        ("Location score", ("—" if l.get("location_score") is None
                            else f"{l['location_score']}/100")
                           + (f" {l['location_tier']}" if l.get("location_tier") else "")),
        ("Nearest transit", f"{l['nearest_transit_m']:.0f} m"
                            if l.get("nearest_transit_m") is not None else "—"),
        ("Energy class", l.get("energy_class") or "—"),
        ("Geocode", precision or "—"),
    ])
    pdf.para(
        f"Construction: {_flag(l.get('construction_risk'), 'YES', 'no')} — {l.get('construction_detail') or 'not checked'}\n"
        f"Noise: {_flag(l.get('noise_flag'), 'YES', 'no')} — {l.get('noise_detail') or 'not checked'}\n"
        f"Flood (Q100): {_flag(l.get('flood_zone'), 'YES', 'no')} — {l.get('flood_detail') or 'not checked'}")
    facts = []
    if l.get("floor") is not None:
        facts.append(f"floor {l['floor']}" + (f"/{l['building_floors']}" if l.get("building_floors") else ""))
    for col, label in (("has_elevator", "elevator"), ("has_cellar", "cellar"),
                       ("has_balcony", "balcony"), ("has_terrace", "terrace"),
                       ("has_loggia", "loggia"), ("has_parking", "parking")):
        if l.get(col):
            facts.append(label)
    if l.get("condition") and l["condition"] != "unknown":
        facts.append(f"condition: {l['condition']}")
    if l.get("furnished") and l["furnished"] != "unknown":
        facts.append(f"furnishing: {l['furnished']}")
    if facts:
        pdf.para("Flat: " + ", ".join(facts))

    pdf.h2("Title deed (LV)")
    # The flat's own LV is the only one that can verify it (the building
    # plot's LV is not); lv_detail is why the last check came out as it did.
    lv_no = l.get("lv_number")
    pdf.para(f"Status: {l.get('lv_status') or 'PENDING'}"
             + (f" · risk {l['lv_risk_level']}" if l.get("lv_risk_level") else "")
             + (f"\nFlat's LV: {lv_no}"
                + (f", k.ú. {l['cadastral_area']}" if l.get("cadastral_area") else "")
                if lv_no else "\nFlat's LV: not known — ask the seller or agent")
             + (f"\nLast check: {l['lv_detail']}"
                + (f" ({str(l['lv_checked_at'])[:10]})" if l.get("lv_checked_at") else "")
                if l.get("lv_detail") else "")
             # A check Claude decided has "[Claude LEVEL] <summary>" as its
             # detail; the summary again would repeat it.
             + (f"\n{l['lv_summary']}"
                if l.get("lv_summary") and l["lv_summary"] not in (l.get("lv_detail") or "")
                else "")
             + (f"\nSoft flags (not rejected — check with your lawyer): {l['lv_soft_flags']}"
                if l.get("lv_soft_flags") else "")
             + "\nRe-verify the LV 48 hours before signing.")

    def day(stamp):
        # Stored in UTC; dated in Bratislava time, like "Memo generated". A
        # value that isn't a time is printed as stored.
        ts = to_local(stamp)
        return ts.strftime("%Y-%m-%d") if ts else str(stamp)[:10]

    if stage or notes:
        pdf.h2("Deal notes")
        if stage:
            pdf.para(f"Stage: {stage.get('stage')} (since {day(stage.get('updated_at'))})"
                     + (f" — {stage['note']}" if stage.get("note") else ""))
        for n in (notes or [])[:8]:
            pdf.para(f"{day(n.get('created_at'))} · vibe {n.get('vibe_score') or '—'}/10 · "
                     f"{n.get('note') or ''}")

    pdf.h2("Caveats")
    if cz:
        medians = ("the market value is judged against the regional median above (its "
                   "source as given; ČSÚ's figure is an average purchase price, which an "
                   "asking price usually exceeds)" if median_m2 else
                   "there is no Czech regional price median for this place in this app, so "
                   "the class is WHITE")
        pdf.para("Rent, market value and risk flags are estimates from public data; "
                 f"{medians}. Rent is the Deloitte Rent Index (Q2 2026) figure "
                 "or live pronájem comps. "
                 f"Taxes use the {l.get('tax_year') or 'current'} Czech tax table (ZDP): "
                 "§ 9 rental income taxed after the larger of actual expenses and the 30 % "
                 "flat rate, s.r.o. 21 % corporate tax and 15 % on dividends, a personal "
                 "sale exempt after 10 years — to be confirmed with a daňový poradce. "
                 "The title deed is verified only from the flat's own výpis z LV. Keep the "
                 "price in úschova until the vklad.", size=7.5, color=MUTED)
        return bytes(pdf.output())
    pdf.para("Rent, market value and risk flags are estimates from public data; the "
             "regional median is for older 3-room flats, adjusted by room count. "
             f"Taxes use the {l.get('tax_year') or 'current'} tax table. Tax treatment (§6(3) personal "
             "rental, s.r.o. corporate + dividend tax, 5-year exemption on a personal "
             "sale) must be confirmed with an účtovník. Use notárska úschova for funds.",
             size=7.5, color=MUTED)
    return bytes(pdf.output())
