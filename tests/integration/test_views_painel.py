"""Views do schema painel (Power BI) e o usuário só de leitura."""

import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ProgrammingError

from app.db.models import (
    AlertaNegocio,
    EnriquecimentoCampo,
    EnriquecimentoConsulta,
    EnriquecimentoEvento,
    FunilEtapa,
    FunilMovimento,
    FunilNegocio,
)
from tests.integration.conftest import TEST_DATABASE_URL

AGORA = datetime.now(UTC)


def _linhas(sessao, view, ordem="1"):
    return [
        dict(r._mapping)
        for r in sessao.execute(text(f"SELECT * FROM painel.{view} ORDER BY {ordem}"))
    ]


@pytest.fixture
def dados(sessao):
    etapas = [
        ("qualificado", "Qualificado", 1, "aberta"),
        ("proposta", "Proposta", 2, "aberta"),
        ("ganho", "Ganho", 3, "ganha"),
        ("perdido", "Perdido", 4, "perdida"),
    ]
    sessao.add_all(
        FunilEtapa(
            pipeline_id="default", etapa_id=e, pipeline_nome="Vendas", etapa_nome=n, ordem=o, tipo=t
        )
        for e, n, o, t in etapas
    )
    inicio = AGORA - timedelta(days=30)
    negocios = [
        ("1", "proposta", "alto", "alto", None),
        ("2", "ganho", "alto", "medio", AGORA - timedelta(days=1)),
        ("3", "perdido", "baixo", "baixo", AGORA - timedelta(days=2)),
        ("4", "ganho", None, None, AGORA - timedelta(days=3)),
    ]
    for deal, etapa, inicial, atual, fechado in negocios:
        sessao.add(
            FunilNegocio(
                hubspot_deal_id=deal,
                pipeline_id="default",
                etapa_id=etapa,
                entrou_na_etapa_em=inicio + timedelta(days=10),
                valor=Decimal("1000"),
                faixa_fit_inicial=inicial,
                faixa_fit=atual,
                fechado_em=fechado,
            )
        )
    sessao.flush()
    for deal, *_ in negocios:
        sessao.add(
            FunilMovimento(
                hubspot_deal_id=deal,
                etapa_id="qualificado",
                entrou_em=inicio,
                saiu_em=inicio + timedelta(days=10),
            )
        )
    sessao.add(
        FunilMovimento(
            hubspot_deal_id="1", etapa_id="proposta", entrou_em=inicio + timedelta(days=10)
        )
    )
    sessao.add_all(
        [
            AlertaNegocio(
                hubspot_deal_id="1",
                etapa_id="proposta",
                entrou_na_etapa_em=inicio + timedelta(days=10),
                ciclo=0,
                dias_parado=20,
                limite_dias=7,
                faixa_fit="alto",
                hubspot_tarefa_id="701",
            ),
            AlertaNegocio(
                hubspot_deal_id="1",
                etapa_id="proposta",
                entrou_na_etapa_em=inicio + timedelta(days=10),
                ciclo=1,
                dias_parado=27,
                limite_dias=7,
                faixa_fit="alto",
                hubspot_tarefa_id="702",
            ),
        ]
    )
    evento = EnriquecimentoEvento(hubspot_contact_id="101", status="concluido")
    sessao.add(evento)
    sessao.flush()
    sessao.add(
        EnriquecimentoConsulta(evento_id=evento.id, fonte="brasilapi", resultado="com_dados")
    )
    sessao.add(
        EnriquecimentoCampo(
            evento_id=evento.id,
            campo="uf",
            valor="SP",
            fonte="brasilapi",
            confianca=Decimal("1"),
            aplicado=True,
            motivo="campo_vazio",
        )
    )
    sessao.commit()


