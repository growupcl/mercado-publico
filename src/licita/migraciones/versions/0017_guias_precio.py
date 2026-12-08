"""guía de precios ya calculada por la tarea diaria (el sitio solo la lee)

Revision ID: 0017
Revises: 0016
Create Date: 2026-12-08 19:45:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '0017'
down_revision: Union[str, Sequence[str], None] = '0016'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        'guias_precio',
        sa.Column('codigo', sa.String(length=20), nullable=False),
        sa.Column('nombre', sa.Text(), nullable=False),
        sa.Column('compras', sa.Integer(), nullable=False),
        sa.Column('datos', sa.JSON(), nullable=False),
        sa.Column('calculada_en', sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint('codigo'),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table('guias_precio')
