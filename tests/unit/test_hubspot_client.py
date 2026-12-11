import json
from datetime import UTC, datetime

import httpx
import pytest

from app.hubspot.client import ClienteHubSpot
from app.hubspot.schemas import definicoes_propriedades_controle
from app.utils.retry import ErroPermanente, LimitadorTaxa
from tests.helpers import fixture_json


def _cliente(handler):
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    limitador = LimitadorTaxa(limite=1000, janela=1.0)
    return ClienteHubSpot(http, "token-de-teste", limitador=limitador), http


async def test_ler_contato_envia_token_e_propriedades():
    pedidos = []

    def handler(request):
        pedidos.append(request)
        return httpx.Response(200, json=fixture_json("hubspot/contato_com_cnpj.json"))

    cliente, http = _cliente(handler)
    async with http:
        props = await cliente.ler_contato("101", ["email", "cnpj", "email"])
    assert props["cnpj"] == "19.131.243/0001-97"
    assert pedidos[0].url.path == "/crm/v3/objects/contacts/101"
    assert pedidos[0].url.params["properties"] == "cnpj,email"
    assert pedidos[0].headers["Authorization"] == "Bearer token-de-teste"


async def test_atualizar_contato_e_empresa_usam_patch():
    pedidos = []

    def handler(request):
        pedidos.append(request)
        return httpx.Response(200, json={"id": "1", "properties": {}})

    cliente, http = _cliente(handler)
    async with http:
        await cliente.atualizar_contato("101", {"city": "SAO PAULO"})
        await cliente.atualizar_empresa("7", {"city": "SAO PAULO"})
        await cliente.ler_empresa("7", ["city"])
    assert [(p.method, p.url.path) for p in pedidos] == [
        ("PATCH", "/crm/v3/objects/contacts/101"),
        ("PATCH", "/crm/v3/objects/companies/7"),
        ("GET", "/crm/v3/objects/companies/7"),
    ]
    assert json.loads(pedidos[0].content) == {"properties": {"city": "SAO PAULO"}}


async def test_criar_nota_associa_ao_contato():
    pedidos = []

    def handler(request):
        pedidos.append(request)
        return httpx.Response(201, json=fixture_json("hubspot/nota_criada.json"))

    cliente, http = _cliente(handler)
    async with http:
        nota_id = await cliente.criar_nota("101", "<p>oi</p>", datetime(2026, 11, 26, tzinfo=UTC))
    corpo = json.loads(pedidos[0].content)
    assert nota_id == "90001"
    assert corpo["properties"] == {"hs_timestamp": "2026-11-26T00:00:00.000Z", "hs_note_body": "<p>oi</p>"}
    assert corpo["associations"][0]["to"] == {"id": "101"}
    assert corpo["associations"][0]["types"][0]["associationTypeId"] == 202


async def test_propriedades_listar_e_criar():
    pedidos = []

    def handler(request):
        pedidos.append(request)
        if request.method == "GET":
            return httpx.Response(200, json=fixture_json("hubspot/propriedades_contato.json"))
        return httpx.Response(201, json={})

    cliente, http = _cliente(handler)
    definicao = definicoes_propriedades_controle("origem_enriquecimento", "data_enriquecimento")[1]
    async with http:
        nomes = await cliente.listar_propriedades_contato()
        await cliente.criar_propriedade_contato(definicao)
    assert {"email", "cnpj", "city"} <= nomes
    assert json.loads(pedidos[1].content)["type"] == "date"


async def test_contato_inexistente_vira_erro_permanente():
    cliente, http = _cliente(lambda r: httpx.Response(404))
    async with http:
        with pytest.raises(ErroPermanente):
            await cliente.ler_contato("999", ["email"])


async def test_429_e_repetido():
    respostas = [httpx.Response(429), httpx.Response(200, json={"properties": {"email": None}})]
    cliente, http = _cliente(lambda r: respostas.pop(0))
    async with http:
        assert await cliente.ler_contato("1", ["email"]) == {"email": None}


async def test_listar_pipelines_negocios():
    def handler(request):
        assert request.url.path == "/crm/v3/pipelines/deals"
        return httpx.Response(200, json=fixture_json("hubspot/pipelines_negocios.json"))

    cliente, http = _cliente(handler)
    async with http:
        pipelines = await cliente.listar_pipelines_negocios()
    assert [p["id"] for p in pipelines] == ["default", "75e28846-ad0d-4be2-a027-5e1da6590b98"]


async def test_buscar_negocios_monta_filtros_ordem_e_cursor():
    pedidos = []

    def handler(request):
        pedidos.append(json.loads(request.content))
        return httpx.Response(200, json={
            "total": 2, "results": [{"id": "1"}], "paging": {"next": {"after": "200"}},
        })

    cliente, http = _cliente(handler)
    filtros = [{"propertyName": "hs_lastmodifieddate", "operator": "GTE", "value": "1"}]
    async with http:
        resultados, depois = await cliente.buscar_negocios(
            filtros, "hs_lastmodifieddate", ["hs_lastmodifieddate"], depois="200"
        )
    assert resultados == [{"id": "1"}]
    assert depois == "200"
    assert pedidos[0] == {
        "filterGroups": [{"filters": filtros}],
        "sorts": [{"propertyName": "hs_lastmodifieddate", "direction": "ASCENDING"}],
        "properties": ["hs_lastmodifieddate"],
        "limit": 200,
        "after": "200",
    }


