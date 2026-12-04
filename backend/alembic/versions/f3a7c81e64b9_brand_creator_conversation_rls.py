"""Let a brand and a creator hold a conversation while RLS is enforcing.

Revision ID: f3a7c81e64b9
Revises: e9b3c7d150af
Create Date: 2026-12-04

With the policies genuinely applied, neither end of the brand<->creator chat works. Two
tables are responsible, and each fails in the same way: a predicate shaped for one side of
the marketplace is applied to a row the other side has to be able to read.

Both findings below were measured on a local cluster built by this chain from empty, with
ENABLE_RLS=true, one brand (user 1, workspace 1) and one creator (user 2, influencer 1,
handle "testcreator").


1. influencers - the brand cannot see or create the row a message points at

c9f3a1b47de2 gave the table one FOR ALL policy:

    USING = WITH CHECK = workspace_id IN (SELECT app_my_workspace_ids())
                         OR user_id = app_current_user_id()
                         OR app_is_admin()

A marketplace creator row satisfies none of those arms for a brand. A row the creator has
claimed carries user_id = <that creator> and no workspace_id; a row a brand created as a
placeholder carries neither column. Both are invisible to every brand:

  * POST /api/inbox/brand/{ws}/creator/{handle} - the first message a brand ever sends -
    500s with `new row violates row-level security policy for table "influencers"`.
    core/marketplace.py:49 creates the placeholder row the chat_messages row then points
    at, and the WITH CHECK above rejects it.
  * GET  /api/inbox/brand/{ws}/creator/{handle} answers has_account: false and
    influencer_id: null for a creator who DOES have an account, because
    influencer_for_handle() cannot see the claimed row. The same SELECT returns the row as
    postgres and nothing as raftra_app.
  * GET  /api/workspaces/{id}/influencers, whose body reads "For marketplace, return all
    influencers globally so brands can discover them" and does query(Influencer).all(),
    returns only the brand's own rows - so a signed-in brand sees a smaller roster than an
    anonymous visitor to /influencer-marketplace, which never enters a tenant scope and so
    is never filtered.
  * POST /api/workspaces/{id}/influencers/import matches incoming creators against
    query(Influencer).all() to avoid duplicates (workspace_routes.py:2863). Seeing none, it
    would re-create every row it was meant to match.

`influencers` holds two different things under one policy - a brand's own shortlist
(workspace_id set) and the shared creator directory (workspace_id null) - and only the first
is tenant data.


2. workspaces - the creator cannot see the brand they are talking to

d8e1f4a60b27 left the table with one FOR ALL policy:

    USING = WITH CHECK = tenant_id IN (SELECT app_my_tenant_ids())
                         OR (tenant_id IS NULL AND user_id = app_current_user_id())

A creator owns no workspace and belongs to no brand's tenant, so every workspace row is
filtered away from them. The creator CAN read the brand's message - chat_messages has an
`influencer_id IN (SELECT app_my_influencer_ids())` arm, and with app.user_id = 2 the
message is visible - but:

  * GET /api/inbox/creator/threads returns [] anyway. It resolves each thread's brand name
    through `query(Workspace).filter(Workspace.id.in_(threads))` and then drops any thread
    whose workspace it could not read (inbox_routes.py:209, `if not w: continue`). Every
    thread is dropped, so the creator's inbox is permanently empty while the message sits
    in the table. Measured: `SELECT count(*) FROM chat_messages` returns 1 and
    `SELECT count(*) FROM workspaces` returns 0 in the same transaction.
  * GET /api/inbox/creator/{workspace_id} raises 404 "Conversation not found" for the same
    reason - it loads the workspace before checking the relationship.

c9f3a1b47de2 set out to fix exactly this ("the creator half of the chat is silent") and
added creator arms to nine tables. `workspaces` was not one of them, so the half it fixed
still cannot be displayed.


WHAT IS WIDENED, AND WHY IT IS NOT A LEAK

influencers, SELECT only: `workspace_id IS NULL`, the shared directory. Those rows are the
public marketplace - /influencer-marketplace is mounted outside RequireAuth (App.tsx) and
serves them to anyone - and models.py:325 lists every column: name, handle, platform,
fit_score, success_rate, niche, base_rate, status, recent_posts, recent_collabs,
recent_reviews, user_id, workspace_id. No email, no phone, no address; a creator's contact
details live on influencer_deals and users, whose policies are untouched. This lets
authenticated users see what unauthenticated ones already see. It is not gated on
app_is_creator() the way posted_deals' public arm is, because there is nothing here to gate.

workspaces, SELECT only: workspaces this creator is already in a conversation, a deal or an
application with. app_my_counterparty_workspace_ids() is the SQL equivalent of
_creator_may_contact() (inbox_routes.py:152), which already decides this question in Python
on every creator request - the policy now agrees with it instead of overruling it. The
columns are name, company_url, brand_logo, brand_color, brand_voice, created_at, user_id and
tenant_id; the chat already shows the creator the first two of those by design, and no
credential is on this table (integrations have their own). A brand the creator has no
relationship with stays invisible.

A brand's own shortlist rows, and every workspace a creator is not dealing with, stay
exactly as restricted as they are now.


WHY PER-COMMAND POLICIES INSTEAD OF ALTER POLICY

d8e1f4a60b27 preferred ALTER POLICY so a table is never left unguarded. That works when one
expression changes; here each new arm belongs to SELECT alone, and a FOR ALL policy cannot
say so. In a FOR ALL policy USING also decides which rows an UPDATE or DELETE may touch:

  * On influencers, a shared USING would let any authenticated user rewrite or delete an
    unclaimed directory row. (A claimed row would still be safe - its user_id fails the
    WITH CHECK - but that is an accident of the data, not a rule.)
  * On workspaces it is worse: DELETE has no WITH CHECK to fall back on, so a creator with
    one message from a brand could delete that brand's entire workspace.

So UPDATE and DELETE keep the existing expressions verbatim, and each new arm is confined to
SELECT. INSERT keeps the existing expression too, except on influencers, where creating an
ownerless stub is how a brand reaches a creator who has not signed up - and that must not
double as permission to strip the owner off a row that has one, hence
`workspace_id IS NULL AND user_id IS NULL` rather than the SELECT arm.

The new policies are created BEFORE the old one is dropped, per table: permissive policies
are OR-ed, so during the overlap access is the union of the two sets and the table is never
without a policy.

RETURNING: SELECT policies apply to the rows an INSERT ... RETURNING gives back, which is
what SQLAlchemy emits for an autoincrement primary key - the trap d8e1f4a60b27 documented
for this very table. Both select policies keep an arm that reads the candidate row's own
columns (`workspace_id IS NULL`; `tenant_id IS NULL AND user_id = app_current_user_id()`),
so a freshly inserted row satisfies one without depending on a STABLE function's snapshot.

Reversible: downgrade() restores the single FOR ALL policy each table had - c9f3a1b47de2's
for influencers, d8e1f4a60b27's for workspaces - verbatim, and drops the one function added
here.
"""
from typing import Sequence, Union

