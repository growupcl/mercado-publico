"""ofertas de las licitaciones en que ofertaron los clientes (posición competitiva) e índice por RUT en precios

Revision ID: 0018
Revises: 0017
Create Date: 2026-12-18 17:30:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '0018'
down_revision: Union[str, Sequence[str], None] = '0017'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        'ofertas',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('codigo_licitacion', sa.String(length=40), nullable=False),
        sa.Column('nombre_licitacion', sa.Text(), nullable=False),
        sa.Column('estado_licitacion', sa.String(length=60), nullable=False),
        sa.Column('organismo', sa.Text(), nullable=False),
        sa.Column('region', sa.String(length=120), nullable=False),
        sa.Column('oferentes', sa.Integer(), nullable=True),
        sa.Column('linea', sa.Integer(), nullable=False),
        sa.Column('codigo_producto', sa.String(length=20), nullable=False),
        sa.Column('producto', sa.Text(), nullable=False),
        sa.Column('unidad', sa.String(length=60), nullable=False),
        sa.Column('cantidad', sa.Float(), nullable=True),
        sa.Column('proveedor_rut', sa.String(length=20), nullable=False),
        sa.Column('proveedor_nombre', sa.Text(), nullable=False),
        sa.Column('precio_unitario', sa.Float(), nullable=True),
        sa.Column('aceptada', sa.Boolean(), nullable=False),
        sa.Column('seleccionada', sa.Boolean(), nullable=False),
        sa.Column('monto_adjudicado', sa.Float(), nullable=True),
        sa.Column('fecha', sa.DateTime(), nullable=True),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(op.f('ix_ofertas_codigo_licitacion'), 'ofertas', ['codigo_licitacion'], unique=False)
    op.create_index(op.f('ix_ofertas_proveedor_rut'), 'ofertas', ['proveedor_rut'], unique=False)
    op.create_index(op.f('ix_ofertas_fecha'), 'ofertas', ['fecha'], unique=False)
    # "Tus clientes" busca las órdenes de compra por el RUT del proveedor (una base creada con create_all ya lo trae).
    existentes = {i["name"] for i in sa.inspect(op.get_bind()).get_indexes('precios')}
    if 'ix_precios_proveedor_rut' not in existentes:
        op.create_index(op.f('ix_precios_proveedor_rut'), 'precios', ['proveedor_rut'], unique=False)


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index(op.f('ix_precios_proveedor_rut'), table_name='precios')
    op.drop_index(op.f('ix_ofertas_fecha'), table_name='ofertas')
    op.drop_index(op.f('ix_ofertas_proveedor_rut'), table_name='ofertas')
    op.drop_index(op.f('ix_ofertas_codigo_licitacion'), table_name='ofertas')
    op.drop_table('ofertas')
