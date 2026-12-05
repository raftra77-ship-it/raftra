"""The operator surface belongs to the addresses in ADMIN_EMAILS, and to nobody else.

Three things are asserted here, and the second is the one that is easy to get wrong.

1. A user cannot reach it. Not a brand, not a creator, not an account holding some other
   role, not an anonymous caller. The routes answer 404, the same as a path that does not
   exist, so the API never confirms this surface is there.

2. The database no longer decides. An account whose users.role is literally 'admin' is
   refused unless its address is on the list, and an account on the list gets in while its
   role is plain 'brand'. That column used to be the gate; moving off it was the point,
   because the set of people who can read every creator's bank details should not be one
   stray UPDATE away from changing - and because granting the role also hands out
   app_is_admin(), the arm in eighteen RLS policies that sees every tenant's rows.

3. It fails closed. An empty or unset ADMIN_EMAILS means nobody, not everybody. A
   deployment that forgets the variable locks the operator out, which is recoverable; the
   other way round opens the payout desk to every signed-in account, which is not.

Roles are supplied by overriding the route dependency, so what is under test is the Python
gate on its own - the same arrangement test_chat_authz.py uses, and for the same reason: a
failure here must not be masked by RLS refusing the row anyway.

    RLS_TEST_DATABASE_URL=postgresql://postgres@127.0.0.1:5432/raftra_rls_test \
        python -m pytest test_admin_authz.py -v
"""
import datetime
import os
from urllib.parse import urlsplit

import pytest

DSN = os.getenv("RLS_TEST_DATABASE_URL")
if not DSN:
    pytest.skip("RLS_TEST_DATABASE_URL is not set", allow_module_level=True)
if urlsplit(DSN).hostname not in ("127.0.0.1", "localhost", "::1"):
    pytest.skip("RLS_TEST_DATABASE_URL must be loopback", allow_module_level=True)

# Before importing `database`, which binds its engine at import time from whatever
# DATABASE_URL holds then. This file sorts first alphabetically, so without this line it
# bound the engine to conftest.py's placeholder and test_auth_real.py and
# test_tenant_bootstrap.py - both of which check that `database` is bound to the test
# database before they run - skipped themselves for the rest of the session. They passed
# individually and vanished from a full run, which is the worst way for a suite to fail.
os.environ["DATABASE_URL"] = DSN

import sqlalchemy as sa                                              # noqa: E402
from fastapi import FastAPI                                          # noqa: E402
from fastapi.testclient import TestClient                            # noqa: E402
from sqlalchemy.orm import sessionmaker                              # noqa: E402

import admin_routes                                                  # noqa: E402
import auth                                                          # noqa: E402
import database                                                      # noqa: E402
import models                                                        # noqa: E402

BRAND, CREATOR, OPERATOR, ODD_ROLE, ROLE_ADMIN = 7001, 7002, 7003, 7004, 7005
REFUSED = (BRAND, CREATOR, ODD_ROLE, ROLE_ADMIN)

OPERATOR_EMAIL = "admingate.operator@t.invalid"

# Every route on the admin router that reads data. Parametrised so a new one added without
# require_admin fails here rather than shipping open.
READ_ROUTES = ("/api/admin/me", "/api/admin/users", "/api/admin/summary",
               "/api/admin/activity")

_engine = sa.create_engine(DSN.replace("postgresql://", "postgresql+psycopg2://", 1))
Session = sessionmaker(bind=_engine)
_session = None


@pytest.fixture(scope="module", autouse=True)
def seeded():
    global _session
    s = _session = Session()
    ids = (BRAND, CREATOR, OPERATOR, ODD_ROLE, ROLE_ADMIN)

    def wipe():
        s.execute(sa.text("DELETE FROM auth_events WHERE user_id IN :v"), {"v": ids})
        s.execute(sa.text("DELETE FROM users WHERE id IN :v"), {"v": ids})
        s.commit()

    wipe()
    s.execute(sa.text(
        "INSERT INTO users (id,email,role,is_active) VALUES "
        "(:b,'admingate.brand@t.invalid','brand',true),"
        "(:c,'admingate.creator@t.invalid','creator',true),"
        # The operator is deliberately role 'brand'. If the gate still consulted the
        # column this user would be refused, and the suite would say so.
        "(:op,:opmail,'brand',true),"
        # Not a role the app can produce. A gate written as "not a creator" rather than
        # "is on the list" would let this through.
        "(:o,'admingate.other@t.invalid','viewer',true),"
        # role='admin' in the database and NOT on the allowlist: the case the move off the
        # column exists to cover.
        "(:ra,'admingate.rolehaver@t.invalid','admin',true)"),
        {"b": BRAND, "c": CREATOR, "op": OPERATOR, "opmail": OPERATOR_EMAIL,
         "o": ODD_ROLE, "ra": ROLE_ADMIN})
    now = datetime.datetime.utcnow()
    s.execute(sa.text(
        "INSERT INTO auth_events (user_id,email,event_type,detail,ip_address,created_at)"
        " VALUES (:b,'admingate.brand@t.invalid','register','role=brand','10.0.0.1',:t1),"
        "        (:b,'admingate.brand@t.invalid','login','role=brand','10.0.0.1',:t2),"
        "        (:c,'admingate.creator@t.invalid','login_failed','bad','10.0.0.2',:t2)"),
        {"b": BRAND, "c": CREATOR, "t1": now - datetime.timedelta(days=2), "t2": now})
    s.commit()
    yield
    wipe()
    s.close()


