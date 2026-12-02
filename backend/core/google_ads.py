"""
Google Ads API connector.

Uses the Google Ads REST API directly via httpx (same pattern as meta_ads.py) rather than the
official google-ads Python client library, to avoid its heavy gRPC dependency and match this
codebase's existing style.

Requires (founder, one-time):
  - A Google Cloud OAuth client (can reuse the one already used for GOOGLE_CLIENT_ID/SECRET)
    with the https://www.googleapis.com/auth/adwords scope added on its consent screen, and
    this redirect URI registered: {BACKEND_URL}/api/connectors/google-ads/callback
  - A Google Ads developer token (Manager account -> Tools & Settings -> API Center).
    Test Account access works immediately against a designated test account; Basic Access
    (needed for a real customer account) requires Google's review (~5 business days).
  - The Manager (MCC) account's Customer ID, used as the login-customer-id header on every call.

NOT YET LIVE-TESTED end to end: unlike the Meta connector, this has not been exercised against
a real Google Ads account, since Basic Access approval is pending at the time this was written.
The REST contract below follows Google's documented Ads API shape; verify against a real/test
account once access is granted, and treat error messages as the first debugging signal.
"""
import os
import datetime
import httpx

# Pinned via env so a Google deprecation is a config change, not a code change - the same
# arrangement core/meta_ads.py uses for GRAPH_VERSION, and for the same reason.
#
# v22 was hardcoded here and Google has since BLOCKED it: every call answered
#   400 UNSUPPORTED_VERSION "Version v22 is deprecated. Requests to this version will be
#   blocked."
# so Google Ads was entirely non-functional, including listing the accounts a user can
# publish into. Measured against the live API on 2026-12-02 with a real token: v22 blocked,
# v23/v24/v25/v26 all answered 200, v27 does not exist. v26 is the newest that works, which
# buys the longest runway before the next block.
#
# Checked for field drift rather than assumed: the same GAQL customer query returned
# byte-identical results on v23 and v26, so moving several versions forward changes nothing
# this module reads. Bump GOOGLE_ADS_API_VERSION when Google blocks this one too; the
# symptom is UNSUPPORTED_VERSION on every call.
API_VERSION = os.getenv("GOOGLE_ADS_API_VERSION", "v26")
GOOGLE_ADS_HOST = f"https://googleads.googleapis.com/{API_VERSION}"
TOKEN_URI = "https://oauth2.googleapis.com/token"

CLIENT_ID = os.getenv("GOOGLE_ADS_CLIENT_ID", "")
CLIENT_SECRET = os.getenv("GOOGLE_ADS_CLIENT_SECRET", "")
DEVELOPER_TOKEN = os.getenv("GOOGLE_ADS_DEVELOPER_TOKEN", "")
LOGIN_CUSTOMER_ID = os.getenv("GOOGLE_ADS_LOGIN_CUSTOMER_ID", "")
BACKEND_URL = os.getenv("BACKEND_URL", "http://localhost:8005")
from core.oauth_base import callback_url  # noqa: E402
# Resolved through core.oauth_base so every connector agrees on one origin, and so a
# deployment can move them off the API host onto the app's own domain by setting
# CONNECTOR_REDIRECT_BASE. Unset, this is byte-identical to the previous value.
REDIRECT_URI = callback_url("/api/connectors/google-ads/callback")
# `adwords` alone is enough to run the Ads API, but fetch_user_email() below reads
# oauth2/v3/userinfo, which is gated on openid+email. Without them that call 401s and
# returns "", so a fully connected account rendered as "Google Ads connected ·" with a
# dangling separator and no address — indistinguishable from a half-finished connection.
SCOPE = "https://www.googleapis.com/auth/adwords openid email"

# Conservative bidding defaults that work without a conversion-tracking setup. Conversions-style
# objectives still use Maximize Clicks until the caller confirms conversion tracking exists -
# Maximize Conversions with no conversion data configured is a common source of API errors.
_OBJECTIVE_TO_BIDDING = {
    "traffic": "MAXIMIZE_CLICKS",
    "awareness": "MAXIMIZE_CLICKS",
    "brand awareness": "MAXIMIZE_CLICKS",
    "engagement": "MAXIMIZE_CLICKS",
}


def is_configured() -> bool:
    return bool(CLIENT_ID and CLIENT_SECRET and DEVELOPER_TOKEN)


def build_authorize_url(state: str) -> str:
    from urllib.parse import urlencode
    params = urlencode({
        "client_id": CLIENT_ID,
        "redirect_uri": REDIRECT_URI,
        "response_type": "code",
        "scope": SCOPE,
        "state": state,
        # offline + consent so Google returns a refresh_token (needed since access tokens
        # expire in ~1 hour and there's no user present to re-consent on every call).
        "access_type": "offline",
        "prompt": "consent",
    })
    return f"https://accounts.google.com/o/oauth2/v2/auth?{params}"


async def exchange_code(code: str) -> dict:
    async with httpx.AsyncClient(timeout=30) as client:
        r = await client.post(TOKEN_URI, data={
            "code": code,
            "client_id": CLIENT_ID,
            "client_secret": CLIENT_SECRET,
            "redirect_uri": REDIRECT_URI,
            "grant_type": "authorization_code",
        })
    if r.status_code != 200:
        raise RuntimeError(f"Google Ads token exchange failed: {r.status_code} {r.text[:300]}")
    return r.json()


async def fetch_user_email(access_token: str) -> str:
    async with httpx.AsyncClient(timeout=20) as client:
        r = await client.get("https://www.googleapis.com/oauth2/v3/userinfo",
                             headers={"Authorization": f"Bearer {access_token}"})
    return r.json().get("email", "") if r.status_code == 200 else ""


def _set_auth_error(conn, message) -> None:
    """Record (or clear, with None) a connection-level auth failure and COMMIT it.

    Committed here, not left to the caller, because the caller is a route that turns the
    failure into an HTTPException — it never reaches its own db.commit(), so a flag set on
    the ORM object would be thrown away with the request and the next status call would
    report the dead connection as Connected again.
    """
    if getattr(conn, "auth_error", None) == message:
        return
    try:
        from sqlalchemy.orm import object_session
        conn.auth_error = message
        sess = object_session(conn)
        if sess is not None:
            sess.commit()
    except Exception as e:      # recording the flag must never mask the real error
        print(f"[google_ads] could not record auth state: {e}")


async def _ensure_access_token(conn) -> str:
    """Refresh the access token if missing/near-expiry, persisting the new token + expiry onto
    the connection object. Caller (the route handler) is responsible for db.commit()."""
    if (conn.access_token and conn.token_expiry
            and conn.token_expiry > datetime.datetime.utcnow() + datetime.timedelta(minutes=2)):
        return conn.access_token
    if not conn.refresh_token:
        raise RuntimeError("Google Ads connection has no refresh token - reconnect required.")
    async with httpx.AsyncClient(timeout=30) as client:
        r = await client.post(TOKEN_URI, data={
            "refresh_token": conn.refresh_token,
            "client_id": CLIENT_ID,
            "client_secret": CLIENT_SECRET,
            "grant_type": "refresh_token",
        })
    if r.status_code != 200:
        # invalid_grant is permanent: the refresh token was revoked, or expired (Google
        # expires every refresh token from an OAuth app still in "Testing" mode after 7
        # days). Only a reconnect fixes it, so remember it rather than rediscovering it on
        # every call. Other failures (5xx, network) are transient and are not recorded.
        if "invalid_grant" in r.text:
            _set_auth_error(conn, "Google revoked or expired this connection's access. "
                                  "Reconnect Google Ads to continue.")
        raise RuntimeError(f"Could not refresh Google Ads token: {r.status_code} {r.text[:300]}")
    data = r.json()
    conn.access_token = data["access_token"]
    conn.token_expiry = datetime.datetime.utcnow() + datetime.timedelta(seconds=int(data.get("expires_in", 3600)))
    if getattr(conn, "auth_error", None):
        conn.auth_error = None      # a successful refresh proves the grant is alive again
    return conn.access_token


