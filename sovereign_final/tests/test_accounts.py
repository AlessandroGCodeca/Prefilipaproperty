"""
Accounts: several people, each with their own login (database/accounts.py,
dashboard/login.py), one shared pipeline that says who did what
(database/personal.py), their own filters and look, and the paid and shared
actions kept for the admin (dashboard/access.py).
"""

import json
import logging

import pytest

import tests.test_app_smoke as smoke

db = smoke.db
populated_db = smoke.populated_db

SIGNUP = "the three of us know this"
PW = {"alex": "correct horse battery", "bea": "blue paper lantern sky",
      "cyd": "seven quiet orange boats"}


@pytest.fixture(autouse=True)
def _fresh_gate(monkeypatch):
    from dashboard import login
    login.reset_attempts()
    monkeypatch.setattr(login, "WRONG_PASSWORD_DELAY_S", 0)
    with login._lock:
        login._tickets.clear()
    yield
    login.reset_attempts()


@pytest.fixture
def signup(monkeypatch):
    import config
    monkeypatch.setattr(config, "SIGNUP_PASSWORD", SIGNUP)
    monkeypatch.setattr(config, "DASHBOARD_PASSWORD", "")


def _ok(at):
    assert not at.exception, [e.value for e in at.exception]
    return at


def _button(at, label, where=None):
    return next(b for b in (where or at).button if b.label == label)


def _sign_up(at, name, pw=None, code=SIGNUP, again=None):
    pw = pw or PW[name]
    at.text_input(key="signup_code").input(code)
    at.text_input(key="signup_user").input(name)
    at.text_input(key="signup_pw").input(pw)
    at.text_input(key="signup_pw2").input(again if again is not None else pw)
    return _ok(_button(at, "CREATE ACCOUNT").click().run())


def _log_in(at, name, pw=None):
    at.text_input(key="login_user").input(name)
    at.text_input(key="login_pw").input(pw if pw is not None else PW[name])
    return _ok(_button(at, "LOG IN").click().run())


def _log_out(at):
    btn = next(b for b in at.sidebar.button if b.label.startswith("🔒 LOG OUT"))
    return _ok(btn.click().run())


def _accounts(*names):
    """Make the accounts directly (the first is the admin)."""
    from database import accounts
    for n in names:
        accounts.create(n, PW[n])


# ── Storage ──────────────────────────────────────────────────────────────────
def test_a_password_is_kept_as_a_salted_scrypt_hash():
    from database import accounts
    h1, h2 = accounts.hash_password(PW["alex"]), accounts.hash_password(PW["alex"])
    assert h1.startswith("scrypt$16384$8$1$") and h1 != h2          # its own salt
    assert PW["alex"] not in h1
    assert accounts.verify_password(PW["alex"], h1)
    assert not accounts.verify_password(PW["bea"], h1)
    for broken in ("", "plain", "scrypt$x$8$1$aa$bb", "bcrypt$1$2$3$4$5", None):
        assert not accounts.verify_password(PW["alex"], broken)


def test_the_first_account_is_the_admin_and_the_rest_members(db):
    from database import accounts
    assert accounts.count() == 0
    assert accounts.create("Alex", PW["alex"])["role"] == "admin"
    assert accounts.create("bea", PW["bea"])["role"] == "member"
    assert [a["username"] for a in accounts.list_accounts()] == ["alex", "bea"]
    with pytest.raises(accounts.AccountError, match="taken"):
        accounts.create("ALEX", "another long password")
    row = db.get_conn().execute("SELECT pw_hash FROM accounts WHERE username='alex'").fetchone()
    assert row[0].startswith("scrypt$")
    assert "pw_hash" not in accounts.get("alex")


@pytest.mark.parametrize("name,pw,why", [
    ("al", PW["alex"], "3 to 32"),
    ("a b", PW["alex"], "3 to 32"),
    ("-alex", PW["alex"], "3 to 32"),
    ("x" * 33, PW["alex"], "3 to 32"),
    ("alex", "too short", "at least 12"),
    ("alex", "alex is my name ok", "username"),
    ("alex", SIGNUP, "not the shared one"),
])
def test_what_an_account_must_be(db, name, pw, why):
    from database import accounts
    with pytest.raises(accounts.AccountError, match=why):
        accounts.create(name, pw, SIGNUP)
    assert accounts.count() == 0


