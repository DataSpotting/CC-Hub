"""merge the two recurrence-widening branches

Two sessions found that scheduled_posts.recurrence was too narrow and each
widened it off the same parent: 7c4b1e9a0d52 to 500 (with 9a1f3c7d24b8 chained
after it) and 7c1e4a9d2b30 to 512. Merged, that is two heads, and
`alembic upgrade head` refuses to run.

Neither parent can be dropped: real databases are already stamped with
revisions from one side or the other. So this joins them and then sets the
width explicitly. Whichever parent ran last would otherwise decide the final
width -- the two run in no fixed order, and the 500 one running second would
narrow a 512 column back down.

Revision ID: b3d85e1f6a07
Revises: 9a1f3c7d24b8, 7c1e4a9d2b30
Create Date: 2026-09-24 00:00:00.000000
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = 'b3d85e1f6a07'
down_revision: Union[str, Sequence[str], None] = ('9a1f3c7d24b8', '7c1e4a9d2b30')
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.alter_column(
        'scheduled_posts',
        'recurrence',
        type_=sa.String(length=512),
        existing_nullable=True,
    )


def downgrade() -> None:
    # Back to the two heads, each of which already leaves the column wide
    # enough for anything it stored; nothing to undo here.
    pass
