"""add post_tests

A/B tests: posts that are the same idea done differently, grouped into
versions, so how each did can be compared and tests that changed the same
thing pooled.

Revision ID: a7c3e9b51d28
Revises: e5b2c8f13a47
Create Date: 2026-11-23 00:00:00.000000
"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql

revision: str = 'a7c3e9b51d28'
down_revision: Union[str, None] = 'e5b2c8f13a47'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'post_tests',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('name', sa.String(length=200), nullable=False),
        sa.Column('change_kind', sa.String(length=30), nullable=False),
        sa.Column('expectation', sa.Text(), nullable=True),
        sa.Column('status', sa.String(length=20), server_default='open', nullable=False),
        sa.Column('excluded', sa.Boolean(), server_default='0', nullable=False),
        sa.Column('excluded_reason', sa.String(length=300), nullable=True),
        sa.Column('source', sa.String(length=20), server_default='manual', nullable=False),
        sa.Column('external_ref', sa.String(length=64), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('closed_at', sa.DateTime(), nullable=True),
        sa.Column('verdict', mysql.JSON(), nullable=True),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('external_ref'),
    )
    op.create_index('ix_post_tests_status', 'post_tests', ['status'])
    op.create_table(
        'post_test_variants',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('test_id', sa.Integer(), nullable=False),
        sa.Column('label', sa.String(length=5), nullable=False),
        sa.Column('description', sa.String(length=300), nullable=True),
        sa.ForeignKeyConstraint(['test_id'], ['post_tests.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('test_id', 'label', name='uq_post_test_variant_label'),
    )
    op.create_table(
        'post_test_members',
        sa.Column('id', sa.Integer(), autoincrement=True, nullable=False),
        sa.Column('test_id', sa.Integer(), nullable=False),
        sa.Column('variant_id', sa.Integer(), nullable=False),
        sa.Column('published_post_id', sa.Integer(), nullable=True),
        sa.Column('scheduled_post_id', sa.Integer(), nullable=True),
        sa.ForeignKeyConstraint(['test_id'], ['post_tests.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['variant_id'], ['post_test_variants.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['published_post_id'], ['published_posts.id'], ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['scheduled_post_id'], ['scheduled_posts.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('test_id', 'published_post_id', name='uq_post_test_member_published'),
        sa.UniqueConstraint('test_id', 'scheduled_post_id', name='uq_post_test_member_scheduled'),
    )


def downgrade() -> None:
    op.drop_table('post_test_members')
    op.drop_table('post_test_variants')
    op.drop_table('post_tests')
