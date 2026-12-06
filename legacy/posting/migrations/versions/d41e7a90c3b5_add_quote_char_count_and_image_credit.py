"""add quotes.char_count and author_images credit/license

quotes.char_count stores the length of the quote text so the Quotes page can
filter on it with an index, and overlong quotes can be pruned in bulk. Existing
rows are backfilled in place with CHAR_LENGTH(text) -- nothing is rebuilt.

author_images.credit / license record where a photo imported from Wikipedia
came from and under what licence.

Revision ID: d41e7a90c3b5
Revises: b3d85e1f6a07
Create Date: 2026-09-28 00:00:00.000000
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = 'd41e7a90c3b5'
down_revision: Union[str, None] = 'b3d85e1f6a07'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        'quotes',
        sa.Column('char_count', sa.Integer(), server_default='0', nullable=False),
    )
    op.execute("UPDATE quotes SET char_count = CHAR_LENGTH(text)")
    op.create_index('ix_quotes_char_count', 'quotes', ['char_count'])

    op.add_column('author_images', sa.Column('credit', sa.String(length=500), nullable=True))
    op.add_column('author_images', sa.Column('license', sa.String(length=100), nullable=True))


def downgrade() -> None:
    op.drop_column('author_images', 'license')
    op.drop_column('author_images', 'credit')
    op.drop_index('ix_quotes_char_count', table_name='quotes')
    op.drop_column('quotes', 'char_count')