@pytest.fixture(autouse=True)
def allowlist(monkeypatch):
    """The deployment's ADMIN_EMAILS, as the server would hold it. Spacing and case are
    deliberately untidy: the value is typed into a dashboard by a person."""
    monkeypatch.setenv("ADMIN_EMAILS", "  AdminGate.Operator@T.Invalid , spare@t.invalid ")


def client_as(user_id):
    app = FastAPI()
    app.include_router(admin_routes.router)
    # get_db too, and for the anonymous client as well: database.SessionLocal binds to
    # whatever DATABASE_URL held at import, which conftest.py replaces with a placeholder
    # that points at nothing. Without this the routes answer 500 and a test asserting
    # "not 200" would pass for entirely the wrong reason.
    app.dependency_overrides[database.get_db] = lambda: _session
    if user_id is not None:
        user = _session.get(models.User, user_id)
        app.dependency_overrides[auth.get_current_user] = lambda: user
    return TestClient(app, raise_server_exceptions=False)


# ------------------------------------------------------------------ who is refused

@pytest.mark.parametrize("route", READ_ROUTES)
@pytest.mark.parametrize("user_id", REFUSED)
def test_anyone_not_on_the_list_gets_a_404(route, user_id):
    r = client_as(user_id).get(route)
    assert r.status_code == 404, f"{route} answered {r.status_code}"
    # 404 is the point: a 403 would confirm there is something here.
    assert r.json() == {"detail": "Not Found"}
    assert "@t.invalid" not in r.text


@pytest.mark.parametrize("route", READ_ROUTES)
def test_no_identity_is_refused(route):
    """No dependency override and no header: get_current_user runs for real and 401s."""
    r = client_as(None).get(route)
    assert r.status_code == 401, f"{route} answered {r.status_code}"


def test_the_database_role_grants_nothing():
    """users.role = 'admin' without being on the list is refused on every route."""
    c = client_as(ROLE_ADMIN)
    assert _session.get(models.User, ROLE_ADMIN).role == "admin"
    for route in READ_ROUTES:
        assert c.get(route).status_code == 404, route


def test_the_price_endpoints_are_restricted_too():
    """These write, so they are worth naming separately from the reads above."""
    for user_id in REFUSED:
        c = client_as(user_id)
        assert c.put("/api/admin/specialist-packages/seo",
                     json={"price_label": "free"}).status_code == 404
        assert c.delete("/api/admin/specialist-packages/seo").status_code == 404


# ------------------------------------------------------------------ who is allowed

@pytest.mark.parametrize("route", READ_ROUTES)
def test_an_address_on_the_list_is_allowed(route):
    r = client_as(OPERATOR).get(route)
    assert r.status_code == 200, r.text


def test_the_list_decides_regardless_of_role():
    """The operator's account is role 'brand'. It gets in because of its address."""
    assert _session.get(models.User, OPERATOR).role == "brand"
    assert client_as(OPERATOR).get("/api/admin/me").json() == {
        "is_admin": True, "email": OPERATOR_EMAIL}


@pytest.mark.parametrize("value", ["", "   ", None])
def test_an_empty_allowlist_means_nobody(monkeypatch, value):
    """Fails closed. A deployment that forgets the variable locks the operator out rather
    than opening the payout desk to everyone."""
    if value is None:
        monkeypatch.delenv("ADMIN_EMAILS", raising=False)
    else:
        monkeypatch.setenv("ADMIN_EMAILS", value)
    assert client_as(OPERATOR).get("/api/admin/activity").status_code == 404
    assert auth.admin_access_status()["configured"] is False


def test_the_summary_reports_whether_the_list_is_configured():
    """An unset allowlist is otherwise invisible: every route just 404s, which looks
    exactly like a typo."""
    d = client_as(OPERATOR).get("/api/admin/summary").json()
    assert d["admin_access"]["configured"] is True
    assert d["admin_access"]["count"] == 2
    # Never who is on it.
    assert "@t.invalid" not in str(d["admin_access"])


# ------------------------------------------------------------------ what it returns

def test_activity_reports_the_seeded_events():
    d = client_as(OPERATOR).get("/api/admin/activity?days=30").json()
    assert d["all_time_totals"].get("register", 0) >= 1
    assert d["all_time_totals"].get("login", 0) >= 1
    assert d["all_time_totals"].get("login_failed", 0) >= 1
    assert any(e["email"] == "admingate.brand@t.invalid" for e in d["recent"])


def test_every_day_in_the_window_is_present():
    """Including the empty ones: a chart with gaps reads as missing data, not a quiet day."""
    d = client_as(OPERATOR).get("/api/admin/activity?days=14").json()
    assert d["days"] == 14
    assert len(d["daily"]) == 14
    assert [x["date"] for x in d["daily"]] == sorted(x["date"] for x in d["daily"])
    assert all({"register", "login", "login_failed"} <= set(x) for x in d["daily"])


@pytest.mark.parametrize("asked,expected", [(0, 1), (-5, 1), (99999, 365), (7, 7)])
def test_the_window_is_clamped(asked, expected):
    """?days is in the URL, so it is user input: a huge value would ask Postgres to group
    the whole table, and a zero or negative one would produce an empty range."""
    d = client_as(OPERATOR).get(f"/api/admin/activity?days={asked}").json()
    assert d["days"] == expected


def test_both_user_counts_are_reported():
    """users_total and users_with_register_event are returned together on purpose: accounts
    created before the audit log existed have no register event, and showing only the
    second would under-report how many people have signed up."""
    d = client_as(OPERATOR).get("/api/admin/activity").json()
    assert d["users_total"] >= d["users_with_register_event"]