def _headers(access_token: str, login_customer_id: str = None) -> dict:
    """Headers for one Google Ads API call.

    login-customer-id is ONLY sent when this connection reaches its account *through* a
    manager. It tells Google "act as this manager", and Google then requires that manager
    to have access to the target customer — so sending our own manager id for every tenant
    made every customer's account unreachable unless they first linked it under us.

    Customers returned by listAccessibleCustomers are reachable directly by the
    authenticating user, so their connections store login_customer_id = None and the
    header is omitted: the customer's own OAuth grant is what authorises the call, and
    they can revoke it from their Google account at any time.
    """
    h = {
        "Authorization": f"Bearer {access_token}",
        "developer-token": DEVELOPER_TOKEN,
        "Content-Type": "application/json",
    }
    lcid = (login_customer_id or "").replace("-", "")
    if lcid:
        h["login-customer-id"] = lcid
    return h


def _conn_lcid(conn) -> str:
    """The manager id this connection must act through, or None for direct access."""
    return getattr(conn, "login_customer_id", None) or None


def _micros_to_major(v):
    try:
        return round(int(v) / 1_000_000, 2) if v is not None else None
    except (TypeError, ValueError):
        return None


async def _search(conn, customer_id: str, query: str, token_override: str = None) -> list:
    token = token_override or await _ensure_access_token(conn)
    async with httpx.AsyncClient(timeout=40) as client:
        r = await client.post(
            f"{GOOGLE_ADS_HOST}/customers/{customer_id}/googleAds:search",
            headers=_headers(token, _conn_lcid(conn)),
            json={"query": query},
        )
    if r.status_code != 200:
        raise RuntimeError(f"Google Ads query failed: {r.status_code} {r.text[:400]}")
    return r.json().get("results", [])


async def list_accessible_customers(conn) -> list:
    """Every Google Ads customer account this OAuth user can reach (typically the accounts
    under the connected Manager/MCC account)."""
    token = await _ensure_access_token(conn)
    async with httpx.AsyncClient(timeout=30) as client:
        r = await client.get(f"{GOOGLE_ADS_HOST}/customers:listAccessibleCustomers",
                             headers=_headers(token, _conn_lcid(conn)))
    if r.status_code != 200:
        raise RuntimeError(f"Could not list accessible customers: {r.status_code} {r.text[:300]}")
    customer_ids = [rn.split("/")[-1] for rn in r.json().get("resourceNames", [])]
    out = []
    for cid in customer_ids:
        name, is_manager = cid, False
        try:
            # customer.manager is the only reliable way to tell a manager (MCC) apart from
            # an ad account. Campaigns cannot exist inside a manager, so selecting one is
            # always a mistake — and the picker lists both side by side.
            rows = await _search(conn, cid,
                "SELECT customer.descriptive_name, customer.currency_code, customer.manager "
                "FROM customer LIMIT 1",
                token_override=token)
            if rows:
                cust = rows[0]["customer"]
                name = cust.get("descriptiveName") or cid
                is_manager = bool(cust.get("manager"))
        except Exception:
            pass  # a single account failing to resolve a display name isn't fatal
        out.append({"customer_id": cid, "name": name, "manager": is_manager})
    return out


async def list_campaigns(conn) -> list:
    if not conn.customer_id:
        raise RuntimeError("No Google Ads customer account selected.")
    rows = await _search(conn, conn.customer_id,
        "SELECT campaign.id, campaign.name, campaign.status, campaign.advertising_channel_type, "
        "campaign_budget.amount_micros, campaign_budget.resource_name FROM campaign "
        "ORDER BY campaign.id DESC LIMIT 50")
    out = []
    for row in rows:
        c = row.get("campaign", {})
        budget = row.get("campaignBudget", {})
        out.append({
            "id": c.get("id"),
            "name": c.get("name"),
            "status": c.get("status"),
            "channel_type": c.get("advertisingChannelType"),
            "daily_budget": _micros_to_major(budget.get("amountMicros")),
            "budget_resource_name": budget.get("resourceName"),
        })
    return out


async def publish_campaign(conn, name: str, objective: str, daily_budget_major: float = 200.0) -> dict:
    """Create a campaign on the connected customer account, in PAUSED status (no spend).
    Two-step mutate: a standalone campaign budget, then the campaign itself."""
    if not conn.customer_id:
        raise RuntimeError("No Google Ads customer account selected.")
    token = await _ensure_access_token(conn)
    customer_id = conn.customer_id
    micros = int(round(float(daily_budget_major) * 1_000_000))

    async with httpx.AsyncClient(timeout=40) as client:
        budget_res = await client.post(
            f"{GOOGLE_ADS_HOST}/customers/{customer_id}/campaignBudgets:mutate",
            headers=_headers(token, _conn_lcid(conn)),
            json={"operations": [{"create": {
                "name": f"{name or 'Raftra Campaign'} - Budget - {int(datetime.datetime.utcnow().timestamp())}",
                "amountMicros": str(micros),
                "deliveryMethod": "STANDARD",
            }}]},
        )
        if budget_res.status_code not in (200, 201):
            raise RuntimeError(f"Budget create failed: {budget_res.status_code} {budget_res.text[:400]}")
        budget_resource = budget_res.json()["results"][0]["resourceName"]

        bidding = _OBJECTIVE_TO_BIDDING.get((objective or "").strip().lower(), "MAXIMIZE_CONVERSIONS")
        bidding_field = "maximizeClicks" if bidding == "MAXIMIZE_CLICKS" else "maximizeConversions"
        campaign_body = {
            "name": name or "Raftra Campaign",
            "status": "PAUSED",              # never auto-spend
            "advertisingChannelType": "SEARCH",
            "campaignBudget": budget_resource,
            bidding_field: {},
            "networkSettings": {
                "targetGoogleSearch": True,
                "targetSearchNetwork": True,
                "targetContentNetwork": False,
                "targetPartnerSearchNetwork": False,
            },
        }
        camp_res = await client.post(
            f"{GOOGLE_ADS_HOST}/customers/{customer_id}/campaigns:mutate",
            headers=_headers(token, _conn_lcid(conn)),
            json={"operations": [{"create": campaign_body}]},
        )
    if camp_res.status_code not in (200, 201):
        raise RuntimeError(f"Campaign create failed: {camp_res.status_code} {camp_res.text[:400]}")
    resource_name = camp_res.json()["results"][0]["resourceName"]
    campaign_id = resource_name.split("/")[-1]
    return {
        "campaign_id": campaign_id,
        "url": f"https://ads.google.com/aw/campaigns?campaignId={campaign_id}&ocid={customer_id}",
    }


