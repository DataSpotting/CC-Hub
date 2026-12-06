"""The metrics tables

The metrics app's schema as it stood after its 17 MySQL migrations, in a
PostgreSQL schema of its own, ``metrics``, with the rows those migrations seeded.
The SQL is in ``migrations/sql/0003_metrics.sql``; the reasons for the schema and
the type changes are in CLAUDE.md ("Metrics on PostgreSQL").

Revision ID: 0003_metrics
Revises: 0002_curator
Create Date: 2026-12-06
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Sequence, Union

from alembic import op

revision: str = '0003_metrics'
down_revision: Union[str, None] = '0002_curator'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SQL = Path(__file__).resolve().parents[1] / "sql" / "0003_metrics.sql"


def _statements(sql: str) -> list[str]:
    # Kept here rather than imported from hub.metrics.schema: a revision must keep
    # doing what it did when it was written, whatever the app's code becomes.
    lines = [ln for ln in sql.splitlines() if not ln.lstrip().startswith("--")]
    parts = re.split(r";[ \t]*\n", "\n".join(lines) + "\n")
    return [p.strip() for p in parts if p.strip()]


def upgrade() -> None:
    op.execute("CREATE SCHEMA metrics")
    op.execute("SET LOCAL search_path TO metrics, public")
    for stmt in _statements(SQL.read_text()):
        op.execute(stmt)
    op.execute("SET LOCAL search_path TO public")


def downgrade() -> None:
    op.execute("DROP SCHEMA metrics CASCADE")