def test_fato_negocio(sessao, dados):
    linhas = {r["negocio_id"]: r for r in _linhas(sessao, "fato_negocio")}
    assert linhas["1"]["situacao"] == "aberto"
    assert linhas["1"]["chave_etapa"] == "default|proposta"
    assert linhas["1"]["dias_na_etapa"] == 20
    assert linhas["1"]["alertado_na_etapa_atual"] is True
    assert linhas["2"]["situacao"] == "ganho" and linhas["3"]["situacao"] == "perdido"
    assert linhas["4"]["faixa_fit"] == "sem fit" and linhas["4"]["faixa_porte"] == "sem porte"


def test_funil_por_etapa(sessao, dados):
    linhas = {r["etapa_nome"]: r for r in _linhas(sessao, "funil_por_etapa", "ordem")}
    assert (
        linhas["Qualificado"]["negocios_que_passaram"],
        linhas["Qualificado"]["negocios_na_etapa"],
    ) == (4, 0)
    assert (
        linhas["Proposta"]["negocios_que_passaram"],
        linhas["Proposta"]["negocios_na_etapa"],
    ) == (1, 1)
    assert linhas["Ganho"]["negocios_na_etapa"] == 2


def test_fit_resultado_conta_negocio_com_varios_alertas_uma_vez(sessao, dados):
    linhas = {r["faixa_fit_inicial"]: r for r in _linhas(sessao, "fit_resultado")}
    alto = linhas["alto"]
    assert (alto["ganhos"], alto["perdidos"], alto["abertos"]) == (1, 0, 1)
    assert alto["taxa_ganho"] == Decimal("1.00")
    assert alto["negocios_com_alerta"] == 1
    assert linhas["baixo"]["taxa_ganho"] == Decimal("0.00")
    assert linhas["sem fit"]["ganhos"] == 1


def test_movimentos_alertas_e_enriquecimento(sessao, dados):
    movimentos = _linhas(sessao, "fato_movimento", "negocio_id, entrou_em")
    assert movimentos[0]["dias"] == Decimal("10.0") and movimentos[0]["encerrado"] is True
    assert movimentos[1]["encerrado"] is False
    alertas = _linhas(sessao, "fato_alerta", "alerta_id")
    assert [a["tarefa_criada"] for a in alertas] == [True, True]
    assert _linhas(sessao, "enriquecimento_por_dia")[0]["consultas"] == 1
    campos = _linhas(sessao, "campos_por_dia")
    assert (campos[0]["campo"], campos[0]["quantidade"]) == ("uf", 1)


def test_views_nao_expoem_contato_nem_valor_de_campo(sessao, dados):
    colunas = {
        r[0]
        for r in sessao.execute(
            text("SELECT column_name FROM information_schema.columns WHERE table_schema = 'painel'")
        )
    }
    assert not colunas & {"hubspot_contact_id", "contato_id", "valor_campo", "email", "dealname"}
    assert "valor" in colunas  # valor do negócio, não do campo enriquecido
    assert "SP" not in str(_linhas(sessao, "campos_por_dia"))


@pytest.mark.skipif(shutil.which("psql") is None, reason="psql não instalado")
def test_usuario_painel_so_le_as_views(engine, sessao, dados):
    url = make_url(TEST_DATABASE_URL)
    libpq = url.set(drivername="postgresql").render_as_string(hide_password=False)
    subprocess.run(
        [
            "psql",
            libpq,
            "-v",
            "ON_ERROR_STOP=1",
            "-v",
            "senha='senha-de-teste'",
            "-f",
            "docs/sql/usuario_painel.sql",
        ],
        check=True,
        capture_output=True,
    )
    leitor = create_engine(url.set(username="painel_leitura", password="senha-de-teste"))
    try:
        with leitor.connect() as conn:
            assert conn.execute(text("SELECT count(*) FROM painel.fato_negocio")).scalar() == 4
            with pytest.raises(ProgrammingError):
                conn.execute(text("SELECT * FROM enriquecimento_campo"))
    finally:
        leitor.dispose()
        with engine.begin() as conn:
            conn.execute(text("DROP OWNED BY painel_leitura"))
            conn.execute(text("DROP ROLE painel_leitura"))
