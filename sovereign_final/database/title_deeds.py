"""
database/title_deeds.py — Title deeds (LV, list vlastníctva): check status, the stored deed text,
parcel data, and the dashboard's LV to-do list.
"""

import re
from datetime import datetime, timedelta, timezone

import database as _db  # get_conn through the package: tests swap database.get_conn
from database.schema import (
    _ensure_enrichment_columns, _ensure_market_columns, _has_table, _market_sql,
)


def set_lv_status(listing_id: str, status: str, reason: str = "", detail: str = "",
                  module: str = "debt_bot", soft_flags: str | None = None):
    """Record an LV check. status: PASS (the flat's own LV was read and is
    clean), UNVERIFIED (no title deed of this flat was read — lv_detail says
    why), or REJECTED (the flat's LV carries a blocking encumbrance).
    soft_flags: what the flat's own LV carries that is flagged, not blocking
    (modules/lv_screen tiers); each check replaces the last one's."""
    import uuid
    conn = _db.get_conn()
    try:
        _ensure_enrichment_columns(conn)
        conn.execute(
            "UPDATE listings SET lv_status=?, lv_detail=?, lv_checked_at=?, "
            "lv_soft_flags=? WHERE id=?",
            (status, (detail or "")[:1000] or None,
             datetime.now(timezone.utc).isoformat(),
             (soft_flags or "")[:1000] or None, listing_id))
        if status == "REJECTED":
            conn.execute("""
                INSERT INTO rejections_log (id, listing_id, reason, detail, module, flagged_at)
                VALUES (?,?,?,?,?,?)
            """, (str(uuid.uuid4()), listing_id, reason, detail, module,
                  datetime.now(timezone.utc).isoformat()))
        conn.commit()
    finally:
        conn.close()


def reset_demo_rejections() -> int:
    """Undo rejections fabricated by the old demo LV mode.

    Before modules/debt_bot stopped inventing verdicts, listings without a
    cadastral parcel number (i.e. all of them) were REJECTED with invented
    "[DEMO] ..." liens — every one sharing the same hash seed — which hid the
    entire dashboard. Flip those rows back to PENDING and drop their fabricated
    rejection-log entries so the next debt-filter run re-checks them honestly.
    Real rejections (no [DEMO] marker) are untouched. Returns rows healed.
    """
    conn = _db.get_conn()
    try:
        ids = [r[0] for r in conn.execute(
            "SELECT DISTINCT listing_id FROM rejections_log WHERE detail LIKE '%[DEMO]%'"
        )]
        if not ids:
            return 0
        ph = ",".join("?" * len(ids))
        conn.execute(
            f"UPDATE listings SET lv_status='PENDING' "
            f"WHERE id IN ({ph}) AND lv_status='REJECTED'", ids)
        conn.execute(
            f"DELETE FROM rejections_log WHERE detail LIKE '%[DEMO]%' "
            f"AND listing_id IN ({ph})", ids)
        conn.commit()
    finally:
        conn.close()
    return len(ids)


def set_lv_analysis(listing_id: str, risk_level: str, summary: str = ""):
    """Persist Claude's analyze_lv read (modules/debt_bot._decide_lv) so the
    dashboard can show the title-deed risk level and rationale. Previously this
    was computed and discarded. No-op-safe on older DBs via the column migration."""
    conn = _db.get_conn()
    try:
        _ensure_enrichment_columns(conn)
        conn.execute(
            "UPDATE listings SET lv_risk_level=?, lv_summary=? WHERE id=?",
            (risk_level or None, (summary or "")[:1000] or None, listing_id),
        )
        conn.commit()
    finally:
        conn.close()


_LV_ROW_COLUMNS = """
    id, address_raw, district, lat, lng, coords_source,
    cadastral_area, cadastral_number, cadastral_unit_code,
    plot_lv_number, lv_number, market, lv_status, title,
    lv_checked_at, lv_detail
"""
# The stages from which a tracked deal's PASS is read again weekly.
_LATE_STAGES = ("OFFER", "NEGOTIATING", "DUE DILIGENCE", "NOTARY")


