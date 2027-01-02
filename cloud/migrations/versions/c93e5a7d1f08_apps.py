"""how long each app was in use on a day, and the one in use now

Only adds nullable columns, so the previous version of the server keeps working.

Revision ID: c93e5a7d1f08
Revises: b7d2f19c4e60
Create Date: 2027-01-02

"""
from alembic import op
import sqlalchemy as sa


revision = 'c93e5a7d1f08'
down_revision = 'b7d2f19c4e60'
branch_labels = None
depends_on = None


def upgrade() -> None:
    if op.get_bind().dialect.name == 'postgresql':
        # See a41c7e0b52d9
        op.execute('LOCK TABLE child_users, daily_usage_mirror IN ACCESS EXCLUSIVE MODE NOWAIT')
    op.add_column('child_users', sa.Column('current_app', sa.Text(), nullable=True))
    op.add_column('daily_usage_mirror', sa.Column('apps', sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column('daily_usage_mirror', 'apps')
    op.drop_column('child_users', 'current_app')