async def set_campaign_status(conn, campaign_id: str, status: str) -> dict:
    """Pause (kill) or re-activate a campaign. status in {PAUSED, ENABLED}."""
    status = (status or "").upper()
    if status not in ("PAUSED", "ENABLED"):
        raise RuntimeError("status must be PAUSED or ENABLED")
    token = await _ensure_access_token(conn)
    resource_name = f"customers/{conn.customer_id}/campaigns/{campaign_id}"
    async with httpx.AsyncClient(timeout=30) as client:
        r = await client.post(
            f"{GOOGLE_ADS_HOST}/customers/{conn.customer_id}/campaigns:mutate",
            headers=_headers(token, _conn_lcid(conn)),
            json={"operations": [{
                "update": {"resourceName": resource_name, "status": status},
                "updateMask": "status",
            }]},
        )
    if r.status_code not in (200, 201):
        raise RuntimeError(f"Could not update campaign status: {r.status_code} {r.text[:300]}")
    return {"campaign_id": campaign_id, "status": status}


async def update_campaign_budget(conn, budget_resource_name: str, daily_budget_major: float) -> dict:
    """Note: unlike Meta, the budget lives on a separate CampaignBudget resource, not the
    campaign itself - the caller needs that resource name (from list_campaigns), not the
    campaign id."""
    token = await _ensure_access_token(conn)
    minor = int(round(float(daily_budget_major) * 1_000_000))
    async with httpx.AsyncClient(timeout=30) as client:
        r = await client.post(
            f"{GOOGLE_ADS_HOST}/customers/{conn.customer_id}/campaignBudgets:mutate",
            headers=_headers(token, _conn_lcid(conn)),
            json={"operations": [{
                "update": {"resourceName": budget_resource_name, "amountMicros": str(minor)},
                "updateMask": "amount_micros",
            }]},
        )
    if r.status_code not in (200, 201):
        raise RuntimeError(f"Could not update budget: {r.status_code} {r.text[:300]}")
    return {"daily_budget": round(minor / 1_000_000, 2)}


# ───────────────────────────────────────────────── full Search launch (campaign → ad → assets)
#
# publish_campaign() above creates a campaign shell only. Everything below builds the whole
# hierarchy a Search campaign needs to actually deliver once a human enables it:
#
#   CampaignBudget → Campaign → AdGroup → Keywords → ResponsiveSearchAd → Sitelinks → Callouts
#
# Google enforces hard limits on every asset. We validate the entire payload BEFORE the first
# mutate, because Google Ads has no transaction across services: a headline rejected at step 5
# would otherwise leave an orphaned campaign + budget behind.

RSA_HEADLINE_MAX = 30
RSA_DESCRIPTION_MAX = 90
RSA_MIN_HEADLINES = 3       # Google rejects a responsive search ad with fewer
RSA_MAX_HEADLINES = 15
RSA_MIN_DESCRIPTIONS = 2
RSA_MAX_DESCRIPTIONS = 4
KEYWORD_TEXT_MAX = 80
KEYWORD_WORD_MAX = 10
SITELINK_TEXT_MAX = 25
SITELINK_DESC_MAX = 35
CALLOUT_TEXT_MAX = 25


class GoogleAdsValidationError(Exception):
    """The approved strategy cannot produce a valid Search campaign. Raised before any API
    call is made, and carries every problem at once so the user fixes them in one pass rather
    than discovering them one failed publish at a time."""

    def __init__(self, problems):
        self.problems = list(problems)
        super().__init__(" ".join(self.problems))


class GoogleAdsApiError(Exception):
    """A Google Ads API call failed. `.message` is already phrased for the user."""

    def __init__(self, message: str, status_code: int = None, codes=None):
        self.message = message
        self.status_code = status_code
        self.codes = list(codes or [])
        super().__init__(message)


# Google returns enum names like "DEVELOPER_TOKEN_NOT_APPROVED" buried in a GoogleAdsFailure.
# Raw enums are useless to whoever clicked Publish, so map the ones that actually happen.
_ERROR_HINTS = {
    "DEVELOPER_TOKEN_NOT_APPROVED":
        "Your Google Ads developer token is not approved for production accounts. Apply for "
        "Basic Access in your manager account under Tools & Settings → API Center.",
    "DEVELOPER_TOKEN_PROHIBITED":
        "This developer token cannot be used with this account. Check that the token belongs to "
        "the manager account set as GOOGLE_ADS_LOGIN_CUSTOMER_ID.",
    "CUSTOMER_NOT_ENABLED":
        "That Google Ads account is not active (it may be closed, suspended, or missing billing).",
    "USER_PERMISSION_DENIED":
        "The connected Google account cannot access this Ads account. Confirm it is linked under "
        "your manager account and reconnect.",
    "NOT_ADS_USER":
        "The connected Google account has no Google Ads profile.",
    "CUSTOMER_NOT_FOUND":
        "That Google Ads customer account no longer exists. Pick a different account.",
    "INVALID_CUSTOMER_ID":
        "The selected Google Ads customer id is malformed. Re-select the account.",
    "AUTHENTICATION_ERROR":
        "Google rejected the stored credentials. Disconnect and reconnect Google Ads.",
    "OAUTH_TOKEN_EXPIRED":
        "The Google Ads authorisation expired. Disconnect and reconnect Google Ads.",
    "RESOURCE_EXHAUSTED":
        "Google Ads is rate-limiting this account. Wait a few minutes and publish again.",
    "QUOTA_ERROR":
        "The Google Ads API quota for this developer token is exhausted. Try again later.",
    "BUDGET_AMOUNT_TOO_SMALL":
        "The daily budget is below the minimum Google allows for this account's currency.",
    "DUPLICATE_NAME":
        "A campaign or budget with this name already exists in the account. Rename the campaign.",
    "STRING_TOO_LONG":
        "One of the text assets exceeds the Google Ads character limit.",
    "INVALID_URL":
        "The landing page URL is not a valid destination Google will accept.",
    "SERVICE_DISABLED":
        "The Google Ads API is not enabled on the Google Cloud project behind this OAuth client.",
}


def _friendly_error(resp, action: str) -> "GoogleAdsApiError":
    """Turn a failed Google Ads REST response into an error a user can act on."""
    codes, messages = [], []
    try:
        payload = resp.json()
    except Exception:
        payload = {}
    err = (payload or {}).get("error") or {}
    for detail in err.get("details") or []:
        for e in detail.get("errors") or []:
            msg = (e.get("message") or "").strip()
            if msg:
                messages.append(msg)
            for value in (e.get("errorCode") or {}).values():
                if isinstance(value, str):
                    codes.append(value)
    if not messages and err.get("message"):
        messages.append(err["message"])
    if not messages:
        messages.append((resp.text or "")[:200] or f"HTTP {resp.status_code}")

    hint = next((_ERROR_HINTS[c] for c in codes if c in _ERROR_HINTS), None)
    if not hint:
        blob = " ".join(codes + messages).upper()
        hint = next((v for k, v in _ERROR_HINTS.items() if k in blob), None)

    detail = messages[0]
    if len(messages) > 1:
        detail += f" (+{len(messages) - 1} more)"
    text = f"{action} failed: {detail}"
    if hint:
        text += f" — {hint}"
    return GoogleAdsApiError(text, status_code=resp.status_code, codes=codes)


