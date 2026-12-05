from fastapi import APIRouter, Depends, HTTPException, status, BackgroundTasks, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session
from sqlalchemy import func
from fastapi.security import OAuth2PasswordBearer
import os
import jwt
from jwt import PyJWKClient
import bcrypt
from datetime import datetime, timedelta
from urllib.parse import urlencode, quote
import secrets
import hashlib
import smtplib
import threading
import traceback
from email.mime.text import MIMEText
from email.utils import formataddr
import httpx

import database, models, schemas
# settings.is_production gates the refusal below. database already imports config,
# so this adds no cycle.
from config import settings
from pydantic import BaseModel
from core import tenancy

router = APIRouter(prefix="/api/auth", tags=["auth"])
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="token", auto_error=False)

SECRET_KEY = os.getenv("JWT_SECRET_KEY", "fallback_secret_key_for_raftra_dev")

# Signing keys that are public knowledge. The fallback above is the worst of them: it is
# committed in this file, so anyone who can read the repository can sign a token with it.
_PUBLISHED_SECRETS = frozenset({
    "fallback_secret_key_for_raftra_dev",
    "dev_secret_change_me_in_production",
    "super_secret_jwt_key_here",
    "change_me_generate_a_strong_random_value",
    "",
})
# HS256 signs with the secret itself, so a short one is the weakest link in the whole
# scheme. 32 characters is the floor worth having.
_MIN_SECRET_CHARS = 32

_HOW_TO_FIX = ("Generate one and set JWT_SECRET_KEY in the deployment environment:\n"
               '    python -c "import secrets; print(secrets.token_urlsafe(64))"')


def _signing_key_problem(key):
    """Why this key is unusable, or None if it is fine."""
    if key in _PUBLISHED_SECRETS:
        return "it is a known default value, published in this repository"
    if len(key) < _MIN_SECRET_CHARS:
        return "it is %d characters long; the minimum is %d" % (len(key), _MIN_SECRET_CHARS)
    return None


def auth_config_status() -> dict:
    """Whether the token signing key is usable, WITHOUT revealing it.

    Exposed through /api/admin/summary because the honest answer to "is production signing
    tokens with the default from our own repository?" should not require shell access to a
    deployed instance. Returns the reason only - never the key, never its length when it is
    fine, and nothing an admin could not already work out.
    """
    problem = _signing_key_problem(SECRET_KEY)
    return {
        "jwt_key_ok": problem is None,
        "reason": problem,
        "detail": (
            "The token signing key is a published default or too short, so anyone able to "
            "read this repository can mint a token for any user id - role 'admin' included "
            "- and be that user. Every access token, password-reset token and OAuth state "
            "parameter is signed with it."
            if problem else
            "The token signing key is set and of usable length."
        ),
    }


_KEY_PROBLEM = _signing_key_problem(SECRET_KEY)
if _KEY_PROBLEM:
    # In production this stops the process. Before this it only printed a warning, and a
    # warning on a deployed instance is read by nobody - the server came up and served
    # traffic signing tokens with a key anyone could read off GitHub. This key signs access
    # tokens, password-reset tokens and the OAuth `state` parameter, so a guessable value
    # lets anyone mint a token for any user id, role 'admin' included, and simply be that
    # user. Refusing to boot is the safer failure because it is the loud one.
    #
    # Shipped only after confirming the deployed instance sets JWT_SECRET_KEY to a value
    # over the 32-character floor, so this cannot fire there. The reporting half
    # (auth_config_status, and the warning below) went out first for exactly that reason -
    # a refusal deployed blind trades a quiet security hole for an outage.
    if settings.is_production:
        raise RuntimeError(
            "JWT_SECRET_KEY is not usable in production: %s.\n\n"
            "Every access token, password-reset token and OAuth state parameter is signed "
            "with this key, so a guessable value lets anyone forge a session as any "
            "user.\n\n%s" % (_KEY_PROBLEM, _HOW_TO_FIX))
    print("WARNING: JWT_SECRET_KEY is weak - %s. Tokens signed now are forgeable, which is "
          "tolerable locally; with APP_ENV=production this would refuse to start.\n%s"
          % (_KEY_PROBLEM, _HOW_TO_FIX))
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 60 * 24 * 7 # 7 days

FRONTEND_URL = os.getenv("FRONTEND_URL", "http://localhost:5173")
BACKEND_URL = os.getenv("BACKEND_URL", "http://localhost:8005")

