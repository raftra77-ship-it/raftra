from fastapi import APIRouter, Depends, HTTPException, status, BackgroundTasks, UploadFile, File
from sqlalchemy.orm import Session
from typing import List, Optional
import database, models, schemas, auth
from core import tenancy
import asyncio
import datetime
import os
from core import meta_ads as meta, google_ads as gads

router = APIRouter(prefix="/api/workspaces", tags=["workspaces"])

@router.get("", response_model=List[schemas.WorkspaceResponse])
def get_workspaces(db: Session = Depends(database.get_db), current_user: models.User = Depends(auth.get_current_user)):
    workspaces = db.query(models.Workspace).filter(tenancy.visible_workspace(current_user)).all()
    return workspaces

@router.get("/onboarding-state")
def onboarding_state(db: Session = Depends(database.get_db),
                     current_user: models.User = Depends(auth.get_current_user)):
    """Where this user should land after logging in, decided server-side.

    The client used to answer this itself with "does /api/workspaces return anything" -
    which is not the same question. A workspace row is created before the onboarding crawl
    finishes, and BrandDashboard also creates one lazily, so "has a workspace" was true for
    people who had never completed onboarding and false for people who had. The stored
    is_onboarded flag was written by the crawl and then read by nothing except a badge, so
    a user who finished onboarding could still be sent back through it on the next login.

    Returning both facts from one endpoint also keeps login to a single round trip, which
    is the other half of the complaint: the client previously fetched the workspace list and
    then would have needed a second call for the profile.
    """
    workspaces = (db.query(models.Workspace)
                    .filter(tenancy.visible_workspace(current_user))
                    .order_by(models.Workspace.id.asc()).all())
    if not workspaces:
        return {"has_workspace": False, "is_onboarded": False, "workspace_id": None,
                "next": "onboarding"}

    ws_ids = [w.id for w in workspaces]
    onboarded = (db.query(models.BrandProfile)
                   .filter(models.BrandProfile.workspace_id.in_(ws_ids),
                           models.BrandProfile.is_onboarded.is_(True))
                   .first())
    return {
        "has_workspace": True,
        "is_onboarded": bool(onboarded),
        # The onboarded workspace when there is one, so the dashboard opens on a brand that
        # actually has a kit rather than whichever row happens to sort first.
        "workspace_id": (onboarded.workspace_id if onboarded else workspaces[0].id),
        "next": "dashboard" if onboarded else "onboarding",
    }


@router.get("/discover")
def discover_brands(db: Session = Depends(database.get_db), current_user: models.User = Depends(auth.get_current_user)):
    workspaces = db.query(models.Workspace).all()
    return [{"id": w.id, "name": w.name} for w in workspaces]

from pydantic import BaseModel as _OnboardingBase


class OnboardingSetup(_OnboardingBase):
    name: Optional[str] = None
    company_url: Optional[str] = None
    brand_color: Optional[str] = None
    brand_voice: Optional[str] = None


@router.post("/setup")
def setup_workspace(body: OnboardingSetup, db: Session = Depends(database.get_db),
                    current_user: models.User = Depends(auth.get_current_user)):
    """Finish onboarding in a single request: find-or-create the workspace, then lock it.

    The wizard used to do this in four awaited calls - list workspaces, create one, list
    again to learn the id, then mark onboarded. Against a remote database each of those is
    a second or more, which was most of the wait between clicking Initialize and seeing the
    dashboard. They are one transaction's worth of work, so they are now one request.

    Idempotent: an account that already has a workspace keeps it and is simply marked
    onboarded, which is what re-running the wizard should do.
    """
    from agents.seo_geo import normalize_target_url

    ws = (db.query(models.Workspace)
            .filter(tenancy.visible_workspace(current_user))
            .order_by(models.Workspace.id.asc()).first())

    created = False
    if not ws:
        name = (body.name or "").strip() or "My Workspace"
        url = normalize_target_url(body.company_url or "") or (body.company_url or None)

        # Refuse a host nothing could ever crawl, before a workspace is built around it.
        #
        # normalize_target_url fixes the shape of a URL and asks nothing about the host, so
        # "hdh", "bdh" and "12345678" were accepted on production and became three
        # permanent, unusable workspaces - each one ran a full onboarding crawl against
        # nothing, reported COMPLETED, and left its owner with an empty brand kit and no
        # explanation. Catching it here costs one regex and gives the user something they
        # can act on.
        from core.brand_kit import is_crawlable_host
        if url and not is_crawlable_host(url):
            raise HTTPException(
                status_code=400,
                detail=(f"{body.company_url!r} is not a website address we can read. "
                        f"Enter your brand's public domain, for example "
                        f"https://yourbrand.com"))
        ws = models.Workspace(name=name, company_url=url, brand_color=body.brand_color,
                              brand_voice=body.brand_voice, user_id=current_user.id)
        db.add(ws)
        db.flush()          # assigns ws.id inside this transaction, no extra round trip
        created = True

    bp = (db.query(models.BrandProfile)
            .filter(models.BrandProfile.workspace_id == ws.id).first())
    if not bp:
        bp = models.BrandProfile(workspace_id=ws.id)
        db.add(bp)
    bp.is_onboarded = True
    db.commit()

    return {"status": "success", "workspace_id": ws.id, "is_onboarded": True,
            "created": created, "company_url": ws.company_url}


@router.post("/{workspace_id}/complete-onboarding")
async def complete_onboarding(workspace_id: int,
                              db: Session = Depends(database.get_db),
                              current_user: models.User = Depends(auth.get_current_user)):
    """Mark this workspace's onboarding finished, and enrich it in the background.

    Nothing in the wizard's path ever wrote is_onboarded. The only writer was the crawl in
    onboarding_graph, reached solely through /reindex - and the wizard instead called
    /api/agents/onboard, which runs that pipeline with workspace_id=0, so the flag (and the
    whole brand profile) was written against a workspace that does not exist. The real
    workspace stayed is_onboarded=False forever, and because login correctly routes on that
    flag, every single login sent the user back through the wizard.

    Completing the wizard is what "onboarded" means to the user, so the flag is committed
    here and now. The crawl still runs, but only to enrich the profile: it is queued as a
    background task against the REAL workspace id, and if it fails the user stays onboarded
    rather than being trapped in the wizard by a scrape they cannot influence.
    """
    ws = _require_workspace(workspace_id, db, current_user)

    bp = (db.query(models.BrandProfile)
            .filter(models.BrandProfile.workspace_id == workspace_id).first())
    if not bp:
        bp = models.BrandProfile(workspace_id=workspace_id)
        db.add(bp)
    bp.is_onboarded = True
    db.commit()

    # Deliberately does NOT start the crawl. Two earlier attempts both put it in front of
    # the user: BackgroundTasks runs before the request coroutine finishes (~13s), and
    # asyncio.create_task still stalled the response (~4s) because the pipeline blocks the
    # loop as soon as it starts. Enrichment is a separate concern from "this user is
    # onboarded", so the client fires the existing /reindex route for it and does not wait.
    # That keeps this endpoint what it should be: one indexed write.
    return {"status": "success", "workspace_id": workspace_id, "is_onboarded": True,
            "company_url": ws.company_url}


@router.post("", response_model=schemas.WorkspaceResponse)
def create_workspace(ws: schemas.WorkspaceCreate, db: Session = Depends(database.get_db), current_user: models.User = Depends(auth.get_current_user)):
    from agents.seo_geo import normalize_target_url
    new_ws = models.Workspace(
        name=ws.name,
        # Normalized on the way in so a stray space typed at onboarding never reaches
        # the crawler later as "https:// example.com" (HTTP 400).
        company_url=normalize_target_url(ws.company_url) or ws.company_url,
        brand_logo=ws.brand_logo,
        brand_color=ws.brand_color,
        brand_voice=ws.brand_voice,
        user_id=current_user.id
    )
    db.add(new_ws)
    db.commit()
    db.refresh(new_ws)
    return new_ws

from pydantic import BaseModel as _WorkspaceBase


class WorkspaceUpdate(_WorkspaceBase):
    name: Optional[str] = None
    company_url: Optional[str] = None
    brand_logo: Optional[str] = None
    brand_color: Optional[str] = None
    brand_voice: Optional[str] = None


@router.patch("/{workspace_id}", response_model=schemas.WorkspaceResponse)
def update_workspace(workspace_id: int, body: WorkspaceUpdate,
                     db: Session = Depends(database.get_db),
                     current_user: models.User = Depends(auth.get_current_user)):
    """Edit a workspace's brand settings.

    There was no update route at all, so the Settings screen's "Save Settings" button had
    nothing to call - it showed "Settings saved successfully!" and the edits were lost on
    the next reload.
    """
    ws = _require_workspace(workspace_id, db, current_user)

    data = body.model_dump(exclude_unset=True)
    if "name" in data:
        name = (data["name"] or "").strip()
        if not name:
            raise HTTPException(status_code=400, detail="A workspace needs a name.")
        data["name"] = name
    if data.get("company_url"):
        # Same normalisation as create, so a pasted URL with a stray space does not reach
        # the crawler as an invalid address later.
        from agents.seo_geo import normalize_target_url
        data["company_url"] = normalize_target_url(data["company_url"]) or data["company_url"]

    for k, v in data.items():
        setattr(ws, k, v)
    db.commit()
    db.refresh(ws)
    return ws


class BrandProfileUpdate(_WorkspaceBase):
    brand_guidelines_summary: Optional[str] = None
    target_audience: Optional[str] = None
    color_palette: Optional[List[str]] = None
    # Editable for the same reason the palette is: the crawl's read of a site's CSS
    # variables is a starting point, and a designer correcting a role or dropping a
    # mis-detected logo must not be forced to re-run onboarding to do it.
    color_tokens: Optional[List[dict]] = None
    logos: Optional[List[dict]] = None
    typography: Optional[dict] = None
    guidelines: Optional[dict] = None


from core.brand_kit import extraction_report  # noqa: E402


def _brand_profile_json(ws, bp) -> dict:
    """Merges the workspace's own brand fields with the scraped profile. The Knowledge Vault
    needs both: name/url/voice/colour live on the workspace, while the summary, audience,
    palette and typography come from onboarding's crawl."""
    return {
        "name": ws.name,
        "url": ws.company_url,
        "brand_voice": ws.brand_voice,
        "brand_color": ws.brand_color,
        "brand_guidelines_summary": (bp.brand_guidelines_summary if bp else None),
        "target_audience": (bp.target_audience if bp else None),
        "color_palette": (bp.color_palette if bp else None) or [],
        # The same colours with the name and role the site's own CSS variables gave them,
        # plus the logo files found in its markup. Both are empty for workspaces onboarded
        # before extraction existed, and the vault falls back accordingly.
        "color_tokens": (bp.color_tokens if bp else None) or [],
        "logos": (bp.logos if bp else None) or [],
        "typography": (bp.typography if bp else None) or {},
        "guidelines": (bp.guidelines if bp else None) or {},
        "is_onboarded": bool(bp.is_onboarded) if bp else False,
        # How good this brand's knowledge actually is, computed from the stored kit rather
        # than asserted. The vault shows it so a thin extraction is visible as thin instead
        # of looking finished, and so someone can see WHICH sections are missing.
        "quality": _brand_quality(bp),
        # What the crawl actually obtained, across the six dimensions the Brand Kit card
        # renders. Distinct from `quality`, which scores the written guidelines and returns
        # {} when there are none - silence in exactly the case worth reporting. Six of nine
        # production workspaces held no logo, palette or typography and were all flagged
        # onboarded; two had crawled zero pages. This is what lets the card say so.
        "extraction": extraction_report(bp, (bp.guidelines if bp else None) or {},
                                        brand_voice=ws.brand_voice),
    }


def _brand_quality(bp) -> dict:
    """Run the quality rules over the stored guidelines.

    Rebuilds a BrandKit from what is in the database rather than scoring the live crawl,
    so the report describes what agents will actually be given - including for brands
    onboarded before the structured schema existed, which is exactly the case worth
    surfacing. Never raises: a report is a nice-to-have, the profile is not.
    """
    if not bp or not (bp.guidelines or {}):
        return {}
    try:
        from core.brand_kit import BrandKit, assess_brand_kit
        g = bp.guidelines or {}

        def _lines(text):
            return [l.lstrip("- ").strip() for l in str(text or "").split("\n") if l.strip()]

        def _csv(text):
            if isinstance(text, list):
                return [str(t).strip() for t in text if str(t).strip()]
            return [p.strip() for p in str(text or "").split(",") if p.strip()]

        kit = BrandKit(
            overview=g.get("overview") or "",
            positioning=g.get("competitive") or "",
            business_model=g.get("business_model") or "",
            visual_identity=g.get("visual") or "",
            markets=g.get("markets") or "",
            audience_summary=(bp.target_audience or ""),
            product_categories=g.get("categories") or [],
            usps=_lines(g.get("usps")),
            benefits=_lines(g.get("features")),
            personality=_csv(g.get("personality")),
            tone_of_voice=_csv(g.get("tone_of_voice") or g.get("tone")),
            key_messages=g.get("key_messages") or [],
            target_audiences=g.get("target_audiences") or [],
            industry=g.get("industry") or "",
            value_proposition=g.get("value_proposition") or "",
            structured_usps=g.get("structured_usps") or [],
            catalogue=g.get("catalogue") or [],
            jobs_to_be_done=g.get("jobs_to_be_done") or [],
            voice=g.get("voice") or {},
            messaging=g.get("messaging") or {},
            story=g.get("story") or {},
            positioning_signals=g.get("positioning_signals") or {},
            verified_claims=g.get("verified_claims") or [],
            unsupported_topics=g.get("unsupported_topics") or [],
        )
        return assess_brand_kit(kit)
    except Exception as e:
        print("brand quality assessment failed: %s" % e)
        return {}


@router.delete("/{workspace_id}")
def delete_workspace(workspace_id: int, db: Session = Depends(database.get_db),
                     current_user: models.User = Depends(auth.get_current_user)):
    """Delete a workspace and everything scoped to it.

    Same schema-driven sweep as delete-account: the child tables pointing at workspaces.id
    are found from the mapper registry rather than a hand-written list, so a table added
    later does not quietly break this with a foreign-key error.
    """
    _require_workspace(workspace_id, db, current_user)

    # Refuse to remove the last one: the whole dashboard is keyed on having a workspace,
    # and an account with none lands on a permanently empty screen.
    remaining = (db.query(models.Workspace)
                   .filter(tenancy.visible_workspace(current_user)).count())
    if remaining <= 1:
        raise HTTPException(status_code=400,
                            detail="This is your only workspace, so it cannot be deleted.")

    for model in [m.class_ for m in models.Base.registry.mappers]:
        col = getattr(model, "workspace_id", None)
        if col is not None and model is not models.Workspace:
            db.query(model).filter(col == workspace_id).delete(synchronize_session=False)

    db.query(models.Workspace).filter(models.Workspace.id == workspace_id)      .delete(synchronize_session=False)
    db.commit()
    return {"status": "deleted"}


@router.get("/{workspace_id}/brand-profile")
def get_brand_profile(workspace_id: int, db: Session = Depends(database.get_db),
                      current_user: models.User = Depends(auth.get_current_user)):
    """What onboarding actually learned about this brand.

    brand_profiles has been written by the onboarding crawl and read by the agents since the
    start, but nothing ever exposed it over HTTP - which is why the Brand Knowledge vault
    showed five paragraphs about a fictional power-bank company instead.
    """
    ws = _require_workspace(workspace_id, db, current_user)
    bp = (db.query(models.BrandProfile)
            .filter(models.BrandProfile.workspace_id == workspace_id).first())
    return _brand_profile_json(ws, bp)


@router.patch("/{workspace_id}/brand-profile")
def update_brand_profile(workspace_id: int, body: BrandProfileUpdate,
                         db: Session = Depends(database.get_db),
                         current_user: models.User = Depends(auth.get_current_user)):
    """Edit what the agents are told about this brand. The crawl's guess is a starting point,
    not the final word, so this is editable rather than read-only."""
    ws = _require_workspace(workspace_id, db, current_user)
    bp = (db.query(models.BrandProfile)
            .filter(models.BrandProfile.workspace_id == workspace_id).first())
    if not bp:
        bp = models.BrandProfile(workspace_id=workspace_id)
        db.add(bp)

    from core.brand_kit import USER_EDITED_KEY

    payload = body.model_dump(exclude_unset=True)

    # Record WHICH sections a person changed, so the next Sync Knowledge Graph steps around
    # them instead of replacing a human correction with the model's opinion. The client
    # sends the whole guidelines object, so "what changed" is computed here by comparing
    # against what is stored rather than trusted from the request.
    if "guidelines" in payload and isinstance(payload["guidelines"], dict):
        previous = dict(bp.guidelines or {})
        incoming = dict(payload["guidelines"])
        edited = set(previous.get(USER_EDITED_KEY) or [])
        for key, value in incoming.items():
            if key.startswith("_"):
                continue            # bookkeeping keys are not brand content
            if previous.get(key) != value:
                edited.add(key)
        incoming[USER_EDITED_KEY] = sorted(edited)
        # Bookkeeping the client never sends back must survive the round trip.
        for key in previous:
            if key.startswith("_") and key not in incoming:
                incoming[key] = previous[key]
        payload["guidelines"] = incoming

    # A profile column the user typed is an edit too - target_audience is edited this way.
    if any(k in payload for k in ("target_audience", "brand_guidelines_summary")):
        g = dict(payload.get("guidelines") or bp.guidelines or {})
        edited = set(g.get(USER_EDITED_KEY) or [])
        for k in ("target_audience", "brand_guidelines_summary"):
            if k in payload and payload[k] != getattr(bp, k, None):
                edited.add(k)
        g[USER_EDITED_KEY] = sorted(edited)
        payload["guidelines"] = g

    for k, v in payload.items():
        setattr(bp, k, v)
    db.commit()
    db.refresh(bp)

    # Drop the cached brand context for this workspace.
    #
    # core.brand_context caches the Postgres half of the context for five minutes, because
    # building it costs ~13s and the creative pipeline asks for it on every generation.
    # Without this, a correction made here would not reach a generated image until the TTL
    # expired - the edit would look saved and be ignored, which is the worst of both.
    try:
        from core.brand_context import invalidate_brand_context
        invalidate_brand_context(workspace_id)
    except Exception:
        pass   # a stale cache entry for a few minutes must not fail the save

    return _brand_profile_json(ws, bp)


def _brand_domain(url: Optional[str]) -> str:
    """The registrable host of a workspace URL, for deciding whether two URLs are the same
    brand. "https://www.nike.in/men" and "nike.in" are; nike.in and ambraneindia.com are not."""
    from urllib.parse import urlparse
    raw = (url or "").strip()
    if not raw:
        return ""
    if "//" not in raw:
        raw = "https://" + raw
    host = (urlparse(raw).netloc or "").lower().split(":")[0]
    return host[4:] if host.startswith("www.") else host


