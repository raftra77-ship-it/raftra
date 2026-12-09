"""Admin console API.

The admin page called /api/auth/users, which does not exist, and its "Add User" button only
appended a row to local state - so the page showed an empty user list and a user that was never
created. Everything here is restricted to the addresses in ADMIN_EMAILS - see
auth.is_platform_admin - and answers 404 to everyone else, so the API never admits
that this surface exists to an account that may not use it.
"""
import datetime
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import distinct, func
from sqlalchemy.orm import Session

import auth
import database
import models
import payments

router = APIRouter(prefix="/api/admin", tags=["admin"])


# 404 rather than 403, and the same body FastAPI gives for a route that does not
# exist. A 403 is an answer: it tells whoever asked that there is something here,
# worth coming back to. Nothing in the product links to /admin, so the only people
# who know these paths are the ones who should.
_NOT_FOUND = HTTPException(status_code=404, detail="Not Found")


def require_admin(user: models.User, db: Session = None) -> None:
    """The allowlist check, and then out of the caller's tenant scope.

    Pass `db` on anything that reads platform-wide data. get_current_user puts every
    authenticated request into an RLS tenant scope, and the policies exempt only
    app_is_admin() - users.role = 'admin' - which the console deliberately does not
    require. Without this step the console renders a view filtered to the operator's own
    rows and says nothing about it: see database.leave_tenant_scope.
    """
    if not auth.is_platform_admin(user):
        raise _NOT_FOUND
    if db is not None:
        database.leave_tenant_scope(db)


@router.get("/me")
def admin_me(current_user: models.User = Depends(auth.get_current_user)):
    """Whether this caller may open the console. 404 when they may not, so the
    answer is indistinguishable from the route not being there - the page uses the
    status, not the body, to decide what to render."""
    # No db dependency and nothing to read but the caller's own address, so there is
    # no tenant scope to step out of here.
    require_admin(current_user)
    return {"is_admin": True, "email": current_user.email}


@router.get("/users")
def list_users(db: Session = Depends(database.get_db),
               current_user: models.User = Depends(auth.get_current_user)):
    require_admin(current_user, db)
    rows = db.query(models.User).order_by(models.User.id.desc()).all()
    return [{
        "id": u.id,
        "email": u.email,
        "name": " ".join(filter(None, [u.first_name, u.last_name])) or None,
        "role": u.role,
        "is_active": bool(u.is_active),
        "payment_status": u.payment_status,
    } for u in rows]


@router.get("/summary")
def summary(db: Session = Depends(database.get_db),
            current_user: models.User = Depends(auth.get_current_user)):
    require_admin(current_user, db)

    def counts(column):
        return {k or "unknown": n for k, n in db.query(column, func.count()).group_by(column).all()}

    return {
        "users_by_role": counts(models.User.role),
        "payouts_by_status": counts(models.CreatorPayoutRequest.status),
        "direct_deals_by_status": counts(models.InfluencerDeal.status),
        "posted_deals_by_status": counts(models.PostedDeal.status),
        "collab_payment_requests": db.query(func.count(models.DealApplication.id))
                                     .filter(models.DealApplication.cashout_requested.is_(True)).scalar() or 0,
        # Configuration health, not a count. A deployment where checkout works but
        # the webhook secret is missing takes money without crediting anyone who
        # closes the tab, and that was previously visible only in the server log,
        # after the fact.
        "payments_config": payments.payments_config_status(),
        # Same reasoning as payments_config: a deployment signing tokens with the
        # default from this repository looks completely normal from outside, so the
        # state has to be readable somewhere other than a boot log nobody tails.
        "auth_config": auth.auth_config_status(),
        # Whether the database is actually filtering rows, not merely whether
        # ENABLE_RLS is set. enter_tenant_scope falls back silently by design, so
        # those two can disagree and nothing outside the log would show it.
        "rls_config": database.rls_status(),
        # Whether anyone can reach this surface at all. An empty allowlist locks
        # the operator out, and the only place that would otherwise show is a
        # 404 that looks exactly like a typo.
        "admin_access": auth.admin_access_status(),
    }


