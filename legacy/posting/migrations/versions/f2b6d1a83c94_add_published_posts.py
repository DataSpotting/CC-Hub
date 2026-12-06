"""add published_posts and backfill it from post_log

One row per live post on one platform, with the permalink, the exact text sent
and the context (card theme, photo, hashtags) that post_log does not keep.
post_log stays the authority on what has already been sent; this is the record
for analysis.

The backfill turns every existing successful post_log row into a row here.
What the log never recorded stays NULL (text_sent, card context); the
permalink is filled in only where it can be read back safely -- Mastodon puts
it in the stored response, Facebook's is built from the post id. Nothing
re-derives a Bluesky link because that needs the account handle.

Revision ID: f2b6d1a83c94
Revises: e8a2c5f10b47
Create Date: 2026-09-30 00:00:00.000000
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql

revision: str = 'f2b6d1a83c94'
down_revision: Union[str, None] = 'e8a2c5f10b47'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'published_posts',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('post_id', sa.Integer(), nullable=True),
        sa.Column('post_log_id', sa.Integer(), nullable=True),
        sa.Column('platform', sa.String(length=50), nullable=False),
        sa.Column('external_id', sa.String(length=500), nullable=True),
        sa.Column('permalink', sa.String(length=1000), nullable=True),
        sa.Column('attempt_number', sa.Integer(), server_default='1', nullable=False),
        sa.Column('prior_failures', sa.Integer(), server_default='0', nullable=False),
        sa.Column('origin', sa.String(length=20), server_default='system', nullable=False),
        sa.Column('status', sa.String(length=20), server_default='live', nullable=False),
        sa.Column('posted_at', sa.DateTime(), nullable=False),
        sa.Column('scheduled_time', sa.DateTime(), nullable=True),
        sa.Column('content_type', sa.String(length=30), nullable=True),
        sa.Column('quote_id', sa.Integer(), nullable=True),
        sa.Column('quote_text', mysql.LONGTEXT(), nullable=True),
        sa.Column('author_name', sa.String(length=255), nullable=True),
        sa.Column('author_field', sa.String(length=40), nullable=True),
        sa.Column('text_sent', mysql.LONGTEXT(), nullable=True),
        sa.Column('hashtags_sent', sa.String(length=500), nullable=True),
        sa.Column('topic', sa.String(length=100), nullable=True),
        sa.Column('image_count', sa.Integer(), server_default='0', nullable=False),
        sa.Column('card_preset', sa.String(length=20), nullable=True),
        sa.Column('card_theme', sa.String(length=20), nullable=True),
        sa.Column('author_image_id', sa.Integer(), nullable=True),
        sa.Column('attribution', sa.String(length=200), nullable=True),
        sa.Column('extra', mysql.JSON(), nullable=True),
        sa.ForeignKeyConstraint(['post_id'], ['scheduled_posts.id'], ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['post_log_id'], ['post_log.id'], ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['quote_id'], ['quotes.id'], ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['author_image_id'], ['author_images.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('post_log_id'),
        sa.UniqueConstraint('platform', 'external_id', name='uq_published_platform_external'),
    )
    op.create_index('ix_published_posts_posted_at', 'published_posts', ['posted_at'])
    op.create_index(
        'ix_published_posts_platform_posted', 'published_posts', ['platform', 'posted_at']
    )
    op.create_index('ix_published_posts_quote_id', 'published_posts', ['quote_id'])
    op.create_index('ix_published_posts_post_id', 'published_posts', ['post_id'])

    # Backfill. IGNORE: a (platform, external_id) already present -- or one
    # that a repeated log row would duplicate -- is skipped rather than failing
    # the whole upgrade, and post_log_id makes a second run a no-op.
    op.execute(
        """
        INSERT IGNORE INTO published_posts (
            post_id, post_log_id, platform, external_id, permalink,
            attempt_number, prior_failures, origin, status, posted_at,
            scheduled_time, content_type, quote_id, quote_text, author_name,
            author_field, extra
        )
        SELECT
            l.post_id,
            l.id,
            l.platform,
            l.post_external_id,
            CASE
                WHEN l.platform = 'mastodon' AND JSON_VALID(l.response_json)
                    THEN JSON_UNQUOTE(JSON_EXTRACT(l.response_json, '$.url'))
                WHEN l.platform = 'facebook' AND l.post_external_id IS NOT NULL
                    THEN CONCAT('https://www.facebook.com/', l.post_external_id)
                ELSE NULL
            END,
            l.attempt_number,
            (
                SELECT COUNT(*) FROM post_log f
                WHERE f.post_id = l.post_id AND f.platform = l.platform
                  AND f.status <> 'success' AND f.id < l.id
            ),
            'system',
            'live',
            l.posted_at,
            p.scheduled_time,
            p.content_type,
            p.quote_id,
            q.text,
            a.name,
            a.field,
            JSON_OBJECT('backfilled', TRUE)
        FROM post_log l
        JOIN scheduled_posts p ON p.id = l.post_id
        LEFT JOIN quotes q ON q.id = p.quote_id
        LEFT JOIN authors a ON a.id = q.author_id
        WHERE l.status = 'success'
        """
    )


def downgrade() -> None:
    # The table's own indexes go with it. Dropping them one by one first fails:
    # MySQL will not drop an index a foreign key still relies on.
    op.drop_table('published_posts')