def _name_from_url(url: Optional[str]) -> str:
    """A readable workspace name from a domain: nike.in -> "Nike"."""
    host = _brand_domain(url)
    return host.split(".")[0].replace("-", " ").title() if host else ""


@router.post("/{workspace_id}/reindex")
def reindex_workspace(workspace_id: int, req: schemas.ReindexRequest, background_tasks: BackgroundTasks, db: Session = Depends(database.get_db), current_user: models.User = Depends(auth.get_current_user)):
    ws = db.query(models.Workspace).filter(models.Workspace.id == workspace_id, tenancy.visible_workspace(current_user)).first()
    if not ws:
        raise HTTPException(status_code=403, detail="Workspace access denied")
    
    # Update initial values immediately
    from agents.seo_geo import normalize_target_url
    clean_url = normalize_target_url(req.url) or req.url
    previous_url = ws.company_url
    ws.company_url = clean_url
    ws.brand_voice = req.tone

    # Pointing a workspace at a different brand makes everything the previous site produced
    # wrong, not stale. The onboarding pipeline overwrites the brand profile and voice, but
    # it only ever *adds* scraped assets and knowledge chunks, so the old brand's product
    # shots and RAG passages survived the switch - a workspace re-onboarded from
    # ambraneindia.com onto nike.in kept serving power-bank imagery and fed power-bank
    # passages to every agent that retrieves brand context. Clear what the old domain
    # produced before the new crawl starts.
    if _brand_domain(previous_url) and _brand_domain(previous_url) != _brand_domain(clean_url):
        # Only the scraped assets: gdrive/device/generated ones are the user's own files and
        # belong to them, not to whichever URL the workspace pointed at when they arrived.
        db.query(models.MediaAsset).filter(
            models.MediaAsset.workspace_id == workspace_id,
            models.MediaAsset.source == "scraped").delete(synchronize_session=False)
        db.query(models.KnowledgeChunk).filter(
            models.KnowledgeChunk.workspace_id == workspace_id,
            models.KnowledgeChunk.kind.in_(("media_asset", "onboarding_scrape"))
        ).delete(synchronize_session=False)
        # Competitors and market trends are derived from the brand, so they describe the old
        # one. Deleting them lets the next scheduled sync rebuild against the new brand.
        for model in (models.CompetitorAd, models.CompetitorAdStrategy, models.MarketTrendReport):
            db.query(model).filter(model.workspace_id == workspace_id).delete(
                synchronize_session=False)
        # The WRITTEN knowledge has to go too.
        #
        # Purging assets and chunks was only half the job. kit_to_guidelines merges over what
        # is already stored and omits its own empty fields - deliberately, so a thin re-crawl
        # cannot blank a rich one. On a change of BRAND that protection works against us: any
        # section the new site does not fill keeps the previous brand's answer, so a
        # workspace could show one brand's overview beside another's USPs and personas.
        #
        # Bookkeeping keys are dropped as well. _user_edited protects hand-written
        # corrections from being overwritten, but those corrections were about the old brand,
        # so carrying them forward would pin the wrong brand's text in place permanently.
        bp = (db.query(models.BrandProfile)
                .filter(models.BrandProfile.workspace_id == workspace_id).first())
        if bp:
            bp.guidelines = {}
            bp.brand_guidelines_summary = None
            bp.target_audience = None
            # Visual identity belongs to the old site's markup, not this one.
            bp.color_palette = []
            bp.color_tokens = []
            bp.typography = {}
            bp.logos = []
            bp.is_onboarded = False      # until the new crawl finishes

        # The name was typed for the old brand and nothing else ever rewrites it, which is
        # why the workspace stayed called "ambrane" while every panel below it said Nike.
        #
        # Cleared rather than derived from the domain: extraction reads the brand's real name
        # off the page, and a domain-derived placeholder would look like it "belongs" to the
        # new host, which is exactly the test onboarding uses to decide whether to replace it.
        # A guess here would therefore block the real answer.
        ws.name = ""
        ws.brand_voice = None
        ws.brand_color = None

    db.commit()

    # Fire off the onboarding background task to actually scrape and update the knowledge base
    from agents.creative_nodes.onboarding_graph import run_onboarding_pipeline
    background_tasks.add_task(run_onboarding_pipeline, workspace_id, clean_url)
    
    return {"status": "success", "message": "Knowledge Graph re-indexing started."}


# Friendly names for the point `type` payload written into the vector store.
_KB_TYPE_LABELS = {
    "onboarding_scrape": "Brand & onboarding context",
    "seo": "SEO audit context",
    "geo": "GEO audit context",
    "campaign": "Campaign context",
    "content": "Generated content",
}


@router.get("/{workspace_id}/knowledge/stats")
def knowledge_stats(workspace_id: int, db: Session = Depends(database.get_db),
                    current_user: models.User = Depends(auth.get_current_user)):
    """Real vector-store stats for this workspace's knowledge base — actual chunk counts
    grouped by source type. Fails open (available=False) if the store isn't reachable, so
    the dashboard never crashes.

    Reads through core.vector_store rather than Qdrant directly: with pgvector as the
    default backend, counting Qdrant here reported an empty knowledge base for a workspace
    whose chunks were sitting in Postgres.
    """
    _require_workspace(workspace_id, db, current_user)

    from core.embeddings import COLLECTION_NAME, EMBEDDING_MODEL_NAME, EMBEDDING_DIM
    from core import vector_store
    base = {
        "available": False,
        "backend": vector_store.BACKEND,
        "collection": COLLECTION_NAME,
        "embedding_model": EMBEDDING_MODEL_NAME,
        "dimensions": EMBEDDING_DIM,
        "total_vectors": 0,
        "stores": [],
        # Chunks this workspace HAS but the running provider cannot search, keyed by the
        # model that wrote them. Without this the screen cannot tell "never indexed" from
        # "indexed by the other provider": stats() counts only the active model, so a
        # stranded page reports as a flat zero and the user is told their site was never
        # crawled. Measured on workspace 4, whose only brand page sat under bge-small
        # while the deploy searched for gemini rows.
        "stranded": {},
        "stranded_total": 0,
    }
    try:
        st = vector_store.stats(workspace_id)
        by_type = st.get("by_kind") or {}
        srcs_by_type: dict[str, list] = {}

        # Source URLs, for the "what pages are indexed" list. Only the pgvector backend can
        # answer this cheaply (a grouped read of the meta column); the Qdrant path leaves
        # the lists empty rather than scrolling the whole collection for them.
        if vector_store.BACKEND == "pgvector":
            rows = (db.query(models.KnowledgeChunk.kind, models.KnowledgeChunk.meta)
                      .filter(models.KnowledgeChunk.workspace_id == workspace_id).all())
            for kind, meta in rows:
                su = (meta or {}).get("source_url")
                if su:
                    lst = srcs_by_type.setdefault(kind, [])
                    if su not in lst:
                        lst.append(su)

        stores = [
            {"type": t, "name": _KB_TYPE_LABELS.get(t, t.replace("_", " ").title()),
             "vectors": n, "sources": srcs_by_type.get(t, [])[:25]}
            for t, n in sorted(by_type.items(), key=lambda kv: -kv[1])
        ]
        base.update({"available": True, "total_vectors": st.get("total", 0), "stores": stores})
        try:
            health = vector_store.index_health(workspace_id)
            base["stranded"] = health.get("stale") or {}
            base["stranded_total"] = health.get("stale_total", 0)
        except Exception as e:
            # Never fail the whole panel over the diagnostic half of it.
            print(f"knowledge_stats: index health unavailable for ws {workspace_id}: {e}")
        return base
    except Exception as e:
        print(f"knowledge_stats: vector store unavailable for ws {workspace_id}: {e}")
        return base


def _require_workspace(workspace_id: int, db: Session, current_user: models.User):
    ws = db.query(models.Workspace).filter(models.Workspace.id == workspace_id, tenancy.visible_workspace(current_user)).first()
    if not ws:
        raise HTTPException(status_code=403, detail="Workspace access denied")
    return ws


def _looks_like_real_topic(topic: str) -> bool:
    """Reject obvious junk (random key-mashing like 'fgg', 'asdfgh') before spending an
    LLM call. Not a spell-checker — just enough to catch nonsense."""
    import re as _re
    t = (topic or "").strip()
    if len(t) < 4:
        return False
    words = _re.findall(r"[A-Za-z][A-Za-z'-]*", t)
    if not words:
        return False
    # At least one word must look word-like: >=3 letters AND contain a vowel.
    return any(len(w) >= 3 and _re.search(r"[aeiou]", w.lower()) for w in words)


@router.post("/{workspace_id}/content/generate")
async def generate_content(workspace_id: int, req: schemas.ContentGenerateRequest, background_tasks: BackgroundTasks, db: Session = Depends(database.get_db), current_user: models.User = Depends(auth.get_current_user)):
    """Kick off content generation. Produces a ContentDraft (pending_review) grounded in the brand KB."""
    _require_workspace(workspace_id, db, current_user)
    if not _looks_like_real_topic(req.topic):
        raise HTTPException(status_code=422, detail="Please enter a real topic or keyword (a few words describing what to write about).")
    from agents.content_studio import run_content_generation
    background_tasks.add_task(run_content_generation, workspace_id, req.topic, req.content_type or "blog")
    return {"status": "success", "message": "Content generation started. It will appear in the review queue when ready."}


@router.get("/{workspace_id}/content")
def list_content(workspace_id: int, db: Session = Depends(database.get_db), current_user: models.User = Depends(auth.get_current_user)):
    """List content drafts for the human-review queue."""
    _require_workspace(workspace_id, db, current_user)
    drafts = db.query(models.ContentDraft).filter(models.ContentDraft.workspace_id == workspace_id).order_by(models.ContentDraft.id.desc()).all()
    return {"drafts": [
        {"id": d.id, "title": d.title, "body": d.body, "content_type": d.content_type,
         "target_keyword": d.target_keyword, "status": d.status,
         "created_at": d.created_at.isoformat() if d.created_at else None}
        for d in drafts
    ]}


@router.post("/{workspace_id}/content/{draft_id}/review")
def review_content(workspace_id: int, draft_id: int, req: schemas.ContentReviewRequest, db: Session = Depends(database.get_db), current_user: models.User = Depends(auth.get_current_user)):
    """Human review action: approve, reject, or publish a content draft."""
    _require_workspace(workspace_id, db, current_user)
    draft = db.query(models.ContentDraft).filter(models.ContentDraft.id == draft_id, models.ContentDraft.workspace_id == workspace_id).first()
    if not draft:
        raise HTTPException(status_code=404, detail="Draft not found")
    action = (req.action or "").lower()
    mapping = {"approve": "approved", "reject": "rejected", "publish": "published"}
    if action not in mapping:
        raise HTTPException(status_code=400, detail="action must be approve, reject or publish")
    draft.status = mapping[action]
    db.commit()
    return {"status": "success", "draft_id": draft_id, "new_status": draft.status}


@router.post("/{workspace_id}/content/{draft_id}/edit")
def edit_content(workspace_id: int, draft_id: int, req: schemas.ContentEditRequest, db: Session = Depends(database.get_db), current_user: models.User = Depends(auth.get_current_user)):
    """Let the human edit a draft's title/body (and reset it to pending_review so the
    edited version is re-approved before it can be sent to a site)."""
    _require_workspace(workspace_id, db, current_user)
    draft = db.query(models.ContentDraft).filter(models.ContentDraft.id == draft_id, models.ContentDraft.workspace_id == workspace_id).first()
    if not draft:
        raise HTTPException(status_code=404, detail="Draft not found")
    if req.title is not None and req.title.strip():
        draft.title = req.title.strip()
    if req.body is not None:
        draft.body = req.body
    # An edited draft goes back to pending so the new version is reviewed, not the old one.
    draft.status = "pending_review"
    db.commit()
    return {"status": "success", "draft_id": draft_id, "new_status": draft.status}


@router.get("/{workspace_id}/agents")
def list_agent_tasks(workspace_id: int, db: Session = Depends(database.get_db), current_user: models.User = Depends(auth.get_current_user)):
    """Real agent activity for this workspace, from the agent_tasks table (populated by
    pipelines as they run). Powers the dashboard's 'AI Agents' panel with live data."""
    ws = db.query(models.Workspace).filter(models.Workspace.id == workspace_id, tenancy.visible_workspace(current_user)).first()
    if not ws:
        raise HTTPException(status_code=403, detail="Workspace access denied")

    from core.agent_status import AGENT_LABELS
    tasks = db.query(models.AgentTask).filter(models.AgentTask.workspace_id == workspace_id).all()
    by_type = {t.agent_type: t for t in tasks}

    agents = []
    for agent_type, label in AGENT_LABELS.items():
        t = by_type.get(agent_type)
        if t:
            logs = t.logs or {}
            agents.append({
                "type": agent_type,
                "name": label,
                "status": t.status,                       # RUNNING | COMPLETED | FAILED
                "summary": logs.get("summary", ""),
                "updated_at": t.updated_at.isoformat() if t.updated_at else None,
            })
        else:
            # Agent that has never run yet in this workspace.
            agents.append({"type": agent_type, "name": label, "status": "IDLE", "summary": "", "updated_at": None})
    return {"agents": agents}


@router.get("/{workspace_id}/recent-actions")
def recent_actions(workspace_id: int, db: Session = Depends(database.get_db), current_user: models.User = Depends(auth.get_current_user)):
    """Recent REAL outputs the agents produced (generated ads, SEO audits, social posts,
    campaigns) - replaces the dashboard's hardcoded 'Recent AI Actions' list."""
    ws = db.query(models.Workspace).filter(models.Workspace.id == workspace_id, tenancy.visible_workspace(current_user)).first()
    if not ws:
        raise HTTPException(status_code=403, detail="Workspace access denied")

    # Every query below selects COLUMNS, not entities. Loading whole rows made this the
    # slowest call on the dashboard by a wide margin: ad_assets.image_url holds base64 data
    # URIs (measured ~900KB per row on a live workspace), so fetching the five most recent
    # creatives dragged roughly 4MB across the wire from ap-northeast-1 - 16.9 SECONDS - to
    # read an id and a headline. The other four tables have the same shape of problem in
    # miniature: long recommendation, caption and body columns nobody reads in full here.
    actions = []
    # Generated ad creatives (no created_at column, so id is the recency proxy)
    for a_id, headline in (db.query(models.AdAsset.id, models.AdAsset.headline)
                             .filter(models.AdAsset.workspace_id == workspace_id)
                             .order_by(models.AdAsset.id.desc()).limit(5).all()):
        actions.append({"sort": a_id, "type": "creative", "title": "Generated Ad Creative",
                        "detail": (headline or "")[:90]})
    # SEO audits (has created_at)
    for s_id, created_at, score, rec in (
            db.query(models.SEOAudit.id, models.SEOAudit.created_at,
                     models.SEOAudit.score, models.SEOAudit.recommendation)
              .filter(models.SEOAudit.workspace_id == workspace_id)
              .order_by(models.SEOAudit.created_at.desc()).limit(3).all()):
        actions.append({"sort": int(created_at.timestamp()) if created_at else s_id,
                        "type": "seo", "title": f"SEO Audit (score {score})",
                        "detail": (rec or "")[:90]})
    # Social posts
    for p_id, platform, caption in (
            db.query(models.SocialPost.id, models.SocialPost.platform, models.SocialPost.caption)
              .filter(models.SocialPost.workspace_id == workspace_id)
              .order_by(models.SocialPost.id.desc()).limit(3).all()):
        actions.append({"sort": p_id, "type": "social", "title": f"{platform} Post Drafted",
                        "detail": (caption or "")[:90]})
    # Campaigns
    for c_id, platform, c_status in (
            db.query(models.Campaign.id, models.Campaign.platform, models.Campaign.status)
              .filter(models.Campaign.workspace_id == workspace_id)
              .order_by(models.Campaign.id.desc()).limit(3).all()):
        actions.append({"sort": c_id, "type": "campaign", "title": f"Campaign ({platform})",
                        "detail": f"Status: {c_status}"})
    # Content drafts
    for d_id, created_at, title, ctype, d_status in (
            db.query(models.ContentDraft.id, models.ContentDraft.created_at,
                     models.ContentDraft.title, models.ContentDraft.content_type,
                     models.ContentDraft.status)
              .filter(models.ContentDraft.workspace_id == workspace_id)
              .order_by(models.ContentDraft.id.desc()).limit(3).all()):
        actions.append({"sort": int(created_at.timestamp()) if created_at else d_id,
                        "type": "content", "title": f"Content: {(title or '')[:50]}",
                        "detail": f"{ctype} - {d_status}"})

    actions.sort(key=lambda x: x["sort"], reverse=True)
    return {"actions": [{k: v for k, v in a.items() if k != "sort"} for a in actions[:8]]}


@router.get("/{workspace_id}/dashboard/metrics")
def get_dashboard_metrics(workspace_id: int, db: Session = Depends(database.get_db), current_user: models.User = Depends(auth.get_current_user)):
    ws = db.query(models.Workspace).filter(models.Workspace.id == workspace_id, tenancy.visible_workspace(current_user)).first()
    if not ws:
        raise HTTPException(status_code=403, detail="Workspace access denied")
        
    # Calculate real data from db
    from sqlalchemy.sql import func
    
    # Ad Spend & ROAS
    campaigns = db.query(models.Campaign).filter(models.Campaign.workspace_id == workspace_id).all()
    total_spend = sum(c.budget for c in campaigns if c.status != 'DRAFT')
    avg_roas = sum(c.roas for c in campaigns if c.status != 'DRAFT') / (len([c for c in campaigns if c.status != 'DRAFT']) or 1)
    
    # SEO/GEO Score
    audits = db.query(models.SEOAudit).filter(models.SEOAudit.workspace_id == workspace_id).order_by(models.SEOAudit.created_at.desc()).all()
    seo_score = audits[0].score if audits else 0
    geo_visibility = seo_score * 0.9 if seo_score else 0 # Mock calculation for GEO based on SEO

    # Active Agents
    agents = db.query(models.AgentTask).filter(models.AgentTask.workspace_id == workspace_id, models.AgentTask.status == "RUNNING").count()

    return {
        "recent_quarter_spend": total_spend,
        "roas": round(avg_roas, 2),
        "seo_score": seo_score,
        "geo_visibility_score": round(geo_visibility, 1),
        "active_ai_agents": agents,
    }

# The /dashboard/organic and /dashboard/paid endpoints were removed here. Both returned a
# hardcoded dictionary - 15,400 organic sessions, 88 GEO visibility, $4,500 ad spend, 3.4
# ROAS - and then passed those invented figures to an LLM for a "recommendation", so the
# advice was reasoning about numbers no one had measured. Nothing in the app called either
# one. Real equivalents already exist: /dashboard/metrics reads campaigns and audits from
# the database, and the GA4 and Search Console panels read the connected accounts.

