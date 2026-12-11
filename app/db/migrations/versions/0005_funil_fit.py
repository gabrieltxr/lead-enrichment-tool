"""funil: porte e fit do negócio

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-11
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

COLUNAS = ("faixa_porte", "fit_score", "faixa_fit", "faixa_fit_inicial")


def upgrade() -> None:
    op.add_column("funil_negocio", sa.Column("faixa_porte", sa.String(10), nullable=True))
    op.add_column("funil_negocio", sa.Column("fit_score", sa.Numeric(3, 2), nullable=True))
    op.add_column("funil_negocio", sa.Column("faixa_fit", sa.String(10), nullable=True))
    op.add_column("funil_negocio", sa.Column("faixa_fit_inicial", sa.String(10), nullable=True))


def downgrade() -> None:
    for coluna in reversed(COLUNAS):
        op.drop_column("funil_negocio", coluna)