from alembic import op

revision: str = 'f3a7c81e64b9'
down_revision: Union[str, Sequence[str], None] = 'e9b3c7d150af'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

APP_ROLE = "raftra_app"

# c9f3a1b47de2's expression for influencers, repeated verbatim so a reader can see that
# nothing in it is relaxed.
INF_OWN = ("workspace_id IN (SELECT app_my_workspace_ids()) "
           "OR user_id = app_current_user_id() "
           "OR app_is_admin()")

# The shared creator directory: rows that belong to no workspace.
INF_DIRECTORY = "workspace_id IS NULL"

# A placeholder for a creator who has not signed up yet - no workspace, no owner.
INF_UNCLAIMED = "(workspace_id IS NULL AND user_id IS NULL)"

# d8e1f4a60b27's expression for workspaces, likewise verbatim.
WS_OWN = ("tenant_id IN (SELECT app_my_tenant_ids()) "
          "OR (tenant_id IS NULL AND user_id = app_current_user_id())")

WS_COUNTERPARTY = "id IN (SELECT app_my_counterparty_workspace_ids())"


def _split(table: str, select_using: str, insert_check: str,
           own_using: str, own_check: str) -> None:
    """Replace one FOR ALL tenant_isolation policy with four per-command ones.

    The four are created first and the old one dropped last, so the table is covered
    throughout - by the union of both sets during the overlap.
    """
    op.execute("CREATE POLICY tenant_isolation_select ON %s "
               "FOR SELECT USING (%s)" % (table, select_using))
    op.execute("CREATE POLICY tenant_isolation_insert ON %s "
               "FOR INSERT WITH CHECK (%s)" % (table, insert_check))
    op.execute("CREATE POLICY tenant_isolation_update ON %s "
               "FOR UPDATE USING (%s) WITH CHECK (%s)" % (table, own_using, own_check))
    op.execute("CREATE POLICY tenant_isolation_delete ON %s "
               "FOR DELETE USING (%s)" % (table, own_using))
    op.execute("DROP POLICY IF EXISTS tenant_isolation ON %s" % table)