# Campaigns
@router.get("/{workspace_id}/campaigns", response_model=List[schemas.CampaignResponse])
def get_campaigns(workspace_id: int, db: Session = Depends(database.get_db), current_user: models.User = Depends(auth.get_current_user)):
    ws = db.query(models.Workspace).filter(models.Workspace.id == workspace_id, tenancy.visible_workspace(current_user)).first()
    if not ws:
        raise HTTPException(status_code=403, detail="Workspace access denied")
    campaigns = db.query(models.Campaign).filter(models.Campaign.workspace_id == workspace_id).all()
    return campaigns

def _get_campaign_or_404(workspace_id: int, campaign_id: int, db: Session) -> "models.Campaign":
    camp = db.query(models.Campaign).filter(
        models.Campaign.id == campaign_id, models.Campaign.workspace_id == workspace_id
    ).first()
    if not camp:
        raise HTTPException(status_code=404, detail="Campaign not found")
    return camp


@router.get("/{workspace_id}/campaigns/{campaign_id}", response_model=schemas.CampaignResponse)
def get_campaign(workspace_id: int, campaign_id: int, db: Session = Depends(database.get_db),
                 current_user: models.User = Depends(auth.get_current_user)):
    """One campaign including its full generated strategy (in `metrics`)."""
    _require_workspace(workspace_id, db, current_user)
    return _get_campaign_or_404(workspace_id, campaign_id, db)


@router.post("/{workspace_id}/campaigns/{campaign_id}/approve")
def approve_campaign(workspace_id: int, campaign_id: int, db: Session = Depends(database.get_db),
                     current_user: models.User = Depends(auth.get_current_user)):
    """Human approves the AI strategy. From here the approved strategy is the single source of
    truth — creatives and ad setup stay locked until this happens."""
    _require_workspace(workspace_id, db, current_user)
    camp = _get_campaign_or_404(workspace_id, campaign_id, db)
    import datetime as _dt
    camp.status = "APPROVED"
    m = dict(camp.metrics or {})
    m["status"] = "approved"
    m["approved_at"] = _dt.datetime.utcnow().isoformat()
    if not camp.version_group:
        camp.version_group = f"vg-{workspace_id}-{camp.id}"
    m = _append_activity(m, "Strategy approved")
    camp.metrics = m
    db.commit()
    return {"status": "success", "campaign_id": camp.id, "new_status": camp.status,
            "message": "Strategy approved — it is now the source of truth for creatives and ad setup."}


def _platform_readiness(platform: str, workspace_id: int, db: Session) -> tuple:
    """Can this workspace's REAL ad-platform connection publish? Returns (ok, reason, identity).

    Deliberately reuses connector_routes' status payloads instead of re-deriving "connected"
    here. That is the same verdict the connection header, the connector list and the publish
    gate already show the user, and a second implementation of "is this account usable" would
    eventually disagree with them about a half-connected account.

    Network-free, and that is a real limit worth naming: both payloads are pure reads of the
    connection row. Token health lives there as `auth_error`, written by the code that
    actually calls Meta/Google, so this reflects the last answer those APIs really gave — not
    a guess, but not a fresh check either. A token revoked since the last call still reads as
    live here; publish surfaces that, and this step no longer pretends to have proven more
    than it did. The import is local because it is the only edge from this module to
    connector_routes, and a module-level one would couple their import order for one helper.
    """
    from connector_routes import _meta_status_payload, _gads_status_payload

    if platform == "meta":
        conn = (db.query(models.MetaAdsConnection)
                  .filter(models.MetaAdsConnection.workspace_id == workspace_id).first())
        s = _meta_status_payload(conn)
        identity = {
            "account": f"act_{s['ad_account_id']}" if s["ad_account_id"] else None,
            "account_id": s["ad_account_id"],
            "connected_as": s["name"],
            "page_id": s["page_id"],
            "page_name": s["page_name"],
            # None = Meta has not been asked yet. Recorded rather than resolved to a bool so
            # "no payment method" and "not checked" stay distinguishable after the fact.
            "can_spend": s["can_spend"],
        }
        if not s["configured"]:
            return False, "Meta Ads is not configured on this server.", identity
        if not s["connected"]:
            return False, (s["auth_error"] or
                           "Meta Ads is not connected for this workspace. Connect it above."), identity
        if not s["ad_account_id"]:
            return False, "No Meta ad account selected — choose one on the Meta connection above.", identity
        if not s["page_id"]:
            return False, ("No Facebook Page selected. Every Meta ad is published as a Page, "
                           "so one has to be chosen before this campaign can go out."), identity
        return True, None, identity

    conn = (db.query(models.GoogleAdsConnection)
              .filter(models.GoogleAdsConnection.workspace_id == workspace_id).first())
    s = _gads_status_payload(conn)
    identity = {
        "account": s["customer_id"],
        "account_id": s["customer_id"],
        "connected_as": s["email"],
        "login_customer_id": s["login_customer_id"],
        "is_manager_account": s["is_manager_account"],
    }
    if not s["configured"]:
        return False, "Google Ads is not configured on this server.", identity
    if not s["connected"]:
        return False, (s["auth_error"] or
                       "Google Ads is not connected for this workspace. Connect it above."), identity
    if not s["customer_id"]:
        return False, "No Google Ads account selected — choose one on the Google connection above.", identity
    if s["is_manager_account"]:
        return False, ("The selected Google Ads account is a manager (MCC) account, and Google "
                       "does not allow campaigns inside one. Select a client account instead."), identity
    return True, None, identity


@router.post("/{workspace_id}/campaigns/{campaign_id}/ad-setup")
def campaign_ad_setup(workspace_id: int, campaign_id: int, req: schemas.AdSetupRequest,
                      db: Session = Depends(database.get_db),
                      current_user: models.User = Depends(auth.get_current_user)):
    """Bind this campaign to the workspace's real ad-platform connection and mark it ready.

    This step used to fabricate its answer. Every call wrote
    {"connected": true, "mock": true, "account": "Mock Meta Ad Account"} without ever looking
    at MetaAdsConnection or GoogleAdsConnection, and `launch` set launched=true
    unconditionally. Because publish_campaign gates on exactly that flag, the one checkpoint
    in the seven-step flow certified nothing: a workspace with no ad account at all cleared it
    identically to a fully connected one, and only the publish call — several screens later —
    ever found out.

    It now reads the real connection through the same status helpers the rest of the product
    uses, and refuses with the specific reason when that connection could not publish.
    """
    _require_workspace(workspace_id, db, current_user)
    camp = _get_campaign_or_404(workspace_id, campaign_id, db)

    # The rule: nothing downstream may populate until the strategy is approved.
    if (camp.status or "").upper() != "APPROVED":
        raise HTTPException(status_code=409, detail="Approve the strategy first — ad setup is locked until then.")

    platform = (req.platform or "").lower()
    if platform not in ("meta", "google"):
        raise HTTPException(status_code=400, detail="platform must be 'meta' or 'google'")
    action = (req.action or "").lower()
    if action not in ("connect", "disconnect", "launch"):
        raise HTTPException(status_code=400, detail="action must be 'connect', 'disconnect' or 'launch'")

    import datetime as _dt
    now = _dt.datetime.utcnow().isoformat()
    m = dict(camp.metrics or {})
    key = f"{platform}_setup"
    setup = dict(m.get(key) or {})
    label = "Meta" if platform == "meta" else "Google Ads"

    def _persist(s: dict) -> None:
        m[key] = s
        camp.metrics = m
        db.commit()

    if action == "disconnect":
        # Unbinds this campaign from the account; the workspace-level connection is untouched,
        # which is the distinction the header owns and this step does not.
        setup.update({"connected": False, "launched": False, "mock": False,
                      "disconnected_at": now})
        for stale in ("account", "account_id", "connected_as", "page_id", "page_name",
                      "can_spend", "login_customer_id", "is_manager_account", "verified_at"):
            setup.pop(stale, None)
        _persist(setup)
        return {"status": "success", "platform": platform, "action": action,
                "mock": False, "setup": setup}

    ok, reason, identity = _platform_readiness(platform, workspace_id, db)

    if not ok:
        # Record the refusal rather than leaving whatever was here before. Rows written by the
        # old mock path still say connected=true, and silently keeping that while telling the
        # user the opposite is the same failure in a new place.
        #
        # The identity is written even on refusal, and deliberately: it is what the connection
        # genuinely points at, so it replaces any "Mock Google Ad Account" left behind instead
        # of letting a fabricated name outlive the flag that made it look plausible. With no
        # connection at all its fields are None, which clears that name rather than keeping it.
        setup.update(identity)
        setup.update({"connected": False, "launched": False, "mock": False,
                      "blocked_reason": reason, "checked_at": now})
        _persist(setup)
        raise HTTPException(status_code=409, detail=reason)

    if action == "connect":
        setup.update(identity)
        setup.update({"connected": True, "mock": False, "connected_at": now,
                      "checked_at": now})
        setup.pop("blocked_reason", None)
        _persist(setup)
        return {"status": "success", "platform": platform, "action": action,
                "mock": False, "setup": setup}

    # launch
    if not setup.get("connected"):
        raise HTTPException(status_code=409, detail=f"Connect {label} first.")
    # Re-checked here, not inherited from the connect call: the two are separate requests and
    # an account can be deselected or a token revoked between them. `verified_at` records when
    # that check actually passed, so a stale "Ready" is identifiable afterwards.
    setup.update(identity)
    setup.update({"launched": True, "mock": False, "launched_at": now, "verified_at": now})
    setup.pop("blocked_reason", None)
    _persist(setup)
    return {"status": "success", "platform": platform, "action": action,
            "mock": False, "setup": setup}


async def _launch_meta_ad(camp, spec: dict, conn, req, db: Session, workspace_id: int) -> dict:
    """Build a complete, PAUSED Meta ad (campaign + ad set + creative + ad) on
    Facebook and Instagram from the campaign's approved strategy.

    Creating only a campaign — which is what this used to do — produces a shell
    with nothing inside it, so it can never deliver even once activated. The
    creative comes from the publish request when the user picked one in the UI,
    otherwise from the strategy the agent generated.
    """
    meta_spec = (spec.get("meta") or {}) if isinstance(spec.get("meta"), dict) else {}

    image_url = (req.image_url if req else None) or spec.get("image_url")
    headline = (req.headline if req else None) or meta_spec.get("headline") or camp.name
    primary_text = (req.primary_text if req else None) or meta_spec.get("primary_text") or ""
    cta = (req.cta if req else None) or meta_spec.get("cta") or "LEARN_MORE"

    # Destination: explicit → the connection's default → the workspace's site.
    ws = db.query(models.Workspace).filter(models.Workspace.id == workspace_id).first()
    link_url = ((req.link_url if req else None)
                or conn.default_link_url
                or (ws.company_url if ws else None))
    if not link_url:
        raise RuntimeError(
            "No destination URL. Set one on the Meta connection or add your website "
            "to the workspace — an ad with nowhere to click cannot be created."
        )

    if not conn.page_id:
        raise RuntimeError(
            "No Facebook Page selected. Pick the Page to publish as in the Meta "
            "setup step — Meta cannot create an ad without one."
        )

    # Meta's CTA enum is upper snake case; the strategy may phrase it as "Learn more".
    cta_enum = str(cta).strip().upper().replace(" ", "_").replace("-", "_")

    return await meta.launch(
        conn,
        name=camp.name or "Raftra Campaign",
        objective=camp.objective or "traffic",
        page_id=conn.page_id,
        headline=headline,
        primary_text=primary_text,
        link_url=link_url,
        cta=cta_enum,
        image_url=image_url,
        daily_budget_major=camp.daily_budget or camp.budget or 200.0,
        country=(req.country if req and req.country else None) or "IN",
        platforms=(req.meta_placements if req and req.meta_placements else ["facebook", "instagram"]),
    )


def _resolve_google_payload(camp, spec: dict, db: Session, workspace_id: int) -> dict:
    """Collapse the approved strategy into the exact fields a Google Search campaign needs.

    Precedence is always: the Step 5 platform review (`google_review`, what the user edited) →
    the strategy's own `google` block → the flat back-compat keys the older setup screens
    wrote. An edited headline must beat the AI's original, so the review always wins.
    """
    review = spec.get("google_review") if isinstance(spec.get("google_review"), dict) else {}
    g = spec.get("google") if isinstance(spec.get("google"), dict) else {}

    def first_list(*candidates):
        for c in candidates:
            if isinstance(c, (list, tuple)) and len(c):
                return list(c)
        return []

    def first_text(*candidates):
        for c in candidates:
            if isinstance(c, str) and c.strip():
                return c.strip()
        return ""

    # Google needs a DAILY budget, but the strategy allocates a total across the run. An
    # explicit daily figure wins; otherwise divide the Google share by the campaign duration.
    days = spec.get("duration_days") or 15
    try:
        days = max(1, int(days))
    except (TypeError, ValueError):
        days = 15
    google_share = ((spec.get("budget_split") or {}).get("google") or {}).get("amount")
    daily_budget = None
    for candidate, is_total in ((review.get("daily_budget"), False), (review.get("budget"), True),
                                (google_share, True), (camp.daily_budget, False)):
        try:
            value = float(candidate)
        except (TypeError, ValueError):
            continue
        if value > 0:
            daily_budget = value / days if is_total else value
            break
    if not daily_budget:
        daily_budget = 200.0

    ws = db.query(models.Workspace).filter(models.Workspace.id == workspace_id).first()
    final_url = first_text(review.get("landing_page"), review.get("tracking_url"),
                           spec.get("landing_page"), ws.company_url if ws else "")

    sitelinks, callouts, ext_warnings = gads.parse_extensions(
        first_list(review.get("extensions"), g.get("extensions")))

    return {
        "name": first_text(review.get("campaign_name"), camp.name) or "Raftra Campaign",
        "objective": camp.objective or "",
        "headlines": first_list(review.get("headlines"), g.get("headlines"), spec.get("google_headlines")),
        "descriptions": first_list(review.get("descriptions"), g.get("descriptions"),
                                   spec.get("google_descriptions")),
        "keywords": first_list(review.get("keywords"), g.get("keywords"), spec.get("top_keywords")),
        "final_url": final_url,
        "sitelinks": sitelinks,
        "callouts": callouts,
        "daily_budget_major": round(daily_budget, 2),
        "geo_locations": (spec.get("geo_targeting") or {}).get("locations") or [],
        "duration_days": days,
        "campaign_type": first_text(review.get("campaign_type"), spec.get("google_campaign_type")) or "Search",
        "_extension_warnings": ext_warnings,
    }


async def _launch_google_ad(camp, spec: dict, conn, db: Session, workspace_id: int) -> dict:
    """Build a complete, PAUSED Google Search campaign from the approved strategy.

    Creating only a campaign + budget — which is what this used to do — produces a shell with
    no ad group, keywords or ad inside it, so it can never deliver even once activated.
    """
    payload = _resolve_google_payload(camp, spec, db, workspace_id)
    extension_warnings = payload.pop("_extension_warnings", [])

    # A Display strategy now builds a Display campaign carrying the generated creative.
    #
    # gads.launch() only ever built Search, and warned when the approved strategy asked
    # for anything else: "only Search campaigns can be built through the API today - a
    # Search campaign was created instead". That was honest but it meant the image this
    # product generates never reached Google, while the same creative published fine to
    # Meta. The warning is now a feature.
    #
    # Search stays the default, because that is what the strategy produces - headlines,
    # descriptions and keywords. Display is taken only when the strategy explicitly asks
    # for it AND there is a creative to carry; without an image a Display campaign cannot
    # be built at all, so falling back to Search is better than failing the publish.
    wants_display = (payload.get("campaign_type") or "").strip().lower() in (
        "display", "image", "display ads", "responsive display")
    creative_url = spec.get("image_url") if isinstance(spec, dict) else None

    if wants_display and creative_url:
        ws = db.query(models.Workspace).filter(models.Workspace.id == workspace_id).first()
        heads = list(payload.get("headlines") or [])
        display_spec = (spec.get("google") or {}) if isinstance(spec.get("google"), dict) else {}
        result = await gads.launch_display(
            conn,
            name=payload.get("name") or "Raftra Campaign",
            headlines=heads,
            descriptions=payload.get("descriptions") or [],
            long_headline=(display_spec.get("long_headline")
                           or spec.get("long_headline")
                           or (heads[0] if heads else "")),
            business_name=(display_spec.get("business_name")
                           or spec.get("brand")
                           or (ws.name if ws else "")),
            final_url=payload.get("final_url") or "",
            image_url=creative_url,
            logo_url=(ws.brand_logo if ws else None),
            daily_budget_major=payload.get("daily_budget_major") or 200.0,
            geo_locations=payload.get("geo_locations") or [],
            duration_days=payload.get("duration_days"),
        )
    else:
        if wants_display and not creative_url:
            extension_warnings = list(extension_warnings) + [
                "The strategy asked for a Display campaign, but no creative image was "
                "attached, so a Search campaign was built instead. Generate an image in "
                "Creative Studio and publish again for a Display ad."]
        result = await gads.launch(conn, **payload)
    if extension_warnings:
        result["warnings"] = extension_warnings + list(result.get("warnings") or [])
    return result


from pydantic import BaseModel as _DeliveryBaseModel


class CampaignDeliveryRequest(_DeliveryBaseModel):
    action: str    # "start" | "pause"