def test_authenticate(db):
    from database import accounts
    _accounts("alex", "bea")
    assert accounts.get("alex")["last_login_at"] is None
    assert accounts.authenticate(" ALEX ", PW["alex"])["username"] == "alex"
    assert accounts.get("alex")["last_login_at"]
    assert accounts.authenticate("alex", PW["bea"]) is None
    assert accounts.authenticate("nobody", PW["alex"]) is None
    accounts.set_disabled("bea", True)
    assert accounts.authenticate("bea", PW["bea"]) is None
    accounts.set_disabled("bea", False)
    assert accounts.authenticate("bea", PW["bea"])


def test_there_is_always_an_admin(db):
    from database import accounts
    _accounts("alex", "bea")
    for change in (lambda: accounts.set_role("alex", "member"),
                   lambda: accounts.set_disabled("alex", True),
                   lambda: accounts.delete("alex")):
        with pytest.raises(accounts.AccountError, match="only admin"):
            change()
    accounts.set_role("bea", "admin")
    accounts.set_role("alex", "member")                 # now bea is admin
    assert accounts.get("alex")["role"] == "member"
    with pytest.raises(accounts.AccountError, match="role"):
        accounts.set_role("bea", "owner")
    with pytest.raises(accounts.AccountError, match="No account"):
        accounts.delete("nobody")


def test_deleting_an_account_drops_its_settings_and_keeps_what_it_did(db, monkeypatch):
    from database import accounts, personal
    _accounts("alex", "bea")
    monkeypatch.setattr(personal, "actor", lambda: "bea")
    db.set_deal_stage("x1", "VIEWING", "bea's note")
    conn = db.get_conn()
    conn.execute("INSERT INTO app_state (key, value) VALUES ('filters_last:bea', '{}'), "
                 "('pref_theme:bea', 'light'), ('pref_theme:xbea', 'dark')")
    personal.ensure_saved_searches(conn)
    conn.execute("INSERT INTO saved_searches VALUES ('bea', 'cheap', '{}', 'now')")
    conn.commit()
    conn.close()
    accounts.delete("bea")
    conn = db.get_conn()
    keys = {r[0] for r in conn.execute("SELECT key FROM app_state")}
    assert "filters_last:bea" not in keys and "pref_theme:bea" not in keys
    assert "pref_theme:xbea" in keys                        # another name
    assert conn.execute("SELECT COUNT(*) FROM saved_searches WHERE owner='bea'").fetchone()[0] == 0
    conn.close()
    assert db.get_deal_stage_history("x1")[0]["by_user"] == "bea"


def test_the_owner_keeps_the_filters_and_searches_from_before_accounts(db):
    """The first account starts with what the dashboard remembered before:
    the old one-list table gains an owner, and the old rows are copied."""
    conn = db.get_conn()
    conn.execute("DROP TABLE IF EXISTS saved_searches")
    conn.execute("CREATE TABLE saved_searches (name TEXT PRIMARY KEY, filters TEXT NOT NULL, "
                 "saved_at TEXT NOT NULL)")
    conn.execute("INSERT INTO saved_searches VALUES ('Bratislava 2-room', '{}', 'then')")
    conn.execute("CREATE TABLE IF NOT EXISTS app_state (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("INSERT OR REPLACE INTO app_state VALUES "
                 "('filters_last', '{\"fl_max_price\": 150000}'), "
                 "('pref_theme', 'light'), ('prefs_other', 'x'), ('lv_rules_sk', '3')")
    conn.commit()
    conn.close()
    _accounts("alex", "bea")
    conn = db.get_conn()
    state = dict(conn.execute("SELECT key, value FROM app_state").fetchall())
    searches = conn.execute("SELECT owner, name FROM saved_searches ORDER BY owner").fetchall()
    conn.close()
    assert state["filters_last:alex"] == '{"fl_max_price": 150000}'
    assert state["pref_theme:alex"] == "light"
    assert "prefs_other:alex" not in state and "lv_rules_sk:alex" not in state
    assert not any(k.endswith(":bea") for k in state)       # only the first account
    assert [tuple(r) for r in searches] == [("", "Bratislava 2-room"),
                                            ("alex", "Bratislava 2-room")]