def parse_keyword(raw):
    """Normalise one approved keyword into (text, match_type).

    Match type may be explicit (``{"text": ..., "match_type": "EXACT"}``) or encoded in the
    conventional Google Ads Editor punctuation the strategy tends to produce:
    ``[shoes]`` = exact, ``"shoes"`` = phrase, bare = broad.
    """
    match_type = ""
    if isinstance(raw, dict):
        text = str(raw.get("text") or raw.get("keyword") or raw.get("term") or "").strip()
        match_type = str(raw.get("match_type") or raw.get("matchType") or "").strip().upper()
        if match_type not in ("EXACT", "PHRASE", "BROAD"):
            match_type = ""
    else:
        text = str(raw or "").strip()

    if not text:
        return None
    if not match_type:
        if text.startswith("[") and text.endswith("]"):
            match_type, text = "EXACT", text[1:-1].strip()
        elif text.startswith('"') and text.endswith('"'):
            match_type, text = "PHRASE", text[1:-1].strip()
        else:
            match_type = "BROAD"
    else:
        text = text.strip('[]"').strip()
    return (text, match_type) if text else None


def parse_extensions(items):
    """Split the strategy's flat ``extensions`` list into sitelinks and callouts.

    The strategy agent emits prefixed strings ("Sitelink: Free Shipping", "Callout: 24/7
    Support"), so the prefix is the only type signal available. Anything unprefixed is treated
    as a callout when it fits the callout limit; whatever can't be classified is returned as a
    warning rather than dropped, so the publish result can say what was skipped.
    """
    sitelinks, callouts, warnings = [], [], []
    for raw in items or []:
        if isinstance(raw, dict):
            kind = str(raw.get("type") or "").strip().lower()
            text = str(raw.get("text") or raw.get("link_text") or raw.get("value") or "").strip()
            url = str(raw.get("url") or raw.get("final_url") or "").strip() or None
            if not text:
                continue
            if kind.startswith("sitelink"):
                sitelinks.append({"text": text, "url": url,
                                  "description": str(raw.get("description") or "").strip() or None})
            else:
                callouts.append(text)
            continue

        s = str(raw or "").strip()
        if not s:
            continue
        label, _, rest = s.partition(":")
        label_l = label.strip().lower()
        rest = rest.strip()
        if label_l.startswith("sitelink") and rest:
            # The strategy writes "Sitelink: Start Practice - Try real coding challenges",
            # packing the link text and its description around a dash. Google stores those as
            # separate fields with very different limits (linkText 25, description 35), so
            # treating the whole string as link text makes every sitelink fail validation.
            link_text, sep, description = rest.partition(" - ")
            sitelinks.append({"text": link_text.strip() if sep else rest,
                              "description": description.strip() if sep else None,
                              "url": None})
        elif label_l.startswith("callout") and rest:
            callouts.append(rest)
        elif len(s) <= CALLOUT_TEXT_MAX:
            callouts.append(s)
        else:
            warnings.append(f'Extension "{s[:40]}…" has no Sitelink:/Callout: prefix and is too '
                            f'long for a callout ({len(s)}/{CALLOUT_TEXT_MAX}) — skipped.')
    return sitelinks, callouts, warnings


def _valid_url(url: str) -> bool:
    from urllib.parse import urlparse
    try:
        parts = urlparse(str(url or "").strip())
    except Exception:
        return False
    return parts.scheme in ("http", "https") and bool(parts.netloc)


def validate_search_payload(*, headlines, descriptions, keywords, final_url,
                            sitelinks, callouts, daily_budget_major) -> dict:
    """Check everything Google will check, before anything is created.

    Two severities, split by whether the campaign can still be built:

      * **problems** stop the publish (raised as GoogleAdsValidationError, all at once, each
        naming the offending field and value) — too few usable headlines or descriptions, no
        valid landing page, no budget. Nothing is created.
      * **warnings** are individual assets that were skipped — one over-long headline out of
        twelve, a duplicate, an oversized callout. Google caps these anyway, so dropping the
        offender and publishing the valid remainder beats failing the whole campaign over a
        single character. Every skip is reported, never silent.

    Returns the cleaned payload plus those warnings.
    """
    problems, warnings = [], []

    clean_headlines = [str(h).strip() for h in (headlines or []) if str(h).strip()]
    clean_descriptions = [str(d).strip() for d in (descriptions or []) if str(d).strip()]

    def usable(values, limit, kind):
        """Drop the over-long and the duplicated, saying exactly what went and why."""
        out, seen = [], set()
        for i, v in enumerate(values):
            if len(v) > limit:
                warnings.append(f'{kind} {i + 1} skipped — {len(v)}/{limit} characters: "{v}".')
                continue
            if v.casefold() in seen:
                warnings.append(f'Duplicate {kind.lower()} skipped — "{v}".')
                continue
            seen.add(v.casefold())
            out.append(v)
        return out

    fitting_headlines = usable(clean_headlines, RSA_HEADLINE_MAX, "Headline")
    fitting_descriptions = usable(clean_descriptions, RSA_DESCRIPTION_MAX, "Description")

    if len(fitting_headlines) < RSA_MIN_HEADLINES:
        problems.append(f"A responsive search ad needs at least {RSA_MIN_HEADLINES} headlines of "
                        f"{RSA_HEADLINE_MAX} characters or fewer — only {len(fitting_headlines)} of "
                        f"the {len(clean_headlines)} approved headlines qualify.")
    if len(fitting_descriptions) < RSA_MIN_DESCRIPTIONS:
        problems.append(f"A responsive search ad needs at least {RSA_MIN_DESCRIPTIONS} descriptions "
                        f"of {RSA_DESCRIPTION_MAX} characters or fewer — only "
                        f"{len(fitting_descriptions)} of the {len(clean_descriptions)} approved "
                        f"descriptions qualify.")

    # Keep the first N — Google caps the ad, and the strategy often generates more.
    final_headlines = fitting_headlines[:RSA_MAX_HEADLINES]
    final_descriptions = fitting_descriptions[:RSA_MAX_DESCRIPTIONS]

    parsed, seen_keywords = [], set()
    for raw in keywords or []:
        item = parse_keyword(raw)
        if not item:
            continue
        text, match_type = item
        if len(text) > KEYWORD_TEXT_MAX:
            warnings.append(f'Keyword skipped — {len(text)}/{KEYWORD_TEXT_MAX} characters: "{text[:40]}…".')
            continue
        if len(text.split()) > KEYWORD_WORD_MAX:
            warnings.append(f'Keyword skipped — more than {KEYWORD_WORD_MAX} words: "{text}".')
            continue
        key = (text.casefold(), match_type)
        if key in seen_keywords:
            continue          # silently de-duplicated; a repeat is not worth reporting
        seen_keywords.add(key)
        parsed.append({"text": text, "match_type": match_type})

    if not _valid_url(final_url):
        problems.append(f'Landing page "{final_url or "(empty)"}" is not a valid http(s) URL. '
                        f"Set one on the campaign or add your website to the workspace.")

    try:
        budget = float(daily_budget_major)
    except (TypeError, ValueError):
        budget = 0.0
    if budget <= 0:
        problems.append(f"Daily budget must be greater than zero (got {daily_budget_major!r}).")

    clean_sitelinks, clean_callouts = [], []
    for sl in sitelinks or []:
        text = str(sl.get("text") or "").strip()
        if not text:
            continue
        if len(text) > SITELINK_TEXT_MAX:
            warnings.append(f'Sitelink skipped — link text is {len(text)}/{SITELINK_TEXT_MAX} '
                            f'characters: "{text}".')
            continue
        url = sl.get("url") or final_url
        if not _valid_url(url):
            continue          # falls back to the campaign URL, which is validated above
        description = str(sl.get("description") or "").strip()
        if description and len(description) > SITELINK_DESC_MAX:
            warnings.append(f'Sitelink "{text}" kept, but its description is '
                            f'{len(description)}/{SITELINK_DESC_MAX} characters and was dropped.')
            description = ""
        clean_sitelinks.append({"text": text, "url": url, "description": description or None})
    for text in callouts or []:
        text = str(text).strip()
        if not text:
            continue
        if len(text) > CALLOUT_TEXT_MAX:
            warnings.append(f'Callout skipped — {len(text)}/{CALLOUT_TEXT_MAX} characters: "{text}".')
            continue
        clean_callouts.append(text)

    if problems:
        raise GoogleAdsValidationError(problems)

    return {
        "headlines": final_headlines,
        "descriptions": final_descriptions,
        "keywords": parsed,
        "final_url": str(final_url).strip(),
        "sitelinks": clean_sitelinks,
        "callouts": clean_callouts,
        "daily_budget_major": budget,
        "warnings": warnings,
        "dropped_headlines": len(fitting_headlines) - len(final_headlines),
        "dropped_descriptions": len(fitting_descriptions) - len(final_descriptions),
    }