@router.post("/{workspace_id}/campaigns/{campaign_id}/delivery")
async def set_campaign_delivery(workspace_id: int, campaign_id: int, req: CampaignDeliveryRequest,
                                db: Session = Depends(database.get_db),
                                current_user: models.User = Depends(auth.get_current_user)):
    """Start or pause a campaign that was published for REAL, on every platform it reached.

    Publishing creates everything PAUSED so nothing spends by accident, and until now the
    app had no way to switch it on: the only on/off control (BrandDashboard's
    handleToggleCampaign) flipped a React value and never called Meta or Google. Users had
    to find the campaign in Ads Manager themselves.

    Meta is the subtle one. An ad delivers only when the campaign, its ad set AND the ad are
    all ACTIVE; flipping the campaign alone (all the old status route did) leaves it looking
    live and serving nothing. So start goes through meta_ads.activate_ad, which activates
    all three parents-first, using the ad id publish recorded in metrics.meta_objects.
    Pausing the campaign alone is enough to stop delivery, so pause stays one call.

    Demo publishes are refused: they have MOCK ids, and there is nothing on either platform
    to switch on.
    """
    from core import meta_ads as meta_api, google_ads as gads_api
    import datetime as _dt

    _require_workspace(workspace_id, db, current_user)
    camp = _get_campaign_or_404(workspace_id, campaign_id, db)
    action = (req.action or "").strip().lower()
    if action not in ("start", "pause"):
        raise HTTPException(status_code=400, detail="action must be 'start' or 'pause'.")

    m = dict(camp.metrics or {})
    modes = m.get("published_modes") or {}
    ids = m.get("campaign_ids") or {}
    real = [p for p in ("meta", "google") if modes.get(p) == "real" and ids.get(p)]
    if not real:
        raise HTTPException(status_code=409, detail=(
            "This campaign was only published in demo mode, so nothing exists on Meta or Google "
            "to start or pause. Connect an ad account and publish it for real first."))

    results: dict = {}
    delivery = dict(m.get("delivery") or {})
    now = _dt.datetime.utcnow().isoformat()

    for p in real:
        try:
            if p == "meta":
                conn = (db.query(models.MetaAdsConnection)
                          .filter(models.MetaAdsConnection.workspace_id == workspace_id).first())
                if not conn or not conn.access_token:
                    raise RuntimeError("Meta is not connected for this workspace.")
                if getattr(conn, "auth_error", None):
                    raise RuntimeError(conn.auth_error)
                cid = str(ids["meta"])
                if action == "start":
                    # Refuse rather than report "live": an account with no payment method
                    # accepts an ACTIVE ad and then never delivers a single impression.
                    if getattr(conn, "funding_ok", None) is False:
                        raise RuntimeError(
                            "The ad account has no payment method, so Meta would accept this "
                            "but never deliver it. Add one in Meta Billing & payments, then "
                            "start again.")
                    ad_id = ((m.get("meta_objects") or {}).get(cid) or {}).get("ad_id")
                    if not ad_id:
                        raise RuntimeError(
                            "The ad id for this campaign wasn't recorded when it was published, "
                            "so it can't be started safely from here — start it in Meta Ads Manager.")
                    res = await meta_api.activate_ad(conn, str(ad_id))
                    results[p] = {"ok": True, "status": "ACTIVE",
                                  "effective_status": res.get("effective_status"),
                                  "note": res.get("note")}
                else:
                    await meta_api.set_campaign_status(conn, cid, "PAUSED")
                    results[p] = {"ok": True, "status": "PAUSED"}
            else:
                conn = (db.query(models.GoogleAdsConnection)
                          .filter(models.GoogleAdsConnection.workspace_id == workspace_id).first())
                if not conn or not conn.refresh_token:
                    raise RuntimeError("Google Ads is not connected for this workspace.")
                if getattr(conn, "auth_error", None):
                    raise RuntimeError(conn.auth_error)
                # Google's ad group and ad were created ENABLED under the PAUSED campaign, so
                # the campaign is the only switch that controls delivery.
                status = "ENABLED" if action == "start" else "PAUSED"
                await gads_api.set_campaign_status(conn, str(ids["google"]), status)
                results[p] = {"ok": True, "status": status}
        except Exception as e:
            results[p] = {"ok": False, "error": getattr(e, "detail", None) or str(e)}

        verb = "started" if action == "start" else "paused"
        if results[p].get("ok"):
            delivery[p] = {"status": results[p]["status"], "at": now}
            m = _append_activity(m, f"{p.title()} campaign {verb} ({results[p]['status']})")
        else:
            m = _append_activity(m, f"{p.title()} could not be {verb}: {results[p]['error']}")

    m["delivery"] = delivery
    camp.metrics = m
    db.commit()

    # Partial success is reported per platform, not flattened into one error: Meta starting
    # while Google refuses is a real, useful outcome the UI should show as such.
    if not any(r.get("ok") for r in results.values()):
        raise HTTPException(status_code=502, detail="; ".join(
            f"{p.title()}: {r.get('error')}" for p, r in results.items()))
    return {"status": "success", "action": action, "results": results, "delivery": delivery}


@router.post("/{workspace_id}/campaigns/{campaign_id}/publish")
async def publish_campaign(workspace_id: int, campaign_id: int,
                     req: Optional[schemas.PublishCampaignRequest] = None,
                     db: Session = Depends(database.get_db),
                     current_user: models.User = Depends(auth.get_current_user)):
    """Final publish to the chosen platforms. Uses the real Meta/Google Ads connection already
    linked to this workspace when one exists (real ad account selected); otherwise falls back to
    a simulated (DEMO) publish for that platform, and the response says so explicitly."""
    _require_workspace(workspace_id, db, current_user)
    camp = _get_campaign_or_404(workspace_id, campaign_id, db)
    # PUBLISHED covers a real publish, PUBLISHED_DEMO a simulated one — both may be
    # re-published (e.g. adding Google after Meta already went out), so accept either.
    if (camp.status or "").upper() not in ("APPROVED", "PUBLISHED", "PUBLISHED_DEMO"):
        raise HTTPException(status_code=409, detail="Approve the strategy before publishing.")

    wanted = [p.lower() for p in ((req.platforms if req and req.platforms else None) or ["meta", "google"])]
    bad = [p for p in wanted if p not in ("meta", "google")]
    if bad:
        raise HTTPException(status_code=400, detail=f"Unknown platform(s): {', '.join(bad)}")

    m = dict(camp.metrics or {})
    # `mock` disqualifies a setup as firmly as a missing one. Campaigns set up before ad-setup
    # read the real connection carry launched=true alongside mock=true, and that flag was
    # written without anything being checked — so honouring it here would let exactly the
    # campaigns the old behaviour misled walk straight through the gate that now exists to
    # catch them. Pressing Mark as Ready again re-checks the account and clears the flag.
    def _ready(p: str) -> bool:
        s = m.get(f"{p}_setup") or {}
        return bool(s.get("launched")) and not s.get("mock")

    missing = [p for p in wanted if not _ready(p)]
    if missing:
        raise HTTPException(status_code=409,
                            detail=f"Complete the {', '.join(p.title() for p in missing)} setup before publishing.")

    import datetime as _dt, random as _rand
    ids = dict(m.get("campaign_ids") or {})
    modes = dict(m.get("published_modes") or {})
    urls = dict(m.get("campaign_urls") or {})
    meta_error = None      # why a connected Meta account still fell back to demo
    google_error = None    # why a connected Google account did not publish at all
    google_warnings = []

    meta_conn = db.query(models.MetaAdsConnection).filter(models.MetaAdsConnection.workspace_id == workspace_id).first()
    gads_conn = db.query(models.GoogleAdsConnection).filter(models.GoogleAdsConnection.workspace_id == workspace_id).first()

    for p in wanted:
        # Already published on a previous call — keep the existing id/mode rather than creating
        # a duplicate. A Google campaign that only ever went out in DEMO mode is the one
        # exception: it may be re-published for real once the account is connected.
        if p in ids and not (p == "google" and modes.get(p) == "demo"):
            continue
        if p == "meta" and meta_conn and meta_conn.access_token and meta_conn.ad_account_id:
            try:
                result = await _launch_meta_ad(camp, m, meta_conn, req, db, workspace_id)
                ids[p] = result["campaign_id"]
                urls[p] = result.get("url")
                modes[p] = "real"
                m = _append_activity(
                    m, f"Meta ad live on {', '.join(result.get('placements') or ['facebook'])} "
                       f"(ad {result.get('ad_id')}, PAUSED)")
                if result.get("warning"):
                    m = _append_activity(m, result["warning"])
                m.setdefault("meta_objects", {})[str(result["campaign_id"])] = {
                    k: result.get(k) for k in ("adset_id", "creative_id", "ad_id", "placements")
                }
                continue
            except Exception as e:
                # A CONNECTED account that fails must NOT be demoted to a mock id. Reporting
                # MOCK-META-... as success is how a broken publish went unnoticed: the API
                # said status=success while nothing existed in Ads Manager. Leave Meta
                # unpublished and let the caller surface the real reason — same contract
                # the Google branch below already follows.
                meta_error = getattr(e, "detail", None) or str(e)
                m = _append_activity(m, f"Meta publish failed: {meta_error}")
                continue
        elif p == "google" and gads_conn and gads_conn.refresh_token and gads_conn.customer_id:
            try:
                result = await _launch_google_ad(camp, m, gads_conn, db, workspace_id)
                ids[p] = result["campaign_id"]
                urls[p] = result.get("url")
                modes[p] = "real"
                google_warnings = list(result.get("warnings") or [])
                m = _append_activity(
                    m, f"Google Search campaign live (campaign {result['campaign_id']}, "
                       f"ad group {result.get('ad_group_id')}, ad {result.get('ad_id')}, "
                       f"{len(result.get('keywords') or [])} keywords, PAUSED)")
                for w in google_warnings:
                    m = _append_activity(m, f"Google: {w}")
                m.setdefault("google_objects", {})[str(result["campaign_id"])] = {
                    k: result.get(k) for k in (
                        "customer_id", "campaign_name", "campaign_status", "campaign_budget_id",
                        "ad_group_id", "ad_id", "keywords", "assets", "final_url", "daily_budget",
                        "headlines", "descriptions", "geo_target_constants", "warnings")
                }
                continue
            except gads.GoogleAdsValidationError as e:
                google_error = ("Google Ads rejected the approved content before anything was "
                                "created: " + " ".join(e.problems))
            except Exception as e:
                google_error = getattr(e, "message", None) or str(e)
            # A connected account that fails is NOT quietly demoted to demo — reporting a
            # mock id as a publish is how a broken launch goes unnoticed for weeks. Leave
            # Google unpublished and let the caller surface the reason.
            m = _append_activity(m, f"Google Ads publish failed: {google_error}")
            continue
        # No real connection for this platform — mock external campaign id (DEMO mode).
        ids[p] = (f"MOCK-META-{_rand.randint(10**11, 10**12 - 1)}" if p == "meta"
                  else f"MOCK-GADS-{_rand.randint(100, 999)}-{_rand.randint(1000, 9999)}-{_rand.randint(1000, 9999)}")
        modes[p] = "demo"

    # Only platforms that actually produced a campaign count as published. A connected Google
    # account that errored is deliberately absent here, so a campaign is never recorded as
    # published to a platform it never reached.
    succeeded = [p for p in wanted if p in ids]
    published = list(dict.fromkeys((m.get("published_platforms") or []) + succeeded))

    if not succeeded:
        # Nothing went out. Leave the campaign editable (status untouched, so the 7-step flow
        # stays where it was) but persist the activity trail explaining why.
        camp.metrics = m
        db.commit()
        raise HTTPException(status_code=502,
                            detail=(meta_error or google_error
                                    or "Publish failed — nothing was created."))

    if not camp.version_group:
        camp.version_group = f"vg-{workspace_id}-{camp.id}"
    if any(modes.get(p) == "real" for p in succeeded) and camp.meta_campaign_id is None and modes.get("meta") == "real":
        camp.meta_campaign_id = ids.get("meta")
    overall_mode = "real" if all(modes.get(p) == "real" for p in succeeded) else ("mixed" if any(modes.get(p) == "real" for p in succeeded) else "demo")
    # A genuinely real publish must not be labelled DEMO. This was hardcoded to
    # PUBLISHED_DEMO, so a live Meta campaign still rendered as "Published (demo) — nothing
    # was sent to a real ad account", contradicting the REAL pill beside it. Assigned after
    # overall_mode exists; "mixed" stays DEMO because one platform did not go out for real.
    camp.status = "PUBLISHED" if overall_mode == "real" else "PUBLISHED_DEMO"
    m["published_at"] = _dt.datetime.utcnow().isoformat()
    m["published_mode"] = overall_mode
    m["published_modes"] = modes
    m["published_platforms"] = published
    m["campaign_ids"] = ids
    m["campaign_urls"] = urls
    label = ", ".join(f"{p.title()} ({modes.get(p)})" for p in succeeded)
    m = _append_activity(m, f"Published to {label}")
    camp.metrics = m
    db.commit()
    real_names = [p.title() for p in succeeded if modes.get(p) == "real"]
    demo_names = [p.title() for p in succeeded if modes.get(p) == "demo"]
    parts = []
    if real_names:
        placements = (m.get("meta_objects", {}).get(str(ids.get("meta")), {}) or {}).get("placements")
        where = f" on {' + '.join(p.title() for p in placements)}" if placements else ""
        parts.append(f"Created a real PAUSED ad on {' & '.join(real_names)}{where} — activate it there to start spending.")
    if demo_names:
        parts.append(f"Published to {' & '.join(demo_names)} in DEMO mode — connect that ad account to publish for real.")
    if meta_error:
        # Meta is now absent from `succeeded` when it fails, so this states plainly that
        # nothing was created rather than implying a partial result.
        parts.append(f"Meta was connected but the publish failed, so nothing was created "
                     f"there: {meta_error}")
    if google_error:
        parts.append(f"Google Ads was connected but the publish failed, so nothing was created "
                     f"there: {google_error}")
    if google_warnings:
        parts.append(" ".join(google_warnings))
    return {"status": "success", "campaign_id": camp.id, "mode": overall_mode, "new_status": camp.status,
            "version": camp.version, "platforms": wanted, "published_platforms": published,
            "campaign_ids": ids, "campaign_urls": urls, "published_modes": modes,
            "meta_objects": m.get("meta_objects", {}), "meta_error": meta_error,
            "google_objects": m.get("google_objects", {}), "google_error": google_error,
            "google_warnings": google_warnings,
            "message": " ".join(parts)}


# ─────────────────────────────────────────── campaign helpers + persisted endpoints
def _append_activity(m: dict, label: str, keep: int = 40) -> dict:
    import datetime as _dt
    log = list(m.get("activity") or [])
    log.insert(0, {"label": label, "at": _dt.datetime.utcnow().isoformat()})
    m["activity"] = log[:keep]
    return m


def _is_published(camp) -> bool:
    # Matches PUBLISHED (at least one real platform) and PUBLISHED_DEMO (simulated).
    # Comparing only to the demo value would leave a real publish editable, letting a
    # live campaign's strategy be changed after it shipped.
    return (camp.status or "").upper().startswith("PUBLISHED")


@router.post("/{workspace_id}/campaigns/{campaign_id}/platforms")
def campaign_platforms(workspace_id: int, campaign_id: int, body: schemas.PlatformsBody,
                       db: Session = Depends(database.get_db),
                       current_user: models.User = Depends(auth.get_current_user)):
    """Save which platforms this campaign targets (Meta / Google / both)."""
    _require_workspace(workspace_id, db, current_user)
    camp = _get_campaign_or_404(workspace_id, campaign_id, db)
    if (camp.status or "").upper() not in ("APPROVED",):
        raise HTTPException(status_code=409, detail="Approve the strategy first.")
    m = dict(camp.metrics or {})
    m["platforms"] = {"meta": bool(body.meta), "google": bool(body.google)}
    camp.metrics = m
    db.commit()
    return {"status": "success", "platforms": m["platforms"]}


def _save_review(workspace_id, campaign_id, key, data, db, current_user, label):
    _require_workspace(workspace_id, db, current_user)
    camp = _get_campaign_or_404(workspace_id, campaign_id, db)
    if _is_published(camp):
        raise HTTPException(status_code=409, detail="This campaign is published — create a new version to edit it.")
    m = dict(camp.metrics or {})
    m[key] = data
    m = _append_activity(m, label)
    camp.metrics = m
    db.commit()
    return {"status": "success", key: data}


@router.post("/{workspace_id}/campaigns/{campaign_id}/meta-review")
def save_meta_review(workspace_id: int, campaign_id: int, body: schemas.ReviewBody,
                     db: Session = Depends(database.get_db),
                     current_user: models.User = Depends(auth.get_current_user)):
    """Persist the edited Meta review (campaign name, objective, audience, budget, placements,
    CTA, landing page, tracking URL, creative). Read only after publish."""
    return _save_review(workspace_id, campaign_id, "meta_review", body.data, db, current_user, "Meta review saved")


@router.post("/{workspace_id}/campaigns/{campaign_id}/google-review")
def save_google_review(workspace_id: int, campaign_id: int, body: schemas.ReviewBody,
                       db: Session = Depends(database.get_db),
                       current_user: models.User = Depends(auth.get_current_user)):
    """Persist the edited Google review (campaign type, keywords, headlines, descriptions,
    extensions, landing page, budget, tracking URL). Read only after publish."""
    return _save_review(workspace_id, campaign_id, "google_review", body.data, db, current_user, "Google review saved")


@router.post("/{workspace_id}/campaigns/{campaign_id}/optimization")
def save_optimization(workspace_id: int, campaign_id: int, body: schemas.OptimizationBody,
                      db: Session = Depends(database.get_db),
                      current_user: models.User = Depends(auth.get_current_user)):
    """Auto-kill / CPA / frequency / creative-rotation / refresh-interval. Read-only once published."""
    _require_workspace(workspace_id, db, current_user)
    camp = _get_campaign_or_404(workspace_id, campaign_id, db)
    if _is_published(camp):
        raise HTTPException(status_code=409, detail="Optimization rules are locked after publishing.")
    m = dict(camp.metrics or {})
    m["optimization"] = body.data
    m = _append_activity(m, "Optimization rules updated")
    camp.metrics = m
    db.commit()
    return {"status": "success", "optimization": body.data}


def _clone_campaign(src, *, version: int, version_group: str, status: str = "PENDING_REVIEW"):
    """A fresh Campaign row copying the source's strategy/reviews/rules but clearing published
    state — used by create-version and duplicate."""
    import copy
    m = copy.deepcopy(src.metrics or {})
    for k in ("published_at", "published_mode", "published_modes", "published_platforms",
              "campaign_ids", "campaign_urls", "meta_objects", "google_objects",
              "meta_setup", "google_setup", "analytics"):
        m.pop(k, None)
    m["activity"] = []
    return models.Campaign(
        workspace_id=src.workspace_id, platform=src.platform, name=src.name,
        objective=src.objective, budget=src.budget, daily_budget=src.daily_budget,
        status=status, roas=0.0, metrics=m, version=version, version_group=version_group,
    )


@router.post("/{workspace_id}/campaigns/{campaign_id}/create-version")
def create_version(workspace_id: int, campaign_id: int, db: Session = Depends(database.get_db),
                   current_user: models.User = Depends(auth.get_current_user)):
    """Duplicate a published campaign into the next version (V2, V3…) as an editable APPROVED
    draft, keeping the previous version read-only. Same version_group ties them together."""
    _require_workspace(workspace_id, db, current_user)
    camp = _get_campaign_or_404(workspace_id, campaign_id, db)
    vg = camp.version_group or f"vg-{workspace_id}-{camp.id}"
    if not camp.version_group:
        camp.version_group = vg
    latest = (db.query(models.Campaign)
              .filter(models.Campaign.version_group == vg)
              .order_by(models.Campaign.version.desc()).first())
    next_version = (latest.version if latest else camp.version or 1) + 1
    # New version starts APPROVED so its Select Platforms / reviews are immediately editable
    # (the strategy is inherited and already approved).
    new = _clone_campaign(camp, version=next_version, version_group=vg, status="APPROVED")
    new.metrics = _append_activity(new.metrics, f"Version {next_version} created from v{camp.version}")
    db.add(new); db.commit(); db.refresh(new)
    return {"status": "success", "campaign_id": new.id, "version": new.version, "version_group": vg}


