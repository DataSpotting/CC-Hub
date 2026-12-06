"""drop weekly_digests

The Analytics page and its weekly digest moved to the metrics app (the
operator's decision, 2026-11-05), whose weekly brief works any week out when it
is opened, so nothing here needs keeping.

Revision ID: c6e2a8d40f17
Revises: b4d7e1a92c36
Create Date: 2026-11-05 00:00:00.000000
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql

revision: str = 'c6e2a8d40f17'
down_revision: Union[str, None] = 'b4d7e1a92c36'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.drop_table('weekly_digests')


def downgrade() -> None:
    # The table comes back empty: the digests it held are not kept anywhere.
    op.create_table(
        'weekly_digests',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('week_start', sa.Date(), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('data', mysql.JSON(), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('week_start', name='uq_weekly_digests_week'),
    )