def test_the_data_export_lists_accounts_without_their_hashes(db, tmp_path, monkeypatch):
    from database import accounts
    from modules import backup
    monkeypatch.setattr(backup, "BACKUP_DIR", str(tmp_path / "backups"))
    _accounts("alex")
    path = backup.export_user_data()
    out = json.load(open(path, encoding="utf-8"))
    assert out["accounts"] == [{k: v for k, v in accounts.get("alex").items()}]
    assert "scrypt" not in open(path, encoding="utf-8").read()


def test_the_recovery_commands(db, monkeypatch, capsys):
    from database import accounts
    _accounts("alex", "bea")
    assert accounts.main([]) == 2
    assert accounts.main(["make-admin", "bea"]) == 0
    assert accounts.get("bea")["role"] == "admin"
    assert accounts.main(["disable", "bea"]) == 0 and accounts.get("bea")["disabled"]
    assert accounts.main(["enable", "bea"]) == 0 and not accounts.get("bea")["disabled"]
    typed = iter(["a brand new password", "a brand new password"])
    monkeypatch.setattr("getpass.getpass", lambda prompt="": next(typed))
    assert accounts.main(["reset-password", "alex"]) == 0
    assert accounts.authenticate("alex", "a brand new password")
    typed = iter(["one long password ok", "another long password"])
    assert accounts.main(["reset-password", "alex"]) == 1      # didn't match
    assert accounts.main(["delete", "nobody"]) == 1
    assert accounts.main(["list"]) == 0
    out = capsys.readouterr().out
    assert "alex" in out and "bea" in out and "scrypt" not in out


# ── Signing up and logging in ────────────────────────────────────────────────
def test_signing_up_with_the_shared_password(db, signup):
    from database import accounts
    at = _ok(smoke.run_app())
    assert not at.tabs
    assert at.text_input(key="login_user") and at.text_input(key="signup_code")
    assert "first one made is the admin" in smoke.markdown_of(at)
    _sign_up(at, "alex", code="a wrong guess here")
    assert any("Wrong sign-up password" in e.value for e in at.error)
    assert accounts.count() == 0 and not at.tabs
    _sign_up(at, "alex", again="not the same password")
    assert any("differ" in e.value for e in at.error) and accounts.count() == 0
    _sign_up(at, "alex")
    assert at.tabs                                          # in
    assert at.session_state["_user"] == {"username": "alex", "role": "admin"}
    assert any(b.label == "🔒 LOG OUT · alex" for b in at.sidebar.button)


def test_a_second_person_is_a_member_and_logs_in_with_their_own_password(db, signup):
    _accounts("alex")
    at = _ok(smoke.run_app())
    assert "first one made is the admin" not in smoke.markdown_of(at)
    _sign_up(at, "bea")
    assert at.session_state["_user"]["role"] == "member"
    _log_out(at)
    assert not at.tabs
    _log_in(at, "bea", PW["alex"])                          # someone else's password
    assert not at.tabs and any("Wrong username or password" in e.value for e in at.error)
    _log_in(at, "bea")
    assert at.tabs and at.session_state["_user"]["username"] == "bea"


def test_closing_sign_up_keeps_the_accounts_and_ignores_the_old_password(db, monkeypatch):
    import config
    _accounts("alex")
    monkeypatch.setattr(config, "SIGNUP_PASSWORD", "")
    monkeypatch.setattr(config, "DASHBOARD_PASSWORD", "the old shared password")
    at = _ok(smoke.run_app())
    assert not at.tabs
    assert not _has(at, "signup_code")
    assert "Create an account" not in [e.label for e in at.expander]
    _log_in(at, "alex", "the old shared password")
    assert not at.tabs
    _log_in(at, "alex")
    assert at.tabs