@router.post("/{workspace_id}/campaigns/{campaign_id}/duplicate")
def duplicate_campaign(workspace_id: int, campaign_id: int, db: Session = Depends(database.get_db),
                       current_user: models.User = Depends(auth.get_current_user)):
    """Copy a campaign into a brand-new campaign (its own version_group, Version 1, editable draft)."""
    _require_workspace(workspace_id, db, current_user)
    camp = _get_campaign_or_404(workspace_id, campaign_id, db)
    new = _clone_campaign(camp, version=1, version_group=None, status="APPROVED")
    new.name = f"{camp.name} (copy)" if camp.name else "Campaign (copy)"
    db.add(new); db.commit(); db.refresh(new)
    new.version_group = f"vg-{workspace_id}-{new.id}"
    new.metrics = _append_activity(new.metrics or {}, "Duplicated into a new campaign")
    db.commit()
    return {"status": "success", "campaign_id": new.id, "version": 1}


def _real_platform_ids(m: dict, camp) -> dict:
    """The platform campaign ids this campaign genuinely has, MOCK placeholders excluded.

    A demo publish wrote ids like MOCK-META-498669468017 into the same field a real publish
    uses. They are not campaign ids — no API will ever answer for one — so they are filtered
    out here rather than being sent to Meta and coming back as a confusing error.
    """
    ids = {}
    for p, raw in (m.get("campaign_ids") or {}).items():
        s = str(raw or "")
        if s and not s.upper().startswith("MOCK-"):
            ids[p] = s
    if not ids.get("meta") and camp.meta_campaign_id:
        ids["meta"] = str(camp.meta_campaign_id)
    return ids


@router.get("/{workspace_id}/campaigns/{campaign_id}/analytics")
async def campaign_analytics(workspace_id: int, campaign_id: int, date_preset: str = "last_7d",
                             db: Session = Depends(database.get_db),
                             current_user: models.User = Depends(auth.get_current_user)):
    """What this campaign actually did, from Meta's and Google's own reporting.

    Every number here used to be invented. The endpoint seeded random.Random(campaign_id *
    7919 + 13) and generated spend, impressions, reach, clicks, CTR, conversions, CPA, ROAS,
    revenue, the per-platform split, the "top keywords" and the "AI recommendations" from it —
    stable across reloads, which made them look like readings rather than dice. The modal did
    carry a DEMO pill, but a user comparing those figures against Ads Manager was comparing
    against nothing at all.

    Now: totals come from meta_ads.fetch_insights / google_ads.fetch_insights for the real
    campaign ids this campaign was published under, recommendations from
    campaign_optimizer.analyze (the same engine behind the optimisation feed, so the two can
    never disagree), and keywords from Google's keyword_view. Nothing is synthesised to fill a
    gap: a campaign that never ran for real, or that ran but has no delivery yet, comes back
    with has_data=false and a reason the UI states plainly.
    """
    _require_workspace(workspace_id, db, current_user)
    camp = _get_campaign_or_404(workspace_id, campaign_id, db)
    m = dict(camp.metrics or {})
    budget = float(camp.budget or m.get("total_budget") or 0)
    ids = _real_platform_ids(m, camp)

    base = {
        "campaign_id": campaign_id, "name": camp.name, "version": camp.version,
        "status": camp.status, "published": _is_published(camp),
        "demo": False, "budget": budget, "date_preset": date_preset,
        "platforms": sorted(ids.keys()),
        "platform_campaign_ids": ids,
    }
    if not ids:
        why = ("This campaign has been published in demo mode only, so no real ad account ever "
               "ran it. Connect Meta or Google Ads and publish for real to see performance here."
               if _is_published(camp) else
               "This campaign has not been published to an ad account yet, so there is nothing "
               "to report on.")
        return {**base, "has_data": False, "reason": why, "totals": None,
                "meta_performance": None, "google_performance": None,
                "top_keywords": [], "recommendations": [], "errors": []}

    errors: list = []
    meta_row: dict = {}
    google_row: dict = {}
    top_keywords: list = []

    if ids.get("meta"):
        conn = (db.query(models.MetaAdsConnection)
                  .filter(models.MetaAdsConnection.workspace_id == workspace_id).first())
        if not conn or not conn.access_token:
            errors.append("Meta is no longer connected, so its numbers are missing.")
        elif getattr(conn, "auth_error", None):
            errors.append(f"Meta: {conn.auth_error}")
        else:
            try:
                insights = await meta.fetch_insights(conn, date_preset=date_preset)
                meta_row = insights.get(ids["meta"]) or {}
            except Exception as e:
                errors.append(f"Meta insights unavailable: {e}")

    if ids.get("google"):
        conn = (db.query(models.GoogleAdsConnection)
                  .filter(models.GoogleAdsConnection.workspace_id == workspace_id).first())
        if not conn or not conn.refresh_token:
            errors.append("Google Ads is no longer connected, so its numbers are missing.")
        elif getattr(conn, "auth_error", None):
            errors.append(f"Google Ads: {conn.auth_error}")
        else:
            gr = "LAST_30_DAYS" if "30" in date_preset else "LAST_7_DAYS"
            try:
                insights = await gads.fetch_insights(conn, date_range=gr)
                google_row = insights.get(ids["google"]) or {}
            except Exception as e:
                errors.append(f"Google Ads insights unavailable: {e}")
            try:
                top_keywords = await gads.fetch_keyword_performance(conn, ids["google"], date_range=gr)
            except Exception as e:
                # A missing keyword leaderboard must not cost the user their spend figures.
                errors.append(f"Google keyword report unavailable: {e}")

    if not meta_row and not google_row:
        why = (" ".join(errors) if errors else
               "Neither platform has reported any delivery for this campaign yet. Campaigns are "
               "created paused, so this stays empty until it is switched on and starts spending.")
        return {**base, "has_data": False, "reason": why, "totals": None,
                "meta_performance": None, "google_performance": None,
                "top_keywords": top_keywords, "recommendations": [], "errors": errors}

    # ── totals, added up from whichever platforms reported ────────────────────────────────
    # Meta calls its conversions "purchases" and reports cost as `spend`; Google calls them
    # "conversions" and `cost`. Summing them is only honest because both are counting the same
    # thing for the same campaign over the same window.
    m_spend = float(meta_row.get("spend", 0) or 0)
    g_spend = float(google_row.get("cost", 0) or 0)
    spend = round(m_spend + g_spend, 2)
    impressions = int(meta_row.get("impressions", 0) or 0) + int(google_row.get("impressions", 0) or 0)
    clicks = int(meta_row.get("clicks", 0) or 0) + int(google_row.get("clicks", 0) or 0)
    # Reach is a Meta metric with no Google equivalent — left as Meta's alone rather than
    # presented as a cross-platform figure it is not.
    reach = int(meta_row.get("reach", 0) or 0)
    conversions = round(float(meta_row.get("purchases", 0) or 0)
                        + float(google_row.get("conversions", 0) or 0), 2)
    # Recomputed from the totals rather than averaging the platforms' own rates, which would
    # weight a 10-impression campaign the same as a 10,000-impression one.
    ctr = round(clicks / impressions * 100, 2) if impressions else 0.0
    cpa = round(spend / conversions, 2) if conversions else 0.0
    revenue = round(float(meta_row.get("roas", 0) or 0) * m_spend
                    + float(google_row.get("roas", 0) or 0) * g_spend, 2)
    roas = round(revenue / spend, 2) if spend else 0.0

    # ── recommendations: the optimisation engine, on this campaign's real numbers ──────────
    # Meta only, deliberately. campaign_optimizer reads Meta's metric vocabulary — `purchases`,
    # `frequency`, `roas` as Meta defines it — and Google's rows use neither the same names nor
    # the same meanings. Passing a Google row through it would produce confident advice derived
    # from fields that are absent, which is worse than the panel saying nothing about Google.
    recommendations = []
    if meta_row:
        try:
            from core.campaign_optimizer import analyze
            rules = m.get("optimization") or {}
            out = analyze({ids["meta"]: meta_row},
                          current_budgets={ids["meta"]: float(camp.daily_budget)} if camp.daily_budget else None,
                          per_campaign={ids["meta"]: rules})
            # Flattened to the {action, why, severity} the modal renders. `title` is the
            # instruction and `detail` the reasoning, which is the same split the old invented
            # recommendations used — so the panel needs no new shape.
            recommendations = [{"action": r.get("title"), "why": r.get("detail"),
                                "severity": r.get("severity"), "signal": r.get("signal"),
                                "evidence": r.get("evidence"), "expected": r.get("expected")}
                               for r in out.get("recommendations", [])]
        except Exception as e:
            errors.append(f"Could not compute recommendations: {e}")

    return {
        **base,
        "has_data": True,
        "reason": None,
        "errors": errors,
        "totals": {"impressions": impressions, "reach": reach, "clicks": clicks, "ctr": ctr,
                   "conversions": conversions, "cpa": cpa, "spend": spend, "roas": roas,
                   "revenue": revenue},
        "meta_performance": ({"spend": round(m_spend, 2),
                              "conversions": float(meta_row.get("purchases", 0) or 0),
                              "roas": float(meta_row.get("roas", 0) or 0),
                              "impressions": int(meta_row.get("impressions", 0) or 0),
                              "clicks": int(meta_row.get("clicks", 0) or 0),
                              "ctr": float(meta_row.get("ctr", 0) or 0),
                              "frequency": float(meta_row.get("frequency", 0) or 0)}
                             if meta_row else None),
        "google_performance": ({"spend": round(g_spend, 2),
                                "conversions": float(google_row.get("conversions", 0) or 0),
                                "roas": float(google_row.get("roas", 0) or 0),
                                "impressions": int(google_row.get("impressions", 0) or 0),
                                "clicks": int(google_row.get("clicks", 0) or 0),
                                "ctr": float(google_row.get("ctr", 0) or 0)}
                               if google_row else None),
        "top_keywords": top_keywords,
        "recommendations": recommendations,
        "best_creative": ({"image_url": m.get("image_url"), "label": "Creative in this campaign"}
                          if m.get("image_url") else None),
    }


@router.post("/{workspace_id}/campaigns/{campaign_id}/toggle")
def toggle_campaign(workspace_id: int, campaign_id: int, db: Session = Depends(database.get_db), current_user: models.User = Depends(auth.get_current_user)):
    ws = db.query(models.Workspace).filter(models.Workspace.id == workspace_id, tenancy.visible_workspace(current_user)).first()
    if not ws:
        raise HTTPException(status_code=403, detail="Workspace access denied")
    camp = db.query(models.Campaign).filter(models.Campaign.id == campaign_id, models.Campaign.workspace_id == workspace_id).first()
    if not camp:
        raise HTTPException(status_code=404, detail="Campaign not found")
    camp.status = "paused" if camp.status == "active" else "active"
    db.commit()
    return {"status": "success", "new_status": camp.status}

# Creative Assets
# ---------------------------------------------------------------------------------------
# Generated ad images are stored in ad_assets.image_url. Providers that answer with bytes
# (Hugging Face, any OpenAI-compatible b64_json response) get encoded as a data: URI and
# saved verbatim, so a single row can hold well over a megabyte of base64. Returning those
# inline made GET /creatives a multi-megabyte response that the dashboard re-downloaded on
# every load and the browser could never cache.
#
# The list endpoint now hands back a URL pointing at the image instead. <img src> cannot
# carry the Authorization header the rest of the API uses, so the URL is signed: the (already
# authenticated) list call mints an HMAC over workspace, asset and a digest of the bytes.
# That keeps sequential asset ids from being enumerable, and the digest makes the URL change
# whenever the image does, so caching it forever is safe.
_IMAGE_URL_TTL = "public, max-age=31536000, immutable"


def _image_digest(data_uri: str) -> str:
    """md5 of the stored text. Not a security property - the HMAC below is - but md5 is what
    Postgres can compute in-database, which lets the list query hash the image without
    selecting it."""
    import hashlib
    return hashlib.md5(data_uri.encode()).hexdigest()


def _sign_image(workspace_id: int, asset_id: int, digest: str) -> str:
    import hmac, hashlib
    return hmac.new(auth.SECRET_KEY.encode(), f"{workspace_id}:{asset_id}:{digest}".encode(),
                    hashlib.sha256).hexdigest()[:32]


def _signed_image_url(workspace_id: int, asset_id: int, digest: str) -> str:
    sig = _sign_image(workspace_id, asset_id, digest)
    return f"/api/workspaces/{workspace_id}/creatives/{asset_id}/image?v={digest}&k={sig}"


def _public_image_url(asset) -> Optional[str]:
    """A data: URI becomes a signed URL; anything already a plain URL is passed through.
    For a single already-loaded asset (save/detail responses); the list endpoint uses the
    column-level query below so the blob never leaves the database."""
    url = asset.image_url or ""
    if not url.startswith("data:"):
        return asset.image_url
    return _signed_image_url(asset.workspace_id, asset.id, _image_digest(url))


from pydantic import BaseModel as _CompetitorBase


class CompetitorBody(_CompetitorBase):
    competitor: str


def _competitor_json(r) -> dict:
    return {
        "id": r.id,
        "competitor": r.competitor,
        "site_url": r.site_url,
        "positioning": r.positioning or "",
        "audience": r.audience or "",
        "tone": r.tone or "",
        "offers": r.offers or [],
        "hooks": r.hooks or [],
        "ctas": r.ctas or [],
        "notes": r.notes or "",
        "sources": r.sources or [],
        "researched_at": (r.updated_at or r.created_at).isoformat() if (r.updated_at or r.created_at) else None,
    }


@router.get("/{workspace_id}/competitors")
def list_competitors(workspace_id: int, db: Session = Depends(database.get_db),
                     current_user: models.User = Depends(auth.get_current_user)):
    """Every competitor researched for this workspace, newest first."""
    _require_workspace(workspace_id, db, current_user)
    rows = (db.query(models.CompetitorReport)
              .filter(models.CompetitorReport.workspace_id == workspace_id)
              .order_by(models.CompetitorReport.updated_at.desc())
              .all())
    return [_competitor_json(r) for r in rows]


@router.post("/{workspace_id}/competitors/analyze")
async def analyze_competitor_route(workspace_id: int, body: CompetitorBody,
                                   db: Session = Depends(database.get_db),
                                   current_user: models.User = Depends(auth.get_current_user)):
    """Live competitor research from public sources - the competitor's own site plus search.

    Deliberately NOT an ad library: Meta's Ad Library API only returns political and
    social-issue ads outside the EU and Google has no Transparency Center API, so there is no
    lawful feed of a rival's commercial creatives to read. This reports what the public web
    actually shows, and returns its sources so every claim can be checked.
    """
    _require_workspace(workspace_id, db, current_user)
    name = (body.competitor or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="Enter a competitor name or website.")

    from core.competitors import analyze_competitor
    try:
        data = await analyze_competitor(name)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Competitor research failed: {e}")

    # Re-researching a competitor updates its report rather than adding a second one, so the
    # list stays one row per rival however often it is refreshed.
    from sqlalchemy import func as _func
    from datetime import datetime as _datetime
    row = (db.query(models.CompetitorReport)
             .filter(models.CompetitorReport.workspace_id == workspace_id,
                     _func.lower(models.CompetitorReport.competitor) == name.lower())
             .first())
    if not row:
        row = models.CompetitorReport(workspace_id=workspace_id, competitor=name)
        db.add(row)

    row.site_url = data.get("site_url")
    row.positioning = data.get("positioning") or ""
    row.audience = data.get("audience") or ""
    row.tone = data.get("tone") or ""
    row.offers = data.get("offers") or []
    row.hooks = data.get("hooks") or []
    row.ctas = data.get("ctas") or []
    row.notes = data.get("notes") or ""
    row.sources = data.get("sources") or []
    row.updated_at = _datetime.utcnow()
    db.commit()
    db.refresh(row)
    return _competitor_json(row)


@router.delete("/{workspace_id}/competitors/{report_id}")
def delete_competitor(workspace_id: int, report_id: int, db: Session = Depends(database.get_db),
                      current_user: models.User = Depends(auth.get_current_user)):
    _require_workspace(workspace_id, db, current_user)
    row = (db.query(models.CompetitorReport)
             .filter(models.CompetitorReport.id == report_id,
                     models.CompetitorReport.workspace_id == workspace_id)
             .first())
    if not row:
        raise HTTPException(status_code=404, detail="Competitor report not found")
    db.delete(row)
    db.commit()
    return {"status": "deleted"}


@router.get("/{workspace_id}/creatives/{asset_id}/image")
def get_creative_image(workspace_id: int, asset_id: int, v: str, k: str,
                       db: Session = Depends(database.get_db)):
    """Serve one generated image's bytes. Authorised by the signature in the query string
    rather than a bearer token, because this URL is loaded by <img src>."""
    import base64, hmac as _hmac
    from fastapi import Response

    asset = db.query(models.AdAsset).filter(models.AdAsset.id == asset_id,
                                            models.AdAsset.workspace_id == workspace_id).first()
    if not asset or not (asset.image_url or "").startswith("data:"):
        raise HTTPException(status_code=404, detail="No stored image for this asset")

    digest = _image_digest(asset.image_url)
    # compare_digest on both halves: `v` must match the current bytes (so a stale URL for a
    # replaced image 404s instead of serving the wrong picture) and `k` must be our signature.
    if not (_hmac.compare_digest(v, digest)
            and _hmac.compare_digest(k, _sign_image(workspace_id, asset_id, digest))):
        raise HTTPException(status_code=404, detail="No stored image for this asset")

    header, _, payload = asset.image_url.partition(",")
    media_type = header[5:].split(";")[0] or "image/png"   # strip the leading "data:"
    try:
        content = base64.b64decode(payload)
    except Exception:
        raise HTTPException(status_code=500, detail="Stored image is not valid base64")
    return Response(content=content, media_type=media_type,
                    headers={"Cache-Control": _IMAGE_URL_TTL})


@router.get("/{workspace_id}/creatives", response_model=List[schemas.AdAssetResponse])
def get_creatives(workspace_id: int, db: Session = Depends(database.get_db), current_user: models.User = Depends(auth.get_current_user)):
    ws = db.query(models.Workspace).filter(models.Workspace.id == workspace_id, tenancy.visible_workspace(current_user)).first()
    if not ws:
        raise HTTPException(status_code=403, detail="Workspace access denied")
    # Deliberately column-level rather than db.query(AdAsset): selecting the whole row pulls
    # every base64 image_url out of the database, which for this table is ~9MB of traffic per
    # call even though none of it reaches the response. Postgres hashes the blob in place and
    # only the hash comes back.
    from sqlalchemy import case, func
    is_data = models.AdAsset.image_url.like("data:%")
    rows = (
        db.query(
            models.AdAsset.id,
            models.AdAsset.headline,
            models.AdAsset.body_text,
            models.AdAsset.cta,
            models.AdAsset.type,
            models.AdAsset.video_url,
            models.AdAsset.status,
            case((is_data, None), else_=models.AdAsset.image_url).label("plain_url"),
            case((is_data, func.md5(models.AdAsset.image_url)), else_=None).label("digest"),
        )
        .filter(models.AdAsset.workspace_id == workspace_id)
        .order_by(models.AdAsset.id.desc())
        .all()
    )

    return [
        schemas.AdAssetResponse(
            id=r.id,
            headline=r.headline,
            body_text=r.body_text,
            cta=r.cta,
            type=r.type,
            video_url=_playable_video_url(r.video_url),
            status=r.status,
            image_url=(_signed_image_url(workspace_id, r.id, r.digest) if r.digest else r.plain_url),
        )
        for r in rows
    ]