def get_pending_lv(recheck_days: int = 7, market: str | None = None,
                   pass_days: int = 0, deal_days: int = 0):
    """Listings the LV debt filter should (re)check: every PENDING one, and an
    UNVERIFIED one that has something new to check with — a portal map pin or
    a flat LV number — once its last check is `recheck_days` old (a portal
    outage or a pin off the building shouldn't park it forever). `market`
    keeps one market's; None returns all, each row carrying its market.

    A PASS is read again too, once its check is `pass_days` old — or
    `deal_days` old for a deal tracked in OFFER or later — so a lien or an
    exekúcia entered since doesn't sit behind an old tick (0: never; the row's
    lv_status says it is a re-read). A Czech flat is read again from the výpis
    on file, whether or not its card has an LV number."""
    now = datetime.now(timezone.utc)
    cutoff = (now - timedelta(days=recheck_days)).isoformat()
    conn = _db.get_conn()
    try:
        _ensure_enrichment_columns(conn)
        _ensure_market_columns(conn)
        only, params = _market_sql(conn, market)
        _ensure_lv_documents_table(conn)
        again, again_params = "", ()
        readable = ("(COALESCE(lv_number, '') != '' OR (market = 'cz' AND id IN "
                    "(SELECT listing_id FROM lv_documents)))")
        if pass_days and pass_days > 0:
            again += (f"OR (lv_status IN ('PASS', 'CLEAN') AND {readable} "
                      "AND lv_checked_at < ?) ")
            again_params += ((now - timedelta(days=pass_days)).isoformat(),)
        if deal_days and deal_days > 0 and _has_table(conn, "deal_stages"):
            again += (f"OR (lv_status IN ('PASS', 'CLEAN') AND {readable} "
                      "AND lv_checked_at < ? AND id IN (SELECT listing_id FROM deal_stages "
                      f"WHERE stage IN ({','.join('?' * len(_LATE_STAGES))}))) ")
            again_params += ((now - timedelta(days=deal_days)).isoformat(), *_LATE_STAGES)
        rows = conn.execute(f"""
            SELECT {_LV_ROW_COLUMNS}
            FROM listings
            WHERE is_active=1 AND (
                lv_status='PENDING'
                OR (lv_status='UNVERIFIED'
                    AND (coords_source='listing' OR COALESCE(lv_number, '') != '')
                    AND (lv_checked_at IS NULL OR lv_checked_at < ?))
                {again}
            ){only}
        """, (cutoff, *again_params, *params)).fetchall()
    finally:
        conn.close()
    return [dict(r) for r in rows]


def get_lv_row(listing_id: str) -> dict | None:
    """One listing's LV inputs, shaped like a get_pending_lv() row."""
    conn = _db.get_conn()
    try:
        _ensure_enrichment_columns(conn)
        _ensure_market_columns(conn)
        row = conn.execute(
            f"SELECT {_LV_ROW_COLUMNS} FROM listings WHERE id=?", (listing_id,)
        ).fetchone()
    finally:
        conn.close()
    return dict(row) if row else None


def set_parcel_data(listing_id: str, cadastral_area: str, parcel_no: str,
                    ku_code=None, plot_lv=None):
    """Store the building parcel found under a listing's map pin."""
    conn = _db.get_conn()
    try:
        _ensure_enrichment_columns(conn)
        conn.execute(
            "UPDATE listings SET cadastral_area=?, cadastral_number=?, "
            "cadastral_unit_code=?, plot_lv_number=? WHERE id=?",
            (cadastral_area, parcel_no,
             str(ku_code) if ku_code is not None else None,
             str(plot_lv) if plot_lv is not None else None, listing_id))
        conn.commit()
    finally:
        conn.close()


def _ensure_lv_documents_table(conn):
    conn.execute("CREATE TABLE IF NOT EXISTS lv_documents ("
                 "listing_id TEXT PRIMARY KEY, lv_text TEXT NOT NULL, "
                 "added_at TEXT NOT NULL)")


def set_lv_document(listing_id: str, lv_text: str) -> None:
    """Store the pasted text of a flat's výpis z LV; blank removes it. Kept
    composed (NFC): text copied from a PDF may come decomposed."""
    import unicodedata
    text = unicodedata.normalize("NFC", lv_text or "").strip()
    conn = _db.get_conn()
    try:
        _ensure_lv_documents_table(conn)
        if text:
            conn.execute(
                "INSERT INTO lv_documents (listing_id, lv_text, added_at) VALUES (?,?,?) "
                "ON CONFLICT(listing_id) DO UPDATE SET lv_text=excluded.lv_text, "
                "added_at=excluded.added_at",
                (listing_id, text, datetime.now(timezone.utc).isoformat()))
        else:
            conn.execute("DELETE FROM lv_documents WHERE listing_id=?", (listing_id,))
        conn.commit()
    finally:
        conn.close()


