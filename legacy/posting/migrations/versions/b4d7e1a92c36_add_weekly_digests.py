"""add weekly_digests

One frozen summary per local week (Monday start), written by the daily refill
and shown on the Analytics digest page.

Revision ID: b4d7e1a92c36
Revises: a9c4e7d13b58
Create Date: 2026-10-14 00:00:00.000000
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql

revision: str = 'b4d7e1a92c36'
down_revision: Union[str, None] = 'a9c4e7d13b58'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'weekly_digests',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('week_start', sa.Date(), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('data', mysql.JSON(), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('week_start', name='uq_weekly_digests_week'),
    )


def downgrade() -> None:
    op.drop_table('weekly_digests')
