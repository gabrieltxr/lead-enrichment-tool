"""campos da consulta paga, para reaproveitar em nova tentativa

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-15

Quando o evento falha depois da consulta paga (na gravação no HubSpot ou na
nota), a nova tentativa reaproveita o que a fonte já devolveu em vez de gastar
outro crédito. Só fontes pagas guardam os campos; somem com o evento no expurgo.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "enriquecimento_consulta", sa.Column("campos", postgresql.JSONB, nullable=True)
    )


def downgrade() -> None:
    op.drop_column("enriquecimento_consulta", "campos")