# Where Google sends the user back to. Google requires an absolute, pre-registered URL, so
# pointing it at the API host meant the browser visibly left the product mid-sign-in and
# landed on raftra-api.onrender.com — and stayed there whenever the callback failed.
#
# Both the Vercel deployment and the Vite dev server already proxy /api/* to this backend,
# so the callback runs exactly the same through the app's own origin while the user never
# leaves it. Google's consent screen names this host too, so it reads as the product rather
# than as a hosting provider.
#
# Defaults to BACKEND_URL, which is the old behaviour — set OAUTH_REDIRECT_BASE to the app
# origin (and register that callback URL in Google Cloud) to move the round trip onto it.
OAUTH_REDIRECT_BASE = (os.getenv("OAUTH_REDIRECT_BASE") or BACKEND_URL).rstrip("/")
GOOGLE_REDIRECT_URI = f"{OAUTH_REDIRECT_BASE}/api/auth/oauth/google/callback"

GOOGLE_CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID", "")
GOOGLE_CLIENT_SECRET = os.getenv("GOOGLE_CLIENT_SECRET", "")

RESET_TOKEN_EXPIRE_MINUTES = 30

def _bcrypt_safe(password: str) -> bytes:
    # bcrypt only uses the first 72 bytes of a password; anything longer raises in
    # bcrypt 4.x+. Truncate to 72 bytes so hashing/verifying never errors.
    return password.encode("utf-8")[:72]

def verify_password(plain_password, hashed_password):
    # Use bcrypt directly (passlib 1.7.x is incompatible with bcrypt 4.x/5.x).
    if not hashed_password:
        return False
    try:
        return bcrypt.checkpw(_bcrypt_safe(plain_password), hashed_password.encode("utf-8"))
    except (ValueError, TypeError):
        # Hash isn't a valid bcrypt hash (e.g. a legacy plaintext seed row).
        return False

def get_password_hash(password):
    return bcrypt.hashpw(_bcrypt_safe(password), bcrypt.gensalt()).decode("utf-8")

def create_access_token(data: dict):
    to_encode = data.copy()
    expire = datetime.utcnow() + timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    to_encode.update({"exp": expire})
    encoded_jwt = jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)
    return encoded_jwt

def create_refresh_token(data: dict):
    to_encode = data.copy()
    expire = datetime.utcnow() + timedelta(days=7) # 7 days refresh
    to_encode.update({"exp": expire})
    encoded_jwt = jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)
    return encoded_jwt

def _client_ip(request: Request = None):
    """Best-effort client IP, honouring a proxy's X-Forwarded-For header."""
    if request is None:
        return None
    fwd = request.headers.get("x-forwarded-for")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.client.host if request.client else None

def _log_auth_event_deferred(event_type: str, user_id: int = None, email: str = None,
                             detail: str = None, ip_address: str = None):
    """The same audit write, run after the response has been sent.

    Against a Supabase instance in ap-northeast-1 the insert+commit measured ~410ms, and on
    a successful login it sat on the critical path for no reason: it is an audit record, not
    something the caller's result depends on. Opens its own session because the request's
    was already closed by the get_db dependency when the response finished.

    Only success paths use this. A failed login still logs synchronously - a raised
    HTTPException means background tasks never run, and a slow failure is not a problem.
    """
    try:
        with database.SessionLocal() as db:
            db.add(models.AuthEvent(user_id=user_id, email=email, event_type=event_type,
                                    detail=detail, ip_address=ip_address))
            db.commit()
    except Exception as e:
        print(f"Failed to log auth event ({event_type}): {e}")


def _log_auth_event(db: Session, event_type: str, user: models.User = None,
                    email: str = None, detail: str = None, request: Request = None):
    """Record an account activity event (register / login / password reset) for auditing.
    Never breaks the request if logging fails."""
    try:
        db.add(models.AuthEvent(
            user_id=user.id if user else None,
            email=email or (user.email if user else None),
            event_type=event_type,
            detail=detail,
            ip_address=_client_ip(request),
        ))
        db.commit()
    except Exception as e:
        db.rollback()
        print(f"Failed to log auth event ({event_type}): {e}")

