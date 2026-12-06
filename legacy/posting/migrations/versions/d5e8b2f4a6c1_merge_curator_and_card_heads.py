"""merge the curator's external_ref with the custom-card and photo-focus line

Both branches grew from add_published_posts at the same time:
scheduled_posts.external_ref (the news curator's idempotency key) on one side,
the custom_card content type and author photo focus on the other. They touch
different tables, so this only joins them; nothing runs.

Revision ID: d5e8b2f4a6c1
Revises: a7d3e5c91f20, c7f3a1b92d58
Create Date: 2026-10-01 00:00:00.000000
"""
from __future__ import annotations

from typing import Sequence, Union

revision: str = 'd5e8b2f4a6c1'
down_revision: Union[str, Sequence[str], None] = ('a7d3e5c91f20', 'c7f3a1b92d58')
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
