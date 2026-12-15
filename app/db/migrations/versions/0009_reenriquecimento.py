"""reenriquecimento: vários eventos por contato, gatilho e chave consultada

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-15

Até aqui, um contato tinha um único evento (UNIQUE em hubspot_contact_id).
Com o reenriquecimento, uma mudança de CNPJ ou de e-mail abre um evento novo.
A idempotência passa a ser:
- no máximo um evento aberto (pendente ou processando) por contato (índice
  único parcial);
- criação de contato só entra se o contato não tem evento nenhum;
- mudança só entra se a chave nova (CNPJ ou domínio) for diferente da que o
  último evento consultou.

O downgrade recria o UNIQUE e falha se já houver mais de um evento por
contato.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "enriquecimento_evento",
        sa.Column("gatilho", sa.String(10), nullable=False, server_default="criacao"),
    )
    op.create_check_constraint(
        "ck_enriquecimento_evento_gatilho",
        "enriquecimento_evento",
        "gatilho IN ('criacao', 'cnpj', 'email')",
    )
    op.add_column("enriquecimento_evento", sa.Column("cnpj_consultado", sa.String(14)))
    op.add_column("enriquecimento_evento", sa.Column("dominio_consultado", sa.String(253)))
    op.drop_constraint(
        "uq_enriquecimento_evento_hubspot_contact_id", "enriquecimento_evento", type_="unique"
    )
    op.create_index(
        "ix_enriquecimento_evento_hubspot_contact_id", "enriquecimento_evento",
        ["hubspot_contact_id", "id"],
    )
    op.create_index(
        "uq_enriquecimento_evento_contato_aberto", "enriquecimento_evento",
        ["hubspot_contact_id"], unique=True,
        postgresql_where=sa.text("status IN ('pendente', 'processando')"),
    )


def downgrade() -> None:
    op.drop_index("uq_enriquecimento_evento_contato_aberto", "enriquecimento_evento")
    op.drop_index("ix_enriquecimento_evento_hubspot_contact_id", "enriquecimento_evento")
    op.create_unique_constraint(
        "uq_enriquecimento_evento_hubspot_contact_id", "enriquecimento_evento",
        ["hubspot_contact_id"],
    )
    op.drop_column("enriquecimento_evento", "dominio_consultado")
    op.drop_column("enriquecimento_evento", "cnpj_consultado")
    op.drop_constraint("ck_enriquecimento_evento_gatilho", "enriquecimento_evento", type_="check")
    op.drop_column("enriquecimento_evento", "gatilho")