async def _mutate(client, token, lcid, customer_id: str, service: str, operations: list, action: str) -> list:
    """One mutate against a Google Ads service. Raises a user-facing GoogleAdsApiError."""
    r = await client.post(
        f"{GOOGLE_ADS_HOST}/customers/{customer_id}/{service}:mutate",
        headers=_headers(token, lcid),
        json={"operations": operations},
    )
    if r.status_code not in (200, 201):
        raise _friendly_error(r, action)
    return r.json().get("results", [])


async def _remove_quietly(client, token, lcid, customer_id: str, service: str, resource_names: list):
    """Best-effort cleanup so a failed launch leaves nothing behind. Never raises: the caller is
    already reporting the original failure, and a cleanup error would mask it."""
    for rn in [x for x in resource_names if x]:
        try:
            await client.post(
                f"{GOOGLE_ADS_HOST}/customers/{customer_id}/{service}:mutate",
                headers=_headers(token, lcid), json={"operations": [{"remove": rn}]})
        except Exception:
            pass


async def _resolve_geo_targets(client, token, lcid, customer_id: str, locations: list) -> tuple:
    """Map plain location names ("Mumbai", "India") onto geo target constants.

    Best effort by design: geo targeting is a refinement, not a precondition for a valid
    campaign, so an unresolvable place name becomes a warning instead of failing the publish.
    """
    names = [str(x).strip() for x in (locations or []) if str(x).strip()]
    if not names:
        return [], []
    try:
        r = await client.post(
            f"{GOOGLE_ADS_HOST}/geoTargetConstants:suggest",
            headers=_headers(token, lcid),
            json={"locale": "en", "countryCode": "IN", "locationNames": {"names": names[:20]}},
        )
        if r.status_code != 200:
            return [], [f"Geo targeting skipped — Google could not resolve the locations "
                        f"({', '.join(names)}). The campaign targets all locations."]
        suggestions = r.json().get("geoTargetConstantSuggestions", [])
    except Exception as e:
        return [], [f"Geo targeting skipped — {e}. The campaign targets all locations."]

    resolved, matched = [], set()
    for s in suggestions:
        const = (s.get("geoTargetConstant") or {})
        rn, status = const.get("resourceName"), const.get("status")
        if rn and status == "ENABLED" and rn not in resolved:
            resolved.append(rn)
            matched.add(str(s.get("searchTerm") or const.get("name") or "").casefold())

    warnings = []
    unmatched = [n for n in names if n.casefold() not in matched]
    if unmatched and resolved:
        warnings.append(f"Geo targeting could not resolve: {', '.join(unmatched)}.")
    elif not resolved:
        warnings.append(f"Geo targeting skipped — none of {', '.join(names)} matched a Google "
                        f"location. The campaign targets all locations.")
    return resolved, warnings


