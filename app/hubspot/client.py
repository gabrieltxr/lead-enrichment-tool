"""Leitura e escrita no HubSpot (API CRM v3 e associações v4).

Só escreve o que o projeto permite: propriedades de enriquecimento do contato
(e da empresa, se usado), as propriedades customizadas de controle e notas.
Negócios e pipelines são lidos pela sincronização do funil; no negócio, só a
faixa de fit é gravada, e só com FUNIL_GRAVAR_FIT_NO_NEGOCIO=true. Os alertas
criam tarefas associadas ao negócio.
"""

from datetime import UTC, datetime

import httpx

from app.utils.retry import TIMEOUT_PADRAO, LimitadorTaxa, politica_http, verificar_resposta

URL_PADRAO = "https://api.hubapi.com"
# Tipo de associação padrão nota -> contato (HUBSPOT_DEFINED).
ASSOCIACAO_NOTA_CONTATO = 202
# Tipo de associação negócio -> empresa principal (HUBSPOT_DEFINED).
ASSOCIACAO_NEGOCIO_EMPRESA_PRINCIPAL = 5
# Tipo de associação tarefa -> negócio (HUBSPOT_DEFINED).
ASSOCIACAO_TAREFA_NEGOCIO = 216
# Leitura em lote com histórico: a API reduz o máximo por requisição.
MAX_LOTE_COM_HISTORICO = 50