_VIDEO_URL_PREFIX = "/api/generated/videos/"


def _playable_video_url(url):
    """Blank a video_url whose file is no longer on disk.

    These URLs are served by StaticFiles from VIDEO_DIR, so the row and the file can
    part company: an ephemeral disk on redeploy, a cleanup, or a restore from a dump
    leaves the row pointing at nothing. The frontend then renders a <video> that can
    never play, which reads as a broken product rather than as a missing file.
    Measured against production: 31 rows pointed at videos, and 9 of those files
    existed.

    Reporting None instead lets the UI fall back to the still image, which is the
    honest answer. A URL that is not ours (a provider's CDN) is returned untouched -
    this cannot verify what it does not serve.
    """
    if not url or not url.startswith(_VIDEO_URL_PREFIX):
        return url
    from core.providers.kenburns_video import VIDEO_DIR
    rel = url[len(_VIDEO_URL_PREFIX):].split("?")[0].split("#")[0]
    try:
        root = VIDEO_DIR.resolve()
        target = (root / rel).resolve()
        # These values come from our own rows, but resolve() then a containment check
        # costs nothing and means a malformed one can never stat a path outside the
        # media directory.
        if root != target and root not in target.parents:
            return None
        return url if target.is_file() else None
    except (OSError, ValueError):
        return None


@router.post("/{workspace_id}/creatives/save", response_model=schemas.AdAssetResponse)
def save_creative(workspace_id: int, asset: schemas.AdAssetCreate, db: Session = Depends(database.get_db), current_user: models.User = Depends(auth.get_current_user)):
    ws = db.query(models.Workspace).filter(models.Workspace.id == workspace_id, tenancy.visible_workspace(current_user)).first()
    if not ws:
        raise HTTPException(status_code=403, detail="Workspace access denied")
    
    new_asset = models.AdAsset(
        workspace_id=workspace_id,
        headline=asset.headline,
        body_text=asset.body_text,
        cta=asset.cta,
        type=asset.type,
        image_url=asset.image_url,
        video_url=_playable_video_url(asset.video_url),
        destination_url=asset.destination_url,
        # Was hardcoded "approved", so a design saved from the Studio as a *draft* came back
        # as an approved library asset. Constrained to the states the review flow knows.
        status=(asset.status if asset.status in ("approved", "pending_review", "rejected")
                else "approved"),
    )
    db.add(new_asset)
    db.commit()
    db.refresh(new_asset)
    return new_asset

# Reference images for the Creative Studio. Stored per workspace under the same
# generated_media tree the rendered videos use, and served by the mount in main.py.
_UPLOAD_MAX_BYTES = 10 * 1024 * 1024
# Extension -> the magic bytes that must actually be present. Trusting the extension (or the
# client-supplied content-type) alone lets "logo.png" contain anything at all.
_UPLOAD_SIGNATURES = {
    ".png":  [b"\x89PNG\r\n\x1a\n"],
    ".jpg":  [b"\xff\xd8\xff"],
    ".jpeg": [b"\xff\xd8\xff"],
    ".webp": [b"RIFF"],
    ".gif":  [b"GIF87a", b"GIF89a"],
}


@router.post("/{workspace_id}/upload")
async def upload_asset(workspace_id: int, file: UploadFile = File(...), db: Session = Depends(database.get_db), current_user: models.User = Depends(auth.get_current_user)):
    """Store a reference image and return a URL the generation pipeline can actually read.

    The previous version wrote the client-supplied filename straight into an `uploads/`
    directory that was never mounted, so the returned URL always 404'd, two users uploading
    "logo.png" overwrote each other, and a crafted name could escape the directory. It also
    accepted any file of any size with no validation.
    """
    ws = db.query(models.Workspace).filter(models.Workspace.id == workspace_id, tenancy.visible_workspace(current_user)).first()
    if not ws:
        raise HTTPException(status_code=403, detail="Workspace access denied")

    import uuid as _uuid
    from pathlib import Path as _Path

    ext = _Path(file.filename or "").suffix.lower()
    if ext not in _UPLOAD_SIGNATURES:
        raise HTTPException(status_code=400, detail=(
            f"Unsupported file type '{ext or 'unknown'}'. Allowed: "
            f"{', '.join(sorted(_UPLOAD_SIGNATURES))}."))

    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="The uploaded file is empty.")
    if len(content) > _UPLOAD_MAX_BYTES:
        raise HTTPException(status_code=413, detail=(
            f"File is {len(content) // 1024 // 1024}MB; the limit is "
            f"{_UPLOAD_MAX_BYTES // 1024 // 1024}MB."))
    if not any(content.startswith(sig) for sig in _UPLOAD_SIGNATURES[ext]):
        raise HTTPException(status_code=400, detail=(
            f"That file is not a valid {ext.lstrip('.').upper()} image — its contents do not "
            "match its extension."))

    # UUID name: no collisions between workspaces, and nothing user-controlled ends up in a
    # filesystem path. Scoped per workspace so assets stay separable.
    from core.providers.kenburns_video import MEDIA_ROOT
    upload_dir = MEDIA_ROOT / "uploads" / str(workspace_id)
    upload_dir.mkdir(parents=True, exist_ok=True)
    stored_name = f"{_uuid.uuid4().hex}{ext}"
    (upload_dir / stored_name).write_bytes(content)

    return {"status": "success",
            "url": f"/api/generated/uploads/{workspace_id}/{stored_name}",
            "filename": file.filename, "size": len(content)}

class CreativeReview(_CompetitorBase):
    """approve | reject | reset — plus optional copy edits applied at the same time."""
    action: str
    headline: Optional[str] = None
    body_text: Optional[str] = None
    cta: Optional[str] = None


@router.post("/{workspace_id}/creatives/{asset_id}/review", response_model=schemas.AdAssetResponse)
def review_creative(workspace_id: int, asset_id: int, req: CreativeReview,
                    db: Session = Depends(database.get_db),
                    current_user: models.User = Depends(auth.get_current_user)):
    """Human review of a generated creative: approve it into the Ad Library, or reject it.

    Nothing could do this before. `AdAsset.status` was written only by /creatives/save at
    insert time, so the ONLY way a creative reached the Ad Library was the Studio editor's
    "Save to Ad Library" - a generated ad sitting in Recent Projects could never be approved,
    however many times the button was pressed. The Ad Library filters on status == approved
    and celery_app.py schedules on it too, so this is the write that both were waiting for.

    Copy edits ride along because approving is exactly when a reviewer fixes a headline, and
    a separate PATCH would let the edit and the approval disagree.
    """
    _require_workspace(workspace_id, db, current_user)
    asset = (db.query(models.AdAsset)
               .filter(models.AdAsset.id == asset_id,
                       models.AdAsset.workspace_id == workspace_id).first())
    if not asset:
        # 404 rather than 403 for another workspace's asset, so the endpoint does not
        # confirm that an id exists elsewhere - same rule as /creative/jobs.
        raise HTTPException(status_code=404, detail="Creative not found")

    mapping = {"approve": "approved", "reject": "rejected", "reset": "pending_review"}
    action = (req.action or "").lower()
    if action not in mapping:
        raise HTTPException(status_code=400,
                            detail="action must be approve, reject or reset")

    if req.headline is not None and req.headline.strip():
        asset.headline = req.headline.strip()[:255]
    if req.body_text is not None:
        asset.body_text = req.body_text
    if req.cta is not None:
        asset.cta = req.cta

    asset.status = mapping[action]
    db.commit()
    db.refresh(asset)
    return asset


@router.delete("/{workspace_id}/creatives/{asset_id}")
def delete_creative(workspace_id: int, asset_id: int, db: Session = Depends(database.get_db), current_user: models.User = Depends(auth.get_current_user)):
    ws = db.query(models.Workspace).filter(models.Workspace.id == workspace_id, tenancy.visible_workspace(current_user)).first()
    if not ws:
        raise HTTPException(status_code=403, detail="Workspace access denied")
        
    asset = db.query(models.AdAsset).filter(models.AdAsset.id == asset_id, models.AdAsset.workspace_id == workspace_id).first()
    if not asset:
        raise HTTPException(status_code=404, detail="Ad asset not found")
        
    db.delete(asset)
    db.commit()
    return {"status": "success", "message": "Ad deleted from library"}


# SEO audits
@router.get("/{workspace_id}/seo", response_model=List[schemas.SEOAuditResponse])
def get_seo_audits(workspace_id: int, db: Session = Depends(database.get_db), current_user: models.User = Depends(auth.get_current_user)):
    ws = db.query(models.Workspace).filter(models.Workspace.id == workspace_id, tenancy.visible_workspace(current_user)).first()
    if not ws:
        raise HTTPException(status_code=403, detail="Workspace access denied")
    audits = db.query(models.SEOAudit).filter(models.SEOAudit.workspace_id == workspace_id).all()
    return audits


@router.get("/{workspace_id}/seo/latest-audit")
def latest_audit(workspace_id: int, db: Session = Depends(database.get_db),
                 current_user: models.User = Depends(auth.get_current_user)):
    """Read-only: the most recent run's structured audit (SEO/GEO scores, category
    breakdown, top issues) for the dashboard. Nothing is computed here — it just returns
    what the pipeline already produced."""
    _require_workspace(workspace_id, db, current_user)
    rows = (db.query(models.SEOAudit)
              .filter(models.SEOAudit.workspace_id == workspace_id)
              .order_by(models.SEOAudit.created_at.desc()).all())

    # SEO and GEO are stored as SEPARATE audit rows, each carrying only its own section
    # ("audit": {"seo": ...} or {"geo": ...}). This used to return the single newest row
    # with an audit on it, so whichever pipeline ran last was shown and the other was
    # invisible - a workspace that had run both saw only one, which is what "the audit
    # results are not coming as expected" looks like from the dashboard.
    #
    # Both are now merged into one response, each from its own most recent run, so the two
    # halves can be months apart and still both appear (with their own timestamps).
    def _newest(pipeline: str):
        for r in rows:
            kd = r.keywords_data or {}
            audit = kd.get("audit") or {}
            if kd.get("pipeline", "SEO") == pipeline and audit.get(pipeline.lower()):
                return r
        return None

    seo_row, geo_row = _newest("SEO"), _newest("GEO")
    if not seo_row and not geo_row:
        return {"has_audit": False, "target_url": None, "created_at": None, "audit": None}

    newest = max([r for r in (seo_row, geo_row) if r],
                 key=lambda r: r.created_at or datetime.datetime.min)
    merged = {}
    for row, key in ((seo_row, "seo"), (geo_row, "geo")):
        if not row:
            continue
        audit = (row.keywords_data or {}).get("audit") or {}
        if audit.get(key):
            merged[key] = audit[key]
        # Shared, non-pipeline-specific sections come from whichever row is newer.
        for shared in ("target_url", "priority_issues", "top_5_issues", "real_keywords"):
            if row is newest and audit.get(shared) is not None:
                merged[shared] = audit[shared]

    kd_newest = newest.keywords_data or {}
    return {
        "has_audit": True,
        "target_url": kd_newest.get("target_url"),
        "created_at": newest.created_at.isoformat() if newest.created_at else None,
        # Per-pipeline timestamps, because the two halves are independent runs and a stale
        # GEO score beside a fresh SEO one should be legible as stale.
        "seo_run_at": seo_row.created_at.isoformat() if seo_row and seo_row.created_at else None,
        "geo_run_at": geo_row.created_at.isoformat() if geo_row and geo_row.created_at else None,
        "audit": merged or None,
    }


@router.get("/{workspace_id}/seo/comparison")
def seo_comparison(workspace_id: int, pipeline: str = "SEO",
                   db: Session = Depends(database.get_db),
                   current_user: models.User = Depends(auth.get_current_user)):
    """Month-over-month comparison: deltas between the two most recent stored runs
    (SEO on-page metrics, or GEO AI-visibility). This is what powers the monthly report."""
    _require_workspace(workspace_id, db, current_user)
    audits = (db.query(models.SEOAudit)
                .filter(models.SEOAudit.workspace_id == workspace_id)
                .order_by(models.SEOAudit.created_at.desc()).all())
    runs = [a for a in audits if (a.keywords_data or {}).get("pipeline", "SEO") == pipeline]

    if not runs:
        return {"pipeline": pipeline, "runs_available": 0,
                "message": "No runs recorded yet — run the pipeline to start tracking."}

    current = runs[0]
    previous = runs[1] if len(runs) > 1 else None
    cur_m = (current.keywords_data or {}).get("metrics", {}) or {}
    prev_m = ((previous.keywords_data or {}).get("metrics", {}) or {}) if previous else {}

    # (metric key, human label, which direction is an improvement)
    fields = [
        ("word_count", "Word count", "higher"),
        ("images_missing_alt", "Images missing alt-text", "lower"),
        ("internal_links", "Internal links", "higher"),
        ("external_links", "External links", "higher"),
        ("h1_count", "H1 tags", "neutral"),
        ("thin_content", "Thin content", "flag"),
    ]
    changes = []
    for key, label, better in fields:
        cv = cur_m.get(key)
        if cv is None:
            continue
        pv = prev_m.get(key) if previous else None
        entry = {"metric": label, "current": cv, "previous": pv, "better_when": better}
        if isinstance(cv, (int, float)) and isinstance(pv, (int, float)) and not isinstance(cv, bool):
            delta = cv - pv
            entry["delta"] = delta
            improved = (delta > 0 and better == "higher") or (delta < 0 and better == "lower")
            worsened = (delta > 0 and better == "lower") or (delta < 0 and better == "higher")
            entry["direction"] = "improved" if improved else ("worsened" if worsened else "same")
        changes.append(entry)

    ai_visibility = None
    if pipeline == "GEO":
        ai_visibility = {
            "current_recognised": cur_m.get("brand_recognised"),
            "previous_recognised": prev_m.get("brand_recognised") if previous else None,
            "current_recall": cur_m.get("llm_recall"),
        }

    return {
        "pipeline": pipeline,
        "target_url": (current.keywords_data or {}).get("target_url"),
        "runs_available": len(runs),
        # Some early runs were recorded in demo mode. Pass the flag through so the UI can mark
        # them: a demo score sitting unlabelled next to real crawls reads as a real result.
        "current_run": {"date": current.created_at, "score": current.score,
                        "demo": bool((current.keywords_data or {}).get("demo"))},
        "previous_run": ({"date": previous.created_at, "score": previous.score,
                          "demo": bool((previous.keywords_data or {}).get("demo"))}
                         if previous else None),
        "changes": changes,
        "ai_visibility": ai_visibility,
        "note": None if previous else "Only one run so far — the comparison fills in on the next run.",
    }


# ---------------------------------------------------------------- unified audit report
# SEO and GEO stay two independent pipelines (separate trigger buttons, separate single-
# flight state, separate scoring) — but they render into ONE combined report: this is the
# read model that report reads. Never create a second report container on the frontend;
# these endpoints all feed the same existing modal.

from agents.seo_geo import SEO_STAGES, GEO_STAGES  # noqa: E402
import datetime as _dt
from pydantic import BaseModel as _BaseModel


@router.get("/{workspace_id}/seo/run-status")
def seo_run_status(workspace_id: int, pipeline: str = "SEO", db: Session = Depends(database.get_db),
                   current_user: models.User = Depends(auth.get_current_user)):
    """Live state of one pipeline's current run: idle / queued / running / completed /
    failed / cancelled, plus its stage checklist. Backed by the AgentTask row (updated as
    each real graph node completes) — not a fabricated timer."""
    _require_workspace(workspace_id, db, current_user)
    if pipeline not in ("SEO", "GEO"):
        raise HTTPException(status_code=400, detail="pipeline must be SEO or GEO")
    from core.agent_status import get_agent_task, is_running, reconcile_stale_running
    reconcile_stale_running(workspace_id, pipeline)
    task = get_agent_task(workspace_id, pipeline)
    stages = SEO_STAGES if pipeline == "SEO" else GEO_STAGES

    if not task:
        return {"status": "idle", "stages": stages, "stages_done": [], "current_stage": None,
                "started_at": None, "target_url": None, "running": False}

    logs = task.get("logs") or {}
    raw_status = task.get("status") or "idle"
    running = raw_status == "RUNNING" and is_running(workspace_id, pipeline)
    status_map = {"RUNNING": "running" if running else "failed", "COMPLETED": "completed",
                 "FAILED": "failed", "CANCELLED": "cancelled"}
    return {
        "status": status_map.get(raw_status, "idle"),
        "running": running,
        "stages": stages,
        "stages_done": logs.get("stages_done") or [],
        "current_stage": logs.get("current_stage"),
        "started_at": logs.get("started_at"),
        "target_url": logs.get("target_url"),
        "summary": logs.get("summary"),
    }


class PreflightBody(_BaseModel):
    target_url: str


