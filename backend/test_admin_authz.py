"""The admin console is admin-only, and the activity log it reads is too.

/api/admin/activity returns the whole platform's sign-in history: every account's email,
what they did and the IP they did it from. Nothing else in the product shows one user
another user's activity, so the gate on this route is the only thing standing between a
signed-in brand and everyone else's. It is asserted here per route and per role rather
than trusted to the one `require_admin` call being present, because that call going
missing from a new endpoint is exactly the mistake this file exists to catch.

Roles are supplied by overriding the route dependency, so what is under test is the
Python gate on its own, the same arrangement test_chat_authz.py uses and for the same
reason: a failure here must not be masked by RLS refusing the row anyway.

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

BRAND, CREATOR, ADMIN, ODD_ROLE = 7001, 7002, 7003, 7004
NON_ADMINS = (BRAND, CREATOR, ODD_ROLE)

# Every route on the admin router that reads data. Parametrised so a new one added without
# require_admin fails here rather than shipping open.
READ_ROUTES = ("/api/admin/users", "/api/admin/summary", "/api/admin/activity")

_engine = sa.create_engine(DSN.replace("postgresql://", "postgresql+psycopg2://", 1))
Session = sessionmaker(bind=_engine)
_session = None


@pytest.fixture(scope="module", autouse=True)
def seeded():
    global _session
    s = _session = Session()
    ids = (BRAND, CREATOR, ADMIN, ODD_ROLE)

    def wipe():
        s.execute(sa.text("DELETE FROM auth_events WHERE user_id IN :v"), {"v": ids})
        s.execute(sa.text("DELETE FROM users WHERE id IN :v"), {"v": ids})
        s.commit()

    wipe()
    s.execute(sa.text(
        "INSERT INTO users (id,email,role,is_active) VALUES "
        "(:b,'admingate.brand@t.invalid','brand',true),"
        "(:c,'admingate.creator@t.invalid','creator',true),"
        "(:a,'admingate.admin@t.invalid','admin',true),"
        # Not a role the app can produce. A gate written as "not a creator" rather than
        # "is an admin" would let this through.
        "(:o,'admingate.other@t.invalid','viewer',true)"),
        {"b": BRAND, "c": CREATOR, "a": ADMIN, "o": ODD_ROLE})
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


# ------------------------------------------------------------------ the gate

@pytest.mark.parametrize("route", READ_ROUTES)
@pytest.mark.parametrize("user_id", NON_ADMINS)
def test_a_non_admin_is_refused(route, user_id):
    r = client_as(user_id).get(route)
    assert r.status_code == 403, f"{route} answered {r.status_code} to a non-admin"
    # The refusal must not leak the thing it is refusing.
    assert "@t.invalid" not in r.text


@pytest.mark.parametrize("route", READ_ROUTES)
def test_an_admin_is_allowed(route):
    r = client_as(ADMIN).get(route)
    assert r.status_code == 200, r.text


@pytest.mark.parametrize("route", READ_ROUTES)
def test_no_identity_is_refused(route):
    """No dependency override and no header: get_current_user runs for real and 401s."""
    r = client_as(None).get(route)
    assert r.status_code == 401, f"{route} answered {r.status_code} to an anonymous caller"


def test_the_price_endpoints_are_admin_only():
    """These write, so they are worth naming separately from the reads above."""
    for user_id in NON_ADMINS:
        c = client_as(user_id)
        assert c.put("/api/admin/specialist-packages/seo",
                     json={"price_label": "free"}).status_code == 403
        assert c.delete("/api/admin/specialist-packages/seo").status_code == 403


# ------------------------------------------------------------------ what it returns

def test_activity_reports_the_seeded_events():
    d = client_as(ADMIN).get("/api/admin/activity?days=30").json()
    assert d["all_time_totals"].get("register", 0) >= 1
    assert d["all_time_totals"].get("login", 0) >= 1
    assert d["all_time_totals"].get("login_failed", 0) >= 1
    assert any(e["email"] == "admingate.brand@t.invalid" for e in d["recent"])


def test_every_day_in_the_window_is_present():
    """Including the empty ones: a chart with gaps reads as missing data, not a quiet day."""
    d = client_as(ADMIN).get("/api/admin/activity?days=14").json()
    assert d["days"] == 14
    assert len(d["daily"]) == 14
    assert [x["date"] for x in d["daily"]] == sorted(x["date"] for x in d["daily"])
    assert all({"register", "login", "login_failed"} <= set(x) for x in d["daily"])


@pytest.mark.parametrize("asked,expected", [(0, 1), (-5, 1), (99999, 365), (7, 7)])
def test_the_window_is_clamped(asked, expected):
    """?days is in the URL, so it is user input: a huge value would ask Postgres to group
    the whole table, and a zero or negative one would produce an empty range."""
    assert client_as(ADMIN).get(f"/api/admin/activity?days={asked}").json()["days"] == expected


def test_both_user_counts_are_reported():
    """users_total and users_with_register_event are returned together on purpose: accounts
    created before the audit log existed have no register event, and showing only the
    second would under-report how many people have signed up."""
    d = client_as(ADMIN).get("/api/admin/activity").json()
    assert d["users_total"] >= d["users_with_register_event"]