# --------------------------------------------------------------- platform administrators
#
# Who may open the admin console, the payout desk and the rest of the operator surface:
# the people named in ADMIN_EMAILS, and nobody else.
#
# This used to be users.role == "admin", a column. The column is a poor place for it:
#   - it is in the same database the application writes to all day, so the set of people
#     who can read every creator's bank details was one stray UPDATE away from changing;
#   - granting it to let someone use the console also handed them app_is_admin(), the arm
#     in eighteen RLS policies that sees every tenant's rows - far more than the console;
#   - and taking it away again meant a database change rather than an environment one.
#
# An environment variable is the right shape: it is set where the deployment is
# configured, it is not reachable from any request, and adding or removing a person is a
# dashboard edit with no deploy and no SQL.
#
# FAILS CLOSED. Unset or empty means nobody is an administrator - not everybody. A
# misconfigured deployment therefore locks the operator out, which is recoverable, rather
# than opening the payout desk to every signed-in account, which is not.
#
# users.role is deliberately NOT consulted here. Nothing in Python reads it for
# authorisation any more, so there is no reason for any account to hold "admin" - see
# scripts/grant_admin.py, which now exists only for the database-level arm.


def platform_admin_emails() -> set:
    """The allowlist, normalised. Comma or whitespace separated."""
    raw = (os.getenv("ADMIN_EMAILS") or "").replace(",", " ")
    return {e.strip().lower() for e in raw.split() if e.strip()}


def is_platform_admin(user) -> bool:
    allowed = platform_admin_emails()
    if not allowed:
        return False
    return (getattr(user, "email", "") or "").strip().lower() in allowed


def admin_access_status() -> dict:
    """For /api/admin/summary: whether the allowlist is configured, never who is on it."""
    n = len(platform_admin_emails())
    return {
        "configured": bool(n),
        "count": n,
        "detail": ("ADMIN_EMAILS is not set, so no account can reach the operator "
                   "surface. Set it in the deployment environment."
                   if not n else
                   "%d address%s may reach the operator surface."
                   % (n, "" if n == 1 else "es")),
    }


def get_current_user(token: str = Depends(oauth2_scheme), db: Session = Depends(database.get_db)):
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated",
            headers={"WWW-Authenticate": "Bearer"},
        )

    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        user_id: int = payload.get("sub")
        if user_id is None:
            raise HTTPException(status_code=401, detail="Invalid token")
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Invalid authentication credentials: {e}",
            headers={"WWW-Authenticate": "Bearer"},
        )

    user = db.query(models.User).filter(models.User.id == int(user_id)).first()
    if not user:
        raise HTTPException(status_code=401, detail="User not found")

    # Bind the rest of this transaction to this user so Postgres RLS filters every query
    # that follows. Done here rather than in get_db because this is the first point at
    # which an identity exists - get_db also serves the unauthenticated routes (login,
    # register, password reset), which must still be able to read `users`.
    database.enter_tenant_scope(db, user.id)
    return user

def _unique_username(db: Session, base: str) -> str:
    """A username that is free, derived from `base` ("john" -> "john", "john1", ...)."""
    import re as _re
    stem = _re.sub(r"[^a-z0-9._]", "", (base or "").strip().lower())[:30] or "user"
    candidate, n = stem, 1
    while db.query(models.User.id).filter(func.lower(models.User.username) == candidate).first():
        candidate = "%s%d" % (stem, n)
        n += 1
    return candidate


@router.get("/providers")
def auth_providers():
    """Which sign-in providers this server can actually complete, so the login page does not
    offer a Google button that ends on a 503."""
    return {"google": bool(GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET)}


