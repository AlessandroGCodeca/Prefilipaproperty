"""
database/accounts.py — the people who can log in, each with their own
password (dashboard/login.py, "accounts mode": SIGNUP_PASSWORD is set or an
account exists).

An account is a username, a scrypt hash of its password (never the password),
a role and when it last logged in. The first account made is the admin: it
runs whatever spends paid API credits or changes shared settings, and
manages the others; everyone after it is a member. The last admin can't be
removed, disabled or made a member, so the dashboard always has one.

Recovery from a terminal (in Docker: docker compose exec -it dashboard …):

    python -m database.accounts list
    python -m database.accounts reset-password NAME      (asks for the new one)
    python -m database.accounts make-admin NAME | make-member NAME
    python -m database.accounts disable NAME | enable NAME | delete NAME
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import re
import sys
from datetime import datetime, timezone

import database as _db

ROLES = ("admin", "member")
MIN_PASSWORD_LEN = 12
USERNAME_RE = re.compile(r"[a-z0-9][a-z0-9._-]{2,31}")

# scrypt with 16 MB of memory a guess: about 50 ms here, far slower for a
# guesser with the database. The parameters are stored with each hash, so
# they can be raised later without breaking the old ones.
_N, _R, _P, _DKLEN = 2 ** 14, 8, 1, 32
_MAXMEM = 64 * 1024 * 1024


class AccountError(ValueError):
    """What was wrong, in a sentence the page can show."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ── Passwords ────────────────────────────────────────────────────────────────
def _b64(b: bytes) -> str:
    return base64.b64encode(b).decode()


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    dk = hashlib.scrypt(password.encode(), salt=salt, n=_N, r=_R, p=_P, dklen=_DKLEN,
                        maxmem=_MAXMEM)
    return f"scrypt${_N}${_R}${_P}${_b64(salt)}${_b64(dk)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        kind, n, r, p, salt, dk = (stored or "").split("$")
        if kind != "scrypt":
            return False
        want = base64.b64decode(dk)
        got = hashlib.scrypt((password or "").encode(), salt=base64.b64decode(salt),
                             n=int(n), r=int(r), p=int(p), dklen=len(want), maxmem=_MAXMEM)
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(got, want)


_dummy_hash: str | None = None


def _waste_a_check(password: str) -> None:
    """As long as a real check, for a name with no account: how long a login
    takes doesn't tell a guesser which names exist."""
    global _dummy_hash
    if _dummy_hash is None:
        _dummy_hash = hash_password("not a real account")
    verify_password(password, _dummy_hash)


def normalize(username: str) -> str:
    return (username or "").strip().lower()


def username_problem(username: str) -> str | None:
    if not USERNAME_RE.fullmatch(normalize(username)):
        return ("A username is 3 to 32 characters: letters, digits, dots, dashes or "
                "underscores, starting with a letter or digit.")
    return None


def password_problem(password: str, username: str = "", *avoid: str) -> str | None:
    """Why `password` won't do, or None. `avoid`: passwords it must not be
    (the sign-up password, the old shared one)."""
    if len(password or "") < MIN_PASSWORD_LEN:
        return (f"Use at least {MIN_PASSWORD_LEN} characters: a few unrelated words are easy "
                "to remember and hard to guess.")
    if len(normalize(username)) >= 4 and normalize(username) in password.lower():
        return "Don't put your username in your password."
    if any(a and hmac.compare_digest(password.encode(), a.encode()) for a in avoid):
        return "Choose a password of your own, not the shared one."
    return None


# ── The table ────────────────────────────────────────────────────────────────
def _ensure(conn) -> None:
    conn.execute("CREATE TABLE IF NOT EXISTS accounts ("
                 "username TEXT PRIMARY KEY, pw_hash TEXT NOT NULL, "
                 "role TEXT NOT NULL DEFAULT 'member', disabled INTEGER NOT NULL DEFAULT 0, "
                 "created_at TEXT NOT NULL, last_login_at TEXT)")


_PUBLIC = "username, role, disabled, created_at, last_login_at"


def count() -> int:
    """How many accounts there are. A database that can't be read raises:
    the login then fails closed instead of falling back to no login."""
    conn = _db.get_conn()
    try:
        _ensure(conn)
        return conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0]
    finally:
        conn.close()


def get(username: str) -> dict | None:
    """The account without its hash, or None."""
    conn = _db.get_conn()
    try:
        _ensure(conn)
        row = conn.execute(f"SELECT {_PUBLIC} FROM accounts WHERE username = ?",
                           (normalize(username),)).fetchone()
    finally:
        conn.close()
    return dict(row) if row else None


def list_accounts() -> list[dict]:
    conn = _db.get_conn()
    try:
        _ensure(conn)
        rows = conn.execute(f"SELECT {_PUBLIC} FROM accounts "
                            "ORDER BY role = 'admin' DESC, username").fetchall()
    finally:
        conn.close()
    return [dict(r) for r in rows]


def authenticate(username: str, password: str) -> dict | None:
    """The account if the password is right and it isn't disabled; None
    otherwise, whatever the reason (the page says the same either way)."""
    name = normalize(username)
    conn = _db.get_conn()
    try:
        _ensure(conn)
        row = conn.execute("SELECT pw_hash, disabled FROM accounts WHERE username = ?",
                           (name,)).fetchone()
        if not row:
            _waste_a_check(password)
            return None
        if not verify_password(password, row["pw_hash"]) or row["disabled"]:
            return None
        conn.execute("UPDATE accounts SET last_login_at = ? WHERE username = ?", (_now(), name))
        conn.commit()
    finally:
        conn.close()
    return get(name)


