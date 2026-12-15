"""Tabelas de auditoria do enriquecimento."""

from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    false,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

STATUS_EVENTO = ("pendente", "processando", "concluido", "erro")


class Base(DeclarativeBase):
    pass


class EnriquecimentoEvento(Base):
    __tablename__ = "enriquecimento_evento"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pendente', 'processando', 'concluido', 'erro')",
            name="ck_enriquecimento_evento_status",
        ),
        CheckConstraint(
            "gatilho IN ('criacao', 'cnpj', 'email')", name="ck_enriquecimento_evento_gatilho"
        ),
        Index("ix_enriquecimento_evento_status_recebido_em", "status", "recebido_em"),
        Index("ix_enriquecimento_evento_hubspot_contact_id", "hubspot_contact_id", "id"),
        # No máximo um evento aberto por contato. A idempotência da ingestão está
        # em app/servicos/ingestao.py (o eventId do HubSpot não é garantidamente
        # único, por isso não é usado).
        Index(
            "uq_enriquecimento_evento_contato_aberto", "hubspot_contact_id", unique=True,
            postgresql_where=text("status IN ('pendente', 'processando')"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    hubspot_contact_id: Mapped[str] = mapped_column(String(32), nullable=False)
    # criacao (contato novo), cnpj ou email (reenriquecimento por mudança).
    gatilho: Mapped[str] = mapped_column(
        String(10), nullable=False, server_default=text("'criacao'")
    )
    # Chaves que o worker usou na consulta: uma mudança para o mesmo valor
    # (ou um reenvio do HubSpot) não abre outro evento.
    cnpj_consultado: Mapped[str | None] = mapped_column(String(14))
    dominio_consultado: Mapped[str | None] = mapped_column(String(253))
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default=text("'pendente'")
    )
    tentativas: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    recebido_em: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    processado_em: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    erro: Mapped[str | None] = mapped_column(Text)
    # Quando o evento pode ser (re)tentado: backoff entre tentativas e reserva
    # enquanto está em processamento.
    proxima_tentativa_em: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    # Nota criada no HubSpot; evita nota duplicada ao reprocessar.
    hubspot_nota_id: Mapped[str | None] = mapped_column(String(32))


class EnriquecimentoCampo(Base):
    __tablename__ = "enriquecimento_campo"
    __table_args__ = (
        CheckConstraint(
            "confianca >= 0 AND confianca <= 1", name="ck_enriquecimento_campo_confianca"
        ),
        UniqueConstraint(
            "evento_id", "campo", "fonte", name="uq_enriquecimento_campo_evento_campo_fonte"
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    evento_id: Mapped[int] = mapped_column(
        ForeignKey("enriquecimento_evento.id", ondelete="CASCADE"), nullable=False, index=True
    )
    campo: Mapped[str] = mapped_column(String(100), nullable=False)
    valor: Mapped[str | None] = mapped_column(Text)
    fonte: Mapped[str] = mapped_column(String(50), nullable=False)
    confianca: Mapped[Decimal] = mapped_column(Numeric(3, 2), nullable=False)
    aplicado: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=false())
    # Por que foi ou não aplicado (ex.: campo_vazio, campo_manual, confianca_baixa).
    motivo: Mapped[str | None] = mapped_column(String(50))


RESULTADOS_CONSULTA = ("com_dados", "sem_dados", "erro", "limite_atingido")


class EnriquecimentoConsulta(Base):
    """Resultado da última consulta de cada fonte para cada evento.

    Base da taxa de sucesso por fonte em GET /metricas. Fica fora da transação
    da auditoria: uma consulta que falhou também precisa ser contada.
    """

    __tablename__ = "enriquecimento_consulta"
    __table_args__ = (
        CheckConstraint(
            "resultado IN ('com_dados', 'sem_dados', 'erro', 'limite_atingido')",
            name="ck_enriquecimento_consulta_resultado",
        ),
        UniqueConstraint("evento_id", "fonte", name="uq_enriquecimento_consulta_evento_fonte"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    evento_id: Mapped[int] = mapped_column(
        ForeignKey("enriquecimento_evento.id", ondelete="CASCADE"), nullable=False
    )
    fonte: Mapped[str] = mapped_column(String(50), nullable=False)
    resultado: Mapped[str] = mapped_column(String(20), nullable=False)
    # Classe do erro ou motivo do pulo; nunca dados do lead.
    motivo: Mapped[str | None] = mapped_column(String(200))
    # Só fontes pagas: campos devolvidos ([{campo, valor, confianca}]), para a
    # nova tentativa do evento não gastar outro crédito.
    campos: Mapped[list[dict] | None] = mapped_column(JSONB)
    consultado_em: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class ConsumoFonte(Base):
    """Contador mensal de consultas por fonte paga (mês no formato AAAA-MM, UTC)."""

    __tablename__ = "consumo_fonte"
    __table_args__ = (
        CheckConstraint("consultas >= 0", name="ck_consumo_fonte_consultas"),
    )

    fonte: Mapped[str] = mapped_column(String(50), primary_key=True)
    mes: Mapped[str] = mapped_column(String(7), primary_key=True)
    consultas: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    atualizado_em: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


# ---- Funil de vendas (cópia mínima dos negócios do HubSpot) -----------------
# Só IDs, etapas, datas e valores. Nada de nome do negócio nem dado de contato
# (decisão de 2026-12-11; ver seção 4 do README).

TIPOS_ETAPA = ("aberta", "ganha", "perdida")


class FunilEtapa(Base):
    """Etapas dos pipelines de negócios, lidas da API de pipelines."""

    __tablename__ = "funil_etapa"
    __table_args__ = (
        CheckConstraint("tipo IN ('aberta', 'ganha', 'perdida')", name="ck_funil_etapa_tipo"),
    )

    pipeline_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    etapa_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    pipeline_nome: Mapped[str] = mapped_column(String(200), nullable=False)
    etapa_nome: Mapped[str] = mapped_column(String(200), nullable=False)
    ordem: Mapped[int] = mapped_column(Integer, nullable=False)
    # Probabilidade de fechamento configurada na etapa (0 a 1).
    probabilidade: Mapped[Decimal | None] = mapped_column(Numeric(3, 2))
    tipo: Mapped[str] = mapped_column(String(10), nullable=False)
    # Etapa que não vem mais na API (removida do pipeline).
    arquivada: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=false())
    atualizado_em: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class FunilNegocio(Base):
    """Estado atual de cada negócio do HubSpot."""

    __tablename__ = "funil_negocio"
    __table_args__ = (
        Index("ix_funil_negocio_pipeline_etapa", "pipeline_id", "etapa_id"),
    )

    hubspot_deal_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    pipeline_id: Mapped[str] = mapped_column(String(64), nullable=False)
    etapa_id: Mapped[str] = mapped_column(String(64), nullable=False)
    # Calculada a partir do histórico de dealstage: no Starter as propriedades
    # "Data de entrada na etapa" não existem.
    entrou_na_etapa_em: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    dono_id: Mapped[str | None] = mapped_column(String(32))
    valor: Mapped[Decimal | None] = mapped_column(Numeric(18, 2))
    moeda: Mapped[str | None] = mapped_column(String(3))
    criado_em: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    fechado_em: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ultima_atividade_em: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    proxima_atividade_em: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Associações usadas para segmentar por fit e porte (empresa principal ou,
    # sem empresa, o primeiro contato).
    empresa_id: Mapped[str | None] = mapped_column(String(32))
    contato_id: Mapped[str | None] = mapped_column(String(32))
    # Porte e fit do contato associado (calculados pelo enriquecimento).
    faixa_porte: Mapped[str | None] = mapped_column(String(10))
    fit_score: Mapped[Decimal | None] = mapped_column(Numeric(3, 2))
    faixa_fit: Mapped[str | None] = mapped_column(String(10))
    # Primeira faixa de fit vista para o negócio: base do feedback loop
    # (seção 4.3), que compara o fit de entrada com o resultado.
    faixa_fit_inicial: Mapped[str | None] = mapped_column(String(10))
    modificado_em: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sincronizado_em: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class FunilMovimento(Base):
    """Cada entrada de um negócio numa etapa, reconstruída do histórico."""

    __tablename__ = "funil_movimento"
    __table_args__ = (
        UniqueConstraint(
            "hubspot_deal_id", "etapa_id", "entrou_em", name="uq_funil_movimento_negocio_etapa_data"
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    hubspot_deal_id: Mapped[str] = mapped_column(
        ForeignKey("funil_negocio.hubspot_deal_id", ondelete="CASCADE"), nullable=False, index=True
    )
    etapa_id: Mapped[str] = mapped_column(String(64), nullable=False)
    entrou_em: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # Quando saiu (entrada seguinte); vazio = etapa atual.
    saiu_em: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class FunilSincronizacao(Base):
    """Estado da sincronização: cursor incremental e última reconciliação."""

    __tablename__ = "funil_sincronizacao"

    nome: Mapped[str] = mapped_column(String(50), primary_key=True)
    cursor_modificado_em: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ultima_execucao_em: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ultima_reconciliacao_em: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AlertaNegocio(Base):
    """Alerta de negócio parado. Um por negócio, etapa e janela (sem reenvio)."""

    __tablename__ = "alerta_negocio"
    __table_args__ = (
        UniqueConstraint(
            "hubspot_deal_id", "etapa_id", "entrou_na_etapa_em", "ciclo",
            name="uq_alerta_negocio_negocio_etapa_ciclo",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    hubspot_deal_id: Mapped[str] = mapped_column(
        ForeignKey("funil_negocio.hubspot_deal_id", ondelete="CASCADE"), nullable=False, index=True
    )
    etapa_id: Mapped[str] = mapped_column(String(64), nullable=False)
    entrou_na_etapa_em: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # Número da janela desde que o limite foi passado (0, 1, 2...): cada janela
    # de ALERTAS_JANELA_DIAS gera no máximo um alerta.
    ciclo: Mapped[int] = mapped_column(Integer, nullable=False)
    dias_parado: Mapped[int] = mapped_column(Integer, nullable=False)
    limite_dias: Mapped[int] = mapped_column(Integer, nullable=False)
    faixa_fit: Mapped[str | None] = mapped_column(String(10))
    hubspot_tarefa_id: Mapped[str | None] = mapped_column(String(32))
    criado_em: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), index=True
    )
