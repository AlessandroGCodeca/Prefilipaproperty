"""
dashboard/login.py — who gets in. One of three ways, set in .env:

- accounts (SIGNUP_PASSWORD is set, or an account exists): each person logs
  in with their own username and password (database/accounts.py). While
  SIGNUP_PASSWORD is set, "Create an account" makes one for whoever knows
  it; the first account made is the admin. Remove SIGNUP_PASSWORD (and
  restart) to close sign-up: the accounts made keep working.
- one shared password (DASHBOARD_PASSWORD), as before accounts;
- open: neither set. Only for a dashboard on 127.0.0.1.

app.py calls resume_session() before the page's theme is picked (the theme
is the account's own) and require_password() after.
"""

import logging
import os
import threading
import time

import streamlit as st

log = logging.getLogger("sovereign")

# Wrong passwords allowed within LOCKOUT_S before the gate locks for
# LOCKOUT_S. With one shared password the count is for the whole dashboard
# process, not per browser tab: a guesser simply opens new sessions. While
# locked, the right password waits too — fifteen minutes is the price of not
# being guessable. With accounts it is per username (and per sign-up
# password), plus GLOBAL_MAX_TRIES across all of them, so trying many names
# doesn't get around it.
MAX_TRIES = 5
GLOBAL_MAX_TRIES = 20
LOCKOUT_S = 15 * 60
# Every wrong password also waits this long before the page answers.
WRONG_PASSWORD_DELAY_S = 1.0

# A session that has been idle this long asks for the password again
# (SESSION_IDLE_MINUTES; 0 = never): a phone or laptop left unlocked with the
# dashboard open doesn't stay logged in for good.
DEFAULT_IDLE_MIN = 60
# Shorter passwords get a warning after login: the gate slows guessing to five
# tries in 15 minutes, which a short or common password doesn't survive long.
MIN_PASSWORD_LEN = 12

_lock = threading.Lock()
_fails: list[float] = []          # times of the recent wrong passwords, all names
_locked_until = 0.0
_name_fails: dict[str, list[float]] = {}     # per username (accounts mode)
_name_locked: dict[str, float] = {}
_MAX_NAMES = 500                  # names tracked at once (a guesser can invent many)
SIGNUP_KEY = "\0signup"           # the sign-up password's own count

# A theme switch reloads the page (Streamlit reads its theme only when a page
# loads), and a reload is a new session: without this it asked for the
# password again. Just before that one reload the page gets a resume ticket:
# random, good once, for RESUME_TTL_S, in a cookie of its own that the
# reloaded page sends back. Kept here hashed, in memory only, with the
# account it logs back in; a restart or a log-out drops them.
RESUME_COOKIE = "sv_resume"
RESUME_TTL_S = 60
_tickets: dict[str, tuple[float, str]] = {}   # sha256 of a ticket → (expires, username)

USER_KEY = "_user"                # st.session_state: {"username", "role"} with accounts
PW_MARK_KEY = "_pw_mark"          # ... and the mark of the password it was logged in with


def _now() -> float:
    return time.time()


