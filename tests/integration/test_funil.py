"""Sincronização do funil contra um Postgres real e um HubSpot falso em memória."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app.config import Settings
from app.db.models import FunilEtapa, FunilMovimento, FunilNegocio, FunilSincronizacao
from app.servicos import funil
from app.servicos.funil import SincronizadorFunil
from tests.helpers import fixture_json


def _iso(data: datetime) -> str:
    return data.isoformat().replace("+00:00", "Z")


class HubSpotFalso:
    """Guarda negócios em memória e responde como a API (busca, lote, associações)."""

    def __init__(self) -> None:
        self.pipelines = fixture_json("hubspot/pipelines_negocios.json")["results"]
        self.negocios: dict[str, dict] = {}
        self.empresas: dict[str, list[tuple[str, set[int]]]] = {}
        self.buscas: list[list[dict]] = []
        self.tamanho_pagina = 200

    def adicionar(
        self,
        deal_id: str,
        etapas: list[tuple[str, datetime]],
        *,
        pipeline: str = "default",
        modificado: datetime | None = None,
        fechado: datetime | None = None,
        valor: str = "1000",
    ) -> None:
        modificado = modificado or etapas[-1][1]
        self.negocios[deal_id] = {
            "id": deal_id,
            "properties": {
                "pipeline": pipeline,
                "dealstage": etapas[-1][0],
                "amount": valor,
                "hubspot_owner_id": "77",
                "createdate": _iso(etapas[0][1]),
                "closedate": _iso(fechado) if fechado else None,
                "hs_lastmodifieddate": _iso(modificado),
                "dealname": "Nome que não pode ser copiado",
            },
            "propertiesWithHistory": {
                "dealstage": [
                    {"value": etapa, "timestamp": _iso(data)} for etapa, data in reversed(etapas)
                ]
            },
        }

    async def listar_pipelines_negocios(self):
        return self.pipelines

    async def buscar_negocios(self, filtros, ordenar_por, propriedades, depois=None, limite=200):
        self.buscas.append(filtros)
        itens = list(self.negocios.values())
        for f in filtros:
            if f["propertyName"] == "pipeline":
                itens = [n for n in itens if n["properties"]["pipeline"] in f["values"]]
            elif f["propertyName"] == "hs_lastmodifieddate":
                minimo = int(f["value"])
                itens = [
                    n
                    for n in itens
                    if int(funil._ms(funil._data(n["properties"]["hs_lastmodifieddate"]))) >= minimo
                ]
            elif f["propertyName"] == "hs_object_id":
                itens = [n for n in itens if int(n["id"]) > int(f["value"])]
        if ordenar_por == "hs_object_id":
            itens.sort(key=lambda n: int(n["id"]))
        else:
            itens.sort(key=lambda n: n["properties"]["hs_lastmodifieddate"])
        inicio = int(depois or 0)
        pagina = itens[inicio : inicio + self.tamanho_pagina]
        fim = inicio + self.tamanho_pagina
        return [{"id": n["id"]} for n in pagina], (str(fim) if fim < len(itens) else None)

    async def ler_negocios(self, ids, propriedades, com_historico):
        return [self.negocios[i] for i in ids if i in self.negocios]

    async def ler_associacoes(self, de, para, ids):
        if para == "companies":
            return {i: self.empresas[i] for i in ids if i in self.empresas}
        return {}


AGORA = datetime.now(UTC).replace(microsecond=0)


def _vencer_reconciliacao(sincronizador) -> None:
    """Faz a próxima execução ser uma reconciliação completa."""
    sincronizador._salvar_estado(ultima_reconciliacao_em=AGORA - timedelta(days=2))


@pytest.fixture
def hubspot():
    return HubSpotFalso()


@pytest.fixture
def sincronizador(engine, sessao, hubspot):
    settings = Settings(_env_file=None, database_url="postgresql://x", funil_ativo=True)
    return SincronizadorFunil(sessionmaker(bind=engine, expire_on_commit=False), hubspot, settings)


async def test_primeira_execucao_reconcilia_e_grava_negocios_etapas_e_movimentos(
    sincronizador, hubspot, sessao
):
    hubspot.adicionar(
        "9001",
        [
            ("appointmentscheduled", AGORA - timedelta(days=10)),
            ("qualifiedtobuy", AGORA - timedelta(days=4)),
        ],
    )
    hubspot.empresas["9001"] = [("501", {341}), ("502", {5, 341})]

    resumo = await sincronizador.sincronizar()

    assert resumo.reconciliacao is True
    assert resumo.negocios_gravados == 1
    assert (
        sessao.scalar(select(FunilEtapa).where(FunilEtapa.etapa_id == "closedwon")).tipo == "ganha"
    )
    negocio = sessao.get(FunilNegocio, "9001")
    assert negocio.etapa_id == "qualifiedtobuy"
    assert negocio.entrou_na_etapa_em == AGORA - timedelta(days=4)
    assert negocio.empresa_id == "502"
    movimentos = sessao.scalars(select(FunilMovimento).order_by(FunilMovimento.entrou_em)).all()
    assert [(m.etapa_id, m.saiu_em) for m in movimentos] == [
        ("appointmentscheduled", AGORA - timedelta(days=4)),
        ("qualifiedtobuy", None),
    ]
    estado = sessao.get(FunilSincronizacao, funil.NOME_ESTADO)
    assert estado.ultima_reconciliacao_em is not None
    assert estado.cursor_modificado_em == AGORA - timedelta(days=4)


async def test_nenhum_valor_do_negocio_alem_do_minimo_e_copiado(sincronizador, hubspot, sessao):
    hubspot.adicionar("1", [("appointmentscheduled", AGORA)])
    await sincronizador.sincronizar()
    negocio = sessao.get(FunilNegocio, "1")
    valores = {str(getattr(negocio, c.key)) for c in FunilNegocio.__table__.columns}
    assert "Nome que não pode ser copiado" not in valores


async def test_execucao_seguinte_e_incremental_e_atualiza_etapa(sincronizador, hubspot, sessao):
    hubspot.adicionar("1", [("appointmentscheduled", AGORA - timedelta(days=3))])
    hubspot.adicionar("2", [("appointmentscheduled", AGORA - timedelta(days=2))])
    await sincronizador.sincronizar()

    hubspot.adicionar(
        "2",
        [
            ("appointmentscheduled", AGORA - timedelta(days=2)),
            ("qualifiedtobuy", AGORA - timedelta(hours=1)),
        ],
    )
    hubspot.buscas.clear()
    resumo = await sincronizador.sincronizar()

    assert resumo.reconciliacao is False
    filtro_data = [f for f in hubspot.buscas[0] if f["propertyName"] == "hs_lastmodifieddate"]
    assert filtro_data and filtro_data[0]["operator"] == "GTE"
    # Só o negócio 2 (e a sobreposição de 5 min do cursor) é relido.
    assert resumo.negocios_gravados == 1
    sessao.expire_all()
    assert sessao.get(FunilNegocio, "2").etapa_id == "qualifiedtobuy"
    assert sessao.get(FunilNegocio, "2").entrou_na_etapa_em == AGORA - timedelta(hours=1)
    assert (
        len(
            sessao.scalars(
                select(FunilMovimento).where(FunilMovimento.hubspot_deal_id == "2")
            ).all()
        )
        == 2
    )


async def test_reprocessar_nao_duplica_movimentos(sincronizador, hubspot, sessao):
    hubspot.adicionar(
        "1", [("appointmentscheduled", AGORA - timedelta(days=3)), ("qualifiedtobuy", AGORA)]
    )
    await sincronizador.sincronizar()
    _vencer_reconciliacao(sincronizador)
    await sincronizador.sincronizar()
    assert len(sessao.scalars(select(FunilMovimento)).all()) == 2


async def test_reconciliacao_apaga_negocio_removido_no_hubspot(sincronizador, hubspot, sessao):
    hubspot.adicionar("1", [("appointmentscheduled", AGORA)])
    hubspot.adicionar("2", [("appointmentscheduled", AGORA)])
    await sincronizador.sincronizar()

    del hubspot.negocios["2"]
    _vencer_reconciliacao(sincronizador)
    resumo = await sincronizador.sincronizar()

    assert resumo.reconciliacao is True
    assert resumo.negocios_removidos == 1
    sessao.expire_all()
    assert sessao.get(FunilNegocio, "2") is None
    assert (
        sessao.scalars(select(FunilMovimento).where(FunilMovimento.hubspot_deal_id == "2")).all()
        == []
    )


async def test_negocio_fechado_alem_da_retencao_nao_e_copiado(sincronizador, hubspot, sessao):
    antigo = AGORA - timedelta(days=400)
    hubspot.adicionar(
        "1",
        [("appointmentscheduled", antigo - timedelta(days=5)), ("closedwon", antigo)],
        fechado=antigo,
    )
    hubspot.adicionar(
        "2",
        [("appointmentscheduled", AGORA - timedelta(days=5)), ("closedlost", AGORA)],
        fechado=AGORA,
    )
    await sincronizador.sincronizar()
    assert sessao.get(FunilNegocio, "1") is None
    assert sessao.get(FunilNegocio, "2") is not None


async def test_filtro_de_pipelines(engine, sessao, hubspot):
    settings = Settings(
        _env_file=None,
        database_url="postgresql://x",
        funil_ativo=True,
        funil_pipelines="75e28846-AD0D-4be2-a027-5e1da6590b98",
    )
    sincronizador = SincronizadorFunil(
        sessionmaker(bind=engine, expire_on_commit=False), hubspot, settings
    )
    hubspot.adicionar("1", [("appointmentscheduled", AGORA)])
    hubspot.adicionar("2", [("1043881", AGORA)], pipeline="75e28846-ad0d-4be2-a027-5e1da6590b98")

    await sincronizador.sincronizar()

    # Pipeline com letras maiúsculas na variável: a busca recebe em minúsculas.
    assert sessao.get(FunilNegocio, "1") is None
    assert sessao.get(FunilNegocio, "2") is not None
    assert {e.pipeline_id for e in sessao.scalars(select(FunilEtapa))} == {
        "75e28846-ad0d-4be2-a027-5e1da6590b98"
    }


async def test_etapa_removida_do_pipeline_fica_arquivada(sincronizador, hubspot, sessao):
    await sincronizador.sincronizar_etapas()
    hubspot.pipelines[0]["stages"] = [
        s for s in hubspot.pipelines[0]["stages"] if s["id"] != "qualifiedtobuy"
    ]
    await sincronizador.sincronizar_etapas()
    sessao.expire_all()
    etapa = sessao.get(FunilEtapa, ("default", "qualifiedtobuy"))
    assert etapa.arquivada is True
    assert sessao.get(FunilEtapa, ("default", "closedwon")).arquivada is False


async def test_busca_recomeca_antes_do_limite_de_10_mil(
    sincronizador, hubspot, sessao, monkeypatch
):
    monkeypatch.setattr(funil, "LIMITE_PAGINACAO_BUSCA", 2)
    hubspot.tamanho_pagina = 2
    for i in range(1, 8):
        hubspot.adicionar(str(i), [("appointmentscheduled", AGORA - timedelta(hours=10 - i))])

    await sincronizador.sincronizar()

    assert len(sessao.scalars(select(FunilNegocio)).all()) == 7
    # A reconciliação refez a consulta a partir do último ID visto.
    assert any(f["propertyName"] == "hs_object_id" for b in hubspot.buscas for f in b)
