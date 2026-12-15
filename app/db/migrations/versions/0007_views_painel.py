"""views do painel (schema painel), lidas pelo Power BI

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-11

O Power BI lê só estas views, com um usuário que só tem SELECT no schema
painel (ver docs/painel-power-bi.md). Nenhuma delas expõe a tabela de eventos
nem ID de contato: a auditoria aparece só em contagens por dia.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

VIEWS = {
    "dim_etapa": """
        SELECT
            pipeline_id || '|' || etapa_id AS chave_etapa,
            pipeline_id, pipeline_nome, etapa_id, etapa_nome, ordem, tipo,
            probabilidade, arquivada
        FROM funil_etapa
    """,
    "fato_negocio": """
        SELECT
            n.hubspot_deal_id AS negocio_id,
            n.pipeline_id || '|' || n.etapa_id AS chave_etapa,
            n.pipeline_id, n.etapa_id,
            CASE e.tipo WHEN 'ganha' THEN 'ganho' WHEN 'perdida' THEN 'perdido'
                ELSE 'aberto' END AS situacao,
            n.dono_id, n.valor, n.moeda,
            n.criado_em, n.fechado_em, n.entrou_na_etapa_em,
            CASE WHEN n.entrou_na_etapa_em IS NOT NULL
                THEN floor(extract(epoch FROM now() - n.entrou_na_etapa_em) / 86400)::int
            END AS dias_na_etapa,
            n.ultima_atividade_em, n.proxima_atividade_em,
            COALESCE(n.faixa_porte, 'sem porte') AS faixa_porte,
            n.fit_score,
            COALESCE(n.faixa_fit, 'sem fit') AS faixa_fit,
            COALESCE(n.faixa_fit_inicial, 'sem fit') AS faixa_fit_inicial,
            EXISTS (
                SELECT 1 FROM alerta_negocio a
                WHERE a.hubspot_deal_id = n.hubspot_deal_id
                  AND a.etapa_id = n.etapa_id
                  AND a.entrou_na_etapa_em = n.entrou_na_etapa_em
            ) AS alertado_na_etapa_atual,
            n.sincronizado_em
        FROM funil_negocio n
        LEFT JOIN funil_etapa e
            ON e.pipeline_id = n.pipeline_id AND e.etapa_id = n.etapa_id
    """,
    "fato_movimento": """
        SELECT
            m.hubspot_deal_id AS negocio_id,
            n.pipeline_id || '|' || m.etapa_id AS chave_etapa,
            n.pipeline_id, m.etapa_id,
            m.entrou_em, m.saiu_em,
            m.saiu_em IS NOT NULL AS encerrado,
            round((extract(epoch FROM COALESCE(m.saiu_em, now()) - m.entrou_em) / 86400)::numeric, 1)
                AS dias
        FROM funil_movimento m
        JOIN funil_negocio n ON n.hubspot_deal_id = m.hubspot_deal_id
    """,
    "fato_alerta": """
        SELECT
            a.id AS alerta_id,
            a.hubspot_deal_id AS negocio_id,
            n.pipeline_id || '|' || a.etapa_id AS chave_etapa,
            a.criado_em, a.dias_parado, a.limite_dias,
            COALESCE(a.faixa_fit, 'sem fit') AS faixa_fit,
            a.hubspot_tarefa_id IS NOT NULL AS tarefa_criada
        FROM alerta_negocio a
        JOIN funil_negocio n ON n.hubspot_deal_id = a.hubspot_deal_id
    """,
    # Quantos negócios já passaram por cada etapa (base do gráfico de funil).
    "funil_por_etapa": """
        SELECT
            e.pipeline_id || '|' || e.etapa_id AS chave_etapa,
            e.pipeline_nome, e.etapa_nome, e.ordem, e.tipo,
            (SELECT count(DISTINCT m.hubspot_deal_id)
               FROM funil_movimento m
               JOIN funil_negocio x ON x.hubspot_deal_id = m.hubspot_deal_id
              WHERE m.etapa_id = e.etapa_id AND x.pipeline_id = e.pipeline_id
            ) AS negocios_que_passaram,
            (SELECT count(*) FROM funil_negocio n
              WHERE n.pipeline_id = e.pipeline_id AND n.etapa_id = e.etapa_id
            ) AS negocios_na_etapa
        FROM funil_etapa e
        WHERE NOT e.arquivada
    """,
    # Feedback loop (seção 4.3 do README): o fit de entrada prevê a conversão?
    "fit_resultado": """
        SELECT
            COALESCE(n.faixa_fit_inicial, 'sem fit') AS faixa_fit_inicial,
            COALESCE(n.faixa_porte, 'sem porte') AS faixa_porte,
            count(*) FILTER (WHERE e.tipo = 'ganha') AS ganhos,
            count(*) FILTER (WHERE e.tipo = 'perdida') AS perdidos,
            count(*) FILTER (WHERE e.tipo = 'aberta' OR e.tipo IS NULL) AS abertos,
            round(
                count(*) FILTER (WHERE e.tipo = 'ganha')::numeric
                / NULLIF(count(*) FILTER (WHERE e.tipo IN ('ganha', 'perdida')), 0), 2
            ) AS taxa_ganho,
            count(*) FILTER (WHERE EXISTS (
                SELECT 1 FROM alerta_negocio a WHERE a.hubspot_deal_id = n.hubspot_deal_id
            )) AS negocios_com_alerta
        FROM funil_negocio n
        LEFT JOIN funil_etapa e
            ON e.pipeline_id = n.pipeline_id AND e.etapa_id = n.etapa_id
        GROUP BY 1, 2
    """,
    # Saúde do enriquecimento por dia (fuso de Brasília) e fonte, só contagens.
    "enriquecimento_por_dia": """
        SELECT
            (c.consultado_em AT TIME ZONE 'America/Sao_Paulo')::date AS dia,
            c.fonte, c.resultado, count(*) AS consultas
        FROM enriquecimento_consulta c
        GROUP BY 1, 2, 3
    """,
    "campos_por_dia": """
        SELECT
            (ev.recebido_em AT TIME ZONE 'America/Sao_Paulo')::date AS dia,
            c.campo, c.fonte, c.aplicado, COALESCE(c.motivo, '') AS motivo,
            count(*) AS quantidade
        FROM enriquecimento_campo c
        JOIN enriquecimento_evento ev ON ev.id = c.evento_id
        GROUP BY 1, 2, 3, 4, 5
    """,
}


def upgrade() -> None:
    op.execute("CREATE SCHEMA IF NOT EXISTS painel")
    for nome, sql in VIEWS.items():
        op.execute(f"CREATE OR REPLACE VIEW painel.{nome} AS {sql}")


def downgrade() -> None:
    for nome in reversed(list(VIEWS)):
        op.execute(f"DROP VIEW IF EXISTS painel.{nome}")
    op.execute("DROP SCHEMA IF EXISTS painel")
