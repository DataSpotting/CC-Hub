"""add engagement_snapshots

Readings of each published post's numbers -- likes, reposts, replies, quotes,
views, saves -- taken 1, 7, 15 and 30 days after it went out, or on demand.
published_posts already had origin ("manual" for a post found on an account
that this app did not send) and status ("removed" once it is gone); nothing
there changes.

Revision ID: d7a4c1e93f25
Revises: c3f9a2e7b514
Create Date: 2026-10-05 00:00:00.000000
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql

revision: str = 'd7a4c1e93f25'
down_revision: Union[str, None] = 'c3f9a2e7b514'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'engagement_snapshots',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('published_post_id', sa.Integer(), nullable=False),
        sa.Column('platform', sa.String(length=50), nullable=False),
        sa.Column('checkpoint', sa.SmallInteger(), nullable=False),
        sa.Column('fetched_at', sa.DateTime(), nullable=False),
        sa.Column('likes', sa.Integer(), nullable=True),
        sa.Column('reposts', sa.Integer(), nullable=True),
        sa.Column('replies', sa.Integer(), nullable=True),
        sa.Column('quotes', sa.Integer(), nullable=True),
        sa.Column('views', sa.Integer(), nullable=True),
        sa.Column('saves', sa.Integer(), nullable=True),
        sa.Column('extra', mysql.JSON(), nullable=True),
        sa.ForeignKeyConstraint(['published_post_id'], ['published_posts.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_engagement_post_time', 'engagement_snapshots', ['published_post_id', 'fetched_at'])
    op.create_index('ix_engagement_fetched_at', 'engagement_snapshots', ['fetched_at'])


def downgrade() -> None:
    op.drop_table('engagement_snapshots')
