from pydantic import BaseModel, EmailStr
from typing import Optional, List, Any
from datetime import datetime

class UserCreate(BaseModel):
    username: str
    first_name: str
    last_name: str
    email: EmailStr
    password: str
    role: Optional[str] = "brand"
    category: Optional[str] = None
    price: Optional[float] = None

class UserLogin(BaseModel):
    identifier: str
    password: str
    # Which side of the product the login form was on ("brand" or "creator"). Optional so
    # existing callers keep working, and advisory only — the session's role always comes
    # from the account, never from this. It exists so that picking "Creator" and signing in
    # with a brand account can say so, instead of silently issuing a brand token and letting
    # the router bounce the user to the brand dashboard with no explanation.
    role: Optional[str] = None

class UserResponse(BaseModel):
    id: int
    username: Optional[str] = None
    first_name: Optional[str] = None
    last_name: Optional[str] = None
    email: EmailStr
    is_active: bool
    payment_status: str
    role: str

    class Config:
        from_attributes = True

class Token(BaseModel):
    access_token: str
    token_type: str
    role: Optional[str] = None

class ForgotPasswordRequest(BaseModel):
    email: EmailStr

class ResetPasswordRequest(BaseModel):
    token: str
    new_password: str

class RefreshTokenRequest(BaseModel):
    refresh_token: str

class OAuthRequest(BaseModel):
    code: str

class ContentGenerateRequest(BaseModel):
    topic: str
    content_type: Optional[str] = "blog"

class ContentReviewRequest(BaseModel):
    action: str  # approve | reject | publish

# Workspace & Agent schemas
class WorkspaceCreate(BaseModel):
    name: str
    company_url: Optional[str] = None
    brand_logo: Optional[str] = None
    brand_color: Optional[str] = None
    brand_voice: Optional[str] = None

class ReindexRequest(BaseModel):
    url: str
    tone: str

class WorkspaceResponse(BaseModel):
    id: int
    name: str
    company_url: Optional[str]
    brand_logo: Optional[str]
    brand_color: Optional[str]
    brand_voice: Optional[str]
    created_at: datetime
    user_id: int

    class Config:
        from_attributes = True

class CampaignCreate(BaseModel):
    platform: str
    name: str
    objective: str
    budget: float

class CampaignAgentTrigger(BaseModel):
    prompt: str
    model: str = "gemini-2.5-flash"
    # Passed through verbatim into the spec (never re-derived by the LLM from prose) so the
    # exact geography the user picked in the form can't drift during strategy generation.
    geo_targeting_level: Optional[str] = None
    geo_locations: Optional[List[str]] = None
    # Words to render ON the ad image. Carried as its own field rather than left for the
    # analyzer to infer, because it could not: the image brief was a 200-character truncation
    # of the campaign form, so it contained budget and UTM values and no mention of text —
    # the analyzer set text_in_image false, and the optimizer then ADDED "text, words,
    # letters" to the negative prompt. Asking for a headline on the creative produced a
    # creative that was instructed not to have one.
    ad_headline: Optional[str] = None

class CampaignResponse(BaseModel):
    id: int
    platform: str
    name: str
    objective: str
    budget: float
    status: str
    roas: float
    version: int = 1
    version_group: Optional[str] = None
    metrics: Optional[Any] = None

    class Config:
        from_attributes = True

class AdAssetCreate(BaseModel):
    headline: str
    body_text: str
    cta: str
    type: str
    image_url: Optional[str] = None
    video_url: Optional[str] = None
    audio_url: Optional[str] = None
    # Per-card click destination (see models.AdAsset.destination_url).
    destination_url: Optional[str] = None
    # Review state. Defaults to "approved" so every existing caller behaves exactly as
    # before; the Studio editor sends "pending_review" when saving a draft, which is the
    # difference between "Save as Draft" and "Save to Vault" actually meaning something.
    status: Optional[str] = "approved"

class AdAssetResponse(BaseModel):
    id: int
    headline: str
    body_text: str
    cta: str
    type: str
    image_url: Optional[str] = None
    video_url: Optional[str] = None
    destination_url: Optional[str] = None
    status: str

    class Config:
        from_attributes = True

class SEOAuditCreate(BaseModel):
    score: int
    keywords_data: Optional[Any] = None
    recommendation: str
    status: str

class SEOAuditResponse(BaseModel):
    id: int
    score: int
    keywords_data: Optional[Any] = None
    recommendation: str
    status: str
    created_at: datetime

    class Config:
        from_attributes = True

