"""funil de vendas: etapas, negócios, movimentos e estado da sincronização

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-11
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _agora():
    return sa.func.now()


def upgrade() -> None:
    op.create_table(
        "funil_etapa",
        sa.Column("pipeline_id", sa.String(64), primary_key=True),
        sa.Column("etapa_id", sa.String(64), primary_key=True),
        sa.Column("pipeline_nome", sa.String(200), nullable=False),
        sa.Column("etapa_nome", sa.String(200), nullable=False),
        sa.Column("ordem", sa.Integer, nullable=False),
        sa.Column("probabilidade", sa.Numeric(3, 2), nullable=True),
        sa.Column("tipo", sa.String(10), nullable=False),
        sa.Column("arquivada", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column(
            "atualizado_em", sa.DateTime(timezone=True), nullable=False, server_default=_agora()
        ),
        sa.CheckConstraint("tipo IN ('aberta', 'ganha', 'perdida')", name="ck_funil_etapa_tipo"),
    )
    op.create_table(
        "funil_negocio",
        sa.Column("hubspot_deal_id", sa.String(32), primary_key=True),
        sa.Column("pipeline_id", sa.String(64), nullable=False),
        sa.Column("etapa_id", sa.String(64), nullable=False),
        sa.Column("entrou_na_etapa_em", sa.DateTime(timezone=True), nullable=True),
        sa.Column("dono_id", sa.String(32), nullable=True),
        sa.Column("valor", sa.Numeric(18, 2), nullable=True),
        sa.Column("moeda", sa.String(3), nullable=True),
        sa.Column("criado_em", sa.DateTime(timezone=True), nullable=True),
        sa.Column("fechado_em", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ultima_atividade_em", sa.DateTime(timezone=True), nullable=True),
        sa.Column("proxima_atividade_em", sa.DateTime(timezone=True), nullable=True),
        sa.Column("empresa_id", sa.String(32), nullable=True),
        sa.Column("contato_id", sa.String(32), nullable=True),
        sa.Column("modificado_em", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "sincronizado_em", sa.DateTime(timezone=True), nullable=False, server_default=_agora()
        ),
    )
    op.create_index("ix_funil_negocio_pipeline_etapa", "funil_negocio", ["pipeline_id", "etapa_id"])
    op.create_table(
        "funil_movimento",
        sa.Column("id", sa.BigInteger, primary_key=True),
        sa.Column(
            "hubspot_deal_id",
            sa.String(32),
            sa.ForeignKey("funil_negocio.hubspot_deal_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("etapa_id", sa.String(64), nullable=False),
        sa.Column("entrou_em", sa.DateTime(timezone=True), nullable=False),
        sa.Column("saiu_em", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint(
            "hubspot_deal_id", "etapa_id", "entrou_em", name="uq_funil_movimento_negocio_etapa_data"
        ),
    )
    op.create_index("ix_funil_movimento_hubspot_deal_id", "funil_movimento", ["hubspot_deal_id"])
    op.create_table(
        "funil_sincronizacao",
        sa.Column("nome", sa.String(50), primary_key=True),
        sa.Column("cursor_modificado_em", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ultima_execucao_em", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ultima_reconciliacao_em", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_table("funil_sincronizacao")
    op.drop_index("ix_funil_movimento_hubspot_deal_id", table_name="funil_movimento")
    op.drop_table("funil_movimento")
    op.drop_index("ix_funil_negocio_pipeline_etapa", table_name="funil_negocio")
    op.drop_table("funil_negocio")
    op.drop_table("funil_etapa")
