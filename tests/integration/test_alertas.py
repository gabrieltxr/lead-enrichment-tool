"""Alertas contra um Postgres real, com HubSpot e e-mail falsos."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app.config import Settings
from app.db.models import (
    AlertaNegocio,
    FunilEtapa,
    FunilMovimento,
    FunilNegocio,
    FunilSincronizacao,
)
from app.servicos.alertas import Alertas, imprimir_sugestao, sugerir_limites

# Quinta-feira, 10/12/2026, 12:00 em São Paulo (15:00 UTC).
AGORA = datetime(2026, 12, 10, 15, tzinfo=UTC)


class HubSpotFalso:
    def __init__(self) -> None:
        self.tarefas: list[dict] = []
        self.falhar = False

    async def criar_tarefa_negocio(
        self, deal_id, assunto, corpo, prazo, dono_id, prioridade="MEDIUM"
    ):
        if self.falhar:
            raise RuntimeError("HubSpot fora")
        self.tarefas.append(
            {
                "deal_id": deal_id,
                "assunto": assunto,
                "corpo": corpo,
                "prazo": prazo,
                "dono_id": dono_id,
                "prioridade": prioridade,
            }
        )
        return str(700 + len(self.tarefas))


class Correio:
    def __init__(self) -> None:
        self.enviados: list[tuple[list[str], str, str]] = []

    def __call__(self, destinatarios, assunto, texto):
        self.enviados.append((destinatarios, assunto, texto))


def _etapas(sessao):
    sessao.add_all(
        [
            FunilEtapa(
                pipeline_id="default",
                etapa_id="qualificado",
                pipeline_nome="Vendas",
                etapa_nome="Qualificado",
                ordem=1,
                tipo="aberta",
            ),
            FunilEtapa(
                pipeline_id="default",
                etapa_id="proposta",
                pipeline_nome="Vendas",
                etapa_nome="Proposta",
                ordem=2,
                tipo="aberta",
            ),
            FunilEtapa(
                pipeline_id="default",
                etapa_id="ganho",
                pipeline_nome="Vendas",
                etapa_nome="Ganho",
                ordem=3,
                tipo="ganha",
            ),
            FunilEtapa(
                pipeline_id="default",
                etapa_id="antiga",
                pipeline_nome="Vendas",
                etapa_nome="Antiga",
                ordem=4,
                tipo="aberta",
                arquivada=True,
            ),
            # Funil sincronizado há pouco (senão as tarefas ficam suspensas).
            FunilSincronizacao(nome="negocios", ultima_execucao_em=AGORA - timedelta(minutes=10)),
        ]
    )
    sessao.commit()


def _negocio(sessao, deal_id, etapa="qualificado", dias=20, fit=None, **extra):
    sessao.add(
        FunilNegocio(
            hubspot_deal_id=deal_id,
            pipeline_id="default",
            etapa_id=etapa,
            entrou_na_etapa_em=AGORA - timedelta(days=dias, hours=1),
            faixa_fit=fit,
            dono_id="77",
            **extra,
        )
    )
    sessao.commit()


@pytest.fixture
def hubspot():
    return HubSpotFalso()


@pytest.fixture
def correio():
    return Correio()


@pytest.fixture
def montar(engine, sessao, hubspot, correio):
    _etapas(sessao)

    def _montar(**config):
        settings = Settings(_env_file=None, database_url="x", alertas_ativo=True, **config)
        return Alertas(
            sessionmaker(bind=engine, expire_on_commit=False), hubspot, settings, correio
        )

    return _montar


async def test_cria_tarefa_para_o_dono_e_nao_repete_na_mesma_janela(montar, sessao, hubspot):
    _negocio(sessao, "1", dias=20, fit="alto")
    _negocio(sessao, "2", dias=3)
    alertas = montar()

    resumo = await alertas.executar_ciclo(AGORA)

    assert (resumo.parados, resumo.alertas_criados) == (1, 1)
    tarefa = hubspot.tarefas[0]
    assert tarefa["deal_id"] == "1" and tarefa["dono_id"] == "77"
    assert tarefa["prioridade"] == "HIGH"
    assert tarefa["prazo"] == AGORA + timedelta(days=1)
    alerta = sessao.scalar(select(AlertaNegocio))
    assert (alerta.hubspot_tarefa_id, alerta.limite_dias, alerta.ciclo) == ("701", 7, 1)

    assert (await alertas.executar_ciclo(AGORA + timedelta(hours=1))).alertas_criados == 0
    # Na janela seguinte (7 dias depois), um novo alerta.
    sessao.get(FunilSincronizacao, "negocios").ultima_execucao_em = AGORA + timedelta(days=7)
    sessao.commit()
    assert (await alertas.executar_ciclo(AGORA + timedelta(days=7))).alertas_criados == 1
    assert len(hubspot.tarefas) == 2


async def test_fit_baixo_etapa_fechada_e_arquivada_nao_geram_tarefa(montar, sessao, hubspot):
    _negocio(sessao, "1", dias=30, fit="baixo")
    _negocio(sessao, "2", etapa="ganho", dias=30)
    _negocio(sessao, "3", etapa="antiga", dias=30)

    resumo = await montar().executar_ciclo(AGORA)

    assert (resumo.parados, resumo.alertas_criados) == (1, 0)
    assert hubspot.tarefas == []


async def test_falha_no_hubspot_nao_registra_alerta_e_tenta_de_novo(montar, sessao, hubspot):
    _negocio(sessao, "1", dias=20)
    alertas = montar()
    hubspot.falhar = True

    resumo = await alertas.executar_ciclo(AGORA)

    assert (resumo.alertas_criados, resumo.falhas) == (0, 1)
    assert sessao.scalars(select(AlertaNegocio)).all() == []
    hubspot.falhar = False
    assert (await alertas.executar_ciclo(AGORA)).alertas_criados == 1


async def test_negocio_que_muda_de_etapa_pode_alertar_de_novo(montar, sessao, hubspot):
    _negocio(sessao, "1", dias=20)
    alertas = montar()
    await alertas.executar_ciclo(AGORA)

    negocio = sessao.get(FunilNegocio, "1")
    negocio.etapa_id = "proposta"
    negocio.entrou_na_etapa_em = AGORA - timedelta(days=16)
    sessao.commit()

    assert (await alertas.executar_ciclo(AGORA)).alertas_criados == 1
    assert hubspot.tarefas[-1]["assunto"] == "Negócio parado há 16 dias em Proposta"


def test_sugestao_usa_so_passagens_encerradas_de_etapas_abertas(montar, sessao):
    for i, dias in enumerate([2, 4, 6, 8], start=1):
        _negocio(sessao, str(i), etapa="proposta", dias=1)
        inicio = AGORA - timedelta(days=60)
        sessao.add(
            FunilMovimento(
                hubspot_deal_id=str(i),
                etapa_id="qualificado",
                entrou_em=inicio,
                saiu_em=inicio + timedelta(days=dias),
            )
        )
        sessao.add(
            FunilMovimento(
                hubspot_deal_id=str(i),
                etapa_id="ganho",
                entrou_em=inicio,
                saiu_em=inicio + timedelta(days=99),
            )
        )
    sessao.add(FunilMovimento(hubspot_deal_id="1", etapa_id="proposta", entrou_em=AGORA))
    sessao.commit()

    sugestoes = sugerir_limites(sessao, 75)

    assert {e: (s.dias, s.amostras) for e, s in sugestoes.items()} == {"qualificado": (6, 4)}


def test_imprimir_sugestao(montar, sessao, engine, capsys):
    inicio = AGORA - timedelta(days=60)
    for i in range(1, 11):
        _negocio(sessao, str(i), etapa="proposta", dias=1)
        sessao.add(
            FunilMovimento(
                hubspot_deal_id=str(i),
                etapa_id="qualificado",
                entrou_em=inicio,
                saiu_em=inicio + timedelta(days=i),
            )
        )
    sessao.commit()
    settings = Settings(_env_file=None, database_url="x", limites_etapa={"proposta": 5})

    sugerido = imprimir_sugestao(sessionmaker(bind=engine), settings)

    saida = capsys.readouterr().out
    assert sugerido == {"qualificado": 8}
    assert (
        "Vendas / Qualificado [qualificado]: sugestão 8 dias (10 passagens); em uso 8 dias (historico)"
        in saida
    )
    assert (
        "Vendas / Proposta [proposta]: sugestão sem histórico; em uso 5 dias (configurado)" in saida
    )
    assert 'LIMITES_ETAPA={"qualificado":8}' in saida


RESUMO = {
    "resumo_destinatarios": "gestor@exemplo.com",
    "smtp_host": "smtp.exemplo.com",
    "smtp_remetente": "alertas@exemplo.com",
    "hubspot_portal_id": "123",
}


async def test_resumo_diario_sai_uma_vez_por_dia_a_partir_da_hora(montar, sessao, correio):
    _negocio(sessao, "1", dias=20)
    _negocio(sessao, "2", dias=30, fit="baixo")
    alertas = montar(**RESUMO, resumo_hora=13)

    assert (await alertas.executar_ciclo(AGORA)).resumo_enviado is False  # 12h em SP
    resumo = await alertas.executar_ciclo(AGORA + timedelta(hours=1))
    assert resumo.resumo_enviado is True
    assert (await alertas.executar_ciclo(AGORA + timedelta(hours=5))).resumo_enviado is False

    destinatarios, assunto, texto = correio.enviados[0]
    assert destinatarios == ["gestor@exemplo.com"]
    assert assunto == "Negócios parados: 1 alerta(s) novo(s) em 10/12"
    assert (
        "- Qualificado: 20 dias (limite 14), fit sem fit. https://app.hubspot.com/contacts/123/record/0-3/1"
        in texto
    )
    assert "Parados agora: 1 com alerta e 1 sem alerta" in texto
    assert "Relatório semanal" not in texto  # quinta-feira

    # No dia seguinte, a partir da hora, sai de novo (sem alertas novos).
    await alertas.executar_ciclo(AGORA + timedelta(days=1, hours=1))
    assert len(correio.enviados) == 2
    assert "Nenhum alerta novo desde o último resumo." in correio.enviados[1][2]


async def test_resumo_de_segunda_traz_os_parados_de_fit_baixo(montar, sessao, correio):
    _negocio(sessao, "2", dias=30, fit="baixo")
    segunda = AGORA + timedelta(days=4)  # 14/12/2026

    await montar(**RESUMO).executar_ciclo(segunda)

    texto = correio.enviados[0][2]
    assert "Relatório semanal: parados sem alerta (fit baixo)" in texto
    assert (
        "- Qualificado: 34 dias (limite 14). https://app.hubspot.com/contacts/123/record/0-3/2"
        in texto
    )


async def test_sem_destinatarios_nao_envia(montar, sessao, correio):
    _negocio(sessao, "1", dias=20)
    assert (await montar().executar_ciclo(AGORA)).resumo_enviado is False
    assert correio.enviados == []


async def test_funil_desatualizado_suspende_tarefas_e_avisa_no_resumo(
    montar, sessao, hubspot, correio
):
    sessao.get(FunilSincronizacao, "negocios").ultima_execucao_em = AGORA - timedelta(hours=3)
    sessao.commit()
    _negocio(sessao, "1", dias=20, fit="alto")
    alertas = montar(
        resumo_destinatarios="gestor@exemplo.com", smtp_host="smtp", smtp_remetente="a@b.c"
    )

    resumo = await alertas.executar_ciclo(AGORA)

    assert resumo.funil_desatualizado is True
    assert (resumo.parados, resumo.alertas_criados) == (1, 0)
    assert hubspot.tarefas == []
    assert sessao.scalars(select(AlertaNegocio)).all() == []
    assert "ATENÇÃO: a sincronização do funil não roda desde 10/12 09:00" in correio.enviados[0][2]

    # Sincronização voltou: o alerta sai no ciclo seguinte.
    sessao.get(FunilSincronizacao, "negocios").ultima_execucao_em = AGORA
    sessao.commit()
    resumo = await alertas.executar_ciclo(AGORA)
    assert (resumo.funil_desatualizado, resumo.alertas_criados) == (False, 1)


async def test_funil_nunca_sincronizado_conta_como_desatualizado(montar, sessao, hubspot):
    sessao.delete(sessao.get(FunilSincronizacao, "negocios"))
    sessao.commit()
    _negocio(sessao, "1", dias=20)

    resumo = await montar().executar_ciclo(AGORA)

    assert resumo.funil_desatualizado is True
    assert hubspot.tarefas == []
