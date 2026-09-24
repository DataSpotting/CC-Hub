"""add quotes.source and authors.field

The Goodreads-era CSV carries a third column -- the book or speech a quote
came from -- which had nowhere to go. Stored so the dashboard can answer
"where is this from"; never rendered on the card.

authors.field records what an author is known for, so the rotation can later
be pointed at one area (Self-Help, Creative Craft) rather than everyone.
VARCHAR rather than ENUM: adding a category should not need a migration.

Revision ID: 9a1f3c7d24b8
Revises: 7c4b1e9a0d52
Create Date: 2026-09-24 00:00:00.000000
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = '9a1f3c7d24b8'
down_revision: Union[str, None] = '7c4b1e9a0d52'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('quotes', sa.Column('source', sa.String(length=500), nullable=True))
    op.add_column('authors', sa.Column('field', sa.String(length=40), nullable=True))


def downgrade() -> None:
    op.drop_column('authors', 'field')
    op.drop_column('quotes', 'source')