class ClienteHubSpot:
    def __init__(
        self,
        http: httpx.AsyncClient,
        token: str,
        url_base: str = URL_PADRAO,
        tentativas: int = 4,
        limitador: LimitadorTaxa | None = None,
        limitador_busca: LimitadorTaxa | None = None,
    ) -> None:
        self._http = http
        self._headers = {"Authorization": f"Bearer {token}"}
        self._url_base = url_base.rstrip("/")
        self._tentativas = tentativas
        # Starter: 100 requisições a cada 10 s por app. Deixamos folga.
        self._limitador = limitador or LimitadorTaxa(limite=90, janela=10.0)
        # Endpoints de busca: 5 requisições por segundo por conta, além do limite geral.
        self._limitador_busca = limitador_busca or LimitadorTaxa(limite=4, janela=1.0)

    async def _requisitar(
        self, metodo: str, caminho: str, *, busca: bool = False, **kwargs
    ) -> httpx.Response:
        async for tentativa in politica_http(self._tentativas):
            with tentativa:
                if busca:
                    await self._limitador_busca.aguardar()
                await self._limitador.aguardar()
                resposta = await self._http.request(
                    metodo, self._url_base + caminho, headers=self._headers,
                    timeout=TIMEOUT_PADRAO, **kwargs,
                )
                verificar_resposta(resposta)
        return resposta

    async def ler_contato(self, contact_id: str, propriedades: list[str]) -> dict[str, str | None]:
        resposta = await self._requisitar(
            "GET", f"/crm/v3/objects/contacts/{contact_id}",
            params={"properties": ",".join(sorted(set(propriedades)))},
        )
        return resposta.json().get("properties", {})

    async def atualizar_contato(self, contact_id: str, propriedades: dict[str, str]) -> None:
        await self._requisitar(
            "PATCH", f"/crm/v3/objects/contacts/{contact_id}", json={"properties": propriedades}
        )

    async def ler_empresa(self, company_id: str, propriedades: list[str]) -> dict[str, str | None]:
        resposta = await self._requisitar(
            "GET", f"/crm/v3/objects/companies/{company_id}",
            params={"properties": ",".join(sorted(set(propriedades)))},
        )
        return resposta.json().get("properties", {})

    async def atualizar_empresa(self, company_id: str, propriedades: dict[str, str]) -> None:
        await self._requisitar(
            "PATCH", f"/crm/v3/objects/companies/{company_id}", json={"properties": propriedades}
        )

    async def criar_nota(self, contact_id: str, corpo: str, quando: datetime | None = None) -> str:
        quando = quando or datetime.now(UTC)
        payload = {
            "properties": {
                "hs_timestamp": quando.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
                "hs_note_body": corpo,
            },
            "associations": [{
                "to": {"id": contact_id},
                "types": [{
                    "associationCategory": "HUBSPOT_DEFINED",
                    "associationTypeId": ASSOCIACAO_NOTA_CONTATO,
                }],
            }],
        }
        resposta = await self._requisitar("POST", "/crm/v3/objects/notes", json=payload)
        return str(resposta.json()["id"])

    async def listar_propriedades_contato(self) -> set[str]:
        resposta = await self._requisitar("GET", "/crm/v3/properties/contacts")
        return {p["name"] for p in resposta.json().get("results", [])}

    async def criar_propriedade_contato(self, definicao: dict) -> None:
        await self._requisitar("POST", "/crm/v3/properties/contacts", json=definicao)

    # ---- funil (somente leitura) ---------------------------------------------

    async def listar_pipelines_negocios(self) -> list[dict]:
        resposta = await self._requisitar("GET", "/crm/v3/pipelines/deals")
        return resposta.json().get("results", [])

    async def buscar_negocios(
        self,
        filtros: list[dict],
        ordenar_por: str,
        propriedades: list[str],
        depois: str | None = None,
        limite: int = 200,
    ) -> tuple[list[dict], str | None]:
        """Uma página da busca de negócios. Devolve os resultados e o cursor seguinte."""
        corpo: dict = {
            "filterGroups": [{"filters": filtros}] if filtros else [],
            "sorts": [{"propertyName": ordenar_por, "direction": "ASCENDING"}],
            "properties": propriedades,
            "limit": limite,
        }
        if depois is not None:
            corpo["after"] = depois
        resposta = await self._requisitar(
            "POST", "/crm/v3/objects/deals/search", busca=True, json=corpo
        )
        dados = resposta.json()
        proximo = dados.get("paging", {}).get("next", {}).get("after")
        return dados.get("results", []), proximo

    async def ler_negocios(
        self, ids: list[str], propriedades: list[str], com_historico: list[str]
    ) -> list[dict]:
        """Lê negócios em lote, com o histórico das propriedades pedidas."""
        resultados: list[dict] = []
        for i in range(0, len(ids), MAX_LOTE_COM_HISTORICO):
            lote = ids[i:i + MAX_LOTE_COM_HISTORICO]
            resposta = await self._requisitar(
                "POST", "/crm/v3/objects/deals/batch/read",
                json={
                    "inputs": [{"id": id_} for id_ in lote],
                    "properties": propriedades,
                    "propertiesWithHistory": com_historico,
                },
            )
            resultados.extend(resposta.json().get("results", []))
        return resultados

    async def ler_associacoes(
        self, de: str, para: str, ids: list[str]
    ) -> dict[str, list[tuple[str, set[int]]]]:
        """Associações em lote (v4): id de origem -> [(id de destino, tipos)]."""
        mapa: dict[str, list[tuple[str, set[int]]]] = {}
        for i in range(0, len(ids), 1000):
            resposta = await self._requisitar(
                "POST", f"/crm/v4/associations/{de}/{para}/batch/read",
                json={"inputs": [{"id": id_} for id_ in ids[i:i + 1000]]},
            )
            for item in resposta.json().get("results", []):
                origem = str(item["from"]["id"])
                mapa[origem] = [
                    (str(destino["toObjectId"]),
                     {t["typeId"] for t in destino.get("associationTypes", [])})
                    for destino in item.get("to", [])
                ]
        return mapa

    async def ler_contatos(self, ids: list[str], propriedades: list[str]) -> dict[str, dict]:
        """Propriedades de vários contatos: id -> propriedades."""
        mapa: dict[str, dict] = {}
        for i in range(0, len(ids), 100):
            resposta = await self._requisitar(
                "POST", "/crm/v3/objects/contacts/batch/read",
                json={"inputs": [{"id": id_} for id_ in ids[i:i + 100]],
                      "properties": propriedades},
            )
            for item in resposta.json().get("results", []):
                mapa[str(item["id"])] = item.get("properties", {})
        return mapa

    async def listar_propriedades_negocio(self) -> set[str]:
        resposta = await self._requisitar("GET", "/crm/v3/properties/deals")
        return {p["name"] for p in resposta.json().get("results", [])}

    async def criar_propriedade_negocio(self, definicao: dict) -> None:
        await self._requisitar("POST", "/crm/v3/properties/deals", json=definicao)

    async def atualizar_negocios(self, propriedades_por_id: dict[str, dict[str, str]]) -> None:
        """Atualiza negócios em lote (até 100 por requisição)."""
        itens = sorted(propriedades_por_id.items())
        for i in range(0, len(itens), 100):
            await self._requisitar(
                "POST", "/crm/v3/objects/deals/batch/update",
                json={"inputs": [{"id": id_, "properties": props}
                                 for id_, props in itens[i:i + 100]]},
            )

    async def criar_tarefa_negocio(
        self,
        deal_id: str,
        assunto: str,
        corpo: str,
        prazo: datetime,
        dono_id: str | None,
        prioridade: str = "MEDIUM",
    ) -> str:
        """Cria uma tarefa (a fazer) associada ao negócio. Devolve o ID da tarefa."""
        propriedades = {
            "hs_timestamp": prazo.astimezone(UTC).isoformat(timespec="milliseconds")
            .replace("+00:00", "Z"),
            "hs_task_subject": assunto,
            "hs_task_body": corpo,
            "hs_task_status": "NOT_STARTED",
            "hs_task_priority": prioridade,
            "hs_task_type": "TODO",
        }
        if dono_id:
            propriedades["hubspot_owner_id"] = dono_id
        resposta = await self._requisitar("POST", "/crm/v3/objects/tasks", json={
            "properties": propriedades,
            "associations": [{
                "to": {"id": deal_id},
                "types": [{
                    "associationCategory": "HUBSPOT_DEFINED",
                    "associationTypeId": ASSOCIACAO_TAREFA_NEGOCIO,
                }],
            }],
        })
        return str(resposta.json()["id"])