@router.post("/register")
def register(user_in: schemas.UserCreate, request: Request, db: Session = Depends(database.get_db)):
    # Normalize email so 'A@x.com' and 'a@x.com' are treated as the same account.
    email = user_in.email.strip().lower()
    # Check if user exists (case-insensitive)
    existing_user = db.query(models.User).filter(func.lower(models.User.email) == email).first()
    if existing_user:
        raise HTTPException(status_code=400, detail="Email already registered")

    role = (user_in.role or "brand").strip().lower()
    if role not in ("brand", "creator"):
        raise HTTPException(status_code=400, detail="Role must be 'brand' or 'creator'.")

    hashed_pwd = get_password_hash(user_in.password)
    user = models.User(
        email=email,
        # users.username is UNIQUE, and callers derive it from the email's local part, so
        # john@gmail.com and john@yahoo.com used to collide and the second signup 500'd
        # after nothing had explained why.
        username=_unique_username(db, user_in.username or email.split("@")[0]),
        first_name=user_in.first_name,
        last_name=user_in.last_name,
        hashed_password=hashed_pwd,
        is_active=True,
        role=role,
        # clerk_id can be left blank or used as a random string since we removed clerk
        clerk_id=f"custom_{email}"
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    _log_auth_event(db, "register", user=user, detail=f"role={user.role}", request=request)

    # Creator signup used to dispatch a Celery task here. With no broker reachable (no Redis
    # locally, or a sleeping Upstash) .delay() retried for tens of seconds and then raised, so
    # the request 500'd AFTER the account was committed: the creator saw "Signup failed", a
    # retry said "Email already registered", and the Creator Portal never opened. The task
    # only wrote a placeholder profile with mock posts and a 95 fit score; GET
    # /api/workspaces/influencer/me already creates the real, empty profile on first load.

    access_token = create_access_token(data={"sub": str(user.id), "role": user.role})
    return {"access_token": access_token, "token_type": "bearer", "user": {"id": user.id, "email": user.email}}

@router.post("/login")
def login(user_in: schemas.UserLogin, request: Request, background_tasks: BackgroundTasks,
          db: Session = Depends(database.get_db)):
    user = db.query(models.User).filter(
        (models.User.email == user_in.identifier) | (models.User.username == user_in.identifier)
    ).first()
    if not user or not user.hashed_password:
        _log_auth_event(db, "login_failed", email=user_in.identifier, detail="no such account", request=request)
        raise HTTPException(status_code=401, detail="Incorrect email/username or password")

    if not verify_password(user_in.password, user.hashed_password):
        _log_auth_event(db, "login_failed", user=user, detail="wrong password", request=request)
        raise HTTPException(status_code=401, detail="Incorrect email/username or password")

    # The form's tab, when it sent one. An account has exactly one role (models.User.role is
    # a single column), so signing in from the wrong tab cannot work — and used to fail
    # silently: a brand account picked from the Creator tab got a brand token, and
    # RequireAuth then redirected to /dashboard with nothing explaining why the Creator
    # Portal never opened. Say it plainly instead. 403 rather than 401: the credentials were
    # correct, the account is just the other kind.
    # The tab only distinguishes the two roles a visitor can sign up as, so it can only
    # speak for an account that holds one of them. An admin - granted by
    # scripts/grant_admin.py, never by the app - matches neither, and comparing it
    # against a tab locked those accounts out of the site completely: the Brand tab
    # answered "This account is registered as a Brand account. Use the Brand tab to sign
    # in." and the Creator tab said exactly the same, because `other` below falls back to
    # Brand for anything that is not a creator. So the advice was to use the tab you had
    # just used, from either tab, with no way through.
    #
    # That also made /admin unreachable for the only people allowed to open it: granting
    # yourself admin was the act that stopped you being able to sign in.
    wanted = (user_in.role or "").strip().lower()
    if wanted in ("brand", "creator") and user.role in ("brand", "creator") \
            and user.role != wanted:
        _log_auth_event(db, "login_failed", user=user,
                        detail=f"role mismatch: account={user.role}, requested={wanted}",
                        request=request)
        other = "Creator" if user.role == "creator" else "Brand"
        raise HTTPException(
            status_code=403,
            detail=f"This account is registered as a {other} account. "
                   f"Use the {other} tab to sign in.")

    # Audit the success after the response goes out - see _log_auth_event_deferred.
    background_tasks.add_task(_log_auth_event_deferred, "login", user_id=user.id,
                              email=user.email, detail=f"role={user.role}",
                              ip_address=_client_ip(request))

    access_token = create_access_token(data={"sub": str(user.id), "role": user.role})
    resp = {"access_token": access_token, "token_type": "bearer", "role": user.role,
            "user": {"id": user.id, "email": user.email}}

    # Where to land, answered here rather than in a second call. The client used to follow
    # every login with GET /workspaces/onboarding-state, which re-authenticated (another user
    # lookup) before running these same two queries - a whole extra sequential round trip to
    # Tokyo on the one path where the user is staring at a spinner. Creators skip it: they go
    # to the Creator Portal and never read this.
    if user.role != "creator":
        try:
            ws_ids = [w.id for w in db.query(models.Workspace.id)
                                      .filter(tenancy.visible_workspace(user)).all()]
            onboarded = bool(ws_ids) and bool(
                db.query(models.BrandProfile.id)
                  .filter(models.BrandProfile.workspace_id.in_(ws_ids),
                          models.BrandProfile.is_onboarded.is_(True)).first())
            resp["has_workspace"] = bool(ws_ids)
            resp["is_onboarded"] = onboarded
        except Exception as e:
            # The client falls back to its own /onboarding-state call if these are absent.
            print(f"login: could not resolve onboarding state: {e}")

    return resp

# Keep the billing endpoints from original auth.py

# What a node costs, in the USD-equivalent credits billing_balance is denominated in.
#
# The price used to arrive in the REQUEST BODY and was spent verbatim, which meant the
# browser decided what it paid. Two ways to abuse that, and the second is the serious
# one:
#   {"price": 0}     unlocks a paid node for nothing.
#   {"price": -100}  passes the balance check (0 < -100 is false) and then subtracts a
#                    negative number - crediting the account 100 of the credits that are
#                    otherwise only obtainable through a verified Razorpay payment.
#
# These figures mirror the lock overlays in BrandDashboard.tsx, which is where they were
# previously the only copy. A node that is not listed here cannot be bought at all: an
# unknown name is a client sending something this server has never priced, and guessing
# a price for it is how the first bug happened.
_NODE_PRICES_USD = {
    "campaign": 149.0,
    "seo": 99.0,
    "analytics": 129.0,
}


class UnlockNodeRequest(BaseModel):
    node_name: str
    # Accepted for older clients and then IGNORED - the server prices the node. Kept in
    # the schema rather than removed so an existing build does not start failing
    # validation mid-release; nothing reads it.
    price: float | None = None

@router.get("/billing")
def get_billing(current_user: models.User = Depends(get_current_user)):
    return {
        "balance": current_user.billing_balance,
        "unlocked_nodes": [n.strip() for n in current_user.unlocked_nodes.split(",") if n.strip()]
    }

# Topping up billing_balance now happens exclusively through /api/payments/create-order
# + /api/payments/verify-payment (Razorpay), so the balance can only increase after a
# server-verified payment — see payments.py.

@router.post("/billing/unlock-node")
def unlock_node(request: UnlockNodeRequest, db: Session = Depends(database.get_db), current_user: models.User = Depends(get_current_user)):
    price = _NODE_PRICES_USD.get((request.node_name or "").strip())
    if price is None:
        raise HTTPException(status_code=400,
                            detail="That is not a purchasable node.")
    # Belt and braces: a price table entry that was ever edited to 0 or below would
    # reintroduce the free-unlock and self-credit paths this endpoint just lost.
    if price <= 0:
        raise HTTPException(status_code=500,
                            detail="That node is misconfigured and cannot be purchased.")
    balance = current_user.billing_balance or 0.0
    if balance < price:
        raise HTTPException(status_code=400, detail="Insufficient funds in billing balance.")
    current_user.billing_balance = balance - price
    nodes = [n.strip() for n in current_user.unlocked_nodes.split(",") if n.strip()]
    if request.node_name not in nodes:
        nodes.append(request.node_name)
    current_user.unlocked_nodes = ",".join(nodes)
    db.commit()
    db.refresh(current_user)
    return {
        "status": "success",
        "balance": current_user.billing_balance,
        "unlocked_nodes": nodes
    }

@router.get("/me", response_model=schemas.UserResponse)
def get_me(current_user: models.User = Depends(get_current_user)):
    return current_user


class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str


@router.post("/change-password")
def change_password(req: ChangePasswordRequest, request: Request,
                    db: Session = Depends(database.get_db),
                    current_user: models.User = Depends(get_current_user)):
    """Change the signed-in user's password.

    The current password is required even though the caller already holds a valid token:
    a token can be left behind on a shared machine, and re-authenticating here is what
    stops that becoming a permanent account takeover.
    """
    pw = req.new_password or ""
    if len(pw) < 8:
        raise HTTPException(status_code=400, detail="Please use a password with at least 8 characters.")
    if len(pw) > 64:
        raise HTTPException(status_code=400, detail="Please use a password no longer than 64 characters.")

    # Google-only accounts have no password to verify or replace.
    if not current_user.hashed_password:
        raise HTTPException(
            status_code=400,
            detail="This account signs in with Google, so it has no password to change. "
                   "Manage it from your Google account instead.")

    if not verify_password(req.current_password or "", current_user.hashed_password):
        raise HTTPException(status_code=400, detail="Your current password is not correct.")

    current_user.hashed_password = get_password_hash(pw)
    # Any outstanding reset link is void once the password changes by another route.
    current_user.reset_token_hash = None
    current_user.reset_token_expires = None
    db.commit()
    _log_auth_event(db, "password_changed", user=current_user, request=request)
    return {"message": "Password updated."}


class DeleteAccountRequest(BaseModel):
    confirm: str
    password: str = ""


@router.post("/delete-account")
def delete_account(req: DeleteAccountRequest, request: Request,
                   db: Session = Depends(database.get_db),
                   current_user: models.User = Depends(get_current_user)):
    """Delete the account and everything owned by it. Irreversible.

    Two gates, because this cannot be undone: the literal word DELETE, and - for accounts
    that have a password - that password. Google-only accounts cannot be asked for a
    password, so the typed confirmation is the whole gate there.
    """
    if (req.confirm or "").strip().upper() != "DELETE":
        raise HTTPException(status_code=400, detail='Type DELETE to confirm.')

    if current_user.hashed_password and not verify_password(req.password or "", current_user.hashed_password):
        raise HTTPException(status_code=400, detail="That password is not correct.")

    _log_auth_event(db, "account_deleted", user=current_user, request=request)

    # Child rows have to go before their parents or the foreign keys block the delete.
    # Walked from the mapper registry rather than a hand-written list: this schema has 30-odd
    # tables pointing at workspaces.id, and a list would silently fall behind the next one
    # added - leaving delete-account broken for whoever tried it next.
    ws_ids = [w.id for w in db.query(models.Workspace)
                                .filter(tenancy.visible_workspace(current_user)).all()]

    mapped = [m.class_ for m in models.Base.registry.mappers]

    if ws_ids:
        for model in mapped:
            col = getattr(model, "workspace_id", None)
            if col is not None and model is not models.Workspace:
                db.query(model).filter(col.in_(ws_ids)).delete(synchronize_session=False)
        db.query(models.Workspace).filter(models.Workspace.id.in_(ws_ids)).delete(synchronize_session=False)

    # Rows hanging off the user rather than a workspace.
    for model in mapped:
        if model is models.User or model is models.AuthEvent:
            continue
        col = getattr(model, "user_id", None)
        if col is not None:
            db.query(model).filter(col == current_user.id).delete(synchronize_session=False)

    # The audit log is kept - it records the deletion itself - so its user_id is released
    # instead. The email column on those rows keeps them readable afterwards.
    db.query(models.AuthEvent).filter(models.AuthEvent.user_id == current_user.id)      .update({models.AuthEvent.user_id: None}, synchronize_session=False)

    db.delete(current_user)
    db.commit()
    return {"message": "Account deleted."}

# ---------------------------------------------------------------------------
# Social login (Google) — server-side authorization-code flow.
# Works for both roles: the chosen role ('brand' or 'creator') is carried in a
# signed, short-lived state token. Existing users keep their stored role.
# ---------------------------------------------------------------------------

def _create_oauth_state(role: str) -> str:
    payload = {
        "purpose": "oauth_state",
        "role": role if role in ("brand", "creator") else "brand",
        "nonce": secrets.token_urlsafe(8),
        # 10 minutes was tight: waking a sleeping instance plus choosing an account
        # and consenting can outlast it, and the user only finds out at the callback.
        "exp": datetime.utcnow() + timedelta(minutes=30),
    }
    return jwt.encode(payload, SECRET_KEY, algorithm=ALGORITHM)

def _decode_oauth_state(state: str):
    """Role from a signed OAuth state, or None if it is missing, tampered or expired.

    Returns rather than raises: this is only ever reached through a browser redirect
    from Google, so raising rendered a raw JSON 400 on the API's own domain and left
    the user stranded there with no way back into the app. The state lives 10 minutes,
    which a slow sign-in or a cold start on a sleeping instance can outlast, so this
    is a routine outcome and not an exceptional one.
    """
    try:
        payload = jwt.decode(state, SECRET_KEY, algorithms=[ALGORITHM])
        if payload.get("purpose") != "oauth_state":
            return None
        return payload.get("role", "brand")
    except Exception:
        return None

def _login_redirect_error(message: str) -> RedirectResponse:
    return RedirectResponse(f"{FRONTEND_URL}/login?error={quote(message)}")

def _get_or_create_oauth_user(db: Session, email: str, first_name: str, last_name: str, provider: str, role: str):
    # Normalize so a social login matches an existing account regardless of email case.
    # Returns (user, created) so callers can tell a brand-new signup from a returning login.
    email = email.strip().lower()
    user = db.query(models.User).filter(func.lower(models.User.email) == email).first()
    if user:
        return user, False
    user = models.User(
        email=email,
        username=_unique_username(db, email.split("@")[0]),
        first_name=first_name or "User",
        last_name=last_name or "",
        hashed_password=None,
        is_active=True,
        role=role,
        auth_provider=provider,
        clerk_id=f"{provider}_{email}",
    )
    db.add(user)
    db.commit()
    db.refresh(user)

    # No Celery dispatch: see register(). The portal creates the profile on first load.
    return user, True

def _finish_oauth_login(user: models.User) -> RedirectResponse:
    access_token = create_access_token(data={"sub": str(user.id), "role": user.role})
    params = urlencode({"token": access_token, "role": user.role})
    return RedirectResponse(f"{FRONTEND_URL}/auth/callback?{params}")

# ----- Google -----

@router.get("/oauth/google/authorize")
def google_authorize(role: str = "brand"):
    if not GOOGLE_CLIENT_ID:
        raise HTTPException(status_code=503, detail="Google login is not configured (GOOGLE_CLIENT_ID missing)")
    params = urlencode({
        "client_id": GOOGLE_CLIENT_ID,
        "redirect_uri": GOOGLE_REDIRECT_URI,
        "response_type": "code",
        "scope": "openid email profile",
        "state": _create_oauth_state(role),
        "prompt": "select_account",
    })
    return RedirectResponse(f"https://accounts.google.com/o/oauth2/v2/auth?{params}")

@router.get("/oauth/google/callback")
async def google_callback(state: str, request: Request, code: str = None, error: str = None, db: Session = Depends(database.get_db)):
    if error or not code:
        return _login_redirect_error(error or "Google login was cancelled")
    role = _decode_oauth_state(state)
    if role is None:
        return _login_redirect_error("That sign-in link expired. Please try again.")

    # Everything from here on talks to Google or the database. Without this net, any
    # unhandled error (a Google timeout, a DB hiccup) fell through to the app's generic
    # exception handler, which answers on this host with a bare JSON error instead of a
    # redirect - stranding the browser on the Render backend URL instead of bouncing it
    # back to the frontend the way every *anticipated* failure above already does.
    try:
        async with httpx.AsyncClient() as client:
            token_res = await client.post("https://oauth2.googleapis.com/token", data={
                "code": code,
                "client_id": GOOGLE_CLIENT_ID,
                "client_secret": GOOGLE_CLIENT_SECRET,
                "redirect_uri": GOOGLE_REDIRECT_URI,
                "grant_type": "authorization_code",
            })
            if token_res.status_code != 200:
                print(f"Google token exchange failed: {token_res.text}")
                return _login_redirect_error("Google login failed. Please try again.")
            access_token = token_res.json().get("access_token")

            userinfo_res = await client.get(
                "https://www.googleapis.com/oauth2/v3/userinfo",
                headers={"Authorization": f"Bearer {access_token}"},
            )
            if userinfo_res.status_code != 200:
                return _login_redirect_error("Could not fetch your Google profile.")
            info = userinfo_res.json()

        email = info.get("email")
        if not email or not info.get("email_verified", False):
            return _login_redirect_error("Your Google account has no verified email.")

        user, created = _get_or_create_oauth_user(db, email, info.get("given_name", ""), info.get("family_name", ""), "google", role)
        # Same rule as the password form. An existing account keeps its one role, so choosing the
        # Creator tab with a brand account's Google login used to land silently on the brand
        # dashboard - which read as "the Creator Portal does not open".
        if not created and role in ("brand", "creator") and user.role != role:
            _log_auth_event(db, "login_failed", user=user,
                            detail=f"role mismatch via google: account={user.role}, requested={role}",
                            request=request)
            other = "Creator" if user.role == "creator" else "Brand / Agency"
            return _login_redirect_error(
                f"{email} is registered as a {other} account. Choose the {other} tab to sign in.")
        if created:
            _log_auth_event(db, "register", user=user, detail=f"role={user.role} via google", request=request)
        _log_auth_event(db, "login", user=user, detail=f"role={user.role} via google", request=request)
        return _finish_oauth_login(user)
    except Exception as e:
        print(f"Google OAuth callback failed: {e}")
        traceback.print_exc()
        return _login_redirect_error("Something went wrong signing you in with Google. Please try again.")

# ---------------------------------------------------------------------------
# Forgot / reset password (works for both brand and creator accounts)
# ---------------------------------------------------------------------------

def _send_email(to_email: str, subject: str, body: str):
    smtp_host = os.getenv("SMTP_HOST")
    if not smtp_host:
        # Dev fallback: no SMTP configured, log the email server-side.
        print(f"[DEV EMAIL] To: {to_email}\nSubject: {subject}\n{body}")
        return
    smtp_port = int(os.getenv("SMTP_PORT", "587"))
    smtp_user = os.getenv("SMTP_USER", "")
    smtp_password = os.getenv("SMTP_PASSWORD", "")
    from_email = os.getenv("SMTP_FROM", smtp_user)
    # Sender shown to the user, e.g. "raftra.ai" instead of a raw email address.
    from_name = os.getenv("SMTP_FROM_NAME", "raftra.ai")
    # Replies go to a no-reply address rather than the sending mailbox.
    reply_to = os.getenv("SMTP_REPLY_TO", "no-reply@raftra.ai")

    msg = MIMEText(body)
    msg["Subject"] = subject
    msg["From"] = formataddr((from_name, from_email))
    msg["To"] = to_email
    msg["Reply-To"] = reply_to

    with smtplib.SMTP(smtp_host, smtp_port) as server:
        server.starttls()
        if smtp_user:
            server.login(smtp_user, smtp_password)
        server.sendmail(from_email, [to_email], msg.as_string())

def _send_email_safe(to_email: str, subject: str, body: str):
    """Wrapper for background sending: never raises (the HTTP response already went out)."""
    try:
        _send_email(to_email, subject, body)
    except Exception as e:
        print(f"Failed to send email to {to_email}: {e}")

@router.post("/forgot-password")
def forgot_password(req: schemas.ForgotPasswordRequest, request: Request, db: Session = Depends(database.get_db)):
    # Match the account case-insensitively (emails are stored lowercase).
    user = db.query(models.User).filter(func.lower(models.User.email) == req.email.strip().lower()).first()
    if user:
        token = secrets.token_urlsafe(32)
        user.reset_token_hash = hashlib.sha256(token.encode()).hexdigest()
        user.reset_token_expires = datetime.utcnow() + timedelta(minutes=RESET_TOKEN_EXPIRE_MINUTES)
        # Record the request in the SAME commit as the token, to save a DB round-trip.
        db.add(models.AuthEvent(user_id=user.id, email=user.email,
                                event_type="password_reset_requested", ip_address=_client_ip(request)))
        db.commit()

        reset_link = f"{FRONTEND_URL}/reset-password?token={token}"
        # Fire the email off in a detached thread so the HTTP response returns immediately
        # instead of waiting on the SMTP connect/TLS/login (which can take several seconds).
        threading.Thread(
            target=_send_email_safe,
            args=(
                user.email,
                "Reset your raftra.ai password",
                f"Hi {user.first_name or 'there'},\n\n"
                f"We received a request to reset your raftra.ai password.\n"
                f"Click the link below to choose a new password (valid for {RESET_TOKEN_EXPIRE_MINUTES} minutes):\n\n"
                f"{reset_link}\n\n"
                f"If you didn't request this, you can safely ignore this email.\n\n"
                f"This is an automated message — please do not reply.",
            ),
            daemon=True,
        ).start()
    else:
        # No account for this email — still record the attempt (outside the fast success path).
        _log_auth_event(db, "password_reset_requested", email=req.email, request=request)

    # Same response whether or not the email exists, to avoid account enumeration.
    return {"message": "If an account exists for that email, a password reset link has been sent."}

@router.post("/reset-password")
def reset_password(req: schemas.ResetPasswordRequest, request: Request, db: Session = Depends(database.get_db)):
    pw = req.new_password
    if len(pw) < 8:
        raise HTTPException(status_code=400, detail="Please use a password with at least 8 characters.")
    if len(pw) > 64:
        raise HTTPException(status_code=400, detail="Please use a password no longer than 64 characters.")

    token_hash = hashlib.sha256(req.token.encode()).hexdigest()
    user = db.query(models.User).filter(models.User.reset_token_hash == token_hash).first()
    if not user or not user.reset_token_expires or user.reset_token_expires < datetime.utcnow():
        raise HTTPException(status_code=400, detail="This reset link is invalid or has expired. Please request a new one.")

    user.hashed_password = get_password_hash(req.new_password)
    user.reset_token_hash = None
    user.reset_token_expires = None
    db.commit()
    _log_auth_event(db, "password_reset", user=user, request=request)

    return {"message": "Password updated successfully. You can now sign in."}
