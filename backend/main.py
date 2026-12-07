# FIRST, before anything else imports or loads configuration.
#
# config.py resolves APP_ENV, loads backend/.env.<app_env> ahead of backend/.env, and
# refuses a remote database outside production. Its precedence rests on python-dotenv's
# override=False rule: the first value set for a key wins. So it only works if it runs
# before any other `load_dotenv()`.
#
# The bare load_dotenv() that used to be line 7 ran first and loaded backend/.env - which
# holds the production DSN - so .env.development could never take effect and a local run
# resolved to Supabase. The guard caught it and refused to start, which is the right
# failure, but the cause was this import order. Keep this import at the top.
import config  # noqa: F401,E402

# Strip credentials out of uvicorn's access log before anything can be served.
#
# uvicorn logs the full request line, query string included, and nothing here configured
# that logger. The Google callback arrives carrying a live authorization `code` and the
# signed `state` JWT, so a completed sign-in wrote a credential straight into the log.
#
# It goes here because uvicorn configures its loggers in Config.__init__, before it
# imports this module - so a filter added at import time is not overwritten, and is in
# place before the first request is logged.
import log_redaction  # noqa: E402

# Said out loud at boot: a security control that fails silently is one nobody notices has
# stopped working.
print("[logs] query-string redaction active on: %s"
      % (", ".join(log_redaction.install()) or "already installed"))

from fastapi import FastAPI, WebSocket, WebSocketDisconnect  # noqa: E402
from fastapi.middleware.cors import CORSMiddleware  # noqa: E402
from dotenv import load_dotenv  # noqa: E402
import os  # noqa: E402
import threading  # noqa: E402

# Now a no-op for anything config.py already set, and still useful for keys it does not
# manage. Left in place so nothing that relied on it changes behaviour.
load_dotenv()

app = FastAPI(title="Raftra Engine API", description="Backend for Raftra Platform")