def _has(at, key) -> bool:
    try:
        at.text_input(key=key)
        return True
    except KeyError:
        return False


def test_wrong_passwords_lock_that_name_not_everyone(db, signup, caplog):
    from dashboard import login
    _accounts("alex", "bea")
    at = _ok(smoke.run_app())
    with caplog.at_level(logging.WARNING, logger="sovereign"):
        for _ in range(login.MAX_TRIES):
            _log_in(at, "bea", "guess number one two")
    assert any("Too many tries" in e.value for e in at.error)
    _log_in(at, "bea")                                      # the right one waits too
    assert not at.tabs and any("Try again in" in e.value for e in at.error)
    _log_in(at, "alex")                                     # another name doesn't
    assert at.tabs
    assert "wrong username or password" in caplog.text
    assert "guess number one two" not in caplog.text and "bea" not in caplog.text


def test_an_unknown_name_gets_the_same_answer(db, signup):
    _accounts("alex")
    at = _ok(smoke.run_app())
    _log_in(at, "nobody", "whatever it is here")
    assert [e.value for e in at.error] == ["Wrong username or password."]


def test_many_names_hit_the_global_cap(db, signup):
    from dashboard import login
    for i in range(login.GLOBAL_MAX_TRIES):
        login._record_failure(1000.0 + i, f"name{i}")
    assert login._locked_for(1000.0 + login.GLOBAL_MAX_TRIES, "someone-new")
    login.reset_attempts()
    for i in range(login.MAX_TRIES * 3):                    # names tracked are capped
        login._record_failure(2000.0, f"n{i}")
    assert len(login._name_fails) <= login._MAX_NAMES


def test_a_disabled_account_is_logged_out_at_its_next_click(db, signup):
    from database import accounts
    _accounts("alex", "bea")
    at = _ok(smoke.run_app())
    _log_in(at, "bea")
    assert at.tabs
    accounts.set_disabled("bea", True)
    _ok(at.run())
    assert not at.tabs and "_user" not in at.session_state
    _log_in(at, "bea")
    assert not at.tabs


def test_a_role_change_takes_effect_at_the_next_click(db, signup):
    from database import accounts
    _accounts("alex", "bea")
    at = _log_in(_ok(smoke.run_app()), "bea")
    assert _button(at, "RUN EVERYTHING", at.sidebar).disabled
    accounts.set_role("bea", "admin")
    _ok(at.run())
    assert not _button(at, "RUN EVERYTHING", at.sidebar).disabled


def test_logging_out_forgets_the_last_persons_settings(db, signup):
    _accounts("alex", "bea")
    at = _log_in(_ok(smoke.run_app()), "alex")
    at.sidebar.slider(key="fl_max_price").set_value(150_000).run()
    _log_out(at)
    assert "fl_max_price" not in at.session_state and "_user" not in at.session_state
    _log_in(at, "bea")
    assert at.sidebar.slider(key="fl_max_price").value == 300_000      # bea's default


def test_a_theme_switch_keeps_the_login_of_that_person(db, signup, monkeypatch):
    from dashboard import login
    from tests.test_theme_login import _ticket_in_page
    _accounts("alex", "bea")
    at = _log_in(_ok(smoke.run_app()), "bea")
    at.sidebar.radio(key="theme").set_value("light").run()
    ticket = _ticket_in_page(at)
    assert ticket
    monkeypatch.setattr(login, "_resume_cookie", lambda: ticket)
    again = _ok(smoke.run_app())
    assert again.tabs and again.session_state["_user"]["username"] == "bea"
    assert again.sidebar.radio(key="theme").value == "light"           # bea's theme


