"""
database/personal.py — what belongs to one account when several people log
in (database/accounts.py), and who did what.

Everyone shares the deals: the flats, stars, stages, notes, viewings and
documents. Each account keeps its own filters, saved searches, card
language and theme: those are stored under the account's name
(app_state 'filters_last:anna', saved_searches.owner 'anna'). With no
accounts (one shared password, or none) the name is "" and nothing changes
from before.

actor() is the account behind the change being made, and is written
next to the deal changes it makes (deal_stage_history, annotations,
deal_files, starred, viewing: column by_user), so the history says who.
"""

from __future__ import annotations

import sys

APP_STATE = "CREATE TABLE IF NOT EXISTS app_state (key TEXT PRIMARY KEY, value TEXT)"

# app_state keys that are one person's, and become the first admin's when
# accounts start: the remembered filters (dashboard/filters.py), the time of
# the last visit (dashboard/tabs/today.py) and the look of the page
# (dashboard/prefs.py: every key that starts with this).
_PERSONAL_KEYS = ("filters_last", "last_visit")
_PERSONAL_PREFIX = "pref_"

_SAVED_SEARCHES = ("CREATE TABLE IF NOT EXISTS {name} (owner TEXT NOT NULL DEFAULT '', "
                   "name TEXT NOT NULL, filters TEXT NOT NULL, saved_at TEXT NOT NULL, "
                   "PRIMARY KEY (owner, name))")


def actor() -> str:
    """The username logged in on this browser session; "" with no accounts,
    or outside the dashboard (the morning run, scripts, most tests)."""
    if "streamlit" not in sys.modules:
        return ""
    try:
        from streamlit.runtime.scriptrunner import get_script_run_ctx
        if get_script_run_ctx(suppress_warning=True) is None:
            return ""
        import streamlit as st
        user = st.session_state.get("_user")
    except Exception:
        return ""
    return str(user.get("username") or "") if isinstance(user, dict) else ""


def key(base: str, user: str | None = None) -> str:
    """`base` for `user` (by default the one logged in): app_state's key."""
    user = actor() if user is None else user
    return f"{base}:{user}" if user else base


def ensure_saved_searches(conn) -> None:
    """The saved searches, one list per account. Before accounts the table
    had one list (name the key): it gains an owner, "" for those rows.
    Commits the change unless the caller has a transaction open."""
    conn.execute(_SAVED_SEARCHES.format(name="saved_searches"))
    def done() -> bool:
        return "owner" in {r[1] for r in conn.execute("PRAGMA table_info(saved_searches)")}
    if done():
        return
    mine = not conn.in_transaction
    if mine:
        conn.execute("BEGIN IMMEDIATE")
        if done():                      # another process got here first
            conn.rollback()
            return
    # SQLite can't change a primary key in place: copy into a new table.
    conn.execute(_SAVED_SEARCHES.format(name="saved_searches_by_owner"))
    conn.execute("INSERT INTO saved_searches_by_owner (owner, name, filters, saved_at) "
                 "SELECT '', name, filters, saved_at FROM saved_searches")
    conn.execute("DROP TABLE saved_searches")
    conn.execute("ALTER TABLE saved_searches_by_owner RENAME TO saved_searches")
    if mine:
        conn.commit()


def adopt_unowned(conn, username: str) -> None:
    """The first account (the owner, who ran the dashboard alone until now)
    starts with the filters, saved searches and look kept before accounts.
    Copied, not moved: they come back if accounts are ever dropped. Runs in
    the caller's transaction; the caller commits."""
    conn.execute(APP_STATE)
    rows = conn.execute("SELECT key, value FROM app_state WHERE key IN (?, ?) OR "
                        "(substr(key, 1, ?) = ? AND instr(key, ':') = 0)",
                        (*_PERSONAL_KEYS, len(_PERSONAL_PREFIX), _PERSONAL_PREFIX)).fetchall()
    for k, v in rows:
        conn.execute("INSERT OR IGNORE INTO app_state (key, value) VALUES (?, ?)",
                     (key(k, username), v))
    ensure_saved_searches(conn)
    conn.execute("INSERT OR IGNORE INTO saved_searches (owner, name, filters, saved_at) "
                 "SELECT ?, name, filters, saved_at FROM saved_searches WHERE owner = ''",
                 (username,))


def forget(conn, username: str) -> None:
    """Drop an account's own settings (its account was deleted). The caller
    commits."""
    if not username:
        return
    conn.execute(APP_STATE)
    conn.execute("DELETE FROM app_state WHERE substr(key, -?) = ?",
                 (len(username) + 1, ":" + username))
    ensure_saved_searches(conn)
    conn.execute("DELETE FROM saved_searches WHERE owner = ?", (username,))


# ── Who did what ─────────────────────────────────────────────────────────────
# The shared tables that say who made each row (or its latest change).
BY_USER_TABLES = ("deal_stage_history", "annotations", "deal_files", "starred", "viewing")


def ensure_by_user(conn, table: str) -> None:
    """Add the by_user column to `table` if it is missing ("" = from before
    accounts, or from the morning run)."""
    cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
    if cols and "by_user" not in cols:
        from database.schema import add_column
        add_column(conn, table, "by_user", "TEXT NOT NULL DEFAULT ''")
