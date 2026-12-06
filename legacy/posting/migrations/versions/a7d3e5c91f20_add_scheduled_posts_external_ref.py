"""add scheduled_posts.external_ref for the news curator's idempotency key

The curator hands over an approved story with a key of its own and retries on
a timeout. A unique column, not a lookup in the options JSON, is what makes
"the same key twice inserts once" hold even when two requests race.

Revision ID: a7d3e5c91f20
Revises: f2b6d1a83c94
Create Date: 2026-09-30 00:00:00.000000
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = 'a7d3e5c91f20'
down_revision: Union[str, None] = 'f2b6d1a83c94'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        'scheduled_posts',
        sa.Column('external_ref', sa.String(length=64), nullable=True),
    )
    op.create_unique_constraint(
        'uq_scheduled_posts_external_ref', 'scheduled_posts', ['external_ref']
    )


def downgrade() -> None:
    op.drop_constraint(
        'uq_scheduled_posts_external_ref', 'scheduled_posts', type_='unique'
    )
    op.drop_column('scheduled_posts', 'external_ref')