async def launch(conn, *, name: str, objective: str = "", headlines, descriptions, keywords,
                 final_url: str, sitelinks=None, callouts=None, daily_budget_major: float = 200.0,
                 geo_locations=None, duration_days: int = None,
                 campaign_type: str = "Search") -> dict:
    """Create a complete, PAUSED Search campaign from the approved strategy.

    Builds CampaignBudget → Campaign → AdGroup → Keywords → ResponsiveSearchAd → Sitelinks →
    Callouts. Prefer this over publish_campaign(), which creates a campaign with nothing inside
    it and therefore can never deliver.

    The campaign is always created PAUSED and is never enabled here — activating it (and
    therefore starting spend) stays a deliberate human action inside Google Ads.
    """
    if not conn.customer_id:
        raise GoogleAdsApiError("No Google Ads customer account selected.")

    # None for a directly-authorised account; a manager id only when we must act through one.
    lcid = _conn_lcid(conn)

    warnings = []
    sitelinks = list(sitelinks or [])
    callouts = list(callouts or [])

    if (campaign_type or "Search").strip().lower() != "search":
        warnings.append(
            f'The approved strategy asks for a "{campaign_type}" campaign, but only Search '
            f"campaigns can be built through the API today — a Search campaign was created "
            f"instead. Change the type inside Google Ads if that is wrong.")

    # Validate everything first: Google has no cross-service transaction, so a late rejection
    # would otherwise strand a half-built campaign in the account.
    clean = validate_search_payload(
        headlines=headlines, descriptions=descriptions, keywords=keywords, final_url=final_url,
        sitelinks=sitelinks, callouts=callouts, daily_budget_major=daily_budget_major)

    warnings.extend(clean.get("warnings") or [])
    if clean["dropped_headlines"]:
        warnings.append(f"{clean['dropped_headlines']} extra headline(s) were not used — Google "
                        f"allows at most {RSA_MAX_HEADLINES} per responsive search ad.")
    if clean["dropped_descriptions"]:
        warnings.append(f"{clean['dropped_descriptions']} extra description(s) were not used — "
                        f"Google allows at most {RSA_MAX_DESCRIPTIONS} per responsive search ad.")
    if not clean["keywords"]:
        warnings.append("No valid keywords were found in the approved strategy, so the ad group "
                        "has none. A Search campaign will not serve without keywords.")

    token = await _ensure_access_token(conn)
    customer_id = conn.customer_id
    micros = int(round(clean["daily_budget_major"] * 1_000_000))
    stamp = int(datetime.datetime.utcnow().timestamp())
    campaign_name = (name or "Raftra Campaign").strip()[:255]

    budget_rn = campaign_rn = None
    async with httpx.AsyncClient(timeout=60) as client:
        results = await _mutate(client, token, lcid, customer_id, "campaignBudgets", [{"create": {
            "name": f"{campaign_name} - Budget - {stamp}",
            "amountMicros": str(micros),
            "deliveryMethod": "STANDARD",
            "explicitlyShared": False,
        }}], "Creating the campaign budget")
        budget_rn = results[0]["resourceName"]

        try:
            campaign_body = {
                "name": f"{campaign_name} - {stamp}",
                "status": "PAUSED",                 # never auto-spend
                "advertisingChannelType": "SEARCH",
                "campaignBudget": budget_rn,
                "networkSettings": {
                    "targetGoogleSearch": True,
                    "targetSearchNetwork": True,
                    "targetContentNetwork": False,
                    "targetPartnerSearchNetwork": False,
                },
            }
            # Bidding: Maximize Clicks is TargetSpend in the API. Everything else falls back to
            # Manual CPC, which is the only strategy that never depends on conversion tracking
            # the workspace may not have set up yet.
            if _OBJECTIVE_TO_BIDDING.get((objective or "").strip().lower()) == "MAXIMIZE_CLICKS":
                campaign_body["targetSpend"] = {}
            else:
                campaign_body["manualCpc"] = {"enhancedCpcEnabled": False}

            today = datetime.date.today()
            campaign_body["startDate"] = today.strftime("%Y-%m-%d")
            if duration_days and int(duration_days) > 0:
                campaign_body["endDate"] = (today + datetime.timedelta(days=int(duration_days))).strftime("%Y-%m-%d")

            results = await _mutate(client, token, lcid, customer_id, "campaigns",
                                    [{"create": campaign_body}], "Creating the campaign")
            campaign_rn = results[0]["resourceName"]
            campaign_id = campaign_rn.split("/")[-1]

            # Geo targeting (best effort — never blocks the launch).
            geo_rns, geo_warnings = await _resolve_geo_targets(client, token, lcid, customer_id, geo_locations)
            warnings.extend(geo_warnings)
            if geo_rns:
                try:
                    await _mutate(client, token, lcid, customer_id, "campaignCriteria",
                                  [{"create": {"campaign": campaign_rn,
                                               "location": {"geoTargetConstant": rn}}} for rn in geo_rns],
                                  "Applying geo targeting")
                except GoogleAdsApiError as e:
                    warnings.append(f"Geo targeting was not applied — {e.message}")

            cpc_bid = max(100_000, min(50_000_000, int(micros * 0.1)))
            results = await _mutate(client, token, lcid, customer_id, "adGroups", [{"create": {
                "name": f"{campaign_name} - Ad Group",
                "campaign": campaign_rn,
                "status": "ENABLED",           # the PAUSED campaign above is what stops delivery
                "type": "SEARCH_STANDARD",
                "cpcBidMicros": str(cpc_bid),
            }}], "Creating the ad group")
            ad_group_rn = results[0]["resourceName"]
            ad_group_id = ad_group_rn.split("/")[-1]

            keyword_resources = []
            if clean["keywords"]:
                results = await _mutate(client, token, lcid, customer_id, "adGroupCriteria", [
                    {"create": {"adGroup": ad_group_rn, "status": "ENABLED",
                                "keyword": {"text": k["text"], "matchType": k["match_type"]}}}
                    for k in clean["keywords"]
                ], "Creating keywords")
                keyword_resources = [
                    {"resource_name": r["resourceName"], "text": k["text"], "match_type": k["match_type"]}
                    for r, k in zip(results, clean["keywords"])
                ]

            results = await _mutate(client, token, lcid, customer_id, "adGroupAds", [{"create": {
                "adGroup": ad_group_rn,
                "status": "ENABLED",
                "ad": {
                    "finalUrls": [clean["final_url"]],
                    "responsiveSearchAd": {
                        "headlines": [{"text": h} for h in clean["headlines"]],
                        "descriptions": [{"text": d} for d in clean["descriptions"]],
                    },
                },
            }}], "Creating the responsive search ad")
            ad_group_ad_rn = results[0]["resourceName"]
            ad_id = ad_group_ad_rn.split("~")[-1]

            # Sitelinks and callouts are refinements: a failure here is reported, not fatal,
            # because the campaign underneath is already valid and complete.
            created_assets = {"sitelinks": [], "callouts": []}
            if clean["sitelinks"]:
                try:
                    # Only linkText is sent. Google requires description1 and description2 to be
                    # set together, and the strategy supplies a single description line, so
                    # sending it would fail the whole asset — the sitelink itself is what
                    # matters, and it is created correctly.
                    results = await _mutate(client, token, lcid, customer_id, "assets", [
                        {"create": {"finalUrls": [sl["url"]],
                                    "sitelinkAsset": {"linkText": sl["text"]}}}
                        for sl in clean["sitelinks"]
                    ], "Creating sitelink assets")
                    asset_rns = [r["resourceName"] for r in results]
                    await _mutate(client, token, lcid, customer_id, "campaignAssets", [
                        {"create": {"campaign": campaign_rn, "asset": rn, "fieldType": "SITELINK"}}
                        for rn in asset_rns
                    ], "Linking sitelinks to the campaign")
                    created_assets["sitelinks"] = [
                        {"resource_name": rn, "text": sl["text"]}
                        for rn, sl in zip(asset_rns, clean["sitelinks"])
                    ]
                except GoogleAdsApiError as e:
                    warnings.append(f"Sitelinks were not created — {e.message}")

            if clean["callouts"]:
                try:
                    results = await _mutate(client, token, lcid, customer_id, "assets", [
                        {"create": {"calloutAsset": {"calloutText": text}}}
                        for text in clean["callouts"]
                    ], "Creating callout assets")
                    asset_rns = [r["resourceName"] for r in results]
                    await _mutate(client, token, lcid, customer_id, "campaignAssets", [
                        {"create": {"campaign": campaign_rn, "asset": rn, "fieldType": "CALLOUT"}}
                        for rn in asset_rns
                    ], "Linking callouts to the campaign")
                    created_assets["callouts"] = [
                        {"resource_name": rn, "text": text}
                        for rn, text in zip(asset_rns, clean["callouts"])
                    ]
                except GoogleAdsApiError as e:
                    warnings.append(f"Callouts were not created — {e.message}")

        except Exception:
            # Anything that got created before the failure is removed, so a retry starts clean
            # instead of piling half-built campaigns into the account.
            await _remove_quietly(client, token, lcid, customer_id, "campaigns", [campaign_rn])
            await _remove_quietly(client, token, lcid, customer_id, "campaignBudgets", [budget_rn])
            raise

    return {
        "customer_id": customer_id,
        "campaign_id": campaign_id,
        "campaign_resource_name": campaign_rn,
        "campaign_name": campaign_body["name"],
        "campaign_status": "PAUSED",
        "campaign_budget_id": budget_rn.split("/")[-1],
        "campaign_budget_resource_name": budget_rn,
        "daily_budget": round(micros / 1_000_000, 2),
        "ad_group_id": ad_group_id,
        "ad_group_resource_name": ad_group_rn,
        "ad_id": ad_id,
        "ad_group_ad_resource_name": ad_group_ad_rn,
        "headlines": clean["headlines"],
        "descriptions": clean["descriptions"],
        "final_url": clean["final_url"],
        "keywords": keyword_resources,
        "assets": created_assets,
        "geo_target_constants": geo_rns,
        "warnings": warnings,
        "url": f"https://ads.google.com/aw/campaigns?campaignId={campaign_id}&ocid={customer_id}",
    }


