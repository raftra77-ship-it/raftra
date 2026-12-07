"""Store "Request Expert Advice" enquiries instead of only emailing them.

Revision ID: a4e07b2c91d3
Revises: f3a7c81e64b9
Create Date: 2026-12-07

The marketplace's expert-advice form posted to /api/deals/expert-inquiry, which emailed the
team and kept nothing. Delivery failures there are swallowed on purpose - the visitor is
never shown a mail problem, and the form answers "our team will be in touch within 24 hours"
either way - so a rotated Gmail app password, a blocked login, or SMTP_* never set on the
host lost every enquiry with no trace: the person believed they had made contact, and
nobody could discover that a lead had existed.

The row is now written before the email is attempted, so a mail failure costs a
notification rather than the lead. `emailed` records which of the two happened.

No RLS and no workspace_id: the form is reachable logged out, so an enquiry belongs to no
tenant. Reading it back is restricted to ADMIN_EMAILS in admin_routes, the same way `plans`
and `specialist_package_prices` are handled. d47b2e8135ac's ALTER DEFAULT PRIVILEGES
already grants the application role access to tables created after it.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = 'a4e07b2c91d3'
down_revision: Union[str, Sequence[str], None] = 'f3a7c81e64b9'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # create_all() may already have built this on a database that ran the app before the
    # migration, and re-running must not fail.
    if sa.inspect(op.get_bind()).has_table("expert_inquiries"):
        return
    op.create_table(
        'expert_inquiries',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('name', sa.String(), nullable=False),
        sa.Column('email', sa.String(), nullable=False),
        sa.Column('phone', sa.String(), nullable=True),
        sa.Column('user_role', sa.String(), nullable=True),
        sa.Column('website_url', sa.String(), nullable=True),
        sa.Column('insta_page', sa.String(), nullable=True),
        sa.Column('campaign_goal', sa.String(), nullable=True),
        sa.Column('budget', sa.String(), nullable=True),
        sa.Column('notes', sa.Text(), nullable=True),
        sa.Column('emailed', sa.Boolean(), nullable=True),
        sa.Column('status', sa.String(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=True),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(op.f('ix_expert_inquiries_id'), 'expert_inquiries', ['id'], unique=False)
    op.create_index(op.f('ix_expert_inquiries_email'), 'expert_inquiries', ['email'], unique=False)
    op.create_index(op.f('ix_expert_inquiries_status'), 'expert_inquiries', ['status'], unique=False)
    op.create_index(op.f('ix_expert_inquiries_created_at'), 'expert_inquiries', ['created_at'], unique=False)


def downgrade() -> None:
    """Indexes only, for the reason upgrade() checks has_table(): create_all() may have built
    the table before this revision ran, and dropping it here would remove something this
    revision never made - taking real enquiries with it."""
    op.execute('DROP INDEX IF EXISTS ix_expert_inquiries_created_at')
    op.execute('DROP INDEX IF EXISTS ix_expert_inquiries_status')
    op.execute('DROP INDEX IF EXISTS ix_expert_inquiries_email')
    op.execute('DROP INDEX IF EXISTS ix_expert_inquiries_id')