def create(username: str, password: str, *avoid: str) -> dict:
    """Make an account. The first one is the admin. Raises AccountError with
    what to fix."""
    name = normalize(username)
    problem = username_problem(name) or password_problem(password, name, *avoid)
    if problem:
        raise AccountError(problem)
    pw_hash = hash_password(password)
    conn = _db.get_conn()
    try:
        _ensure(conn)
        # One writer at a time: two first sign-ups at once can't both be admin.
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute("SELECT 1 FROM accounts WHERE username = ?", (name,)).fetchone():
            conn.rollback()
            raise AccountError("That username is taken.")
        first = conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0] == 0
        conn.execute("INSERT INTO accounts (username, pw_hash, role, created_at) "
                      "VALUES (?, ?, ?, ?)", (name, pw_hash, "admin" if first else "member", _now()))
        if first:
            # The settings kept before there were accounts were the owner's.
            from database.personal import adopt_unowned
            adopt_unowned(conn, name)
        conn.commit()
    finally:
        conn.close()
    return get(name)


def _admins_left_without(conn, name: str) -> int:
    return conn.execute("SELECT COUNT(*) FROM accounts WHERE role = 'admin' AND disabled = 0 "
                        "AND username != ?", (name,)).fetchone()[0]


def _change(name: str, sql: str, args: tuple, keeps_admin: bool) -> None:
    name = normalize(name)
    conn = _db.get_conn()
    try:
        _ensure(conn)
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT role, disabled FROM accounts WHERE username = ?",
                           (name,)).fetchone()
        if not row:
            conn.rollback()
            raise AccountError(f"No account named {name}.")
        if (not keeps_admin and row["role"] == "admin" and not row["disabled"]
                and _admins_left_without(conn, name) == 0):
            conn.rollback()
            raise AccountError("That is the only admin: make someone else admin first.")
        conn.execute(sql, args)
        conn.commit()
    finally:
        conn.close()


def set_password(username: str, password: str, *avoid: str) -> None:
    name = normalize(username)
    problem = password_problem(password, name, *avoid)
    if problem:
        raise AccountError(problem)
    _change(name, "UPDATE accounts SET pw_hash = ? WHERE username = ?",
            (hash_password(password), name), keeps_admin=True)


def set_role(username: str, role: str) -> None:
    if role not in ROLES:
        raise AccountError(f"A role is {' or '.join(ROLES)}.")
    name = normalize(username)
    _change(name, "UPDATE accounts SET role = ? WHERE username = ?", (role, name),
            keeps_admin=role == "admin")


def set_disabled(username: str, disabled: bool) -> None:
    name = normalize(username)
    _change(name, "UPDATE accounts SET disabled = ? WHERE username = ?",
            (1 if disabled else 0, name), keeps_admin=not disabled)


def delete(username: str) -> None:
    """Remove the account and its own filters, saved searches and look. What
    it did to the shared deals stays, with its name."""
    name = normalize(username)
    _change(name, "DELETE FROM accounts WHERE username = ?", (name,), keeps_admin=False)
    from database.personal import forget
    conn = _db.get_conn()
    try:
        forget(conn, name)
        conn.commit()
    finally:
        conn.close()


def password_mark(username: str) -> str:
    """A short digest of the account's stored hash: it changes with the
    password, so a page can tell that it was logged in with an older one."""
    conn = _db.get_conn()
    try:
        _ensure(conn)
        row = conn.execute("SELECT pw_hash FROM accounts WHERE username = ?",
                           (normalize(username),)).fetchone()
    finally:
        conn.close()
    return hashlib.sha256(row["pw_hash"].encode()).hexdigest()[:16] if row else ""


def check_password(username: str, password: str) -> bool:
    """Is it this account's password? (Changing one's own password asks for
    the current one.) Unlike authenticate(), records no login."""
    conn = _db.get_conn()
    try:
        _ensure(conn)
        row = conn.execute("SELECT pw_hash FROM accounts WHERE username = ?",
                           (normalize(username),)).fetchone()
    finally:
        conn.close()
    if not row:
        _waste_a_check(password)
        return False
    return verify_password(password, row["pw_hash"])


# ── From a terminal ──────────────────────────────────────────────────────────
def main(argv: list[str]) -> int:
    import getpass
    usage = ("usage: python -m database.accounts list | reset-password NAME | make-admin NAME |"
             " make-member NAME | disable NAME | enable NAME | delete NAME")
    if not argv or argv[0] not in ("list", "reset-password", "make-admin", "make-member",
                                   "disable", "enable", "delete"):
        print(usage)
        return 2
    cmd, name = argv[0], (argv[1] if len(argv) > 1 else "")
    if cmd == "list":
        for a in list_accounts():
            print(f"{a['username']:<32} {a['role']:<7} "
                  f"{'disabled' if a['disabled'] else 'active  '} "
                  f"last login {a['last_login_at'] or 'never'}")
        return 0
    if not name:
        print(usage)
        return 2
    try:
        if cmd == "reset-password":
            pw = getpass.getpass(f"New password for {name}: ")
            if pw != getpass.getpass("Again: "):
                print("The two didn't match; nothing changed.")
                return 1
            set_password(name, pw)
        elif cmd in ("make-admin", "make-member"):
            set_role(name, cmd.removeprefix("make-"))
        elif cmd in ("disable", "enable"):
            set_disabled(name, cmd == "disable")
        else:
            delete(name)
    except AccountError as e:
        print(e)
        return 1
    print("Done.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