# CORS middleware for React frontend.
# Allowed browser origins are configurable via the CORS_ORIGINS env var (comma-separated).
# Defaults to the local dev frontend; in production set CORS_ORIGINS to your real domain(s).
_cors_env = os.getenv("CORS_ORIGINS", "http://localhost:5173,http://127.0.0.1:5173")
ALLOWED_ORIGINS = [o.strip() for o in _cors_env.split(",") if o.strip()]

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Rate limiting on /api/* (protects login, forgot-password, etc. from brute force / abuse).
# Uses Redis; if REDIS_URL is unset or Redis is down, the middleware fails open (lets
# requests through) so it can never take the app down.
from middleware import RateLimitMiddleware
app.add_middleware(RateLimitMiddleware, max_requests=100, window_seconds=60)

from fastapi.responses import JSONResponse
from fastapi.requests import Request
import traceback

@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return response

from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError

# What a user is shown when the database cannot be reached at all. A 503 (not a 500): the
# request was fine, the dependency is down, and it is worth retrying.
_DB_UNAVAILABLE_DETAIL = (
    "We couldn't reach the database, so this didn't go through. This is usually temporary — "
    "please try again in a moment. If it keeps happening, the database may be paused and "
    "needs to be resumed."
)


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    """Log everything; tell the client only what is safe and useful.

    This used to return `str(exc)` verbatim. On a database outage that meant the browser
    received the raw driver error — including the DSN host name — as the login page's error
    text, and on any other failure it could just as easily carry SQL, table names or server
    file paths. The full exception still goes to the server log, where it belongs.
    """
    print(f"Global Exception on {request.method} {request.url.path}: {exc}")
    traceback.print_exc()

    # Connectivity failures (DNS, refused, dropped mid-query) rather than bad SQL, which is a
    # bug and stays a 500.
    is_db_down = isinstance(exc, (OperationalError, InterfaceError)) or (
        isinstance(exc, DBAPIError) and getattr(exc, "connection_invalidated", False))
    if is_db_down:
        return JSONResponse(
            status_code=503,
            headers={"Retry-After": "30"},
            content={"message": "Database unavailable", "code": "database_unavailable",
                     "detail": _DB_UNAVAILABLE_DETAIL},
        )

    return JSONResponse(status_code=500, content={
        "message": "Internal Server Error", "code": "internal_error",
        "detail": "Something went wrong on our side. The details have been recorded in the "
                  "server log.",
    })

@app.get("/")
def read_root():
    return {"status": "Raftra Engine Backend Running"}


@app.get("/health")
def health():
    """Liveness for uptime pings and platform health checks. Deliberately touches nothing
    (no database, no model), so a keep-alive ping cannot itself be slow or fail on a
    dependency - and it answers during a cold start as soon as uvicorn is up."""
    return {"status": "ok"}


@app.on_event("startup")
async def warn_on_ephemeral_storage():
    """Uploads, Drive imports and Meta creative copies go to Supabase Storage when it is
    configured and to local disk when it is not. On Render the local disk is wiped on every
    deploy and every restart of a sleeping instance, so without Supabase those assets
    vanish and the vault shows broken images. Say so loudly at boot rather than silently."""
    from storage import supabase
    if not supabase and (os.getenv("RENDER") or os.getenv("ENVIRONMENT", "").lower() == "production"):
        print("[startup] WARNING: SUPABASE_URL / SUPABASE_KEY are not set. Uploaded and imported "
              "media will be written to this instance's ephemeral disk and lost on the next "
              "deploy or restart. Set them (and SUPABASE_BUCKET) in the Render dashboard.")

@app.on_event("startup")
async def preload_embedding_model():
    """
    Warms the RAG embedding model (bge-small-en-v1.5) in a background thread.

    Loading it takes ~2 minutes cold, so the first request that needed it used to
    look like it had hung. Preloading fixed that, but doing it inline blocked uvicorn
    from accepting *any* request until torch finished loading - on a low-memory box
    that turned every restart into a multi-minute outage. Warming it off-thread keeps
    the original benefit without holding up boot.

    Set SKIP_EMBEDDING_PRELOAD=1 to skip entirely (useful when working on code that
    never touches RAG).
    """
    if os.getenv("SKIP_EMBEDDING_PRELOAD", "").strip() in ("1", "true", "True"):
        print("Skipping embedding preload (SKIP_EMBEDDING_PRELOAD set).")
        return

    def _warm():
        try:
            from core.embeddings import (get_embedding_model, EMBEDDING_PROVIDER,
                                         EMBEDDING_MODEL_NAME, COLLECTION_NAME)
            # The hosted provider has nothing to load — say which one is active instead, so
            # the log shows whether this instance can embed at all.
            if EMBEDDING_PROVIDER != "local":
                print(f"Embeddings: provider '{EMBEDDING_PROVIDER}' ({EMBEDDING_MODEL_NAME}), "
                      f"collection '{COLLECTION_NAME}' — no local model to preload.", flush=True)
                return
            print(f"Pre-loading embedding model ({EMBEDDING_MODEL_NAME})...", flush=True)
            get_embedding_model()
            print("Embedding model ready.", flush=True)
        except Exception as e:
            print(f"Embedding preload failed (will load on first use): {e}", flush=True)

    threading.Thread(target=_warm, name="embedding-preload", daemon=True).start()


@app.on_event("startup")
async def reconcile_stale_agent_tasks():
    """Fix up any AgentTask left at RUNNING by a previous server instance, so a page opened
    right after a restart never shows a false "Running..." state."""
    from core.agent_status import reconcile_all_stale_running
    reconcile_all_stale_running()


@app.on_event("startup")
async def start_monthly_scheduler():
    """Start the in-process background schedulers (no Redis needed): the monthly SEO/GEO
    audit run, and the fortnightly competitor-ad / four-weekly market-trend syncs. Each is
    independently opt-in - see core/scheduler.py."""
    try:
        from core.scheduler import start_scheduler
        start_scheduler()
    except Exception as e:
        print(f"Failed to start background schedulers: {e}")

# WebSocket streaming endpoint
from core.websocket import manager

@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    # Authenticate the socket with the same JWT used for HTTP. Browsers can't set
    # headers on a WebSocket, and we avoid putting the token in the URL (it can leak
    # into access logs), so the client sends {"type":"auth","token":"..."} as its
    # first frame. Without this, any anonymous client could connect and receive
    # every tenant's agent logs and generated content.
    import jwt as _jwt
    import json as _json
    from auth import SECRET_KEY, ALGORITHM
    import database, models

    await websocket.accept()
    try:
        raw = await websocket.receive_text()
        msg = _json.loads(raw)
        token = msg.get("token")
        payload = _jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        user_id = int(payload.get("sub"))
    except Exception:
        await websocket.close(code=1008)  # policy violation
        return

    # Bind this connection to exactly the workspaces this user owns. Broadcasts are
    # filtered against this set, so a client only ever receives its own tenant's data.
    db = database.SessionLocal()
    try:
        workspace_ids = {
            w.id for w in db.query(models.Workspace)
            .filter(models.Workspace.tenant_id.in_(
                db.query(models.TenantMember.tenant_id)
                  .filter(models.TenantMember.user_id == user_id).scalar_subquery())
                | (models.Workspace.user_id == user_id)).all()
        }
    finally:
        db.close()

    manager.register(websocket, user_id, workspace_ids)
    try:
        while True:
            # The only frames a client sends after auth are heartbeats, and answering them
            # is what makes sending them worth anything: a browser cannot tell a live socket
            # from one that died half-open until something comes back. After the auth frame
            # this connection used to be silent in both directions for its whole life, which
            # is also exactly the kind of connection a proxy or CDN closes on an idle timer.
            raw_frame = await websocket.receive_text()
            try:
                if _json.loads(raw_frame).get("type") == "ping":
                    await websocket.send_text(_json.dumps({"type": "pong"}))
            except Exception:
                # Anything unparseable or unrecognised is ignored, exactly as before: a bad
                # frame from one client must never be the reason that client loses its socket.
                pass
    except WebSocketDisconnect:
        manager.disconnect(websocket)

# Brand <-> creator chat no longer has a socket of its own. The /ws/chat/{room} relay that
# lived here was unauthenticated and keyed on a guessable "ws{workspace}_{handle}" room, and it
# stored nothing. Messages are now rows written through /api/inbox (inbox_routes.py) and pushed
# to exactly the two parties over the authenticated /ws socket above.

# Import and include routers here as they are built (Auth, Stripe, Agents, etc.)
import auth, models, database, payments, agent_routes, workspace_routes, connector_routes, publishing_routes, creative_routes
import schedule_routes

# Create tables in db (in production, use alembic for migrations)
#
# Boot must not depend on the database being reachable. This call used to run bare at
# import time, so any connectivity failure — a paused Supabase project, a DSN whose host
# resolves only over IPv6 on a network without an IPv6 route — raised straight out of
# `import main` and uvicorn exited before binding a port. The API then looked completely
# dead: no /docs, no 503, nothing to tell anyone what was wrong.
#
# Starting anyway means the process serves, the health check answers, and every DB-backed
# request returns the clean 503 the handler below produces, which says the database is
# unreachable and worth retrying. A bad DSN stays just as broken — it is simply legible.
try:
    models.Base.metadata.create_all(bind=database.engine)
except Exception as e:
    print("[startup] Could not reach the database to create tables: %s" % e)
    print("[startup] Serving anyway; database-backed requests will return 503 until it "
          "is reachable.")


def _run_light_migrations():
    """create_all() creates missing TABLES but never adds missing COLUMNS to tables that
    already exist. These idempotent ADD COLUMN IF NOT EXISTS statements bring older
    `campaigns` rows in line with the model without needing Alembic. Safe to run every boot."""
    from sqlalchemy import text
    stmts = [
        "ALTER TABLE campaigns ADD COLUMN IF NOT EXISTS name VARCHAR",
        "ALTER TABLE campaigns ADD COLUMN IF NOT EXISTS objective VARCHAR",
        "ALTER TABLE campaigns ADD COLUMN IF NOT EXISTS budget DOUBLE PRECISION DEFAULT 0.0",
        "ALTER TABLE campaigns ADD COLUMN IF NOT EXISTS daily_budget DOUBLE PRECISION",
        "ALTER TABLE campaigns ADD COLUMN IF NOT EXISTS meta_campaign_id VARCHAR",
        "ALTER TABLE campaigns ADD COLUMN IF NOT EXISTS version INTEGER DEFAULT 1",
        "ALTER TABLE campaigns ADD COLUMN IF NOT EXISTS version_group VARCHAR",
        # Google connection: GA4 property + sync stamp live on the Search Console row (one
        # OAuth grant covers both). Without these the /status endpoint raises on every
        # workspace that has already connected Google.
        "ALTER TABLE search_console_connections ADD COLUMN IF NOT EXISTS ga4_property_id VARCHAR",
        "ALTER TABLE search_console_connections ADD COLUMN IF NOT EXISTS last_synced_at TIMESTAMP",
        # Creative Studio generation metadata (core/creative/). Additive only — `status`
        # keeps its existing review-state meaning and is untouched.
        "ALTER TABLE ad_assets ADD COLUMN IF NOT EXISTS destination_url VARCHAR",
        "ALTER TABLE ad_assets ADD COLUMN IF NOT EXISTS generation_status VARCHAR",
        "ALTER TABLE ad_assets ADD COLUMN IF NOT EXISTS original_prompt TEXT",
        "ALTER TABLE ad_assets ADD COLUMN IF NOT EXISTS optimized_prompt TEXT",
        "ALTER TABLE ad_assets ADD COLUMN IF NOT EXISTS creative_spec JSON",
        "ALTER TABLE ad_assets ADD COLUMN IF NOT EXISTS platform VARCHAR",
        "ALTER TABLE ad_assets ADD COLUMN IF NOT EXISTS placement VARCHAR",
        "ALTER TABLE ad_assets ADD COLUMN IF NOT EXISTS aspect_ratio VARCHAR",
        "ALTER TABLE ad_assets ADD COLUMN IF NOT EXISTS media_type VARCHAR",
        "ALTER TABLE ad_assets ADD COLUMN IF NOT EXISTS provider VARCHAR",
        "ALTER TABLE ad_assets ADD COLUMN IF NOT EXISTS model VARCHAR",
        "ALTER TABLE ad_assets ADD COLUMN IF NOT EXISTS reference_image_url VARCHAR",
        "ALTER TABLE ad_assets ADD COLUMN IF NOT EXISTS error_message TEXT",
        "ALTER TABLE ad_assets ADD COLUMN IF NOT EXISTS created_at TIMESTAMP",
        # Meta Ads: the Facebook Page an ad's creative is published as (required to create
        # any ad) plus a default destination URL.
        "ALTER TABLE meta_ads_connections ADD COLUMN IF NOT EXISTS page_id VARCHAR",
        "ALTER TABLE meta_ads_connections ADD COLUMN IF NOT EXISTS page_name VARCHAR",
        "ALTER TABLE meta_ads_connections ADD COLUMN IF NOT EXISTS default_link_url VARCHAR",
        # Publishing foundation (backend/publishing/) — last_synced_at on existing connections.
        "ALTER TABLE github_connections ADD COLUMN IF NOT EXISTS last_synced_at TIMESTAMP",
        "ALTER TABLE shopify_connections ADD COLUMN IF NOT EXISTS last_synced_at TIMESTAMP",
        "ALTER TABLE wordpress_connections ADD COLUMN IF NOT EXISTS last_synced_at TIMESTAMP",
        # WordPress.com OAuth support + auto-apply (core/wpcom_oauth.py). Existing rows are
        # all Application Password connections, hence the default.
        "ALTER TABLE wordpress_connections ADD COLUMN IF NOT EXISTS auth_type VARCHAR DEFAULT 'app_password'",
        "ALTER TABLE wordpress_connections ADD COLUMN IF NOT EXISTS access_token VARCHAR",
        "ALTER TABLE wordpress_connections ADD COLUMN IF NOT EXISTS wpcom_site_id VARCHAR",
        "ALTER TABLE wordpress_connections ADD COLUMN IF NOT EXISTS api_base VARCHAR",
        "ALTER TABLE wordpress_connections ADD COLUMN IF NOT EXISTS auto_apply BOOLEAN DEFAULT FALSE",
        "ALTER TABLE wordpress_connections ADD COLUMN IF NOT EXISTS seo_plugin VARCHAR",
        "UPDATE wordpress_connections SET auth_type = 'app_password' WHERE auth_type IS NULL",
        # Brand guidelines beyond the four scraped fields (BrandProfile.guidelines).
        "ALTER TABLE brand_profiles ADD COLUMN IF NOT EXISTS guidelines JSON",
        # knowledge_chunks (core/vector_store.py) is the pgvector home of the RAG index.
        # create_all() makes the table, but Supabase turns RLS ON for new tables and a table
        # with RLS enabled and NO policy returns zero rows to every role that does not bypass
        # it. That is fail-closed, so nothing leaks — but it also silently empties the
        # knowledge base for any non-bypassing caller, and it leaves this as the one
        # workspace-scoped table without the isolation policy all its siblings carry.
        # Same predicate as ad_assets/seo_audits, so it inherits one definition of "mine".
        # Vision-written descriptions for Asset Vault search (core/asset_tagging.py).
        "ALTER TABLE media_assets ADD COLUMN IF NOT EXISTS description TEXT",
        "ALTER TABLE media_assets ADD COLUMN IF NOT EXISTS tagged_at TIMESTAMP",
        # Connection health (connector_routes status payloads): a revoked/expired token and
        # the ad account's ability to spend, so "Connected" / "Ready" stop being claims.
        "ALTER TABLE google_ads_connections ADD COLUMN IF NOT EXISTS auth_error TEXT",
        "ALTER TABLE meta_ads_connections ADD COLUMN IF NOT EXISTS auth_error TEXT",
        "ALTER TABLE meta_ads_connections ADD COLUMN IF NOT EXISTS funding_ok BOOLEAN",
        "ALTER TABLE meta_ads_connections ADD COLUMN IF NOT EXISTS funding_checked_at TIMESTAMP",
        "ALTER TABLE knowledge_chunks ENABLE ROW LEVEL SECURITY",
        "DROP POLICY IF EXISTS tenant_isolation ON knowledge_chunks",
        "CREATE POLICY tenant_isolation ON knowledge_chunks FOR ALL "
        "USING (workspace_id IN (SELECT app_my_workspace_ids()))",
    ]
    try:
        with database.engine.begin() as conn:
            for s in stmts:
                conn.execute(text(s))
    except Exception as e:
        print(f"Light migration warning (non-fatal): {e}")


_run_light_migrations()

import influencer_deal_routes
import posted_deal_routes
import payout_routes
import inbox_routes
import admin_routes
app.include_router(auth.router)
app.include_router(inbox_routes.router)
app.include_router(admin_routes.router)
app.include_router(payments.router)
app.include_router(agent_routes.router)
app.include_router(workspace_routes.router)
app.include_router(influencer_deal_routes.router)
app.include_router(posted_deal_routes.router)
app.include_router(payout_routes.router)
app.include_router(connector_routes.router)
app.include_router(publishing_routes.router)
app.include_router(creative_routes.router)
app.include_router(schedule_routes.router)
# notification_routes was written, complete with a model and three endpoints, but never
# included here - so the bell in the dashboard had no API to call and fell back to
# session-local state that vanished on refresh.
import notification_routes
app.include_router(notification_routes.router)
# Same problem: media_routes was written and never mounted, so the creator portal's
# payout-proof upload 404'd and silently submitted an unusable blob: URL instead.
import media_routes
app.include_router(media_routes.router)
# Brand kit, competitor ad vault, market-trend radar and the hybrid RAG query over all
# three. Mounted under the same /api/workspaces prefix, so every route in it goes through
# the workspace ownership check before reading a row.
import analytics_routes
app.include_router(analytics_routes.router)
import intelligence_routes
app.include_router(intelligence_routes.router)

# Locally-rendered media (Ken Burns ad videos from core/providers/kenburns_video.py).
# Mounted under /api so the Vite dev proxy forwards it and the same relative URL keeps
# working in production behind a single origin — no BACKEND_URL baked into stored records.
# Supabase storage would be the place for this once SUPABASE_URL/KEY are configured; until
# then serving from disk is what makes a generated video actually playable.
from fastapi.staticfiles import StaticFiles  # noqa: E402
from core.providers.kenburns_video import VIDEO_DIR  # noqa: E402

from core.providers.kenburns_video import MEDIA_ROOT  # noqa: E402

VIDEO_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/api/generated/videos", StaticFiles(directory=str(VIDEO_DIR)), name="generated-videos")

# Reference images uploaded for Creative Studio generation (workspace_routes.upload_asset).
# Filenames are server-generated UUIDs, so nothing user-controlled reaches the filesystem.
_UPLOAD_DIR = MEDIA_ROOT / "uploads"
_UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/api/generated/uploads", StaticFiles(directory=str(_UPLOAD_DIR)), name="generated-uploads")