class SocialPostCreate(BaseModel):
    platform: str
    caption: str
    scheduled_for: Optional[str] = None

class SocialPostResponse(BaseModel):
    id: int
    platform: str
    caption: str
    media_url: Optional[str] = None
    scheduled_for: Optional[str] = None
    status: str

    class Config:
        from_attributes = True

class InfluencerResponse(BaseModel):
    id: int
    name: str
    handle: Optional[str] = None
    # Whether a real person is behind this listing. Most marketplace rows are scraped
    # handles nobody has signed up for: a brand can message them, but nothing is
    # delivered until someone claims the handle. The grid needs to say so.
    on_raftra: bool = False
    # Optional because the COLUMN is nullable (models.Influencer.platform has no
    # nullable=False). Declared as a required str, any row without a platform made
    # FastAPI raise ResponseValidationError and answer 500 - on /influencer/me, which
    # meant the creator portal never learned its own handle and the inbox told the
    # creator to add one they already had. The workspace influencer LIST shares this
    # model, so a single such row broke that whole response too.
    platform: Optional[str] = None
    fit_score: Optional[int] = 0
    success_rate: Optional[int] = 0
    niche: Optional[str] = None
    status: Optional[str] = "available"
    base_rate: Optional[float] = 0.0
    recent_posts: Optional[Any] = None
    recent_collabs: Optional[Any] = None
    recent_reviews: Optional[Any] = None

    class Config:
        from_attributes = True

class InfluencerProfileUpdate(BaseModel):
    # The Profile Setup screen has always sent name, handle, location, category,
    # followers and expectedPrice alongside base_rate. Only base_rate was declared here,
    # and pydantic drops unknown fields silently - so the screen reported "saved", the
    # server returned 200, and the creator's name and handle were thrown away. That is
    # how creators end up in the marketplace with a blank handle: unreachable, because
    # the handle is the address every message, deal and payout is keyed on.
    #
    # Only the fields that are real columns on Influencer are accepted. location,
    # followers and expectedPrice have nowhere to go, so they stay dropped - but
    # deliberately, not by omission. category is the screen's word for niche.
    name: Optional[str] = None
    handle: Optional[str] = None
    platform: Optional[str] = None
    niche: Optional[str] = None
    category: Optional[str] = None
    base_rate: Optional[float] = None
    recent_posts: Optional[Any] = None
    recent_collabs: Optional[Any] = None
    recent_reviews: Optional[Any] = None

    class Config:
        from_attributes = True

class AgentTaskResponse(BaseModel):
    id: int
    agent_type: str
    status: str
    logs: Optional[Any] = None
    updated_at: datetime

    class Config:
        from_attributes = True


class PublishCampaignRequest(BaseModel):
    """Which platforms to publish to. Omit to publish to every platform that is set up."""
    platforms: Optional[List[str]] = None      # e.g. ["meta"], ["google"], ["meta","google"]

    # Creative for the real Meta ad. Each falls back to the campaign's own
    # strategy (campaign.metrics) when omitted, so an older client that sends
    # only `platforms` still works.
    image_url: Optional[str] = None            # https URL or a data: URL from an upload
    headline: Optional[str] = None
    primary_text: Optional[str] = None
    cta: Optional[str] = None
    link_url: Optional[str] = None             # falls back to the connection / workspace URL
    country: Optional[str] = None              # ISO-2, defaults to IN
    meta_placements: Optional[List[str]] = None  # defaults to ["facebook", "instagram"]


class PlatformsBody(BaseModel):
    """Which platforms this campaign targets."""
    meta: bool = False
    google: bool = False


class ReviewBody(BaseModel):
    """A platform's edited review payload (Meta or Google). Kept as a free-form dict so the
    frontend's typed interface is the single source of truth and new fields need no backend
    change — the real Meta/Google publishers read whichever keys they need later."""
    data: dict


class OptimizationBody(BaseModel):
    """Auto-kill / rotation rules stored with the campaign; read-only after publish."""
    data: dict


class AdSetupRequest(BaseModel):
    """Ad-platform setup step: binds a campaign to the workspace's real Meta / Google Ads
    connection. Refuses with the specific reason when that connection could not publish, so
    `launched` means the account was actually checked rather than that the button was pressed."""
    platform: str            # "meta" | "google"
    action: str              # "connect" | "disconnect" | "launch"


class ContentEditRequest(BaseModel):
    """User edits to a generated content draft before approval. Both fields optional
    so the frontend can send only what changed; editing sends the draft back to
    pending_review."""
    title: Optional[str] = None
    body: Optional[str] = None
