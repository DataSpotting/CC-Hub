"""add library_photos

Photos kept for reuse: picked on Compose, the edit page and in the meme maker.
The files live in media/library; this is their index. The meme templates that
were kept in app_settings are moved in at startup (library.absorb_meme_templates),
not here, because that means moving files as well as rows.

Revision ID: b8e1d4f27c60
Revises: d5e8b2f4a6c1
Create Date: 2026-10-04 00:00:00.000000
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = 'b8e1d4f27c60'
down_revision: Union[str, None] = 'd5e8b2f4a6c1'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'library_photos',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('file_name', sa.String(length=64), nullable=False),
        sa.Column('name', sa.String(length=120), nullable=False),
        sa.Column('sha256', sa.String(length=64), nullable=False),
        sa.Column('width', sa.Integer(), nullable=False),
        sa.Column('height', sa.Integer(), nullable=False),
        sa.Column('size_bytes', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
        sa.Column('last_used', sa.DateTime(), nullable=True),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('file_name'),
        sa.UniqueConstraint('sha256'),
    )
    op.create_index('ix_library_photos_last_used', 'library_photos', ['last_used'], unique=False)


def downgrade() -> None:
    op.drop_index('ix_library_photos_last_used', table_name='library_photos')
    op.drop_table('library_photos')
