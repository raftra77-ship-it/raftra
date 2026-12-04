"""Brand consistency evaluations: scored history of generated assets against the vault.

Revision ID: b4c7e2f09a13
Revises: a7d2e05f9c14
Create Date: 2026-10-17

Generated creatives were never checked against the brand they were generated for. This is
where that check is recorded - one row per evaluation run, never updated in place, so a
changed verdict can be traced to the brand being edited (profile_fingerprint), the rule set
changing (criteria_version) or a different model being used (models_used).

RLS follows the shape a7d2e05f9c14 established: every workspace-scoped table routes through
app_my_workspace_ids(), rather than pasting the membership subquery in again. The default
privileges granted in d47b2e8135ac already cover raftra_app on new tables in this schema,
so no further GRANT is needed here.

ON DELETE CASCADE on both foreign keys: an evaluation describes an asset belonging to a
workspace, and has no meaning once either is gone.

Every step below is applied only where it is missing. The deployed database already has
this table: models.py declares it and main.py calls create_all() at import, so it was
created the first time the app booted after the model was added, long before this
revision could run. `op.create_table` then failed there with `relation
"brand_evaluations" already exists`, which stopped this revision and left the four
behind it unapplied as well - the chain head could not move at all.

The policy is restated either way, and that is the part that matters on such a database:
Supabase's ensure_rls trigger fires on CREATE TABLE and enables RLS without adding a
policy, which is deny-all for raftra_app. A plain early return - the shape
e9b3c7d150af uses, where there is no policy to add - would have left the table in
exactly that state.
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = 'b4c7e2f09a13'
down_revision: Union[str, Sequence[str], None] = 'a7d2e05f9c14'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Named here rather than inline so the same list serves a fresh table and one
# create_all() already built without them.
_INDEXES = [
    ("ix_brand_evaluations_workspace_id", ["workspace_id"]),
    ("ix_brand_evaluations_ad_asset_id", ["ad_asset_id"]),
    ("ix_brand_evaluations_status", ["status"]),
    ("ix_brand_evaluations_profile_fingerprint", ["profile_fingerprint"]),
    ("ix_brand_evaluations_created_at", ["created_at"]),
    # The read the API actually makes: the latest evaluation for one asset.
    ("ix_brand_evaluations_asset_created", ["ad_asset_id", "created_at"]),
]


def upgrade() -> None:
    insp = sa.inspect(op.get_bind())
    if not insp.has_table('brand_evaluations'):
        _create_table()
    existing = {ix['name'] for ix in
                sa.inspect(op.get_bind()).get_indexes('brand_evaluations')}
    for name, cols in _INDEXES:
        if name not in existing:
            op.create_index(name, 'brand_evaluations', cols)

    op.execute('ALTER TABLE brand_evaluations ENABLE ROW LEVEL SECURITY')
    op.execute('ALTER TABLE brand_evaluations FORCE ROW LEVEL SECURITY')
    # Dropped first so this is the same statement whether the table is new or was
    # created by create_all() and left policyless by the ensure_rls trigger.
    op.execute('DROP POLICY IF EXISTS tenant_isolation ON brand_evaluations')
    op.execute(
        "CREATE POLICY tenant_isolation ON brand_evaluations "
        "USING (workspace_id IN (SELECT app_my_workspace_ids())) "
        "WITH CHECK (workspace_id IN (SELECT app_my_workspace_ids()))")


def _create_table() -> None:
    op.create_table(
        'brand_evaluations',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('workspace_id', sa.Integer(), nullable=False),
        sa.Column('ad_asset_id', sa.Integer(), nullable=True),
        sa.Column('media_type', sa.String(), nullable=True),
        sa.Column('status', sa.String(), nullable=False),
        sa.Column('overall_score', sa.Integer(), nullable=True),
        sa.Column('dimension_scores', sa.JSON(), nullable=True),
        sa.Column('violations', sa.JSON(), nullable=True),
        sa.Column('unknowns', sa.JSON(), nullable=True),
        sa.Column('profile_fingerprint', sa.String(), nullable=True),
        sa.Column('criteria_version', sa.String(), nullable=True),
        sa.Column('models_used', sa.JSON(), nullable=True),
        sa.Column('tiers_run', sa.JSON(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(['workspace_id'], ['workspaces.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['ad_asset_id'], ['ad_assets.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
    )


def downgrade() -> None:
    """Undo the policy and the indexes. The table stays.

    This revision no longer necessarily creates brand_evaluations - on a database that
    has run the app, create_all() made it first and upgrade() only adds the indexes and
    the policy to it. Dropping it here would therefore delete a table, and the
    evaluation history in it, that this revision never created: on the deployed
    database that is 6 rows destroyed to undo a policy change. A downgrade should give
    back what was found, and what was found was the table.

    The cost is that a database built from empty keeps an empty table after a
    downgrade. That is recoverable with one DROP TABLE and is the right way round of
    the two mistakes."""
    op.execute("DROP POLICY IF EXISTS tenant_isolation ON brand_evaluations")
    for name, _cols in reversed(_INDEXES):
        op.execute("DROP INDEX IF EXISTS %s" % name)