# ----------------------------------------------------------------- display / image ads
#
# Google publishing was Search-only, which meant the image this product generates never
# reached Google at all: responsive search ads are text, so there was nothing to upload.
# A brand that had a creative sitting in the Ad Library could publish it to Meta and not
# to Google, and nothing in the UI explained the asymmetry.
#
# These build the other half: upload the creative as an image asset, then a DISPLAY
# campaign carrying it. Same rules as everywhere else here - created PAUSED, never
# enabled, and rolled back if any step fails.
#
# Google's own image requirements, which is why the bytes are re-cut rather than sent
# as generated (a 1024x1024 ad image is not a valid landscape marketing image):
#   marketingImages        1.91:1, at least 600x314
#   squareMarketingImages  1:1,    at least 300x300
#   squareLogoImages       1:1,    at least 128x128
# Re-confirm against Google's docs before trusting these numbers - they do change.
_DISPLAY_LANDSCAPE = (1.91, 600, 314)
_DISPLAY_SQUARE = (1.0, 300, 300)
_DISPLAY_LOGO = (1.0, 128, 128)

DISPLAY_MAX_HEADLINE = 30
DISPLAY_MAX_LONG_HEADLINE = 90
DISPLAY_MAX_DESCRIPTION = 90
DISPLAY_MAX_BUSINESS_NAME = 25


async def _image_bytes(url: str) -> bytes:
    """The creative as raw bytes, whatever form it arrived in.

    Providers disagree: Pollinations returns an https URL, Gemini a base64 data: URI. The
    same split core/creative/service.py already handles for the Meta path.
    """
    if not url:
        raise GoogleAdsApiError("No creative image was supplied for the display ad.")
    if url.startswith("data:"):
        import base64 as _b64
        head, _, payload = url.partition(",")
        if not payload:
            raise GoogleAdsApiError("The creative data URI carried no image data.")
        return _b64.b64decode(payload + "=" * (-len(payload) % 4))
    async with httpx.AsyncClient(timeout=60, follow_redirects=True) as client:
        r = await client.get(url)
    if r.status_code != 200:
        raise GoogleAdsApiError(f"Could not fetch the creative image ({r.status_code}).")
    return r.content


def _cut_to_ratio(data: bytes, spec) -> bytes:
    """Centre-crop to an aspect ratio and scale up to Google's minimum, as PNG.

    Cropped rather than letterboxed: Google rejects an image whose ratio is wrong, and
    padding to fit would put bars into the creative. Centre is the safest guess when
    nothing knows where the subject is.
    """
    from PIL import Image
    import io as _io

    ratio, min_w, min_h = spec
    im = Image.open(_io.BytesIO(data))
    if im.mode not in ("RGB", "RGBA"):
        im = im.convert("RGB")
    w, h = im.size
    want_h = int(round(w / ratio))
    if want_h <= h:
        top = (h - want_h) // 2
        im = im.crop((0, top, w, top + want_h))
    else:
        want_w = int(round(h * ratio))
        left = (w - want_w) // 2
        im = im.crop((left, 0, left + want_w, h))

    if im.size[0] < min_w or im.size[1] < min_h:
        scale = max(min_w / im.size[0], min_h / im.size[1])
        im = im.resize((int(round(im.size[0] * scale)), int(round(im.size[1] * scale))),
                       Image.LANCZOS)

    out = _io.BytesIO()
    im.convert("RGB").save(out, format="PNG", optimize=True)
    return out.getvalue()


async def upload_image_asset(client, token, lcid, customer_id: str, data: bytes,
                             name: str) -> str:
    """Upload image bytes as a Google Ads image asset; returns its resource name.

    The shape here was validated against the live API with validateOnly rather than taken
    from memory: assets:mutate with {"type": "IMAGE", "imageAsset": {"data": <base64>}}
    answered 200 with nothing created.
    """
    import base64 as _b64
    results = await _mutate(client, token, lcid, customer_id, "assets", [{"create": {
        "name": name[:120],
        "type": "IMAGE",
        "imageAsset": {"data": _b64.b64encode(data).decode()},
    }}], "Uploading the creative image")
    return results[0]["resourceName"]


