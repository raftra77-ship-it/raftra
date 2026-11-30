# Meta (Facebook/Instagram) Ads — one-time setup

The Campaign Manager connects to a real **Meta Business Manager** ad account over OAuth, then
lets a workspace launch campaigns (created **paused**, so they never spend until you activate
them) and optimize based on real performance. None of that can talk to Meta until the founder
registers a Meta app **once**. This is that checklist.

Until these two env vars are set, the Campaign Manager shows an honest *"Meta isn't set up yet"*
state — it does not fake a connection.

---

## What you need

- A Facebook account that is an **admin** of a Meta Business Manager.
- An **ad account** and a **Facebook Page** inside that Business Manager (a Page is required to
  run any ad).

## Steps (≈15 min at developers.facebook.com)

1. **Create the app** → https://developers.facebook.com/apps → *Create App* → type **Business**.
2. **Add the Marketing API** product to the app (from the app dashboard, "Add product").
3. Copy the app's credentials:
   - **App ID** → this becomes `META_APP_ID`
   - **App Secret** (Settings → Basic → Show) → this becomes `META_APP_SECRET`
4. **Register the OAuth redirect URI.** In the app: *Facebook Login → Settings → Valid OAuth
   Redirect URIs*, add exactly:
   ```
   {BACKEND_URL}/api/connectors/meta/callback
   ```
   - Local dev: `http://localhost:8005/api/connectors/meta/callback`
   - Production: `https://your-api-domain.com/api/connectors/meta/callback`
5. Make sure the backend env has the matching `BACKEND_URL` and `FRONTEND_URL` (used to build the
   redirect and to bounce the user back to the dashboard after connecting).

## Add the env vars

Put these in the backend `.env` (never commit them):

```
META_APP_ID=xxxxxxxxxxxxxxx
META_APP_SECRET=xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
BACKEND_URL=http://localhost:8005          # your real API origin in production
FRONTEND_URL=http://localhost:5173         # your real app origin in production
```

Restart the backend. The Campaign Manager will now show a **Connect Meta** button.

---

## Development mode vs. going live

These are **two separate gates**, and this section used to conflate them.

- **Development mode blocks publishing for everyone, the app admin included.** This section
  previously said it "works immediately for the app admin's own ad account". It does not.
  The campaign is created, and then the ad creative fails with error **1885183** - *"ads
  creative post was created by an app that is in development mode"*. Meta applies that to
  every ad account, including your own. The failure looks like it comes from nowhere because
  `publish_campaign` succeeds first and only `create_ad` fails.
- **Development → Live is a dashboard toggle and needs no App Review.** App Dashboard →
  App Mode. This is what unblocks publishing to your own ad account, and it is the first
  thing to do.
- **App Review for `ads_management` is the later gate**, and governs only letting **other
  people** connect **their** ad accounts. See the next section.

Meta renamed the access tiers in 2026: "Standard access" is now **Limited access** and
"Advanced access" is now **Full access**. The permission names (`ads_management`, `ads_read`)
did not change.

## Scopes requested

Five, not two — the authoritative list is `SCOPES` in `backend/core/meta_ads.py`:

`ads_management, ads_read, business_management, pages_show_list, pages_read_engagement`

`ads_*` alone cannot build an ad. An ad needs a Page, so `pages_show_list` is what makes the
Page picker return anything, and `business_management` resolves assets owned by a Business
Portfolio. Adding a scope invalidates every existing token, so each connected user has to
reconnect — which is the main reason not to add the social-insights scopes
(`read_insights`, `instagram_basic`, `instagram_manage_insights`) until they are actually
needed.

Deliberately **not** requested: `pages_manage_ads`. It is unavailable to an app whose use
case is "Create & manage ads with Marketing API", and requesting it makes the OAuth dialog
fail outright with "Invalid Scopes".

The app never moves money on its own: every object is created **PAUSED**, and activation,
budget changes and pausing are separate calls made only after you confirm them in the UI.

## Quick sanity check

After setting the env vars and connecting, these should return real data (they 400 with a clear
message until Meta is connected + an ad account is selected):

- `GET /api/connectors/meta/{workspace_id}/status` → `{ "configured": true, "connected": true, … }`
- `GET /api/connectors/meta/{workspace_id}/ad-accounts`
- `GET /api/connectors/meta/{workspace_id}/recommendations`

## Troubleshooting

- **"URL blocked" on connect** → the redirect URI in step 4 doesn't match `BACKEND_URL` exactly
  (scheme, host, port, path all must match).
- **No ad accounts listed** → the connected Facebook user isn't assigned to an ad account in
  Business Manager, or you're in Development mode connecting a non-admin account.
- **"A Facebook Page is required"** on launch → pick a Page in the launch form; the connected
  user must manage at least one Page.
- **Ad set/conversion errors** → for `Conversions/Sales` optimized delivery, Meta wants a Pixel +
  configured events. The app defaults new ad sets to link-click optimization so they create
  cleanly without a Pixel; refine to conversion optimization inside Meta Ads Manager once your
  Pixel is set up.