def test_logging_in_brings_the_accounts_own_theme_and_a_ticket_for_its_reload(db, signup):
    from database import personal
    _accounts("alex", "bea")
    conn = db.get_conn()
    conn.execute("INSERT OR REPLACE INTO app_state VALUES (?, 'light')",
                 (personal.key("pref_theme", "bea"),))
    conn.commit()
    conn.close()
    from tests.test_theme_login import _ticket_in_page
    at = _ok(smoke.run_app())
    assert at.session_state["theme"] == "dark"              # the login page: the default
    _log_in(at, "bea")
    assert at.session_state["theme"] == "light"
    assert _ticket_in_page(at)                              # the reload stays logged in


# ── One pipeline: who did what; own filters ──────────────────────────────────
def test_a_star_given_on_the_page_carries_the_name(populated_db, signup):
    import database
    from database.personal import actor
    _accounts("alex", "bea")
    at = _ok(smoke.run_app())
    _log_in(at, "bea")
    at.session_state["card_g1"] = True
    _ok(at.run())
    _ok(at.button(key="star_g1").click().run())
    conn = database.get_conn()
    assert conn.execute("SELECT by_user FROM starred WHERE listing_id='g1'").fetchone()[0] == "bea"
    conn.close()
    assert actor() == ""                                    # outside the page: nobody
    database.set_deal_stage("g1", "VIEWING")                # from a script: no name
    assert database.get_deal_stage_history("g1")[0]["by_user"] == ""


def test_changes_made_on_the_page_carry_the_name(db, monkeypatch):
    import database
    from database import personal
    from database.deal_docs import add_deal_file, list_deal_files
    from database.starred import set_starred
    from database.viewing import get_viewing, set_viewing
    monkeypatch.setattr(personal, "actor", lambda: "bea")
    database.set_deal_stage("x1", "VIEWING")
    database.add_annotation("x1", "nice light", 7)
    set_viewing("x1", "good", {})
    add_deal_file("x1", "LV", "lv.pdf", b"%PDF")
    set_starred("x1", True)
    assert database.get_deal_stage_history("x1")[0]["by_user"] == "bea"
    assert database.get_annotations("x1")[0]["by_user"] == "bea"
    assert get_viewing("x1")["by_user"] == "bea"
    assert list_deal_files("x1")[0]["by_user"] == "bea"
    conn = database.get_conn()
    assert conn.execute("SELECT by_user FROM starred").fetchone()[0] == "bea"
    conn.close()


def test_the_page_shows_who_wrote_a_note(populated_db, monkeypatch):
    import database
    from database import personal
    monkeypatch.setattr(personal, "actor", lambda: "bea<b>")
    database.add_annotation("g1", "nice light", 7)
    from dashboard.tabs import satellite
    html = []
    monkeypatch.setattr(satellite.st, "markdown", lambda s, **k: html.append(s))
    monkeypatch.setattr(satellite.st, "selectbox", lambda *a, **k: a[1][0])
    monkeypatch.setattr(satellite.st, "button", lambda *a, **k: False)
    monkeypatch.setattr(satellite.st, "slider", lambda *a, **k: 5)
    monkeypatch.setattr(satellite.st, "text_input", lambda *a, **k: "")
    monkeypatch.setattr(satellite.st, "image", lambda *a, **k: None)
    monkeypatch.setattr(satellite.st, "link_button", lambda *a, **k: None)
    monkeypatch.setattr(satellite.st, "info", lambda *a, **k: None)
    monkeypatch.setattr(satellite.st, "columns", lambda n: [_Null(), _Null()])
    import dashboard.photos as photos
    monkeypatch.setattr(photos, "listing_photo", lambda url: None)
    row = database.get_conn().execute("SELECT * FROM listings WHERE id='g1'").fetchone()

    class V:
        data = [dict(row)]
        hidden_note = staticmethod(lambda: "")
        n_hidden = 0
        using_demo = False
    satellite.render(V)
    assert any("bea&lt;b&gt;" in h for h in html)


