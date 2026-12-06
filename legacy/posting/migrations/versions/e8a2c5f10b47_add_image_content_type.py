"""add the image content type

A photo with an optional caption and no quote card. Widening a native MySQL
ENUM is an ALTER of the column; existing values are untouched.

Revision ID: e8a2c5f10b47
Revises: d41e7a90c3b5
Create Date: 2026-09-28 00:00:00.000000
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = 'e8a2c5f10b47'
down_revision: Union[str, None] = 'd41e7a90c3b5'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_OLD = ('custom_text', 'quote', 'video', 'quote_image', 'news_link')
_NEW = _OLD + ('image',)


def upgrade() -> None:
    op.alter_column(
        'scheduled_posts',
        'content_type',
        existing_type=sa.Enum(*_OLD, name='content_type'),
        type_=sa.Enum(*_NEW, name='content_type'),
        existing_nullable=False,
    )


def downgrade() -> None:
    # An image post has no home in the old enum; a captioned photo is closest
    # to custom text with an attachment.
    op.execute("UPDATE scheduled_posts SET content_type = 'custom_text' WHERE content_type = 'image'")
    op.alter_column(
        'scheduled_posts',
        'content_type',
        existing_type=sa.Enum(*_NEW, name='content_type'),
        type_=sa.Enum(*_OLD, name='content_type'),
        existing_nullable=False,
    )