def _minutes(seconds: float) -> int:
    """Whole minutes, rounded up: 20 s left reads "1 min", not "0 min"."""
    return max(1, -(-int(seconds) // 60))


def reset_attempts() -> None:
    """Forget the wrong passwords and lift every lockout (tests; a restart
    does the same)."""
    global _locked_until
    with _lock:
        _fails.clear()
        _locked_until = 0.0
        _name_fails.clear()
        _name_locked.clear()


def _locked_for(now: float, name: str | None = None) -> float:
    """Seconds the gate stays locked (for `name`, with accounts); 0 when open."""
    with _lock:
        left = _locked_until - now
        if name is not None:
            left = max(left, _name_locked.get(name, 0.0) - now)
        return max(left, 0.0)


def _record_failure(now: float, name: str | None = None) -> None:
    """A wrong password. With `name` (accounts mode) it counts for that name
    and towards GLOBAL_MAX_TRIES; without, towards MAX_TRIES for everyone."""
    global _locked_until
    with _lock:
        _fails[:] = [t for t in _fails if now - t < LOCKOUT_S] + [now]
        if len(_fails) >= (MAX_TRIES if name is None else GLOBAL_MAX_TRIES):
            _locked_until = now + LOCKOUT_S
            _fails.clear()
        if name is None:
            return
        for k in [k for k, ts in _name_fails.items() if now - ts[-1] >= LOCKOUT_S]:
            del _name_fails[k]
        for k in [k for k, t in _name_locked.items() if t <= now]:
            del _name_locked[k]
        while len(_name_fails) >= _MAX_NAMES and name not in _name_fails:
            del _name_fails[next(iter(_name_fails))]
        mine = [t for t in _name_fails.get(name, []) if now - t < LOCKOUT_S] + [now]
        if len(mine) >= MAX_TRIES:
            _name_locked[name] = now + LOCKOUT_S
            _name_fails.pop(name, None)
        else:
            _name_fails[name] = mine


def _clear_failures(name: str | None = None) -> None:
    with _lock:
        if name is None:
            _fails.clear()
        else:
            _name_fails.pop(name, None)


def idle_limit_s() -> float:
    """Seconds of inactivity before the password is asked again; 0 = never."""
    try:
        minutes = float(os.getenv("SESSION_IDLE_MINUTES", DEFAULT_IDLE_MIN))
    except ValueError:
        minutes = DEFAULT_IDLE_MIN
    return max(minutes, 0.0) * 60


def weak_password(password: str) -> bool:
    return 0 < len(password or "") < MIN_PASSWORD_LEN


# ── Which gate ───────────────────────────────────────────────────────────────
def signup_password() -> str:
    import config
    return getattr(config, "SIGNUP_PASSWORD", "") or ""


def mode() -> str:
    """"accounts", "password" (one shared DASHBOARD_PASSWORD) or "open"."""
    import config
    from database import accounts
    if signup_password() or accounts.count():
        return "accounts"
    return "password" if config.DASHBOARD_PASSWORD else "open"


def current_user() -> dict | None:
    """{"username", "role"} of the account logged in here, or None (no
    accounts, or not logged in)."""
    try:
        user = st.session_state.get(USER_KEY)
    except Exception:
        return None
    return user if isinstance(user, dict) else None


# ── Resume tickets (a theme switch's reload) ─────────────────────────────────
def _digest(ticket: str) -> str:
    import hashlib
    return hashlib.sha256(ticket.encode()).hexdigest()


def issue_resume_ticket() -> str:
    """A ticket that logs the next page load back in, once, within
    RESUME_TTL_S. Only for a session that is logged in."""
    import secrets
    user = (current_user() or {}).get("username", "")
    ticket = secrets.token_urlsafe(32)
    now = _now()
    with _lock:
        for k in [k for k, (t, _u) in _tickets.items() if t <= now]:
            del _tickets[k]
        _tickets[_digest(ticket)] = (now + RESUME_TTL_S, user)
    return ticket


def _redeem(ticket: str | None) -> tuple[bool, str]:
    import re
    # The cookie comes from the browser: only something shaped like a ticket
    # (token_urlsafe(32): 43 characters of A–Z a–z 0–9 - _) is looked up.
    if not isinstance(ticket, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", ticket):
        return False, ""
    with _lock:
        expires, user = _tickets.pop(_digest(ticket), (0.0, ""))
    return expires > _now(), user


def redeem_resume_ticket(ticket: str | None) -> bool:
    """True, once, for a ticket issued here that hasn't expired."""
    return _redeem(ticket)[0]


def _resume_cookie() -> str | None:
    """The resume ticket the page sent with its first request, if any."""
    try:
        return st.context.cookies.get(RESUME_COOKIE)
    except Exception:
        return None


# ── Logging in and out ───────────────────────────────────────────────────────
def _start(account: dict | None) -> None:
    """Log this browser session in (as `account`, with accounts)."""
    if account is not None:
        from dashboard import filters, prefs
        # The previous person's look and filters go; the account's own are
        # read on the next run.
        for k in (*prefs.CHOICES, *filters.DEFAULTS, "fl_saved_pick"):
            st.session_state.pop(k, None)
        st.session_state[USER_KEY] = {"username": account["username"], "role": account["role"]}
        # The account's theme may not be the one on screen: if the page
        # must reload to show it, the reload takes a resume ticket.
        st.session_state["_theme_reload"] = True
    st.session_state["_authed"] = True
    st.session_state["_last_active"] = _now()


def log_out() -> None:
    """End this browser session's login (and its resume tickets not yet used).
    With accounts, everything this session held goes with it, so the next
    person to log in on this browser starts from their own settings."""
    user = (current_user() or {}).get("username", "")
    if current_user() is not None:
        st.session_state.clear()
    else:
        for k in ("_authed", "_last_active"):
            st.session_state.pop(k, None)
    with _lock:
        for k in [k for k, (_t, u) in _tickets.items() if u == user]:
            del _tickets[k]


def logout_button() -> None:
    """🔒 LOG OUT in the sidebar, shown only when there is a login."""
    if st.session_state.get("_mode", "open") == "open" or not st.session_state.get("_authed"):
        return
    user = current_user()
    st.sidebar.button("🔒 LOG OUT" + (f" · {user['username']}" if user else ""), key="logout",
                      on_click=log_out, width="stretch")


def resume_session() -> None:
    """Before the page is drawn: who is logged in on this browser session.
    Logs out a session idle too long, or whose account was disabled or
    removed (re-read on every run, so it takes effect at the next click), and
    logs back in a page reloaded with a resume ticket."""
    m = mode()
    st.session_state["_mode"] = m
    if m == "open":
        return
    if st.session_state.get("_authed"):
        limit, now = idle_limit_s(), _now()
        last = st.session_state.get("_last_active", now)
        if limit and now - last > limit:
            log_out()
            st.session_state["_mode"] = m
            st.session_state["_timed_out"] = True
            return
        if m == "accounts":
            from database import accounts
            user = current_user()
            account = accounts.get(user["username"]) if user else None
            mark = accounts.password_mark(user["username"]) if account else ""
            # A password is changed because someone else may know it: a page
            # opened with the old one is logged out too.
            if (not account or account["disabled"]
                    or st.session_state.setdefault(PW_MARK_KEY, mark) != mark):
                log_out()
                st.session_state["_mode"] = m
                return
            st.session_state[USER_KEY] = {"username": account["username"],
                                          "role": account["role"]}
        st.session_state["_last_active"] = now
        return
    # Back from the reload a theme switch makes: logged in still.
    ok, username = _redeem(_resume_cookie())
    if not ok:
        return
    if m == "accounts":
        from database import accounts
        account = accounts.get(username) if username else None
        if not account or account["disabled"]:
            return
        st.session_state[USER_KEY] = {"username": account["username"], "role": account["role"]}
    elif username:
        return
    st.session_state["_authed"] = True
    st.session_state["_last_active"] = _now()


def require_password() -> None:
    """Stop the page at the login unless this session is logged in (see
    resume_session). Without accounts or a password the dashboard is open to
    anyone who can reach its port — fine on 127.0.0.1, not on a network: its
    buttons spend paid API credits, and it shows deal notes and the buyer
    names in contract drafts."""
    if "_mode" not in st.session_state:
        resume_session()
    m = st.session_state.get("_mode", "open")
    if m == "open":
        return
    if st.session_state.get("_authed"):
        if m == "password":
            from config import DASHBOARD_PASSWORD
            if weak_password(DASHBOARD_PASSWORD) and not st.session_state.get("_weak_warned"):
                st.session_state["_weak_warned"] = True
                st.warning(f"DASHBOARD_PASSWORD is shorter than {MIN_PASSWORD_LEN} characters. "
                           "Use a longer one in .env (a few unrelated words), then restart.")
        return
    st.markdown('<div class="wordmark">MFC PROPERTY</div>', unsafe_allow_html=True)
    if st.session_state.pop("_timed_out", False):
        st.info("Logged out after a while without activity. "
                + ("Log in again." if m == "accounts" else "Enter the password again."))
    if m == "accounts":
        _accounts_page()
    else:
        _password_page()
    # Who runs the dashboard and what happens to data: readable before login.
    from dashboard import legal
    legal.render_footer()
    st.stop()


def _slow_no(message: str) -> None:
    time.sleep(WRONG_PASSWORD_DELAY_S)      # slows guessing
    st.error(message)


def _password_page() -> None:
    """One shared password (DASHBOARD_PASSWORD)."""
    import hmac
    from config import DASHBOARD_PASSWORD
    with st.form("login"):
        typed = st.text_input("Password", type="password", key="login_pw")
        entered = st.form_submit_button("ENTER")
    if not entered:
        return
    wait = _locked_for(_now())
    if wait:
        st.error(f"Too many wrong passwords. Try again in {_minutes(wait)} min.")
        return
    if hmac.compare_digest(typed.encode(), DASHBOARD_PASSWORD.encode()):
        _clear_failures()
        _start(None)
        st.rerun()
    _record_failure(_now())
    # The attempt is logged, never what was typed.
    log.warning("Dashboard login: wrong password")
    wait = _locked_for(_now())
    _slow_no(f"Wrong password. Too many tries: locked for {_minutes(wait)} min."
             if wait else "Wrong password.")


def _accounts_page() -> None:
    """Log in with a username and password; while SIGNUP_PASSWORD is set,
    create an account with it."""
    from database import accounts
    with st.form("login"):
        name = st.text_input("Username", key="login_user", autocomplete="username")
        typed = st.text_input("Password", type="password", key="login_pw",
                              autocomplete="current-password")
        entered = st.form_submit_button("LOG IN")
    if entered:
        _log_in(name, typed)
    signup = signup_password()
    if not signup:
        return
    first = accounts.count() == 0
    with st.expander("Create an account", icon=":material/person_add:", expanded=first):
        st.markdown('<div class="muted">You need the sign-up password the owner gave you. '
                    + ("<b>No account exists yet: the first one made is the admin</b> (it runs "
                       "what costs money and manages the others). " if first else "")
                    + f"Choose your own password, at least {accounts.MIN_PASSWORD_LEN} "
                    "characters.</div>", unsafe_allow_html=True)
        with st.form("signup"):
            code = st.text_input("Sign-up password", type="password", key="signup_code",
                                 autocomplete="off")
            new_name = st.text_input("Username", key="signup_user", autocomplete="username",
                                     help="3 to 32 characters: letters, digits, dots, dashes "
                                          "or underscores. Not case-sensitive.")
            pw1 = st.text_input("Your password", type="password", key="signup_pw",
                                autocomplete="new-password")
            pw2 = st.text_input("The same password again", type="password", key="signup_pw2",
                                autocomplete="new-password")
            made = st.form_submit_button("CREATE ACCOUNT")
        if made:
            _sign_up(signup, code, new_name, pw1, pw2)


def _log_in(name: str, typed: str) -> None:
    from database import accounts
    key = accounts.normalize(name)
    wait = _locked_for(_now(), key)
    if wait:
        st.error(f"Too many wrong passwords. Try again in {_minutes(wait)} min.")
        return
    account = accounts.authenticate(name, typed)
    if account:
        _clear_failures(key)
        _start(account)
        st.rerun()
    _record_failure(_now(), key)
    # Neither the name nor the password typed is logged: a password typed
    # into the name field would end up in the log.
    log.warning("Dashboard login: wrong username or password")
    wait = _locked_for(_now(), key)
    _slow_no("Wrong username or password."
             + (f" Too many tries: locked for {_minutes(wait)} min." if wait else ""))


def _sign_up(signup: str, code: str, name: str, pw1: str, pw2: str) -> None:
    import hmac
    import config
    from database import accounts
    wait = _locked_for(_now(), SIGNUP_KEY)
    if wait:
        st.error(f"Too many wrong sign-up passwords. Try again in {_minutes(wait)} min.")
        return
    if not hmac.compare_digest((code or "").encode(), signup.encode()):
        _record_failure(_now(), SIGNUP_KEY)
        log.warning("Dashboard sign-up: wrong sign-up password")
        _slow_no("Wrong sign-up password.")
        return
    if pw1 != pw2:
        st.error("The two passwords differ.")
        return
    try:
        account = accounts.create(name, pw1, signup, config.DASHBOARD_PASSWORD)
    except accounts.AccountError as e:
        st.error(str(e))
        return
    log.info(f"Dashboard: account {account['username']} created ({account['role']})")
    _start(account)
    st.rerun()
