"""add a crop position to author photos

Where the crop window sits when a photo is cut to fit a card's photo box,
as 0-100 across and down. NULL is the centre, which is what every photo
rendered at before, so existing cards are unchanged.

Revision ID: c7f3a1b92d58
Revises: a9c4e7d20f13
Create Date: 2026-09-30 00:00:00.000000
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = 'c7f3a1b92d58'
down_revision: Union[str, None] = 'a9c4e7d20f13'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('author_images', sa.Column('focus_x', sa.SmallInteger(), nullable=True))
    op.add_column('author_images', sa.Column('focus_y', sa.SmallInteger(), nullable=True))


def downgrade() -> None:
    op.drop_column('author_images', 'focus_y')
    op.drop_column('author_images', 'focus_x')
