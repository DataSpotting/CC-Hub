"""add the custom_card content type

A quote card made from the operator's own photo and a quote they typed, not
from the quotes table. Widening a native MySQL ENUM is an ALTER of the column;
existing values are untouched.

Revision ID: a9c4e7d20f13
Revises: f2b6d1a83c94
Create Date: 2026-09-30 00:00:00.000000
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = 'a9c4e7d20f13'
down_revision: Union[str, None] = 'f2b6d1a83c94'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_OLD = ('custom_text', 'quote', 'video', 'quote_image', 'news_link', 'image')
_NEW = _OLD + ('custom_card',)


def upgrade() -> None:
    op.alter_column(
        'scheduled_posts',
        'content_type',
        existing_type=sa.Enum(*_OLD, name='content_type'),
        type_=sa.Enum(*_NEW, name='content_type'),
        existing_nullable=False,
    )


def downgrade() -> None:
    # A custom card has no home in the old enum; a captioned image is closest.
    op.execute("UPDATE scheduled_posts SET content_type = 'image' WHERE content_type = 'custom_card'")
    op.alter_column(
        'scheduled_posts',
        'content_type',
        existing_type=sa.Enum(*_NEW, name='content_type'),
        type_=sa.Enum(*_OLD, name='content_type'),
        existing_nullable=False,
    )
