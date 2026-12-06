"""add account_snapshots

A follower count per platform per day, so growth can be charted on the
Analytics page. Profile visits are not collected: only Meta offers them and
only some accounts have the permission.

Revision ID: a9c4e7d13b58
Revises: d7a4c1e93f25
Create Date: 2026-10-13 00:00:00.000000
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = 'a9c4e7d13b58'
down_revision: Union[str, None] = 'd7a4c1e93f25'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'account_snapshots',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('platform', sa.String(length=50), nullable=False),
        sa.Column('day', sa.Date(), nullable=False),
        sa.Column('taken_at', sa.DateTime(), nullable=False),
        sa.Column('followers', sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('platform', 'day', name='uq_account_snapshots_platform_day'),
    )


def downgrade() -> None:
    op.drop_table('account_snapshots')
