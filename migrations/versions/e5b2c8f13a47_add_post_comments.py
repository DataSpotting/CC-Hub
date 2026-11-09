"""add post_comments

The comments and replies under the account's posts, read at the same checkpoints
as their numbers and exported to the metrics app, which does the analysis.
Read only; ``own`` marks the account's own replies.

Revision ID: e5b2c8f13a47
Revises: c6e2a8d40f17
Create Date: 2026-11-09 00:00:00.000000
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = 'e5b2c8f13a47'
down_revision: Union[str, None] = 'c6e2a8d40f17'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'post_comments',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('published_post_id', sa.Integer(), nullable=True),
        sa.Column('platform', sa.String(length=50), nullable=False),
        sa.Column('external_id', sa.String(length=255), nullable=False),
        sa.Column('parent_external_id', sa.String(length=255), nullable=True),
        sa.Column('author_handle', sa.String(length=255), nullable=True),
        sa.Column('author_name', sa.String(length=255), nullable=True),
        sa.Column('text', sa.Text(), nullable=True),
        sa.Column('posted_at', sa.DateTime(), nullable=True),
        sa.Column('likes', sa.Integer(), nullable=True),
        sa.Column('own', sa.Boolean(), server_default='0', nullable=False),
        sa.Column('fetched_at', sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(['published_post_id'], ['published_posts.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('platform', 'external_id', name='uq_post_comments_platform_external'),
    )
    op.create_index('ix_post_comments_fetched_at', 'post_comments', ['fetched_at'])
    op.create_index('ix_post_comments_post', 'post_comments', ['published_post_id'])


def downgrade() -> None:
    op.drop_table('post_comments')
