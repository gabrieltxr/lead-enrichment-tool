from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from app.config import Settings
from app.db.models import FunilNegocio
from app.servicos.alertas import (
    Limite,
    Parado,
    Sugestao,
    avaliar,
    limite_da_etapa,
    link_negocio,
    percentil,
    texto_tarefa,
)

AGORA = datetime(2026, 12, 11, 12, tzinfo=UTC)


def _settings(**kw):
    return Settings(_env_file=None, database_url="x", **kw)


def _negocio(dias=20, fit=None, ultima=None, proxima=None):
    return FunilNegocio(
        hubspot_deal_id="1",
        pipeline_id="default",
        etapa_id="qualifiedtobuy",
        entrou_na_etapa_em=AGORA - timedelta(days=dias, hours=1),
        faixa_fit=fit,
        ultima_atividade_em=ultima,
        proxima_atividade_em=proxima,
        dono_id="77",
    )


def test_percentil_posto_mais_proximo_arredondado_para_cima():
    assert percentil([1, 2, 3, 4], 75) == 3
    assert percentil([2.1], 75) == 3
    assert percentil([0.2, 0.1], 50) == 1
    assert percentil(list(range(1, 101)), 75) == 75


def test_limite_por_configuracao_historico_e_padrao():
    s = _settings(limites_etapa={"a": 3}, alertas_minimo_amostras=10)
    sugestoes = {"a": Sugestao(9, 50), "b": Sugestao(5, 10), "c": Sugestao(4, 9)}
    assert limite_da_etapa("a", s, sugestoes) == Limite(3, "configurado")
    assert limite_da_etapa("b", s, sugestoes) == Limite(5, "historico")
    assert limite_da_etapa("c", s, sugestoes) == Limite(14, "padrao")


def test_parado_acima_do_limite_sem_atividade():
    parado = avaliar(_negocio(dias=15), "Qualificado", 14, _settings(), AGORA)
    assert parado == Parado(
        hubspot_deal_id="1",
        etapa_id="qualifiedtobuy",
        etapa_nome="Qualificado",
        entrou_na_etapa_em=AGORA - timedelta(days=15, hours=1),
        dias_parado=15,
        limite_dias=14,
        ciclo=0,
        faixa_fit=None,
        dono_id="77",
        gera_tarefa=True,
    )


def test_no_limite_ainda_nao_e_parado():
    assert avaliar(_negocio(dias=14), "Q", 14, _settings(), AGORA) is None


def test_fit_alto_alerta_na_metade_do_limite_e_baixo_sem_tarefa():
    alto = avaliar(_negocio(dias=8, fit="alto"), "Q", 14, _settings(), AGORA)
    assert alto.limite_dias == 7 and alto.gera_tarefa
    assert avaliar(_negocio(dias=8, fit="medio"), "Q", 14, _settings(), AGORA) is None
    baixo = avaliar(_negocio(dias=15, fit="baixo"), "Q", 14, _settings(), AGORA)
    assert baixo is not None and not baixo.gera_tarefa


def test_atividade_recente_ou_agendada_tira_da_lista():
    s = _settings()
    recente = _negocio(ultima=AGORA - timedelta(days=2))
    agendada = _negocio(proxima=AGORA + timedelta(days=1))
    antiga = _negocio(ultima=AGORA - timedelta(days=30), proxima=AGORA - timedelta(days=3))
    assert avaliar(recente, "Q", 14, s, AGORA) is None
    assert avaliar(agendada, "Q", 14, s, AGORA) is None
    assert avaliar(antiga, "Q", 14, s, AGORA) is not None


def test_ciclo_muda_a_cada_janela():
    s = _settings(alertas_janela_dias=7)
    assert avaliar(_negocio(dias=21), "Q", 14, s, AGORA).ciclo == 0
    assert avaliar(_negocio(dias=22), "Q", 14, s, AGORA).ciclo == 1


def test_texto_da_tarefa_sem_dado_do_negocio():
    parado = avaliar(_negocio(dias=20, fit="alto"), "Qualificado", 14, _settings(), AGORA)
    assunto, corpo = texto_tarefa(parado)
    assert assunto == "Negócio parado há 20 dias em Qualificado"
    assert "limite de 7 dias (limite para fit alto)" in corpo


def test_link_com_e_sem_portal():
    assert link_negocio(_settings(), "9") == "negócio 9"
    assert link_negocio(_settings(hubspot_portal_id="123"), "9") == (
        "https://app.hubspot.com/contacts/123/record/0-3/9"
    )


@pytest.mark.parametrize(
    "extra",
    [
        {"alertas_fatores_fit": {"enorme": 1}},
        {"alertas_fatores_fit": {"alto": 0}},
        {"limites_etapa": {"a": 0}},
        {"resumo_fuso": "Marte/Olympus"},
        {"resumo_destinatarios": "gestor@exemplo.com"},
    ],
)
def test_configuracao_invalida(extra):
    with pytest.raises(ValidationError):
        _settings(**extra)


def test_destinatarios_separados_por_virgula():
    s = _settings(
        resumo_destinatarios=" a@x.com, b@x.com ,", smtp_host="smtp", smtp_remetente="r@x"
    )
    assert s.destinatarios_resumo == ["a@x.com", "b@x.com"]