def _unsplit(table: str, using: str, check: str) -> None:
    op.execute("CREATE POLICY tenant_isolation ON %s USING (%s) WITH CHECK (%s)"
               % (table, using, check))
    for cmd in ("select", "insert", "update", "delete"):
        op.execute("DROP POLICY IF EXISTS tenant_isolation_%s ON %s" % (cmd, table))


def upgrade() -> None:
    # SECURITY DEFINER for the reason c9f3a1b47de2 gives for all of its helpers: executing
    # as the owner means the reads inside are not themselves subject to RLS, so a policy on
    # workspaces cannot recurse into the chat_messages, influencer_deals and
    # deal_applications policies - each of which resolves app_my_workspace_ids() in turn.
    # STABLE so the planner evaluates it once per statement rather than per row.
    #
    # The three arms are _creator_may_contact() (inbox_routes.py:152) as SQL: a brand that
    # has messaged me, proposed to me, or whose brief I applied to. app_norm_handle() is
    # used for the handle comparisons for the same reason that function exists - the rows
    # store handles as typed, and clean_handle() lowercases and strips '@' in Python.
    op.execute("""
        CREATE OR REPLACE FUNCTION app_my_counterparty_workspace_ids()
            RETURNS SETOF integer
        LANGUAGE sql STABLE SECURITY DEFINER
        SET search_path = public
        AS $$
            SELECT workspace_id FROM chat_messages
             WHERE workspace_id IS NOT NULL
               AND influencer_id IN (SELECT app_my_influencer_ids())
            UNION
            SELECT workspace_id FROM influencer_deals
             WHERE workspace_id IS NOT NULL
               AND app_norm_handle(influencer_handle) IN (SELECT app_my_handles())
            UNION
            SELECT workspace_id FROM deal_applications
             WHERE workspace_id IS NOT NULL
               AND app_norm_handle(creator_handle) IN (SELECT app_my_handles())
        $$;
    """)
    op.execute("GRANT EXECUTE ON FUNCTION app_my_counterparty_workspace_ids() TO %s"
               % APP_ROLE)

    _split("influencers",
           select_using="%s OR %s" % (INF_OWN, INF_DIRECTORY),
           insert_check="%s OR %s" % (INF_OWN, INF_UNCLAIMED),
           own_using=INF_OWN, own_check=INF_OWN)

    _split("workspaces",
           select_using="%s OR %s" % (WS_OWN, WS_COUNTERPARTY),
           insert_check=WS_OWN,
           own_using=WS_OWN, own_check=WS_OWN)


def downgrade() -> None:
    _unsplit("workspaces", WS_OWN, WS_OWN)
    _unsplit("influencers", INF_OWN, INF_OWN)
    op.execute("DROP FUNCTION IF EXISTS app_my_counterparty_workspace_ids()")
