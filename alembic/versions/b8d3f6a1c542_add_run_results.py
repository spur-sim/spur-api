"""add run_results

Revision ID: b8d3f6a1c542
Revises: a4c1e9b27d36
Create Date: 2026-11-30 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = 'b8d3f6a1c542'
down_revision: Union[str, None] = 'a4c1e9b27d36'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'run_results',
        sa.Column('run_id', sa.UUID(), nullable=False),
        sa.Column('summary', postgresql.JSONB(), nullable=False),
        sa.Column('visits', postgresql.JSONB(), nullable=False),
        sa.ForeignKeyConstraint(['run_id'], ['simulation_runs.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('run_id'),
    )


def downgrade() -> None:
    op.drop_table('run_results')
