"""children, and which devices and device users are theirs

Only adds nullable columns, so the previous version of the server keeps working.

Revision ID: a41c7e0b52d9
Revises: 6d00c50941c3
Create Date: 2026-12-29

"""
from alembic import op
import sqlalchemy as sa


revision = 'a41c7e0b52d9'
down_revision = '6d00c50941c3'
branch_labels = None
depends_on = None

TABLES = ('devices', 'pairing_codes', 'child_users')


def upgrade() -> None:
    if op.get_bind().dialect.name == 'postgresql':
        # All locks at once and without waiting, or this could deadlock with the
        # requests the previous server version is answering. db/migrate.py retries.
        op.execute('LOCK TABLE families, devices, pairing_codes, child_users IN ACCESS EXCLUSIVE MODE NOWAIT')
    op.create_table(
        'children',
        sa.Column('id', sa.String(), nullable=False),
        sa.Column('family_id', sa.String(), nullable=False),
        sa.Column('name', sa.Text(), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(['family_id'], ['families.id']),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('family_id', 'name'),
    )
    for table in TABLES:
        with op.batch_alter_table(table) as batch:  # SQLite cannot add a foreign key otherwise
            batch.add_column(sa.Column('child_id', sa.String(), nullable=True))
            batch.create_foreign_key(f'{table}_child_id_fkey', 'children', ['child_id'], ['id'])


def downgrade() -> None:
    for table in TABLES:
        with op.batch_alter_table(table) as batch:
            batch.drop_constraint(f'{table}_child_id_fkey', type_='foreignkey')
            batch.drop_column('child_id')
    op.drop_table('children')