@router.post("/{workspace_id}/seo/preflight")
async def seo_preflight(workspace_id: int, body: PreflightBody,
                        db: Session = Depends(database.get_db),
                        current_user: models.User = Depends(auth.get_current_user)):
    """Cheap reachability + gate check BEFORE spending a crawl.

    Without this the only feedback loop was: run the pipeline, wait ~40s for Firecrawl and
    the LLM, then discover the URL served a login page or a host 404. Those pages answer
    HTTP 200 and score like any other page, so the user got a plausible-looking audit of
    something that was not their site. One HTTP request up front turns that into an
    immediate, specific message.

    Deliberately advisory: it returns a verdict, it does not start or block anything. The
    caller decides, so a slow-but-valid site is never made unauditable by this check.
    """
    _require_workspace(workspace_id, db, current_user)
    import httpx
    from agents.seo_geo import detect_gate_page

    # normalize_target_url strips whitespace anywhere in the value, not just the ends:
    # a stored company_url like " ambraneindia.com" otherwise reaches the crawler as
    # "https:// ambraneindia.com" and is rejected with HTTP 400.
    from agents.seo_geo import normalize_target_url
    url = normalize_target_url(body.target_url)
    if not url:
        return {"ok": False, "code": "EMPTY_URL",
                "message": "Enter the website address you want audited."}
    from urllib.parse import urlsplit
    parts = urlsplit(url)
    if not parts.netloc or "." not in parts.netloc:
        return {"ok": False, "code": "INVALID_URL", "url": url,
                "message": f"'{body.target_url}' is not a valid website address."}

    # Retried because a single transient failure here is costly: this check gates the
    # whole audit, so one DNS blip or dropped connection tells the user their perfectly
    # live site is offline. Transport errors only - an HTTP status is a real answer and
    # is handled below, so retrying it would just be slow.
    r = None
    last_exc: Exception | None = None
    for attempt in range(3):
        try:
            async with httpx.AsyncClient(timeout=15, follow_redirects=True,
                                         headers={"User-Agent": "RaftraSEOBot/1.0"}) as c:
                r = await c.get(url)
            break
        except httpx.TransportError as e:
            last_exc = e
            if attempt < 2:
                await asyncio.sleep(0.5 * (attempt + 1))  # 0.5s, then 1s
        except Exception as e:
            last_exc = e
            break  # not a transport problem; retrying won't help

    if r is None:
        return {"ok": False, "code": "UNREACHABLE", "url": url,
                "message": f"Could not reach {parts.netloc}. Check the address is correct "
                           f"and the site is publicly online. ({type(last_exc).__name__})"}

    if r.status_code >= 400:
        return {"ok": False, "code": "HTTP_ERROR", "url": url, "status": r.status_code,
                "message": f"{parts.netloc} returned HTTP {r.status_code}. Audit a page that "
                           "loads successfully."}

    gate = detect_gate_page(str(r.url), r.text, r.text)
    if gate.get("is_gate"):
        return {"ok": False, "code": "NOT_PUBLIC", "url": url, "final_url": str(r.url),
                "markers": gate.get("markers", []),
                "message": ("That address serves a login, placeholder or 'not deployed' page "
                            "to visitors, not your real content. Make the site public (or "
                            "audit a page that is) — auditing this would score the "
                            "placeholder, not your site.")}

    return {"ok": True, "url": url, "final_url": str(r.url),
            "redirected": len(r.history) > 0}


@router.post("/{workspace_id}/seo/cancel")
def seo_cancel_run(workspace_id: int, pipeline: str = "SEO", db: Session = Depends(database.get_db),
                   current_user: models.User = Depends(auth.get_current_user)):
    """Cancel the in-flight audit for this pipeline, if one is running."""
    _require_workspace(workspace_id, db, current_user)
    if pipeline not in ("SEO", "GEO"):
        raise HTTPException(status_code=400, detail="pipeline must be SEO or GEO")
    from core.agent_status import cancel_task
    ok = cancel_task(workspace_id, pipeline)
    if not ok:
        raise HTTPException(status_code=409, detail="No audit is currently running for this pipeline.")
    return {"status": "success", "message": "Cancelling the audit…"}


def _latest_pipeline_row(rows: list, pipeline: str):
    return next((r for r in rows if (r.keywords_data or {}).get("pipeline") == pipeline
                and (r.keywords_data or {}).get("audit")), None)


def _audit_row_view(r) -> Optional[dict]:
    if not r:
        return None
    kd = r.keywords_data or {}
    return {"id": r.id, "target_url": kd.get("target_url"),
            "created_at": r.created_at.isoformat() if r.created_at else None,
            "audit": kd.get("audit"), "decisions": kd.get("decisions") or {},
            "duration_seconds": kd.get("duration_seconds"),
            # The full LLM-written narrative strategy report for this run (the theoretical,
            # plain-language explanation) — the structured scores above are the "what",
            # this is the "why it matters and what to do about it".
            "narrative_report": r.recommendation}


@router.get("/{workspace_id}/seo/audit-report")
def audit_report(workspace_id: int, db: Session = Depends(database.get_db),
                 current_user: models.User = Depends(auth.get_current_user)):
    """The ONE combined Website Audit Report — merges the latest SEO audit row and the
    latest GEO audit row (each scored independently by its own pipeline) into a single
    read model. This is the only audit report surface in the app; it is read-only —
    approval lives per-recommendation via the decision endpoint below, never on the report
    itself."""
    _require_workspace(workspace_id, db, current_user)
    rows = (db.query(models.SEOAudit)
              .filter(models.SEOAudit.workspace_id == workspace_id)
              .order_by(models.SEOAudit.created_at.desc()).all())
    seo_data = _audit_row_view(_latest_pipeline_row(rows, "SEO"))
    geo_data = _audit_row_view(_latest_pipeline_row(rows, "GEO"))

    seo_score = seo_data["audit"]["seo"]["score_100"] if seo_data else None
    geo_score = geo_data["audit"]["geo"]["score_100"] if geo_data else None
    if seo_score is not None and geo_score is not None:
        overall = round((seo_score + geo_score) / 2, 1)
    else:
        overall = seo_score if seo_score is not None else geo_score

    target_url = (seo_data or {}).get("target_url") or (geo_data or {}).get("target_url")
    dates = [d["created_at"] for d in (seo_data, geo_data) if d and d.get("created_at")]
    generated_at = max(dates) if dates else None

    # Merge priority issues from both pipelines, tagging each with where it came from so the
    # frontend knows which audit_id to POST a decision against.
    priority_issues = []
    for pipeline_key, data in (("SEO", seo_data), ("GEO", geo_data)):
        if not data:
            continue
        decisions = data.get("decisions") or {}
        for it in (data["audit"].get("priority_issues") or []):
            key = f"{it.get('area')}::{it.get('issue')}"
            dec = decisions.get(key) or {}
            priority_issues.append({**it, "pipeline": pipeline_key, "audit_id": data["id"], "key": key,
                                    "decision": dec.get("decision"), "edited_text": dec.get("edited_text")})
    order = {"Critical": 0, "High": 1, "Medium": 2, "Low": 3}
    priority_issues.sort(key=lambda i: order.get(i.get("severity"), 4))

    # The two halves are fetched INDEPENDENTLY (latest SEO row, latest GEO row), so nothing
    # guarantees they describe the same page or the same run. In practice they diverged
    # badly: an SEO audit of a Shopify password gate was averaged with a two-week-old GEO
    # audit of an entirely different site, producing a combined "Overall Health" that
    # described neither. Detect the mismatch and let the client render them apart.
    from urllib.parse import urlsplit

    def _host_path(u):
        p = urlsplit(u or "")
        return (p.netloc.lower().removeprefix("www."), (p.path or "/").rstrip("/") or "/")

    seo_url = (seo_data or {}).get("target_url")
    geo_url = (geo_data or {}).get("target_url")
    mismatch = bool(seo_data and geo_data and _host_path(seo_url) != _host_path(geo_url))

    # Materially different ages mean one half is stale even when the URLs agree.
    stale_days = None
    if seo_data and geo_data and seo_data.get("created_at") and geo_data.get("created_at"):
        try:
            import datetime as _d
            a = _d.datetime.fromisoformat(seo_data["created_at"])
            b = _d.datetime.fromisoformat(geo_data["created_at"])
            stale_days = round(abs((a - b).total_seconds()) / 86400, 1)
        except Exception:
            stale_days = None

    return {
        "has_audit": bool(seo_data or geo_data),
        "target_url": target_url,
        "generated_at": generated_at,
        # A combined score across two different URLs is meaningless arithmetic, so it is
        # withheld rather than shown as a real number.
        "overall_health": None if mismatch else overall,
        "seo": seo_data,
        "geo": geo_data,
        "priority_issues": priority_issues,
        # --- provenance, so the UI can show WHICH page and WHEN for each half ---
        "seo_target_url": seo_url,
        "geo_target_url": geo_url,
        "seo_generated_at": (seo_data or {}).get("created_at"),
        "geo_generated_at": (geo_data or {}).get("created_at"),
        "url_mismatch": mismatch,
        "age_gap_days": stale_days,
        "stale_half": ("GEO" if (stale_days or 0) >= 1 and seo_data and geo_data
                       and (seo_data.get("created_at") or "") > (geo_data.get("created_at") or "")
                       else "SEO" if (stale_days or 0) >= 1 else None),
    }


@router.get("/{workspace_id}/seo/audit-history")
def audit_history(workspace_id: int, limit: int = 20, db: Session = Depends(database.get_db),
                  current_user: models.User = Depends(auth.get_current_user)):
    """Compact combined history — one row per day a run happened, showing whichever
    SEO/GEO score was captured that day. Clicking a row loads that day's audits into the
    same report (never a new report card)."""
    _require_workspace(workspace_id, db, current_user)
    rows = (db.query(models.SEOAudit)
              .filter(models.SEOAudit.workspace_id == workspace_id)
              .order_by(models.SEOAudit.created_at.desc()).all())
    buckets: dict = {}
    durations = {"SEO": [], "GEO": []}
    for r in rows:
        kd = r.keywords_data or {}
        if not kd.get("audit") or not r.created_at:
            continue
        day = r.created_at.date().isoformat()
        b = buckets.setdefault(day, {"date": day, "target_url": kd.get("target_url"), "status": "COMPLETED"})
        pipeline = kd.get("pipeline")
        if pipeline == "SEO" and "seo_id" not in b:
            b["seo_id"] = r.id
            b["seo_score"] = kd["audit"]["seo"]["score_100"]
        elif pipeline == "GEO" and "geo_id" not in b:
            b["geo_id"] = r.id
            b["geo_score"] = kd["audit"]["geo"]["score_100"]
        if pipeline in durations and kd.get("duration_seconds"):
            durations[pipeline].append(kd["duration_seconds"])
    out = sorted(buckets.values(), key=lambda b: b["date"], reverse=True)[:limit]
    # Real historical average per pipeline (last 5 runs) — used for the Running state's
    # "estimated time remaining", never a fabricated number.
    avg_duration = {p: round(sum(d[:5]) / len(d[:5]), 1) for p, d in durations.items() if d}
    return {"runs": out, "avg_duration_seconds": avg_duration}


@router.get("/{workspace_id}/seo/audits/{audit_id}")
def get_seo_audit_by_id(workspace_id: int, audit_id: int, db: Session = Depends(database.get_db),
                        current_user: models.User = Depends(auth.get_current_user)):
    """Fetch one specific past audit (for opening an Audit History row) — same per-pipeline
    shape used inside the combined report, so the frontend can compose a historical view by
    fetching the SEO id and/or GEO id from that day's history bucket."""
    _require_workspace(workspace_id, db, current_user)
    row = db.query(models.SEOAudit).filter(models.SEOAudit.id == audit_id,
                                            models.SEOAudit.workspace_id == workspace_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="Audit not found")
    data = _audit_row_view(row)
    pipeline = (row.keywords_data or {}).get("pipeline")
    return {**data, "pipeline": pipeline}


@router.delete("/{workspace_id}/seo/audits/{audit_id}")
def delete_seo_audit(workspace_id: int, audit_id: int, db: Session = Depends(database.get_db),
                     current_user: models.User = Depends(auth.get_current_user)):
    """Delete one past audit run (from Audit History, or the current report).

    Idempotent by design. The client deletes a DAY, which can mean two rows (an SEO id and
    a GEO id) taken from a report snapshot that may be seconds out of date — a re-run, a
    prior delete, or a stale open tab all leave it holding an id that no longer exists.
    404-ing there surfaced "Could not delete: Audit not found" even when the user's intent
    (that audit should be gone) was already satisfied. DELETE on an absent resource is
    conventionally a success, so report it as one and say which case it was.
    """
    _require_workspace(workspace_id, db, current_user)
    row = db.query(models.SEOAudit).filter(models.SEOAudit.id == audit_id,
                                            models.SEOAudit.workspace_id == workspace_id).first()
    if not row:
        return {"status": "success", "deleted": False,
                "message": "That audit was already removed."}
    db.delete(row)
    db.commit()
    return {"status": "success", "deleted": True, "message": "Audit deleted."}


class RecommendationDecisionBody(_BaseModel):
    issue_key: str          # stable key for the issue within this audit (area + issue text)
    decision: str           # "approved" | "edited" | "rejected"
    edited_text: Optional[str] = None


@router.post("/{workspace_id}/seo/audits/{audit_id}/decision")
def set_recommendation_decision(workspace_id: int, audit_id: int, body: RecommendationDecisionBody,
                                background: BackgroundTasks,
                                db: Session = Depends(database.get_db),
                                current_user: models.User = Depends(auth.get_current_user)):
    """Approve / Edit / Reject ONE recommendation inside the combined report. This is the
    only place approval lives — the audit report itself stays read-only. Approved/edited
    decisions surface in the Publishing Queue.

    If the workspace's WordPress connection has auto_apply on, approving here also pushes
    the fix to the live site in the background (see core/seo_autoapply.py). The gate is
    still this endpoint: auto-apply removes the second manual click, not the review."""
    _require_workspace(workspace_id, db, current_user)
    if body.decision not in ("approved", "edited", "rejected"):
        raise HTTPException(status_code=400, detail="decision must be approved, edited or rejected")
    row = db.query(models.SEOAudit).filter(models.SEOAudit.id == audit_id,
                                            models.SEOAudit.workspace_id == workspace_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="Audit not found")
    kd = dict(row.keywords_data or {})
    decisions = dict(kd.get("decisions") or {})
    decisions[body.issue_key] = {"decision": body.decision, "edited_text": body.edited_text,
                                 "decided_at": _dt.datetime.utcnow().isoformat()}
    kd["decisions"] = decisions
    row.keywords_data = kd
    db.commit()
    if body.decision in ("approved", "edited"):
        # Stages the change and notifies; the live write still needs the user to confirm
        # the before/after in the WordPress panel. See core/seo_autoapply.py.
        from core.seo_autoapply import prepare_wordpress_after_approval
        background.add_task(prepare_wordpress_after_approval, workspace_id, current_user.id)
    return {"status": "success", "decisions": decisions}


@router.get("/{workspace_id}/publishing-queue")
def publishing_queue(workspace_id: int, db: Session = Depends(database.get_db),
                     current_user: models.User = Depends(auth.get_current_user)):
    """Approved/edited recommendations from the CURRENT SEO + GEO audits.

    The docstring always said "latest", but the loop ran over every audit ever recorded.
    Approvals are permanent, so a fix approved weeks ago against a different site kept
    surfacing here — e.g. "Add a robots.txt" and "Publish an XML sitemap" from a 28 July
    audit of another domain, both of which the current audit measures as already present.
    Applying those would write stale fixes, for the wrong site, onto a live platform.

    Three guards now:
      1. only the latest SEO row and latest GEO row are considered;
      2. an approval whose finding is absent from that audit is dropped as `resolved` —
         the issue was fixed or the page changed since it was approved;
      3. anything whose audit URL differs from the current target is flagged rather than
         listed silently.
    """
    _require_workspace(workspace_id, db, current_user)
    rows = (db.query(models.SEOAudit)
              .filter(models.SEOAudit.workspace_id == workspace_id)
              .order_by(models.SEOAudit.created_at.desc()).all())

    current_rows = [r for r in (_latest_pipeline_row(rows, "SEO"),
                                _latest_pipeline_row(rows, "GEO")) if r is not None]
    current_url = next(((r.keywords_data or {}).get("target_url") for r in current_rows
                        if (r.keywords_data or {}).get("target_url")), None)

    def _host_path(u):
        from urllib.parse import urlsplit
        p = urlsplit(u or "")
        return (p.netloc.lower().removeprefix("www."), (p.path or "/").rstrip("/") or "/")

    items, resolved, stale_urls = [], [], set()
    for r in current_rows:
        kd = r.keywords_data or {}
        decisions = kd.get("decisions") or {}
        audit = kd.get("audit") or {}
        issues = audit.get("priority_issues") or audit.get("top_5_issues") or []
        by_key = {f"{it.get('area')}::{it.get('issue')}": it for it in issues}
        row_url = kd.get("target_url")
        off_target = bool(current_url and row_url and
                          _host_path(row_url) != _host_path(current_url))
        if off_target:
            stale_urls.add(row_url)
        for key, d in decisions.items():
            if d.get("decision") not in ("approved", "edited"):
                continue
            src = by_key.get(key)
            entry = {
                "audit_id": r.id,
                "pipeline": kd.get("pipeline"),
                "target_url": row_url,
                "area": (src or {}).get("area") or key.rsplit("::", 1)[0],
                "issue": d.get("edited_text") or (src or {}).get("issue") or key.rsplit("::", 1)[-1],
                "decision": d.get("decision"),
                "decided_at": d.get("decided_at"),
                "off_target": off_target,
            }
            # No matching finding in the audit this approval belongs to -> already handled.
            (items if src else resolved).append(entry)

    items.sort(key=lambda x: x.get("decided_at") or "", reverse=True)
    resolved.sort(key=lambda x: x.get("decided_at") or "", reverse=True)
    return {
        "items": items,
        "target_url": current_url,
        # Approved once, but the finding is gone from the current audit. Surfaced separately
        # so the user can see they were dropped rather than silently losing them.
        "resolved": resolved,
        "stale_target_urls": sorted(stale_urls),
    }


# Social posts
@router.get("/{workspace_id}/social", response_model=List[schemas.SocialPostResponse])
def get_social_posts(workspace_id: int, db: Session = Depends(database.get_db), current_user: models.User = Depends(auth.get_current_user)):
    ws = db.query(models.Workspace).filter(models.Workspace.id == workspace_id, tenancy.visible_workspace(current_user)).first()
    if not ws:
        raise HTTPException(status_code=403, detail="Workspace access denied")
    posts = db.query(models.SocialPost).filter(models.SocialPost.workspace_id == workspace_id).all()
    return posts

# Influencers
@router.get("/{workspace_id}/influencers", response_model=List[schemas.InfluencerResponse])
def get_influencers(workspace_id: int, db: Session = Depends(database.get_db), current_user: models.User = Depends(auth.get_current_user)):
    ws = db.query(models.Workspace).filter(models.Workspace.id == workspace_id, tenancy.visible_workspace(current_user)).first()
    if not ws:
        raise HTTPException(status_code=403, detail="Workspace access denied")
    # For marketplace, return all influencers globally so brands can discover them -
    # except the ones a brand could not actually transact with.
    #
    # The handle is the address for everything downstream: inbox_routes keys messaging on
    # /creator/{handle}, InfluencerDeal stores influencer_handle, DealApplication stores
    # creator_handle. A row with a blank handle therefore renders in Discover Creators like
    # any other card, and then every action on it fails - influencer_for_handle() returns
    # None and the send is rejected with "A creator handle is required."
    #
    # Production had three such rows (two half-finished test signups and one real one), so
    # this is not hypothetical. Filtering here rather than deleting rows keeps the profile
    # intact for its owner, who still sees it and can finish it; it is only hidden from the
    # marketplace until it is usable.
    from sqlalchemy import func as _func
    influencers = (db.query(models.Influencer)
                     .filter(models.Influencer.handle.isnot(None),
                             _func.trim(models.Influencer.handle) != "")
                     .all())
    return influencers