def get_lv_documents(listing_ids=None) -> dict[str, str]:
    """{listing id: pasted LV text} — for `listing_ids`, or every one."""
    conn = _db.get_conn()
    try:
        _ensure_lv_documents_table(conn)
        if listing_ids is None:
            rows = conn.execute("SELECT listing_id, lv_text FROM lv_documents").fetchall()
        else:
            ids = list(listing_ids)
            rows = []
            for i in range(0, len(ids), 500):
                chunk = ids[i:i + 500]
                rows += conn.execute(
                    f"SELECT listing_id, lv_text FROM lv_documents WHERE listing_id IN "
                    f"({','.join('?' * len(chunk))})", chunk).fetchall()
    finally:
        conn.close()
    return {r[0]: r[1] for r in rows}


def get_lv_document(listing_id: str) -> str | None:
    return get_lv_documents([listing_id]).get(listing_id)


def get_lv_document_date(listing_id: str) -> str | None:
    """When a flat's výpis was pasted (ISO time), or None without one."""
    conn = _db.get_conn()
    try:
        _ensure_lv_documents_table(conn)
        row = conn.execute("SELECT added_at FROM lv_documents WHERE listing_id = ?",
                           (listing_id,)).fetchone()
    finally:
        conn.close()
    return row[0] if row else None


def set_flat_lv(listing_id: str, lv_number: str, cadastral_area: str = ""):
    """Store the flat's own LV number — typed in from the seller's papers or
    the agent; blank clears it. A katastrálne územie that differs from the
    stored one replaces it, and drops the plot data found under the map pin
    (its parcel number belongs to the old unit; the next check re-finds it)."""
    lv_number = (lv_number or "").strip() or None
    area = (cadastral_area or "").strip()
    conn = _db.get_conn()
    try:
        _ensure_enrichment_columns(conn)
        conn.execute("UPDATE listings SET lv_number=? WHERE id=?",
                     (lv_number, listing_id))
        if area:
            conn.execute(
                "UPDATE listings SET cadastral_area=?, cadastral_unit_code=NULL, "
                "cadastral_number=NULL, plot_lv_number=NULL "
                "WHERE id=? AND COALESCE(cadastral_area, '') != ?",
                (area, listing_id, area))
        conn.commit()
    finally:
        conn.close()


def get_lv_todo() -> list[dict]:
    """The LV to-do queue: active GREEN and YELLOW listings whose title deed
    is not verified yet, best deal first. The debt filter can verify a flat
    only through its own LV number, which comes from the seller's papers or
    the agent — never from the map pin, whose plot LV is a different one — so
    almost every listing starts here as UNVERIFIED."""
    conn = _db.get_conn()
    try:
        _ensure_enrichment_columns(conn)
        if not _has_table(conn, "cashflow_scores"):
            return []
        _ensure_market_columns(conn)
        rows = conn.execute("""
            SELECT l.id, l.title, l.district, l.address_raw, l.url, l.source,
                   l.price_eur, l.size_m2, l.lv_status, l.lv_number,
                   l.market, l.currency,
                   l.cadastral_area, l.cadastral_unit_code, l.cadastral_number,
                   l.plot_lv_number, l.lv_detail, l.lv_checked_at,
                   c.classification AS cf_class, c.market_discount
            FROM listings l JOIN cashflow_scores c ON c.listing_id = l.id
            WHERE l.is_active = 1
              AND COALESCE(l.lv_status, 'PENDING') NOT IN ('PASS', 'CLEAN', 'REJECTED')
              AND c.classification IN ('GREEN', 'YELLOW')
            ORDER BY CASE c.classification WHEN 'GREEN' THEN 0 ELSE 1 END,
                     c.market_discount DESC
        """).fetchall()
    finally:
        conn.close()
    return [dict(r) for r in rows]


