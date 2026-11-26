"""catalog_skus: active flag, vendor_slug, perpetual, seat band

Revision ID: 0002
Revises: 0001
Create Date: 2026-11-27 03:00:00

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = '0002'
down_revision: Union[str, Sequence[str], None] = '0001'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('catalog_skus', sa.Column('vendor_slug', sa.Text(), nullable=True))
    op.add_column('catalog_skus', sa.Column('perpetual', sa.Boolean(), nullable=True))
    op.add_column('catalog_skus', sa.Column('seat_min', sa.Integer(), nullable=True))
    op.add_column('catalog_skus', sa.Column('seat_max', sa.Integer(), nullable=True))
    op.add_column('catalog_skus', sa.Column('active', sa.Boolean(), server_default=sa.text('true'), nullable=False))
    # carry over what the lane-11 loader kept in raw
    op.execute("UPDATE catalog_skus SET vendor_slug = raw->>'vendor_slug' WHERE raw ? 'vendor_slug'")
    op.execute("UPDATE catalog_skus SET active = false WHERE (raw->>'inactive')::boolean IS TRUE")
    op.create_index('ix_catalog_skus_vendor_slug', 'catalog_skus', ['vendor_slug'], unique=False)
    op.create_index('ix_catalog_skus_active', 'catalog_skus', ['active'], unique=False)


def downgrade() -> None:
    op.drop_index('ix_catalog_skus_active', table_name='catalog_skus')
    op.drop_index('ix_catalog_skus_vendor_slug', table_name='catalog_skus')
    for col in ('active', 'seat_max', 'seat_min', 'perpetual', 'vendor_slug'):
        op.drop_column('catalog_skus', col)