# Creators reach the marketplace UI from three places: this table, a bundled JSON file, and a
# Google Sheet sync. Only rows in this table have the numeric id that chat messages and deals
# are keyed on, so anyone arriving from the sheet or the file could be browsed but never
# transacted with. This imports them, matched on handle, so the rest of the marketplace can
# reference them.
class ImportCreator(_CompetitorBase):
    name: str
    handle: str
    platform: Optional[str] = "instagram"
    niche: Optional[str] = None
    base_rate: Optional[float] = 0.0
    fit_score: Optional[int] = None
    success_rate: Optional[int] = None


class ImportCreatorsBody(_CompetitorBase):
    creators: List[ImportCreator]


def _normalise_handle(value: str) -> str:
    return (value or "").strip().lstrip("@").lower()


@router.post("/{workspace_id}/influencers/import")
def import_influencers(workspace_id: int, body: ImportCreatorsBody,
                       db: Session = Depends(database.get_db),
                       current_user: models.User = Depends(auth.get_current_user)):
    """Upsert marketplace creators by handle. Idempotent: re-importing the same sheet updates
    the catalogue fields rather than creating duplicates."""
    _require_workspace(workspace_id, db, current_user)

    incoming = body.creators or []
    if not incoming:
        return {"created": 0, "updated": 0, "skipped": 0, "ids": {}}
    if len(incoming) > 200:
        raise HTTPException(status_code=413, detail="Import at most 200 creators per request.")

    # One pass over existing rows keyed by normalised handle. Rows with a blank handle (a
    # creator who signed up but never set one) must not match anything.
    existing = {}
    for row in db.query(models.Influencer).all():
        key = _normalise_handle(row.handle)
        if key:
            existing.setdefault(key, row)

    created = updated = skipped = 0
    ids = {}

    for item in incoming:
        handle = _normalise_handle(item.handle)
        if not handle or not (item.name or "").strip():
            skipped += 1
            continue

        row = existing.get(handle)
        if row:
            # Catalogue fields follow the source; user_id and status belong to the creator's
            # own account and lifecycle, so they are never overwritten by an import.
            row.name = item.name or row.name
            row.platform = item.platform or row.platform
            row.niche = item.niche or row.niche
            if item.base_rate:
                row.base_rate = item.base_rate
            if item.fit_score is not None:
                row.fit_score = item.fit_score
            if item.success_rate is not None:
                row.success_rate = item.success_rate
            updated += 1
        else:
            row = models.Influencer(
                name=item.name.strip(),
                handle=handle,
                platform=item.platform or "instagram",
                niche=item.niche,
                base_rate=item.base_rate or 0.0,
                fit_score=item.fit_score,
                success_rate=item.success_rate,
                status="available",
                # Left global rather than owned by the importing workspace: the marketplace
                # listing returns every influencer so any brand can discover them.
                workspace_id=None,
            )
            db.add(row)
            existing[handle] = row
            created += 1

    db.commit()

    for handle, row in existing.items():
        if row.id:
            ids[handle] = row.id

    return {"created": created, "updated": updated, "skipped": skipped, "ids": ids}


@router.get("/{workspace_id}/influencers/{influencer_id}/chat")
def get_chat_history(workspace_id: int, influencer_id: int, db: Session = Depends(database.get_db), current_user: models.User = Depends(auth.get_current_user)):
    ws = db.query(models.Workspace).filter(models.Workspace.id == workspace_id, tenancy.visible_workspace(current_user)).first()
    if not ws:
        raise HTTPException(status_code=403, detail="Workspace access denied")
    messages = db.query(models.ChatMessage).filter(models.ChatMessage.workspace_id == workspace_id, models.ChatMessage.influencer_id == influencer_id).order_by(models.ChatMessage.created_at.asc()).all()
    return messages

from pydantic import BaseModel
class ChatMessageCreate(BaseModel):
    content: str
    sender_type: str

class VerifyCreatorRequest(BaseModel):
    username: str
    niche: str
    base_rate: float

@router.post("/influencer/me/verify")
async def verify_creator_profile(req: VerifyCreatorRequest, db: Session = Depends(database.get_db), current_user: models.User = Depends(auth.get_current_user)):
    # The handle is the creator's identity everywhere deals are authorised - posted-deal
    # applications, deliverables, deals and payout requests all check "is this handle one of
    # yours". It was saved exactly as typed and never checked, so any creator could claim
    # another creator's handle and read or act on their applications and payout requests.
    from sqlalchemy import func as _func
    handle = (req.username or "").replace("@", "").strip().lower()
    if not handle:
        raise HTTPException(status_code=400, detail="Enter your Instagram username.")
    taken = (db.query(models.Influencer)
               .filter(models.Influencer.user_id.isnot(None),
                       models.Influencer.user_id != current_user.id,
                       _func.lower(_func.replace(models.Influencer.handle, "@", "")) == handle)
               .first())
    if taken:
        raise HTTPException(status_code=409,
                            detail="That handle is already linked to another Raftra creator "
                                   "account. Contact support if it is yours.")

    inf = db.query(models.Influencer).filter(models.Influencer.user_id == current_user.id).first()
    if not inf:
        # Create a new influencer profile automatically if none exists
        inf = models.Influencer(
            user_id=current_user.id,
            name=f"{current_user.first_name or ''} {current_user.last_name or ''}".strip() or current_user.email.split('@')[0],
            niche=req.niche,
            platform="instagram",
            handle=handle,
            fit_score=95,
            success_rate=90
        )
        db.add(inf)
        db.commit()
        db.refresh(inf)
        
    # Claiming a handle brings its history along. Brands can message and propose to a handle
    # before the creator has an account; those threads sit on an unclaimed marketplace row for
    # the handle and move to this creator's own row here, so nothing sent earlier is lost.
    # This used to run on `db`, which carries the creator's RLS scope - and that scope cannot
    # see chat_messages hanging off an unclaimed listing, so the UPDATE matched nothing and
    # the creator opened an empty inbox. The helper does it on a contained session.
    from core import marketplace as _mkt_adopt
    _mkt_adopt.adopt_unclaimed_history(inf.id, handle)

    # The Instagram read uses blocking SDK calls and can take minutes when Instagram stalls,
    # which held the request open with the creator's handle still unsaved. It runs on a worker
    # thread with a hard limit; the details the creator typed are saved either way.
    import asyncio as _asyncio
    from agents.influencers import verify_instagram_profile
    try:
        result = await _asyncio.wait_for(
            _asyncio.to_thread(lambda: _asyncio.run(verify_instagram_profile(handle, req.niche))),
            timeout=45)
    except _asyncio.TimeoutError:
        result = {"verification_status": "unverified",
                  "reason": "Instagram did not respond in time, so the profile could not be read."}
    except Exception as e:  # noqa: BLE001 - a failed check must not lose the saved handle
        result = {"verification_status": "unverified",
                  "reason": f"The profile check could not run ({type(e).__name__})."}
    
    # The details the creator typed are theirs and are saved either way. Collaborations, posts
    # and reviews are only stored when they were genuinely read from the profile: writing a
    # simulated result here is what put invented brand endorsements on a real creator's card.
    inf.handle = handle
    inf.niche = req.niche
    inf.base_rate = req.base_rate
    if result.get("verification_status") == "verified" and not result.get("simulated"):
        inf.recent_collabs = result.get("recent_collabs", []) or []
        inf.recent_posts = result.get("recent_posts", []) or []
        inf.recent_reviews = result.get("recent_reviews", []) or []
    db.commit()
    db.refresh(inf)
        
    return {
        "status": "success",
        # Passed through so the portal can say what actually happened rather than showing a
        # verified badge for a check that never ran.
        "verification_status": result.get("verification_status", "unverified"),
        "simulated": bool(result.get("simulated")),
        "reason": result.get("reason"),
        "data": result,
        "influencer": {
            "id": inf.id,
            "name": inf.name,
            "handle": inf.handle,
            "niche": inf.niche,
            "platform": inf.platform,
            "base_rate": inf.base_rate,
            "recent_posts": inf.recent_posts or [],
            "recent_collabs": inf.recent_collabs or [],
            "recent_reviews": inf.recent_reviews or []
        }
    }


@router.post("/{workspace_id}/influencers/{influencer_id}/chat")
async def send_chat_message(workspace_id: int, influencer_id: int, msg: ChatMessageCreate, db: Session = Depends(database.get_db), current_user: models.User = Depends(auth.get_current_user)):
    ws = db.query(models.Workspace).filter(models.Workspace.id == workspace_id, tenancy.visible_workspace(current_user)).first()
    if not ws:
        raise HTTPException(status_code=403, detail="Workspace access denied")
    
    new_msg = models.ChatMessage(
        workspace_id=workspace_id,
        influencer_id=influencer_id,
        sender_type=msg.sender_type,
        content=msg.content
    )
    db.add(new_msg)
    db.commit()
    db.refresh(new_msg)
    
    from core.websocket import manager
    # Deliver only to the two participants: the workspace owner and this influencer's user.
    participant_ids = {ws.user_id}
    inf = db.query(models.Influencer).filter(models.Influencer.id == influencer_id).first()
    if inf and inf.user_id:
        participant_ids.add(inf.user_id)
    await manager.broadcast_chat_message({
        "workspace_id": workspace_id,
        "workspace_name": ws.name,
        "influencer_id": influencer_id,
        "sender_type": new_msg.sender_type,
        "content": new_msg.content,
        "created_at": new_msg.created_at.isoformat()
    }, user_ids=participant_ids)
    return new_msg

@router.get("/influencer/me", response_model=schemas.InfluencerResponse)
def get_my_influencer(db: Session = Depends(database.get_db), current_user: models.User = Depends(auth.get_current_user)):
    inf = db.query(models.Influencer).filter(models.Influencer.user_id == current_user.id).first()
    if not inf:
        # follower_count/engagement_rate are not columns on Influencer, and passing them
        # raised a TypeError that surfaced as a 500 on this endpoint for every creator who
        # did not already have a row - i.e. all of them on first load. The portal caught
        # the failure silently and fell back to its hardcoded placeholder card, which is
        # why every creator appeared as the same person.
        inf = models.Influencer(
            user_id=current_user.id,
            name=f"{current_user.first_name or ''} {current_user.last_name or ''}".strip() or current_user.email.split('@')[0],
            niche="",
            platform="instagram",
            handle="",
        )
        db.add(inf)
        db.commit()
        db.refresh(inf)
    return inf

@router.post("/influencer/me/profile", response_model=schemas.InfluencerResponse)
def update_my_influencer_profile(data: schemas.InfluencerProfileUpdate, db: Session = Depends(database.get_db), current_user: models.User = Depends(auth.get_current_user)):
    inf = db.query(models.Influencer).filter(models.Influencer.user_id == current_user.id).first()
    if not inf:
        raise HTTPException(status_code=404, detail="Influencer profile not found")

    if data.name is not None and data.name.strip():
        inf.name = data.name.strip()
    if data.platform is not None and data.platform.strip():
        inf.platform = data.platform.strip()
    # The screen calls it category; the column is niche.
    niche = data.niche if data.niche is not None else data.category
    if niche is not None:
        inf.niche = niche.strip()

    if data.handle is not None:
        from core import marketplace as _mkt
        from sqlalchemy import func as _func
        handle = _mkt.clean_handle(data.handle)
        if handle and handle != _mkt.clean_handle(inf.handle):
            # Two rows can carry the same handle: the one a brand messaged before anyone
            # signed up (user_id NULL, holding the waiting messages) and the empty one
            # /influencer/me created at signup. Claiming has to join them, or the chat
            # banner's promise - "your messages appear in their inbox as soon as they sign
            # up and claim this handle" - is simply untrue: the history stays on the row
            # the creator does not own, and they see an empty inbox.
            others = (db.query(models.Influencer)
                        .filter(_func.lower(_func.replace(models.Influencer.handle, "@", "")) == handle,
                                models.Influencer.id != inf.id)
                        .all())
            taken = [o for o in others if o.user_id and o.user_id != current_user.id]
            if taken:
                raise HTTPException(status_code=409,
                                    detail=f"@{handle} is already claimed by another account.")
            inf.handle = handle
            db.flush()
            # Same adoption the verify route performs, through one implementation rather
            # than two: chat_messages is the only table keyed on influencer_id, so deals,
            # applications and payouts follow the handle on their own.
            _mkt.adopt_unclaimed_history(inf.id, handle)

    if data.recent_posts is not None:
        inf.recent_posts = data.recent_posts
    if data.recent_collabs is not None:
        inf.recent_collabs = data.recent_collabs
    if data.recent_reviews is not None:
        inf.recent_reviews = data.recent_reviews
    if data.base_rate is not None:
        inf.base_rate = data.base_rate
        
    db.commit()
    db.refresh(inf)
    return inf

@router.get("/influencer/me/chats")
def get_my_chats(db: Session = Depends(database.get_db), current_user: models.User = Depends(auth.get_current_user)):
    inf = db.query(models.Influencer).filter(models.Influencer.user_id == current_user.id).first()
    if not inf:
        return []
    messages = db.query(models.ChatMessage).filter(models.ChatMessage.influencer_id == inf.id).order_by(models.ChatMessage.created_at.asc()).all()
    return [{
        "id": msg.id,
        "workspace_id": msg.workspace_id,
        "workspace_name": msg.workspace.name if msg.workspace else "Brand",
        "influencer_id": msg.influencer_id,
        "sender_type": msg.sender_type,
        "content": msg.content,
        "created_at": msg.created_at.isoformat()
    } for msg in messages]

@router.post("/influencer/me/chats/{workspace_id}")
async def send_my_chat(workspace_id: int, msg: ChatMessageCreate, db: Session = Depends(database.get_db), current_user: models.User = Depends(auth.get_current_user)):
    # Legacy sender, kept only so old clients get a clear answer. It wrote into ANY workspace's
    # inbox with no check that this creator had a relationship with the brand. Messaging now
    # goes through POST /api/inbox/creator/{workspace_id}, which enforces that.
    raise HTTPException(status_code=410,
                        detail="This endpoint was retired. Send messages through /api/inbox/creator/{workspace_id}.")
    inf = db.query(models.Influencer).filter(models.Influencer.user_id == current_user.id).first()
    if not inf:
        raise HTTPException(status_code=404, detail="Influencer profile not found")
    
    ws = db.query(models.Workspace).filter(models.Workspace.id == workspace_id).first()
    ws_name = ws.name if ws else "Brand"

    new_msg = models.ChatMessage(
        workspace_id=workspace_id,
        influencer_id=inf.id,
        sender_type="influencer",
        content=msg.content
    )
    db.add(new_msg)
    db.commit()
    db.refresh(new_msg)
    
    from core.websocket import manager
    # Deliver only to the two participants: this influencer's user and the workspace owner.
    participant_ids = {current_user.id}
    if ws and ws.user_id:
        participant_ids.add(ws.user_id)
    await manager.broadcast_chat_message({
        "workspace_id": workspace_id,
        "workspace_name": ws_name,
        "influencer_id": inf.id,
        "sender_type": new_msg.sender_type,
        "content": new_msg.content,
        "created_at": new_msg.created_at.isoformat()
    }, user_ids=participant_ids)
    return new_msg

# Metrics endpoint
# Campaign statuses that mean the campaign was actually launched somewhere, and the subset
# of those that are running right now. models.Campaign stores these uppercase, but rows
# written by older code and by platform syncs are inconsistent, so comparisons upper() first.
_LIVE_CAMPAIGN_STATUSES = {"ACTIVE", "PUBLISHED", "PUBLISHED_DEMO"}
_LAUNCHED_CAMPAIGN_STATUSES = _LIVE_CAMPAIGN_STATUSES | {"PAUSED"}


@router.get("/{workspace_id}/metrics")
def get_workspace_metrics(workspace_id: int, db: Session = Depends(database.get_db), current_user: models.User = Depends(auth.get_current_user)):
    ws = db.query(models.Workspace).filter(models.Workspace.id == workspace_id, tenancy.visible_workspace(current_user)).first()
    if not ws:
        raise HTTPException(status_code=403, detail="Workspace access denied")

    campaigns = db.query(models.Campaign).filter(models.Campaign.workspace_id == workspace_id).all()
    seo_audits = db.query(models.SEOAudit).filter(models.SEOAudit.workspace_id == workspace_id).all()

    total_budget = sum(c.budget or 0 for c in campaigns)
    avg_roas = (sum(c.roas or 0 for c in campaigns) / len(campaigns)) if campaigns else 0.0
    # SEO/GEO scores are independent of campaigns. This used to sit behind an early return
    # for workspaces with no campaigns, which reported 0% SEO visibility to any workspace
    # that had run audits but never built a campaign.
    avg_seo = (sum(a.score or 0 for a in seo_audits) / len(seo_audits)) if seo_audits else 0

    # Campaign health = share of launched campaigns that are currently running. The previous
    # version counted `c.status == 'active'` - a lowercase literal no row ever holds - so
    # this tile read 0% in every workspace regardless of what was actually running.
    statuses = [(c.status or "").upper() for c in campaigns]
    launched = [s for s in statuses if s in _LAUNCHED_CAMPAIGN_STATUSES]
    live = [s for s in launched if s in _LIVE_CAMPAIGN_STATUSES]
    health = int(round(len(live) / len(launched) * 100)) if launched else 0

    return {
        "revenue": int(total_budget * avg_roas),
        "roas": round(avg_roas, 1),
        "seoVisibility": int(avg_seo),
        "aiVisibility": int(avg_seo * 0.85),
        "campaignHealth": health,
        # Counts behind the health percentage, so the dashboard can say what it is a share
        # of instead of captioning the tile "Optimal".
        "campaignsLive": len(live),
        "campaignsLaunched": len(launched),
        "growthScore": min(100, int((health + int(avg_seo) + int(avg_roas * 10)) / 3)),
    }

from pydantic import BaseModel
class AnalyticsQuery(BaseModel):
    message: str

@router.post("/{workspace_id}/analytics/query")
def query_analytics(workspace_id: int, query: AnalyticsQuery, db: Session = Depends(database.get_db), current_user: models.User = Depends(auth.get_current_user)):
    ws = db.query(models.Workspace).filter(models.Workspace.id == workspace_id, tenancy.visible_workspace(current_user)).first()
    if not ws:
        raise HTTPException(status_code=403, detail="Workspace access denied")
    msg = query.message.lower()
    if "conversion" in msg or "drop" in msg:
        explanation = "Conversions dropped 12% on Meta Campaign cp-1. Analysis: CPA rose to $28.40 due to static creative fatigue. Suggestion: Transfer 15% budget to Google Search Ads immediately."
    elif "fatigue" in msg:
        explanation = "Creative fatigue is active on Facebook Static Adset 4. Analysis: Average frequency reached 4.8x. Suggestion: Swap Concept A headline with variant B."
    else:
        explanation = "Analytics summary compiled. Analysis: Core channels indicate high target conversions. ROAS sits strong at 4.0x. Suggestion: Scale Google Ads limits by 14%."
    return {"sender": "claude", "text": explanation}
