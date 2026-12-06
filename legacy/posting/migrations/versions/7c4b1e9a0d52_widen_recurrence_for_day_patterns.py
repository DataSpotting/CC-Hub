"""widen scheduled_posts.recurrence for day patterns

A cron expression fits in 100 characters comfortably. A day pattern does not:
24 time slots with every day of the month ticked is roughly 250, and MySQL 8
runs STRICT_TRANS_TABLES by default, so the insert errors rather than
truncating. 500 leaves headroom for the rules still to come.

Revision ID: 7c4b1e9a0d52
Revises: 02811187890a
Create Date: 2026-09-22 00:00:00.000000
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = '7c4b1e9a0d52'
down_revision: Union[str, None] = '02811187890a'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.alter_column(
        'scheduled_posts',
        'recurrence',
        existing_type=sa.String(length=100),
        type_=sa.String(length=500),
        existing_nullable=True,
    )


def downgrade() -> None:
    # MySQL is in strict mode, so this does not truncate -- it fails outright
    # with "Data too long" if any row still holds a pattern over 100
    # characters. Shorten or delete those schedules before downgrading.
    op.alter_column(
        'scheduled_posts',
        'recurrence',
        existing_type=sa.String(length=500),
        type_=sa.String(length=100),
        existing_nullable=True,
    )