# ----------------------------------------------------------------------- activity log

# How many days of history /activity will aggregate in one request. A year of daily
# buckets is 365 rows; the cap exists so a hand-written ?days=100000 cannot ask Postgres
# to group the whole table.
_ACTIVITY_MAX_DAYS = 365

# The events worth charting. login_failed is here deliberately: a spike in it is either
# someone locked out of their own account or someone trying to get into a stranger's, and
# both are things an operator should be able to see without opening the database.
_CHARTED = ("register", "login", "login_failed")


@router.get("/activity")
def activity(days: int = 30, db: Session = Depends(database.get_db),
             current_user: models.User = Depends(auth.get_current_user)):
    """Who arrived, who came back, and when - from the auth_events audit log.

    Admin only, through the same require_admin as everything else in this file: the role
    is read from the database by get_current_user, never from the token's claim, and
    nothing in the application can set it (register rejects any role but brand/creator,
    the OAuth role is clamped inside a signed state token, and `admin` is granted only by
    backend/scripts/grant_admin.py with server access).

    auth_events is the only record of WHEN an account appeared: models.User has no
    created_at column, so "how many signed up last week" cannot be answered from the user
    table at all. The log has been written on every register, login, failed login and
    password reset since it was added, and until now nothing read it back.

    That history does not reach all the way back, which is why users_total and
    users_with_register_event are both returned rather than just the one that flatters:
    accounts created before the log existed have no register event, and showing the
    register count alone would quietly under-report how many people have signed up.
    """
    require_admin(current_user, db)
    # Clamped, not defaulted: `days or 30` turned ?days=0 into a month, which is a
    # surprising answer to a nonsense question. The rule is simply [1, 365].
    days = max(1, min(int(days), _ACTIVITY_MAX_DAYS))

    E = models.AuthEvent
    today = datetime.date.today()
    first_day = today - datetime.timedelta(days=days - 1)
    since = datetime.datetime.combine(first_day, datetime.time.min)
    day = func.date(E.created_at)

    # One grouped read for the whole window, rather than a query per day or per type.
    buckets = {}
    for d, event_type, n in (db.query(day, E.event_type, func.count())
                               .filter(E.created_at >= since)
                               .group_by(day, E.event_type).all()):
        key = d.isoformat() if hasattr(d, "isoformat") else str(d)
        buckets.setdefault(key, {})[event_type or "unknown"] = n

    # Every day in the window, including the empty ones - a chart with holes in it reads
    # as missing data rather than as a quiet day.
    daily = []
    for i in range(days):
        d = (first_day + datetime.timedelta(days=i)).isoformat()
        row = {"date": d}
        row.update({k: buckets.get(d, {}).get(k, 0) for k in _CHARTED})
        daily.append(row)

    def totals(start=None):
        q = db.query(E.event_type, func.count())
        if start is not None:
            q = q.filter(E.created_at >= start)
        return {k or "unknown": n for k, n in q.group_by(E.event_type).all()}

    def signed_in_since(start):
        return db.query(func.count(distinct(func.lower(E.email)))).filter(
            E.event_type == "login", E.email.isnot(None), E.created_at >= start).scalar() or 0

    week = datetime.datetime.utcnow() - datetime.timedelta(days=7)
    month = datetime.datetime.utcnow() - datetime.timedelta(days=30)
    earliest = db.query(func.min(E.created_at)).scalar()

    recent = (db.query(E).order_by(E.created_at.desc()).limit(50).all())

    return {
        "days": days,
        "since": first_day.isoformat(),
        "history_starts": earliest.date().isoformat() if earliest else None,
        "daily": daily,
        "window_totals": totals(since),
        "all_time_totals": totals(),
        "returning_users": {"last_7_days": signed_in_since(week),
                            "last_30_days": signed_in_since(month)},
        # Both, for the reason in the docstring.
        "users_total": db.query(func.count(models.User.id)).scalar() or 0,
        "users_with_register_event": db.query(
            func.count(distinct(func.lower(E.email)))).filter(
                E.event_type == "register", E.email.isnot(None)).scalar() or 0,
        "recent": [{
            "id": e.id,
            "email": e.email,
            "event_type": e.event_type,
            "detail": e.detail,
            "ip_address": e.ip_address,
            "created_at": e.created_at.isoformat() if e.created_at else None,
        } for e in recent],
    }


