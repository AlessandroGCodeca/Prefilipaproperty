"""
dashboard/access.py — what the account logged in may do (dashboard/login.py).

The admin may do everything. A member works on the shared deals (star,
stage, notes, viewings, documents, offer and memo PDFs, contract drafts)
and keeps their own filters and look, but can't run what spends paid API
credits (Claude, the title-deed reader, ScraperAPI, Google's pictures and
routes) or change what everyone shares (the scoring figures, alert rules,
tax rates, the morning run's steps). Without accounts whoever gets in is the
admin, as before.

A button a member may not use is drawn disabled with ADMIN_ONLY as its help,
and its handler asks admin() again: a disabled button is the page's
courtesy, not the check.
"""

from __future__ import annotations

import streamlit as st

ADMIN_ONLY = ("Admin only: this spends paid API credits or changes settings everyone "
              "shares.")


def admin() -> bool:
    """True for the admin, and for everyone when there are no accounts."""
    try:
        from streamlit.runtime.scriptrunner import get_script_run_ctx
        if get_script_run_ctx(suppress_warning=True) is None:
            return True            # scripts and the morning run: not a person
        user = st.session_state.get("_user")
        mode = st.session_state.get("_mode")
    except Exception:
        return True
    if isinstance(user, dict):
        return user.get("role") == "admin"
    return mode != "accounts"


def member() -> bool:
    return not admin()


def help_for(text: str | None = None) -> str | None:
    """A button's help: its own, or ADMIN_ONLY for a member."""
    return ADMIN_ONLY if member() else text


def refuse() -> bool:
    """In a paid or shared action's handler: True (with a note on the page)
    when this account may not run it."""
    if admin():
        return False
    st.warning(ADMIN_ONLY)
    return True
