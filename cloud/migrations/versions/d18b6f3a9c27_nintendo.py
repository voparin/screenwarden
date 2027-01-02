"""the parent's Nintendo account

Only adds a table, so the previous version of the server keeps working.

Revision ID: d18b6f3a9c27
Revises: c93e5a7d1f08
Create Date: 2027-01-02

"""
from alembic import op
import sqlalchemy as sa


revision = 'd18b6f3a9c27'
down_revision = 'c93e5a7d1f08'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'nintendo_accounts',
        sa.Column('id', sa.String(), nullable=False),
        sa.Column('family_id', sa.String(), nullable=False),
        sa.Column('token', sa.Text(), nullable=False),
        sa.Column('children', sa.JSON(), nullable=False),
        sa.Column('consoles', sa.JSON(), nullable=True),
        sa.Column('read_at', sa.DateTime(), nullable=True),
        sa.Column('ask_at', sa.DateTime(), nullable=True),
        sa.Column('error', sa.Text(), nullable=True),
        sa.ForeignKeyConstraint(['family_id'], ['families.id']),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('family_id'),
    )


def downgrade() -> None:
    op.drop_table('nintendo_accounts')
