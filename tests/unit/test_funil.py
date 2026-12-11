from datetime import UTC, datetime
from decimal import Decimal

from app.servicos.funil import (
    Movimento,
    _data,
    etapas_dos_pipelines,
    fit_do_contato,
    linha_negocio,
    movimentos_do_historico,
    tipo_etapa,
)
from tests.helpers import fixture_json

AGORA = datetime(2026, 12, 11, tzinfo=UTC)


def test_tipo_etapa():
    assert tipo_etapa({"isClosed": "false", "probability": "0.4"}) == "aberta"
    assert tipo_etapa({"isClosed": "true", "probability": "1.0"}) == "ganha"
    assert tipo_etapa({"isClosed": "true", "probability": "0.0"}) == "perdida"
    assert tipo_etapa({"isClosed": "true"}) == "perdida"
    assert tipo_etapa({}) == "aberta"


def test_etapas_dos_pipelines_todos_e_filtrado():
    pipelines = fixture_json("hubspot/pipelines_negocios.json")["results"]
    todas = etapas_dos_pipelines(pipelines, [])
    assert len(todas) == 5
    ganho = next(e for e in todas if e["etapa_id"] == "closedwon")
    assert ganho == {
        "pipeline_id": "default",
        "etapa_id": "closedwon",
        "pipeline_nome": "Pipeline de vendas",
        "etapa_nome": "Ganho",
        "ordem": 2,
        "probabilidade": Decimal("1.0"),
        "tipo": "ganha",
    }
    filtradas = etapas_dos_pipelines(pipelines, ["75e28846-ad0d-4be2-a027-5e1da6590b98"])
    assert [e["etapa_id"] for e in filtradas] == ["1043881"]


def test_movimentos_ordena_e_junta_gravacoes_repetidas():
    historico = [
        {"value": "closedwon", "timestamp": "2026-11-20T10:00:00Z"},
        {"value": "qualifiedtobuy", "timestamp": "2026-11-12T10:00:00Z"},
        {"value": "qualifiedtobuy", "timestamp": "2026-11-10T10:00:00Z"},
        {"value": "appointmentscheduled", "timestamp": "2026-11-01T10:00:00Z"},
        {"value": "", "timestamp": "2026-11-05T10:00:00Z"},
    ]
    assert movimentos_do_historico(historico) == [
        Movimento(
            "appointmentscheduled", _data("2026-11-01T10:00:00Z"), _data("2026-11-10T10:00:00Z")
        ),
        Movimento("qualifiedtobuy", _data("2026-11-10T10:00:00Z"), _data("2026-11-20T10:00:00Z")),
        Movimento("closedwon", _data("2026-11-20T10:00:00Z"), None),
    ]


def test_movimentos_negocio_que_volta_de_etapa():
    historico = [
        {"value": "a", "timestamp": "2026-11-01T00:00:00Z"},
        {"value": "b", "timestamp": "2026-11-02T00:00:00Z"},
        {"value": "a", "timestamp": "2026-11-03T00:00:00Z"},
    ]
    etapas = [m.etapa_id for m in movimentos_do_historico(historico)]
    assert etapas == ["a", "b", "a"]


def test_data_aceita_iso_e_milissegundos():
    assert _data("2026-11-01T12:00:00.000Z") == datetime(2026, 11, 1, 12, tzinfo=UTC)
    assert _data("1764590400000") == datetime(2025, 12, 1, 12, tzinfo=UTC)
    assert _data("") is None
    assert _data("lixo") is None


def test_linha_negocio_usa_empresa_principal_e_data_da_etapa_atual():
    resultado = fixture_json("hubspot/negocio_com_historico.json")["results"][0]
    movimentos = movimentos_do_historico(resultado["propertiesWithHistory"]["dealstage"])
    empresas = [("501", {341}), ("502", {5, 341})]
    contatos = [("3002", {3}), ("301", {3})]
    linha = linha_negocio(resultado, empresas, contatos, movimentos, AGORA)
    assert linha == {
        "hubspot_deal_id": "9001",
        "pipeline_id": "default",
        "etapa_id": "qualifiedtobuy",
        "entrou_na_etapa_em": datetime(2026, 11, 10, 9, tzinfo=UTC),
        "dono_id": "77",
        "valor": Decimal("15000.50"),
        "moeda": "BRL",
        "criado_em": datetime(2026, 11, 1, 12, tzinfo=UTC),
        "fechado_em": None,
        "ultima_atividade_em": datetime(2026, 11, 20, 15, 30, tzinfo=UTC),
        "proxima_atividade_em": None,
        "empresa_id": "502",
        "contato_id": "301",
        "modificado_em": datetime(2026, 11, 20, 15, 31, 2, 123000, tzinfo=UTC),
        "sincronizado_em": AGORA,
    }


def test_linha_negocio_sem_associacoes_nem_valor():
    resultado = {"id": "1", "properties": {"pipeline": "default", "dealstage": "x", "amount": ""}}
    linha = linha_negocio(resultado, [], [], [], AGORA)
    assert linha["empresa_id"] is None
    assert linha["contato_id"] is None
    assert linha["valor"] is None
    assert linha["entrou_na_etapa_em"] is None


def test_linha_negocio_nao_guarda_nome_do_negocio():
    resultado = {
        "id": "1",
        "properties": {"dealname": "ACME LTDA", "dealstage": "x", "pipeline": "p"},
    }
    linha = linha_negocio(resultado, [], [], [], AGORA)
    assert "ACME LTDA" not in {str(v) for v in linha.values()}


def test_fit_do_contato_valida_valores():
    nomes = {"faixa_porte": "faixa_porte", "fit_score": "fit_score", "faixa_fit": "icp"}
    assert fit_do_contato({"faixa_porte": "Grande", "fit_score": "0.8", "icp": "ALTO"}, nomes) == {
        "faixa_porte": "grande",
        "fit_score": Decimal("0.80"),
        "faixa_fit": "alto",
    }
    assert fit_do_contato({"faixa_porte": "x", "fit_score": "-1", "icp": None}, nomes) == {
        "faixa_porte": None,
        "fit_score": None,
        "faixa_fit": None,
    }
    assert fit_do_contato({"faixa_fit": "alto"}, {}) == {
        "faixa_porte": None,
        "fit_score": None,
        "faixa_fit": None,
    }