# ------------------------------------------------------------ specialist package prices

class SpecialistPriceBody(BaseModel):
    price_label: str
    base_price: Optional[int] = None


@router.put("/specialist-packages/{slug}")
def set_specialist_price(slug: str, body: SpecialistPriceBody,
                         db: Session = Depends(database.get_db),
                         current_user: models.User = Depends(auth.get_current_user)):
    """Set what a Social Hub specialist package is quoted at, without a deploy.

    Admin only: this is what prospects are told a service costs. Upserts by slug, so the
    same call creates the override or changes it.
    """
    require_admin(current_user, db)
    label = (body.price_label or "").strip()
    if not label:
        raise HTTPException(status_code=400, detail="price_label is required.")

    row = (db.query(models.SpecialistPackagePrice)
             .filter(models.SpecialistPackagePrice.slug == slug).first())
    if row is None:
        row = models.SpecialistPackagePrice(slug=slug)
        db.add(row)
    row.price_label = label
    row.base_price = body.base_price
    db.commit()
    db.refresh(row)
    return {"success": True, "package": {"slug": row.slug, "price_label": row.price_label,
                                         "base_price": row.base_price}}


@router.delete("/specialist-packages/{slug}")
def clear_specialist_price(slug: str, db: Session = Depends(database.get_db),
                           current_user: models.User = Depends(auth.get_current_user)):
    """Drop an override, so the package goes back to the figure built into the page."""
    require_admin(current_user, db)
    row = (db.query(models.SpecialistPackagePrice)
             .filter(models.SpecialistPackagePrice.slug == slug).first())
    if row is None:
        raise HTTPException(status_code=404, detail="No override set for that package.")
    db.delete(row)
    db.commit()
    return {"success": True, "cleared": slug}


_INQUIRY_STATUSES = {"new", "contacted", "closed"}


@router.get("/expert-inquiries")
def list_expert_inquiries(db: Session = Depends(database.get_db),
                          current_user: models.User = Depends(auth.get_current_user)):
    """Every "Request Expert Advice" enquiry, newest first.

    `emailed` is the part worth reading: false means the email never went out and this row
    is the only record that anyone asked. Before these were stored, that case was invisible.
    """
    require_admin(current_user, db)
    rows = (db.query(models.ExpertInquiry)
              .order_by(models.ExpertInquiry.created_at.desc(),
                        models.ExpertInquiry.id.desc()).all())
    return [{
        "id": r.id,
        "name": r.name,
        "email": r.email,
        "phone": r.phone,
        "user_role": r.user_role,
        "website_url": r.website_url,
        "insta_page": r.insta_page,
        "campaign_goal": r.campaign_goal,
        "budget": r.budget,
        "notes": r.notes,
        "emailed": bool(r.emailed),
        "status": r.status or "new",
        "created_at": r.created_at.isoformat() if r.created_at else None,
    } for r in rows]


class InquiryStatusBody(BaseModel):
    status: str


@router.post("/expert-inquiries/{inquiry_id}/status")
def set_expert_inquiry_status(inquiry_id: int, body: InquiryStatusBody,
                              db: Session = Depends(database.get_db),
                              current_user: models.User = Depends(auth.get_current_user)):
    """Mark an enquiry new / contacted / closed, so the desk is not run from memory."""
    require_admin(current_user, db)
    status = (body.status or "").strip().lower()
    if status not in _INQUIRY_STATUSES:
        raise HTTPException(status_code=400,
                            detail="status must be one of: " + ", ".join(sorted(_INQUIRY_STATUSES)))
    row = db.query(models.ExpertInquiry).filter(models.ExpertInquiry.id == inquiry_id).first()
    if row is None:
        raise HTTPException(status_code=404, detail="Enquiry not found.")
    row.status = status
    db.commit()
    return {"success": True, "id": row.id, "status": row.status}
