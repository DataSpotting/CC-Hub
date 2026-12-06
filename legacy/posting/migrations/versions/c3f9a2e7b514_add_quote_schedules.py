"""add quote_schedules, and move the one schedule into it

The Automation page ran one schedule, configured in app_settings
("quote_automation"). It can now run several, each a quote_schedules row, and
each series row names its schedule in scheduled_posts.schedule_id.

The upgrade turns the stored configuration into schedule 1 -- same settings,
same on/off -- and points every post the old schedule made (its live head and
its history, all marked options.automation) at it, so the running series
carries on untouched. A single author_id becomes a list of one. The downgrade
writes the first schedule back as the single configuration.

Revision ID: c3f9a2e7b514
Revises: b8e1d4f27c60
Create Date: 2026-10-04 12:00:00.000000
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql

revision: str = 'c3f9a2e7b514'
down_revision: Union[str, None] = 'b8e1d4f27c60'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

OLD_KEY = 'quote_automation'


def _loads(value):
    if value is None:
        return None
    return value if isinstance(value, dict) else json.loads(value)


def upgrade() -> None:
    op.create_table(
        'quote_schedules',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('name', sa.String(length=80), nullable=False),
        sa.Column('enabled', sa.Boolean(), server_default='0', nullable=False),
        sa.Column('config', mysql.JSON(), nullable=False),
        sa.Column('posts_sent', sa.Integer(), server_default='0', nullable=False),
        sa.Column('started_at', sa.DateTime(), nullable=True),
        sa.Column('ended_at', sa.DateTime(), nullable=True),
        sa.Column('end_note', sa.String(length=255), nullable=True),
        sa.Column('created_at', sa.DateTime(), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=False),
        sa.PrimaryKeyConstraint('id'),
    )
    op.add_column('scheduled_posts', sa.Column('schedule_id', sa.Integer(), nullable=True))
    op.create_foreign_key(
        'fk_scheduled_posts_schedule', 'scheduled_posts', 'quote_schedules',
        ['schedule_id'], ['id'], ondelete='SET NULL',
    )
    op.create_index('ix_scheduled_posts_schedule', 'scheduled_posts', ['schedule_id', 'status'], unique=False)

    bind = op.get_bind()
    stored = bind.execute(
        sa.text("SELECT value FROM app_settings WHERE `key` = :k"), {"k": OLD_KEY}
    ).scalar()
    config = _loads(stored)
    flagged = bind.execute(
        sa.text("SELECT COUNT(*) FROM scheduled_posts WHERE JSON_EXTRACT(options, '$.automation') = true")
    ).scalar()
    if config is None and not flagged:
        return  # never used: nothing to move

    config = dict(config or {})
    author = config.pop('author_id', None)
    config.setdefault('author_ids', [author] if author is not None else [])
    config.setdefault('author_fields', [])
    # Equal turns per author from now on, as the operator chose.
    config.setdefault('rotation', 'authors')
    enabled = bool(config.get('enabled'))
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    result = bind.execute(
        sa.text(
            "INSERT INTO quote_schedules (name, enabled, config, posts_sent, started_at) "
            "VALUES (:name, :enabled, :config, 0, :started)"
        ),
        {"name": "Quote schedule", "enabled": enabled, "config": json.dumps(config),
         "started": now if enabled else None},
    )
    schedule_id = result.lastrowid
    bind.execute(
        sa.text(
            "UPDATE scheduled_posts SET schedule_id = :id "
            "WHERE JSON_EXTRACT(options, '$.automation') = true"
        ),
        {"id": schedule_id},
    )
    bind.execute(sa.text("DELETE FROM app_settings WHERE `key` = :k"), {"k": OLD_KEY})


def downgrade() -> None:
    bind = op.get_bind()
    first = bind.execute(
        sa.text("SELECT enabled, config FROM quote_schedules ORDER BY id LIMIT 1")
    ).first()
    if first is not None:
        config = dict(_loads(first.config) or {})
        authors = config.pop('author_ids', None) or []
        config['author_id'] = authors[0] if authors else None
        config['enabled'] = bool(first.enabled)
        bind.execute(sa.text("DELETE FROM app_settings WHERE `key` = :k"), {"k": OLD_KEY})
        bind.execute(
            sa.text("INSERT INTO app_settings (`key`, value) VALUES (:k, :v)"),
            {"k": OLD_KEY, "v": json.dumps(config)},
        )
    # The key before its index: MySQL will not drop an index a key still uses.
    op.drop_constraint('fk_scheduled_posts_schedule', 'scheduled_posts', type_='foreignkey')
    op.drop_index('ix_scheduled_posts_schedule', table_name='scheduled_posts')
    op.drop_column('scheduled_posts', 'schedule_id')
    op.drop_table('quote_schedules')
