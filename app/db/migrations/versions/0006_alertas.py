"""alertas de negócios parados

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-11
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "alerta_negocio",
        sa.Column("id", sa.BigInteger, primary_key=True),
        sa.Column(
            "hubspot_deal_id",
            sa.String(32),
            sa.ForeignKey("funil_negocio.hubspot_deal_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("etapa_id", sa.String(64), nullable=False),
        sa.Column("entrou_na_etapa_em", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ciclo", sa.Integer, nullable=False),
        sa.Column("dias_parado", sa.Integer, nullable=False),
        sa.Column("limite_dias", sa.Integer, nullable=False),
        sa.Column("faixa_fit", sa.String(10), nullable=True),
        sa.Column("hubspot_tarefa_id", sa.String(32), nullable=True),
        sa.Column(
            "criado_em", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint(
            "hubspot_deal_id",
            "etapa_id",
            "entrou_na_etapa_em",
            "ciclo",
            name="uq_alerta_negocio_negocio_etapa_ciclo",
        ),
    )
    op.create_index("ix_alerta_negocio_hubspot_deal_id", "alerta_negocio", ["hubspot_deal_id"])
    op.create_index("ix_alerta_negocio_criado_em", "alerta_negocio", ["criado_em"])


def downgrade() -> None:
    op.drop_index("ix_alerta_negocio_criado_em", table_name="alerta_negocio")
    op.drop_index("ix_alerta_negocio_hubspot_deal_id", table_name="alerta_negocio")
    op.drop_table("alerta_negocio")
