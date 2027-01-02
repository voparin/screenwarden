"""what runs on each device, and the update the parent asked for

Only adds nullable columns, so the previous version of the server keeps working.

Revision ID: b7d2f19c4e60
Revises: a41c7e0b52d9
Create Date: 2027-01-02

"""
from alembic import op
import sqlalchemy as sa


revision = 'b7d2f19c4e60'
down_revision = 'a41c7e0b52d9'
branch_labels = None
depends_on = None

COLUMNS = {
    'platform': sa.Text,
    'version': sa.Text,
    'update_id': sa.Text,
    'update_version': sa.Text,
    'update_requested_at': sa.DateTime,
    'update_error': sa.Text,
}


def upgrade() -> None:
    if op.get_bind().dialect.name == 'postgresql':
        # See the previous migration
        op.execute('LOCK TABLE devices IN ACCESS EXCLUSIVE MODE NOWAIT')
    for name, kind in COLUMNS.items():
        op.add_column('devices', sa.Column(name, kind(), nullable=True))


def downgrade() -> None:
    for name in COLUMNS:
        op.drop_column('devices', name)