class _Null:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_each_person_has_their_own_filters_and_saved_searches(db, signup):
    _accounts("alex", "bea")
    at = _log_in(_ok(smoke.run_app()), "alex")
    at.sidebar.slider(key="fl_max_price").set_value(150_000).run()
    at.sidebar.text_input(key="fl_save_name").input("alex cheap").run()
    _ok(_button(at, "Save", at.sidebar).click().run())
    assert at.sidebar.selectbox(key="fl_saved_pick").options == ["alex cheap"]
    # bea, in another browser
    other = _log_in(_ok(smoke.run_app()), "bea")
    assert other.sidebar.slider(key="fl_max_price").value == 300_000
    assert other.sidebar.selectbox(key="fl_saved_pick").options == []
    # alex again, on the phone
    phone = _log_in(_ok(smoke.run_app()), "alex")
    assert phone.sidebar.slider(key="fl_max_price").value == 150_000
    assert phone.sidebar.selectbox(key="fl_saved_pick").options == ["alex cheap"]


# ── What a member may not do ─────────────────────────────────────────────────
PAID = ("RUN EVERYTHING", "FILL MISSING DETAILS", "RENT COMPS", "LV DEBT FILTER",
        "NORMALIZE ADDRESSES", "PARSE DESCRIPTIONS", "RESCORE ALL", "UPDATE TAX RATES",
        "TEST SITES", "TEST TELEGRAM", "SAVE AND RE-SCORE")


def test_a_member_sees_the_runs_but_cannot_start_them(populated_db, signup):
    from modules import jobs
    _accounts("alex", "bea")
    at = _log_in(_ok(smoke.run_app()), "bea")
    for label in PAID:
        assert _button(at, label, at.sidebar).disabled, label
    assert "Running these steps is the admin's" in " ".join(c.value for c in at.sidebar.caption)
    assert jobs.current() is None
    admin = _log_in(_ok(smoke.run_app()), "alex")
    for label in PAID:
        assert not _button(admin, label, admin.sidebar).disabled, label


def test_a_click_that_reaches_the_server_anyway_starts_nothing(monkeypatch):
    """A disabled button is the page's courtesy: the handlers ask again."""
    from types import SimpleNamespace
    from dashboard import access, actions, diagnostics, filters
    from modules import jobs
    monkeypatch.setattr(access, "member", lambda: True)
    started = []
    monkeypatch.setattr(jobs, "start", lambda *a, **k: started.append(a))
    sb = SimpleNamespace(**{k: True for k in (
        "do_all", "do_addr", "do_bazos", "do_cf", "do_desc", "do_dupes", "do_fill", "do_loc",
        "do_lv", "do_nehnut", "do_rent", "do_reparse", "do_rescore", "do_risk", "do_stale",
        "do_tax", "do_topreal", "do_test", "do_test_cz", "do_test_tg")}, cz_clicks=[])
    actions.dispatch(sb)
    diagnostics.render(sb)
    assert started == [] and jobs.current() is None
    monkeypatch.setattr(filters.st, "toast", lambda m: started.append(m))
    monkeypatch.setattr(filters.st, "session_state", {"fl_saved_pick": "x"})
    filters.alert_rule_from_saved()
    assert started == [access.ADMIN_ONLY]


def test_a_member_cannot_spend_from_a_card(populated_db, signup, monkeypatch):
    from modules import llm_enrichment
    monkeypatch.setattr(llm_enrichment, "is_enabled", lambda: True)
    called = []
    monkeypatch.setattr(llm_enrichment, "ask_about_flat",
                        lambda q, f: called.append(q) or {"answer": "x", "used": []})
    _accounts("alex", "bea")
    at = _ok(smoke.run_app(open_cards=("g1",)))
    _log_in(at, "bea")
    at.session_state["card_g1"] = True
    _ok(at.run())
    assert _button(at, "RE-VERIFY LV").disabled
    at.toggle(key="ask_t_g1").set_value(True).run()
    at.text_input(key="ask_q_g1").input("why grade C?").run()
    assert _button(at, "ASK").disabled
    assert called == []


def test_a_member_is_kept_out_of_shared_settings(populated_db, signup):
    from dashboard import access
    from dashboard.tabs import tax_rates  # noqa: F401
    _accounts("alex", "bea")
    at = _log_in(_ok(smoke.run_app()), "bea")
    assert any("Tax rates are the admin's" in i.value for i in at.info)
    assert _button(at, "💾 SAVE RULES").disabled
    assert access.ADMIN_ONLY.startswith("Admin only")


