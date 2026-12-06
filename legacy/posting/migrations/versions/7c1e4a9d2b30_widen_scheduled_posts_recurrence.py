"""widen scheduled_posts.recurrence

String(100) could not hold the schedules the Automation page already let the
operator build. MAX_SLOTS permits 24 times a day, which encodes to 150
characters as `@slots ...`, and the longest legal pattern -- every day of the
month plus the last, at 24 times -- reaches 251. Saving one raised a DataError
the route did not catch, so the operator got a 500 while the settings blob had
already been committed: the Automation page then showed a schedule the
scheduler was not running.

512 leaves room for any combination the UI can produce. The index on this
column stays within InnoDB's limit at utf8mb4 (512 * 4 = 2048 bytes < 3072).

Revision ID: 7c1e4a9d2b30
Revises: 02811187890a
Create Date: 2026-09-22 06:10:00.000000
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = '7c1e4a9d2b30'
down_revision: Union[str, None] = '02811187890a'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.alter_column(
        'scheduled_posts',
        'recurrence',
        existing_type=sa.String(length=100),
        type_=sa.String(length=512),
        existing_nullable=True,
    )


def downgrade() -> None:
    # Rows written since the upgrade may not fit; MySQL truncates or errors
    # depending on sql_mode, so this is only safe on a database that never
    # stored a long schedule.
    op.alter_column(
        'scheduled_posts',
        'recurrence',
        existing_type=sa.String(length=512),
        type_=sa.String(length=100),
        existing_nullable=True,
    )