def queue_lv_check(listing_id: str) -> None:
    """Have the next LV debt-filter run check this listing whatever its last
    check's age — for an LV number typed in without verifying it now."""
    conn = _db.get_conn()
    try:
        _ensure_enrichment_columns(conn)
        conn.execute("UPDATE listings SET lv_checked_at=NULL "
                     "WHERE id=? AND lv_status='UNVERIFIED'", (listing_id,))
        conn.commit()
    finally:
        conn.close()


def purge_old_lv_texts(days: int) -> dict[str, int]:
    """Delete the title-deed texts kept longer than `days` (GDPR's storage
    limitation: they name owners, addresses and creditors):

    - cadastre_cache rows fetched before then (the scraper's cache, unused
      after its own 30-day limit anyway);
    - pasted LV texts (lv_documents) and raw LV responses (lv_checks) of
      listings off the market since before then — not a deal you still
      track (any stage but PASSED);
    - the ad texts (listings.description) of those listings: they can name
      an agent or a seller and give a phone number.

    Each listing keeps its LV verdict and reason. {table: rows}; {} for
    days <= 0."""
    if days <= 0:
        return {}
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    gone = ("SELECT id FROM listings WHERE is_active = 0 AND last_seen_at < ? "
            "AND id NOT IN (SELECT listing_id FROM deal_stages WHERE stage != 'PASSED')")
    out = {}
    conn = _db.get_conn()
    try:
        if _has_table(conn, "cadastre_cache"):
            out["cadastre_cache"] = conn.execute(
                "DELETE FROM cadastre_cache WHERE fetched_at < ?", (cutoff,)).rowcount
        if _has_table(conn, "lv_documents"):
            out["lv_documents"] = conn.execute(
                f"DELETE FROM lv_documents WHERE listing_id IN ({gone})", (cutoff,)).rowcount
        if _has_table(conn, "lv_checks"):
            out["lv_checks"] = conn.execute(
                "UPDATE lv_checks SET raw_response = NULL WHERE raw_response IS NOT NULL "
                f"AND listing_id IN ({gone})", (cutoff,)).rowcount
        # The ad's own text can name the agent or seller and give a phone
        # number; long off the market, the price history doesn't need it.
        out["listings"] = conn.execute(
            "UPDATE listings SET description = NULL WHERE description IS NOT NULL "
            f"AND description != '' AND id IN ({gone})", (cutoff,)).rowcount
        conn.commit()
    finally:
        conn.close()
    return out


def _deed_kinds(text: str) -> list[str]:
    """The kinds of entry a stored LV reason names ("exekúcia", "záložné
    právo"), in the screens' own words and in the order they stand there."""
    from modules.lv_screen import SK_VOCABULARY
    from modules.lv_screen_cz import VOCABULARY
    labels = {label for v in (SK_VOCABULARY, VOCABULARY) for label, _, _ in v.rules}
    return sorted((k for k in labels if k in text), key=text.index)


_ERASED = "names erased on request"


def _reason_without_names(detail: str | None, status: str | None) -> str | None:
    """An LV verdict's reason with only the kinds of entry left: the creditor,
    the quoted entry and Claude's own words go. A reason that quotes no deed
    ("the listing has no map pin of its own") stays as it is."""
    detail = detail or ""
    kinds = _deed_kinds(detail)
    quotes = kinds or "“" in detail or "[Claude" in detail or "bank lien" in detail
    if not quotes or _ERASED in detail:
        return detail or None
    if detail.startswith("Cooperative flat"):       # the card's badge reads this
        return f"{detail.split(':')[0]}: no LV of its own ({_ERASED})"
    number = re.match(r"LV \S+?(?=[: ])", detail)
    said = {"REJECTED": "LV encumbrance", "PASS": "Clean title", "CLEAN": "Clean title"}.get(
        status or "", "Not verified")
    return (f"{number.group() + ': ' if number else ''}{said}"
            f"{' — ' + ', '.join(kinds) if kinds else ''} ({_ERASED})")