async def test_buscar_negocios_sem_filtro_e_ultima_pagina():
    def handler(request):
        assert json.loads(request.content)["filterGroups"] == []
        return httpx.Response(200, json={"total": 0, "results": []})

    cliente, http = _cliente(handler)
    async with http:
        assert await cliente.buscar_negocios([], "hs_object_id", []) == ([], None)


async def test_buscar_negocios_respeita_limite_da_busca():
    esperas = []

    class Limitador:
        async def aguardar(self):
            esperas.append("busca")

    def handler(request):
        return httpx.Response(200, json={"results": []})

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    cliente = ClienteHubSpot(
        http, "t", limitador=LimitadorTaxa(1000, 1.0), limitador_busca=Limitador()
    )
    async with http:
        await cliente.buscar_negocios([], "hs_object_id", [])
        await cliente.listar_pipelines_negocios()
    assert esperas == ["busca"]


async def test_ler_negocios_em_lotes_de_50_com_historico():
    pedidos = []

    def handler(request):
        corpo = json.loads(request.content)
        pedidos.append(corpo)
        return httpx.Response(200, json={"results": [{"id": i["id"]} for i in corpo["inputs"]]})

    cliente, http = _cliente(handler)
    ids = [str(i) for i in range(120)]
    async with http:
        resultados = await cliente.ler_negocios(ids, ["dealstage"], ["dealstage"])
    assert [len(p["inputs"]) for p in pedidos] == [50, 50, 20]
    assert pedidos[0]["propertiesWithHistory"] == ["dealstage"]
    assert [r["id"] for r in resultados] == ids


async def test_ler_associacoes_v4():
    def handler(request):
        assert request.url.path == "/crm/v4/associations/deals/companies/batch/read"
        return httpx.Response(200, json=fixture_json("hubspot/associacoes_negocio_empresa.json"))

    cliente, http = _cliente(handler)
    async with http:
        mapa = await cliente.ler_associacoes("deals", "companies", ["9001"])
    assert mapa == {"9001": [("501", {341}), ("502", {5, 341})]}


async def test_ler_associacoes_aceita_207_de_negocio_sem_associacao():
    def handler(request):
        return httpx.Response(207, json={
            "status": "COMPLETE", "results": [],
            "numErrors": 1, "errors": [{"status": "error", "category": "OBJECT_NOT_FOUND"}],
        })

    cliente, http = _cliente(handler)
    async with http:
        assert await cliente.ler_associacoes("deals", "contacts", ["1"]) == {}


async def test_ler_contatos_em_lote():
    pedidos = []

    def handler(request):
        corpo = json.loads(request.content)
        pedidos.append((request.url.path, corpo))
        return httpx.Response(200, json={"results": [
            {"id": i["id"], "properties": {"faixa_fit": "alto"}} for i in corpo["inputs"]
        ]})

    cliente, http = _cliente(handler)
    async with http:
        mapa = await cliente.ler_contatos([str(i) for i in range(150)], ["faixa_fit"])
    assert [p for p, _ in pedidos] == ["/crm/v3/objects/contacts/batch/read"] * 2
    assert [len(c["inputs"]) for _, c in pedidos] == [100, 50]
    assert mapa["149"] == {"faixa_fit": "alto"}


async def test_propriedades_e_atualizacao_de_negocios():
    pedidos = []

    def handler(request):
        pedidos.append((request.method, request.url.path, request.content))
        if request.method == "GET":
            return httpx.Response(200, json={"results": [{"name": "dealname"}]})
        return httpx.Response(200, json={"status": "COMPLETE", "results": []})

    cliente, http = _cliente(handler)
    async with http:
        assert await cliente.listar_propriedades_negocio() == {"dealname"}
        await cliente.criar_propriedade_negocio({"name": "faixa_fit"})
        await cliente.atualizar_negocios({"2": {"faixa_fit": "alto"}, "1": {"faixa_fit": "baixo"}})
    assert [(m, p) for m, p, _ in pedidos] == [
        ("GET", "/crm/v3/properties/deals"),
        ("POST", "/crm/v3/properties/deals"),
        ("POST", "/crm/v3/objects/deals/batch/update"),
    ]
    assert json.loads(pedidos[2][2]) == {"inputs": [
        {"id": "1", "properties": {"faixa_fit": "baixo"}},
        {"id": "2", "properties": {"faixa_fit": "alto"}},
    ]}


async def test_criar_tarefa_associada_ao_negocio():
    pedidos = []

    def handler(request):
        pedidos.append(request)
        return httpx.Response(201, json={"id": "555"})

    cliente, http = _cliente(handler)
    async with http:
        tarefa = await cliente.criar_tarefa_negocio(
            "9001", "Assunto", "<p>Corpo</p>", datetime(2026, 12, 12, 12, tzinfo=UTC), "77", "HIGH"
        )
        await cliente.criar_tarefa_negocio("9002", "A", "B", datetime(2026, 12, 12, tzinfo=UTC), None)
    assert tarefa == "555"
    assert pedidos[0].url.path == "/crm/v3/objects/tasks"
    corpo = json.loads(pedidos[0].content)
    assert corpo == {
        "properties": {
            "hs_timestamp": "2026-12-12T12:00:00.000Z", "hs_task_subject": "Assunto",
            "hs_task_body": "<p>Corpo</p>", "hs_task_status": "NOT_STARTED",
            "hs_task_priority": "HIGH", "hs_task_type": "TODO", "hubspot_owner_id": "77",
        },
        "associations": [{
            "to": {"id": "9001"},
            "types": [{"associationCategory": "HUBSPOT_DEFINED", "associationTypeId": 216}],
        }],
    }
    assert "hubspot_owner_id" not in json.loads(pedidos[1].content)["properties"]
