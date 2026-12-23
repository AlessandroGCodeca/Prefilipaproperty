"""
dashboard/account.py — ACCOUNT in the sidebar, with accounts (dashboard/
login.py): who is logged in, a change of one's own password, and for the
admin the other accounts (make admin or member, disable, reset a password,
delete) and whether sign-up is open.
"""

from __future__ import annotations

import streamlit as st

from dashboard import login
from dashboard.fmt import _local_stamp, esc

ROLE_WORDS = {"admin": "admin: runs what costs money, manages accounts",
              "member": "member: works on the deals"}
ACTIONS = ("Make admin", "Make member", "Disable", "Enable", "Reset password", "Delete")


def render() -> None:
    user = login.current_user()
    if not user:
        return
    with st.sidebar.expander("ACCOUNT", icon=":material/badge:", expanded=False):
        st.markdown(f'<div class="muted">Logged in as <b>{esc(user["username"])}</b> · '
                    f'{esc(ROLE_WORDS.get(user["role"], user["role"]))}</div>',
                    unsafe_allow_html=True)
        _own_password(user["username"])
        if user["role"] == "admin":
            _admin(user["username"])


def _own_password(me: str) -> None:
    import config
    from database import accounts
    with st.form("acct_pw", clear_on_submit=True, border=False):
        st.markdown('<div class="muted" style="margin-top:8px">CHANGE YOUR PASSWORD</div>',
                    unsafe_allow_html=True)
        old = st.text_input("Current password", type="password", key="acct_old",
                            autocomplete="current-password")
        new1 = st.text_input("New password", type="password", key="acct_new1",
                             autocomplete="new-password")
        new2 = st.text_input("The new password again", type="password", key="acct_new2",
                             autocomplete="new-password")
        go = st.form_submit_button("CHANGE PASSWORD", width="stretch")
    if not go:
        return
    now = login._now()
    if login._locked_for(now, me):
        st.error("Too many wrong passwords: try again later.")
        return
    if not accounts.check_password(me, old):
        login._record_failure(now, me)
        st.error("That isn't your current password.")
        return
    if new1 != new2:
        st.error("The two new passwords differ.")
        return
    try:
        accounts.set_password(me, new1, login.signup_password(), config.DASHBOARD_PASSWORD)
    except accounts.AccountError as e:
        st.error(str(e))
        return
    # This page stays logged in; the account's other ones are logged out.
    st.session_state[login.PW_MARK_KEY] = accounts.password_mark(me)
    st.success("Password changed.")


def _admin(me: str) -> None:
    import config
    from database import accounts
    signup = login.signup_password()
    st.markdown('<div class="muted" style="margin-top:12px">EVERYONE</div>',
                unsafe_allow_html=True)
    if signup:
        st.caption("Sign-up is open: anyone with SIGNUP_PASSWORD can make an account. Once "
                   "everyone has one, remove SIGNUP_PASSWORD from .env and restart "
                   "(docker compose up -d).")
        if login.weak_password(signup):
            st.warning(f"SIGNUP_PASSWORD is shorter than {login.MIN_PASSWORD_LEN} characters: "
                       "use a longer one, or close sign-up.")
    else:
        st.caption("Sign-up is closed. To let someone new in, set SIGNUP_PASSWORD in .env and "
                   "restart.")
    people = accounts.list_accounts()
    # One line each: the sidebar is too narrow for two columns.
    st.markdown("".join(
        f'<div class="muted" style="margin:4px 0"><b>{esc(a["username"])}</b>'
        f'{" (you)" if a["username"] == me else ""} · {esc(a["role"])}'
        f'{" · <b>disabled</b>" if a["disabled"] else ""} · last login '
        f'{_local_stamp(a["last_login_at"])[0] if a["last_login_at"] else "never"}</div>'
        for a in people), unsafe_allow_html=True)
    others = [a["username"] for a in people if a["username"] != me]
    if not others:
        return
    with st.form("acct_admin", clear_on_submit=True, border=False):
        who = st.selectbox("Account", others, key="acct_who")
        what = st.selectbox("Do", ACTIONS, key="acct_what",
                            help="Disable: they can't log in, and are logged out at their next "
                                 "click; their work stays. Delete: the account and its own "
                                 "filters go; what it did to the deals stays, with its name.")
        temp = st.text_input("New password (for Reset password)", type="password",
                             key="acct_temp", autocomplete="new-password",
                             help="Tell it to them in person; they change it under ACCOUNT.")
        sure = st.checkbox("Yes, do it", key="acct_sure")
        go = st.form_submit_button("APPLY", width="stretch")
    if not go:
        return
    if not sure:
        st.warning("Tick “Yes, do it” first.")
        return
    try:
        if what == "Make admin":
            accounts.set_role(who, "admin")
        elif what == "Make member":
            accounts.set_role(who, "member")
        elif what in ("Disable", "Enable"):
            accounts.set_disabled(who, what == "Disable")
        elif what == "Reset password":
            accounts.set_password(who, temp, signup, config.DASHBOARD_PASSWORD)
        else:
            accounts.delete(who)
    except accounts.AccountError as e:
        st.error(str(e))
        return
    import logging
    logging.getLogger("sovereign").info(f"Dashboard: {me} → {what.lower()} for {who}")
    st.success(f"{what}: {who}.")