def _erase_cached_deeds(conn, row) -> int:
    """Delete the cadastre's answers kept for this flat: its own LV and its
    building plot's (owners, addresses, deed text), under whichever spelling
    of the katastrálne územie each was asked."""
    import json
    from kataster_scraper import _norm
    units = {_norm(str(u)) for u in (row["cadastral_unit_code"], row["cadastral_area"]) if u}
    deeds = {str(n) for n in (row["lv_number"], row["plot_lv_number"]) if n}
    wanted = deeds | ({str(row["cadastral_number"])} if row["cadastral_number"] else set())
    if not units or not wanted:
        return 0
    gone = []
    for key, area, no, register, payload in conn.execute(
            "SELECT cache_key, cadastral_area, parcel_no, register, result_json "
            f"FROM cadastre_cache WHERE parcel_no IN ({','.join('?' * len(wanted))})",
            sorted(wanted)).fetchall():
        if (register == "LV") != (str(no) in deeds) and str(no) != str(row["cadastral_number"]):
            continue
        try:
            unit = json.loads(payload or "{}").get("cadastral_unit") or {}
        except ValueError:
            unit = {}
        if units & {_norm(str(u)) for u in (area, unit.get("code"), unit.get("name")) if u}:
            gone.append((key,))
    conn.executemany("DELETE FROM cadastre_cache WHERE cache_key = ?", gone)
    return len(gone)


def erase_owner_data(listing_id: str) -> dict[str, int]:
    """Remove what names this flat's owners, creditors and seller (a GDPR
    erasure or objection request, or simply data no longer needed): the deed
    text on file, the cadastre's raw answer and Claude's reading of it, the
    execution and court details, and the seller's name and text of a contract
    draft. The LV verdict and the kinds of entry it rests on stay, so the
    deal's history still reads. {table: rows changed}.

    A Slovak deed is in the cadastre's cache, Claude's reading and the names
    of creditors in the listing's own LV columns and the rejection log. The
    flat keeps its LV number: a later re-check reads the deed again."""
    out = {}
    conn = _db.get_conn()
    try:
        _ensure_enrichment_columns(conn)
        row = conn.execute(
            "SELECT lv_status, lv_detail, lv_summary, lv_soft_flags, lv_number, plot_lv_number, "
            "cadastral_area, cadastral_unit_code, cadastral_number FROM listings WHERE id = ?",
            (listing_id,)).fetchone()
        if row and _has_table(conn, "cadastre_cache"):
            out["cadastre_cache"] = _erase_cached_deeds(conn, row)
        if row:
            soft = row["lv_soft_flags"]
            if soft and _ERASED not in soft:
                soft = f"{', '.join(_deed_kinds(soft)) or 'a flagged entry'} ({_ERASED})"
            new = (_reason_without_names(row["lv_detail"], row["lv_status"]), None, soft)
            if new != (row["lv_detail"], row["lv_summary"], row["lv_soft_flags"]):
                out["listings"] = conn.execute(
                    "UPDATE listings SET lv_detail = ?, lv_summary = ?, lv_soft_flags = ? "
                    "WHERE id = ?", (*new, listing_id)).rowcount
        if _has_table(conn, "rejections_log"):
            out["rejections_log"] = 0
            for rid, reason, detail in conn.execute(
                    "SELECT id, reason, detail FROM rejections_log WHERE listing_id = ?",
                    (listing_id,)).fetchall():
                # A reason in Claude's words may name a creditor too.
                plain = (reason if reason in ("LV_RISK", "DEBT_FLAG", None, "")
                         or _deed_kinds(reason) == [reason] else "LV_RISK")
                short = _reason_without_names(detail, "REJECTED")
                if (plain, short) != (reason, detail or None):
                    out["rejections_log"] += conn.execute(
                        "UPDATE rejections_log SET reason = ?, detail = ? WHERE id = ?",
                        (plain, short, rid)).rowcount
        if _has_table(conn, "lv_documents"):
            out["lv_documents"] = conn.execute(
                "DELETE FROM lv_documents WHERE listing_id = ?", (listing_id,)).rowcount
        if _has_table(conn, "lv_checks"):
            out["lv_checks"] = conn.execute(
                "UPDATE lv_checks SET raw_response = NULL, llm_analysis = NULL, "
                "exekucia_detail = NULL, sudny_spor_detail = NULL WHERE listing_id = ?",
                (listing_id,)).rowcount
        if _has_table(conn, "contract_drafts"):
            out["contract_drafts"] = conn.execute(
                "UPDATE contract_drafts SET seller_name = NULL, draft_text = NULL "
                "WHERE listing_id = ?", (listing_id,)).rowcount
        conn.commit()
    finally:
        conn.close()
    return out