def test_without_accounts_everyone_is_the_admin(db, monkeypatch):
    import config
    from dashboard import access
    monkeypatch.setattr(config, "SIGNUP_PASSWORD", "")
    monkeypatch.setattr(config, "DASHBOARD_PASSWORD", "")
    at = _ok(smoke.run_app())
    assert at.tabs and "_user" not in at.session_state
    assert not _button(at, "RUN EVERYTHING", at.sidebar).disabled
    assert access.admin()                                   # outside the page too
    assert "ACCOUNT" not in [e.label for e in at.sidebar.expander]


# ── ACCOUNT in the sidebar ───────────────────────────────────────────────────
def test_changing_your_own_password(db, signup):
    from database import accounts
    _accounts("alex", "bea")
    at = _log_in(_ok(smoke.run_app()), "bea")
    assert "ACCOUNT" in [e.label for e in at.sidebar.expander]

    def change(old, new, again=None):
        at.sidebar.text_input(key="acct_old").input(old)
        at.sidebar.text_input(key="acct_new1").input(new)
        at.sidebar.text_input(key="acct_new2").input(again or new)
        return _ok(_button(at, "CHANGE PASSWORD", at.sidebar).click().run())
    change("not my password at all", "a better password now")
    assert any("isn't your current password" in e.value for e in at.sidebar.error)
    change(PW["bea"], "short")
    assert any("at least 12" in e.value for e in at.sidebar.error)
    change(PW["bea"], SIGNUP)
    assert any("not the shared one" in e.value for e in at.sidebar.error)
    change(PW["bea"], "a better password now")
    assert any("Password changed" in s.value for s in at.sidebar.success)
    assert accounts.authenticate("bea", "a better password now")
    assert not accounts.authenticate("bea", PW["bea"])
    assert "EVERYONE" not in smoke.markdown_of(at)          # a member manages no one


def test_the_admin_manages_the_others(db, signup):
    from database import accounts
    _accounts("alex", "bea", "cyd")
    at = _log_in(_ok(smoke.run_app()), "alex")
    md = smoke.markdown_of(at)
    assert "EVERYONE" in md and "<b>bea</b> · member" in md and "<b>alex</b> (you) · admin" in md
    assert any("Sign-up is open" in c.value for c in at.sidebar.caption)
    assert at.sidebar.selectbox(key="acct_who").options == ["bea", "cyd"]

    def do(who, what, temp="", sure=True):
        at.sidebar.selectbox(key="acct_who").set_value(who)
        at.sidebar.selectbox(key="acct_what").set_value(what)
        at.sidebar.text_input(key="acct_temp").input(temp)
        at.sidebar.checkbox(key="acct_sure").set_value(sure)
        return _ok(_button(at, "APPLY", at.sidebar).click().run())
    do("bea", "Disable", sure=False)
    assert not accounts.get("bea")["disabled"]
    do("bea", "Disable")
    assert accounts.get("bea")["disabled"]
    do("bea", "Enable")
    do("cyd", "Reset password", temp="given in person ok")
    assert accounts.authenticate("cyd", "given in person ok")
    do("cyd", "Make admin")
    assert accounts.get("cyd")["role"] == "admin"
    do("cyd", "Delete")
    assert accounts.get("cyd") is None


def test_the_privacy_notice_names_accounts():
    from dashboard import legal
    text = legal.privacy_md()
    assert "scrypt hash" in text and "your name next to the deal" in text


def test_the_docs_say_how_to_share_it():
    import os
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

    def read(name):
        return open(os.path.join(root, name), encoding="utf-8").read()
    readme, env = read("README.md"), read(".env.example")
    assert "### Sharing with friends" in readme and "SIGNUP_PASSWORD" in readme
    assert "python -m database.accounts reset-password" in readme
    assert "\nSIGNUP_PASSWORD=\n" in env                    # blank: no accounts by default