---

## App Review for `ads_management`

Needed only so **other people** can connect **their own** ad accounts. You do not need it to
publish to your own, and you should not start it before the app is Live and you have published
one real PAUSED campaign — that campaign is also the evidence the review asks for.

### Prerequisites, as the Graph API reported them on 2026-11-30

Read with an app access token against `/{app-id}`. Re-check rather than trust this table; it
is a snapshot.

| Field | State then | Needed for review |
|---|---|---|
| `privacy_policy_url` | `https://raftra-nine.vercel.app/privacy-policy` | yes — set |
| `terms_of_service_url` | `https://raftra-nine.vercel.app/terms` | yes — set |
| `category` | Business | set |
| `icon_url` | Facebook's default placeholder | **yes — upload a 1024x1024 icon** |
| `user_support_email` | empty | **yes** |
| `website_url` | empty | **yes** |
| `app_domains` | empty | **yes** |
| `deauth_callback_url` | empty | recommended |
| `company` | empty | recommended |
| App Mode (Dev/Live) | **no API exposes it** | must be Live |
| Business verification | **no API exposes it** | required for Full access |

Note the domain mismatch worth resolving first: the policy URLs point at
`raftra-nine.vercel.app`, while `render.yaml` documents `FRONTEND_URL = https://raftra.vercel.app`.
Both domains resolve and both serve the policy pages (checked 2026-11-30), so this is a
consistency choice rather than a blocker — pick one as canonical and use it for
`app_domains`, the policy URLs and `website_url`.

### Unverified, and worth checking before you submit

The production OAuth redirect URI
`https://raftra-api.onrender.com/api/connectors/meta/callback` has **not** been confirmed as
registered. The localhost one is (an OAuth attempt against it reaches Facebook's login rather
than "URL Blocked"), but Facebook only validates the redirect URI *after* login, so a
logged-out probe cannot tell you. If the production URI is missing, no customer can connect
and the reviewer cannot test — so confirm it in App Dashboard → Facebook Login → Settings
→ Valid OAuth Redirect URIs.

### Order of operations

1. Fill the empty Basic Settings fields above, and upload an app icon.
2. Register the production redirect URI if it is missing.
3. Flip App Mode to **Live**. No review needed.
4. Publish one PAUSED campaign to your own ad account. This proves the path works and gives
   you the screencast. Delete it in Ads Manager afterwards.
5. Complete Business verification for the Business Portfolio that owns the app.
6. Submit the request for `ads_management` (and `ads_read`, same submission).

### What the submission has to show

The most commonly cited rejection cause for `ads_management` Full access is a missing or
unclear **client onboarding flow** — the mechanism by which another business grants your app
access to their ad account. Raftra has one; the submission has to make it obvious:

> Raftra is a marketing platform for brands. A brand signs in to Raftra, connects its own
> Meta account through Facebook Login for Business, and chooses which of its ad accounts and
> which of its Facebook Pages to use. Raftra then builds a campaign from a strategy the brand
> reviews and approves in the product: it creates the campaign, ad set, ad creative and ad,
> all in PAUSED status, so nothing can deliver or spend until the brand activates it.
>
> `ads_management` is used to create those paused objects, to upload the creative image, and
> — only after the brand confirms the action in the UI — to activate or pause a campaign and
> to change a daily budget. `ads_read` is used to read delivery insights, which Raftra turns
> into scale / rotate / pause recommendations the brand accepts or ignores.
>
> Raftra never acts on an ad account without an explicit action by the brand that owns it, and
> never creates an object in any state other than PAUSED.

Every clause there is true of the current code (`launch`, `create_ad`, `publish_campaign`,
`upload_ad_image`, `set_campaign_status`, `activate_ad`, `update_campaign_budget`,
`fetch_insights` in `backend/core/meta_ads.py`). Do not embellish it — a reviewer who finds
one claim that the product does not do has a reason to reject the whole submission.

### Screencast shot list

Record against the **production** site, signed in as a brand, with a real ad account:

1. Sign in to Raftra, open Campaign Manager.
2. Click Connect Meta, complete Facebook Login for Business, grant the permissions. Show the
   account and Page pickers and choose both.
3. Show the pre-flight checklist going green.
4. Publish. Show the result stating the campaign was created PAUSED.
5. Open Meta Ads Manager in another tab and show the same campaign there, PAUSED.
6. Back in Raftra, show the performance feed reading insights, and one recommendation.
7. Show the disconnect path, so the reviewer sees the user can revoke access.

Step 5 is the one that matters most: it demonstrates the permission doing real work on a real
ad account, which is what the reviewer is being asked to approve.

### Useful commands

```powershell
cd backend; python -m scripts.meta_readiness --ws 4
```

Read-only. Checks token validity, all five scopes, ad account status, payment method, Page
published state, and the App Review URL prerequisites. It cannot see App Mode or review
status — Meta exposes no API for either.