async def launch_display(conn, *, name: str, headlines, descriptions, long_headline: str,
                         business_name: str, final_url: str, image_url: str,
                         logo_url: str = None, daily_budget_major: float = 200.0,
                         geo_locations=None, duration_days: int = None) -> dict:
    """Create a complete, PAUSED Display campaign carrying the generated creative.

    Budget -> Campaign (DISPLAY) -> AdGroup -> image assets -> ResponsiveDisplayAd. This is
    the Google counterpart to the Meta launch: the creative is uploaded to the advertiser's
    own account, the ad is built around it, and nothing is ever enabled here.

    The image is uploaded BEFORE the campaign for the reason the Meta path gives: a bad
    creative then fails with nothing to clean up.

    NOT YET EXERCISED AGAINST A LIVE ACCOUNT. The image-asset and campaign shapes were
    validated with validateOnly against the real API, but no Google Ads account reachable
    from here is enabled (CUSTOMER_NOT_ENABLED), so the ad-creation step below has never
    run. Treat the first real publish as the test.
    """
    if not conn.customer_id:
        raise GoogleAdsApiError("No Google Ads customer account selected.")

    customer_id = conn.customer_id
    lcid = _conn_lcid(conn)
    warnings = []

    heads = [str(h).strip()[:DISPLAY_MAX_HEADLINE] for h in (headlines or []) if str(h).strip()][:5]
    descs = [str(d).strip()[:DISPLAY_MAX_DESCRIPTION] for d in (descriptions or []) if str(d).strip()][:5]
    long_head = str(long_headline or (heads[0] if heads else "")).strip()[:DISPLAY_MAX_LONG_HEADLINE]
    biz = str(business_name or "").strip()[:DISPLAY_MAX_BUSINESS_NAME]

    # Checked before anything is created: Google has no cross-service transaction, so a late
    # rejection would stranded a half-built campaign in a real advertiser's account.
    missing = []
    if not heads: missing.append("at least one headline")
    if not descs: missing.append("at least one description")
    if not long_head: missing.append("a long headline")
    if not biz: missing.append("a business name")
    if not _valid_url(final_url): missing.append("a valid final URL")
    if not image_url: missing.append("a creative image")
    if missing:
        raise GoogleAdsApiError("A display ad needs " + ", ".join(missing) + ".")

    # Authenticated only once the payload is known to be good. Refreshing the token
    # first meant a missing headline surfaced as "Could not refresh Google Ads token",
    # which sends the reader to OAuth instead of to the empty field that caused it.
    token = await _ensure_access_token(conn)

    original = await _image_bytes(image_url)
    landscape = _cut_to_ratio(original, _DISPLAY_LANDSCAPE)
    square = _cut_to_ratio(original, _DISPLAY_SQUARE)
    logo_src = await _image_bytes(logo_url) if logo_url else original
    logo = _cut_to_ratio(logo_src, _DISPLAY_LOGO)
    if not logo_url:
        warnings.append("No brand logo was supplied, so the creative itself was used as the "
                        "logo. Add a logo in Brand Guidelines for a better-looking ad.")

    micros = int(round(float(daily_budget_major) * 1_000_000))
    stamp = int(datetime.datetime.utcnow().timestamp())
    campaign_name = (name or "Raftra Display Campaign").strip()
    created = []

    async with httpx.AsyncClient(timeout=60) as client:
        try:
            results = await _mutate(client, token, lcid, customer_id, "campaignBudgets",
                                    [{"create": {"name": f"{campaign_name} - Budget - {stamp}",
                                                 "amountMicros": str(micros),
                                                 "deliveryMethod": "STANDARD"}}],
                                    "Creating the campaign budget")
            budget_rn = results[0]["resourceName"]
            created.append(("campaignBudgets", budget_rn))

            today = datetime.date.today()
            campaign_body = {
                "name": f"{campaign_name} - {stamp}",
                "status": "PAUSED",                  # never auto-spend
                "advertisingChannelType": "DISPLAY",
                "campaignBudget": budget_rn,
                # Manual CPC for the same reason the search path uses it: it is the one
                # strategy that never depends on conversion tracking the workspace may not
                # have configured.
                "manualCpc": {"enhancedCpcEnabled": False},
                "startDate": today.strftime("%Y-%m-%d"),
            }
            if duration_days and int(duration_days) > 0:
                campaign_body["endDate"] = (
                    today + datetime.timedelta(days=int(duration_days))).strftime("%Y-%m-%d")

            results = await _mutate(client, token, lcid, customer_id, "campaigns",
                                    [{"create": campaign_body}], "Creating the display campaign")
            campaign_rn = results[0]["resourceName"]
            created.append(("campaigns", campaign_rn))
            campaign_id = campaign_rn.split("/")[-1]

            geo_rns, geo_warnings = await _resolve_geo_targets(
                client, token, lcid, customer_id, geo_locations)
            warnings.extend(geo_warnings)
            if geo_rns:
                try:
                    await _mutate(client, token, lcid, customer_id, "campaignCriteria",
                                  [{"create": {"campaign": campaign_rn,
                                               "location": {"geoTargetConstant": rn}}}
                                   for rn in geo_rns],
                                  "Applying geo targeting")
                except GoogleAdsApiError as e:
                    warnings.append(f"Geo targeting was not applied - {e.message}")

            cpc_bid = max(100_000, min(50_000_000, int(micros * 0.1)))
            results = await _mutate(client, token, lcid, customer_id, "adGroups", [{"create": {
                "name": f"{campaign_name} - Ad Group",
                "campaign": campaign_rn,
                "status": "ENABLED",      # the PAUSED campaign above is what stops delivery
                "type": "DISPLAY_STANDARD",
                "cpcBidMicros": str(cpc_bid),
            }}], "Creating the ad group")
            ad_group_rn = results[0]["resourceName"]

            land_rn = await upload_image_asset(client, token, lcid, customer_id, landscape,
                                               f"{campaign_name} landscape {stamp}")
            sq_rn = await upload_image_asset(client, token, lcid, customer_id, square,
                                             f"{campaign_name} square {stamp}")
            logo_rn = await upload_image_asset(client, token, lcid, customer_id, logo,
                                               f"{campaign_name} logo {stamp}")

            results = await _mutate(client, token, lcid, customer_id, "adGroupAds", [{"create": {
                "adGroup": ad_group_rn,
                "status": "ENABLED",
                "ad": {
                    "finalUrls": [final_url],
                    "responsiveDisplayAd": {
                        "marketingImages": [{"asset": land_rn}],
                        "squareMarketingImages": [{"asset": sq_rn}],
                        "squareLogoImages": [{"asset": logo_rn}],
                        "headlines": [{"text": h} for h in heads],
                        "longHeadline": {"text": long_head},
                        "descriptions": [{"text": d} for d in descs],
                        "businessName": biz,
                    },
                },
            }}], "Creating the responsive display ad")
            ad_group_ad_rn = results[0]["resourceName"]

        except Exception:
            # Roll back so a failed launch leaves nothing in a real advertiser's account.
            for service, rn in reversed(created):
                await _remove_quietly(client, token, lcid, customer_id, service, [rn])
            raise

    return {
        "campaign_id": campaign_id,
        "campaign_resource_name": campaign_rn,
        "ad_group_resource_name": ad_group_rn,
        "ad_group_ad_resource_name": ad_group_ad_rn,
        "image_assets": {"landscape": land_rn, "square": sq_rn, "logo": logo_rn},
        "status": "PAUSED",
        "channel": "DISPLAY",
        "warnings": warnings,
    }


async def fetch_insights(conn, date_range: str = "LAST_7_DAYS") -> dict:
    """Per-campaign performance for the account, keyed by campaign_id. Real numbers only."""
    if not conn.customer_id:
        raise RuntimeError("No Google Ads customer account selected.")
    query = (
        "SELECT campaign.id, campaign.name, metrics.impressions, metrics.clicks, "
        "metrics.cost_micros, metrics.ctr, metrics.average_cpc, metrics.conversions, "
        "metrics.conversions_value "
        f"FROM campaign WHERE segments.date DURING {date_range}"
    )
    rows = await _search(conn, conn.customer_id, query)
    out = {}
    for row in rows:
        c = row.get("campaign", {})
        m = row.get("metrics", {})
        cid = c.get("id")
        cost = _micros_to_major(m.get("costMicros")) or 0.0
        conv_value = float(m.get("conversionsValue", 0) or 0)
        out[cid] = {
            "campaign_id": cid,
            "campaign_name": c.get("name"),
            "impressions": int(m.get("impressions", 0) or 0),
            "clicks": int(m.get("clicks", 0) or 0),
            "cost": cost,
            "ctr": round(float(m.get("ctr", 0) or 0) * 100, 2),
            "avg_cpc": _micros_to_major(m.get("averageCpc")),
            "conversions": float(m.get("conversions", 0) or 0),
            "roas": round(conv_value / cost, 2) if cost > 0 else 0.0,
        }
    return out


async def fetch_keyword_performance(conn, campaign_id: str, date_range: str = "LAST_7_DAYS",
                                    limit: int = 8) -> list:
    """Which search keywords actually earned the clicks, for one campaign.

    Keywords are a Google Search concept with no Meta equivalent, so this is the only real
    source for the analytics view's keyword panel — which previously listed the campaign's
    *planned* keywords beside invented click counts, i.e. the terms we asked Google to bid on
    dressed up as the terms that performed.

    Ordered by clicks and capped, because the panel shows a short leaderboard rather than the
    whole account. Callers treat an empty list as "no keyword data" and hide the panel: a
    campaign that has never delivered genuinely has none.
    """
    if not conn.customer_id:
        raise RuntimeError("No Google Ads customer account selected.")
    query = (
        "SELECT ad_group_criterion.keyword.text, ad_group_criterion.keyword.match_type, "
        "metrics.clicks, metrics.impressions, metrics.ctr, metrics.conversions, "
        "metrics.cost_micros "
        f"FROM keyword_view WHERE segments.date DURING {date_range} "
        f"AND campaign.id = {int(campaign_id)} "
        f"ORDER BY metrics.clicks DESC LIMIT {int(limit)}"
    )
    out = []
    for row in await _search(conn, conn.customer_id, query):
        kw = ((row.get("adGroupCriterion") or {}).get("keyword") or {})
        m = row.get("metrics", {})
        text = kw.get("text")
        if not text:
            continue
        out.append({
            "keyword": text,
            "match_type": kw.get("matchType"),
            "clicks": int(m.get("clicks", 0) or 0),
            "impressions": int(m.get("impressions", 0) or 0),
            # Google returns ctr as a ratio; the panel and Meta's numbers are both percentages.
            "ctr": round(float(m.get("ctr", 0) or 0) * 100, 2),
            "conversions": float(m.get("conversions", 0) or 0),
            "cost": _micros_to_major(m.get("costMicros")) or 0.0,
        })
    return out
