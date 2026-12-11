"""Sincronização do funil: copia pipelines e negócios do HubSpot para o Postgres.

Uso:
    python -m app.servicos.funil              # roda a cada FUNIL_INTERVALO_MINUTOS
    python -m app.servicos.funil --uma-vez    # um ciclo e sai

O painel (Power BI) e os alertas leem só estas tabelas. Fica guardado o mínimo:
IDs, etapa, datas, valor e associações. Nome do negócio e dados de contato não
saem do HubSpot.

Como o Starter não tem as propriedades "Data de entrada na etapa", a data em
que o negócio entrou em cada etapa vem do histórico de `dealstage`
(`propertiesWithHistory`), disponível em todos os planos.

Ciclo:
1. Etapas: lê todos os pipelines de negócios e marca como arquivadas as que
   sumiram.
2. Negócios: busca incremental por `hs_lastmodifieddate` a partir do cursor
   salvo. A cada FUNIL_RECONCILIACAO_HORAS, faz uma leitura completa e apaga
   os negócios que não existem mais no HubSpot (ou saíram dos pipelines
   escolhidos).
3. Retenção: negócio fechado há mais de RETENCAO_DIAS é apagado daqui e não
   volta a ser copiado.

Fit e porte do negócio vêm do contato associado, onde o enriquecimento grava
`faixa_porte`, `fit_score` e `faixa_fit`. Com FUNIL_GRAVAR_FIT_NO_NEGOCIO=true,
a faixa de fit também é gravada no próprio negócio do HubSpot, para filtrar o
quadro do pipeline. Um valor que alguém mudou à mão no negócio é preservado.
"""

import argparse
import asyncio
import logging
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation

import httpx
from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings, get_settings
from app.db.models import FunilEtapa, FunilMovimento, FunilNegocio, FunilSincronizacao
from app.hubspot.client import ASSOCIACAO_NEGOCIO_EMPRESA_PRINCIPAL, ClienteHubSpot
from app.servicos.fit import FAIXAS_FIT, FAIXAS_PORTE, definicoes_propriedades_fit
from app.utils.logging import configurar_logging

logger = logging.getLogger(__name__)

NOME_ESTADO = "negocios"
PROPRIEDADES_NEGOCIO = [
    "pipeline",
    "dealstage",
    "hubspot_owner_id",
    "amount",
    "deal_currency_code",
    "createdate",
    "closedate",
    "notes_last_updated",
    "notes_next_activity_date",
    "hs_lastmodifieddate",
]
# A busca do HubSpot para em 10.000 resultados por consulta: antes disso a
# consulta é refeita a partir do último valor visto.
LIMITE_PAGINACAO_BUSCA = 9800
# Folga no cursor incremental: a busca do HubSpot indexa com atraso.
SOBREPOSICAO_CURSOR = timedelta(minutes=5)


@dataclass(frozen=True)
class Movimento:
    etapa_id: str
    entrou_em: datetime
    saiu_em: datetime | None


@dataclass
class Resumo:
    etapas: int = 0
    negocios_gravados: int = 0
    negocios_removidos: int = 0
    reconciliacao: bool = False


def _agora() -> datetime:
    return datetime.now(UTC)


# ---- conversões ---------------------------------------------------------------


def _data(valor: str | None) -> datetime | None:
    if not valor:
        return None
    try:
        data = datetime.fromisoformat(valor)
    except ValueError:
        # Algumas propriedades de data chegam em milissegundos.
        try:
            return datetime.fromtimestamp(int(valor) / 1000, UTC)
        except ValueError:
            return None
    return data if data.tzinfo else data.replace(tzinfo=UTC)


def _decimal(valor: str | None) -> Decimal | None:
    if valor in (None, ""):
        return None
    try:
        numero = Decimal(valor)
    except InvalidOperation:
        return None
    return numero if numero.is_finite() else None


def _texto(valor: str | None, tamanho: int) -> str | None:
    return valor[:tamanho] if valor else None


def _ms(data: datetime) -> str:
    return str(int(data.timestamp() * 1000))


def tipo_etapa(metadata: dict) -> str:
    """aberta, ganha ou perdida, pelos metadados da etapa no HubSpot."""
    if str(metadata.get("isClosed", "false")).lower() != "true":
        return "aberta"
    probabilidade = _decimal(metadata.get("probability"))
    return "ganha" if probabilidade is not None and probabilidade >= 1 else "perdida"


def etapas_dos_pipelines(pipelines: list[dict], filtro: Sequence[str]) -> list[dict]:
    """Linhas de funil_etapa a partir da resposta da API de pipelines."""
    linhas = []
    for pipeline in pipelines:
        if filtro and pipeline["id"].lower() not in filtro:
            continue
        for etapa in pipeline.get("stages", []):
            metadata = etapa.get("metadata", {})
            probabilidade = _decimal(metadata.get("probability"))
            linhas.append(
                {
                    "pipeline_id": pipeline["id"],
                    "etapa_id": etapa["id"],
                    "pipeline_nome": pipeline.get("label", "")[:200],
                    "etapa_nome": etapa.get("label", "")[:200],
                    "ordem": int(etapa.get("displayOrder", 0)),
                    "probabilidade": probabilidade
                    if probabilidade is not None and 0 <= probabilidade <= 1
                    else None,
                    "tipo": tipo_etapa(metadata),
                }
            )
    return linhas


def movimentos_do_historico(historico: list[dict]) -> list[Movimento]:
    """Entradas em etapa, da mais antiga para a mais recente.

    O histórico traz uma linha por gravação de `dealstage`; gravações seguidas
    com o mesmo valor contam como uma entrada só.
    """
    entradas: list[tuple[str, datetime]] = []
    for item in sorted(
        (h for h in historico if h.get("value") and _data(h.get("timestamp"))),
        key=lambda h: _data(h["timestamp"]),
    ):
        if entradas and entradas[-1][0] == item["value"]:
            continue
        entradas.append((item["value"], _data(item["timestamp"])))
    return [
        Movimento(etapa, entrou, entradas[i + 1][1] if i + 1 < len(entradas) else None)
        for i, (etapa, entrou) in enumerate(entradas)
    ]


def _associacao(
    associacoes: list[tuple[str, set[int]]], tipo_preferido: int | None = None
) -> str | None:
    if not associacoes:
        return None
    if tipo_preferido is not None:
        for destino, tipos in associacoes:
            if tipo_preferido in tipos:
                return destino
    return min((destino for destino, _ in associacoes), key=lambda d: (len(d), d))


def _faixa(valor: str | None, permitidas: tuple[str, ...]) -> str | None:
    valor = (valor or "").strip().lower()
    return valor if valor in permitidas else None


def _score(valor: str | None) -> Decimal | None:
    numero = _decimal(valor)
    return numero.quantize(Decimal("0.01")) if numero is not None and 0 <= numero <= 1 else None


def fit_do_contato(props: dict, nomes: dict[str, str]) -> dict:
    """faixa_porte, fit_score e faixa_fit lidos do contato (nomes = campo -> propriedade)."""
    return {
        "faixa_porte": _faixa(props.get(nomes.get("faixa_porte", "")), FAIXAS_PORTE),
        "fit_score": _score(props.get(nomes.get("fit_score", ""))),
        "faixa_fit": _faixa(props.get(nomes.get("faixa_fit", "")), FAIXAS_FIT),
    }


def linha_negocio(
    resultado: dict,
    empresas: list[tuple[str, set[int]]],
    contatos: list[tuple[str, set[int]]],
    movimentos: list[Movimento],
    agora: datetime,
) -> dict:
    props = resultado.get("properties", {})
    etapa = props.get("dealstage") or ""
    entrou = next(
        (m.entrou_em for m in reversed(movimentos) if m.etapa_id == etapa and m.saiu_em is None),
        None,
    )
    return {
        "hubspot_deal_id": str(resultado["id"]),
        "pipeline_id": (props.get("pipeline") or "")[:64],
        "etapa_id": etapa[:64],
        "entrou_na_etapa_em": entrou,
        "dono_id": _texto(props.get("hubspot_owner_id"), 32),
        "valor": _decimal(props.get("amount")),
        "moeda": _texto(props.get("deal_currency_code"), 3),
        "criado_em": _data(props.get("createdate")),
        "fechado_em": _data(props.get("closedate")),
        "ultima_atividade_em": _data(props.get("notes_last_updated")),
        "proxima_atividade_em": _data(props.get("notes_next_activity_date")),
        "empresa_id": _associacao(empresas, ASSOCIACAO_NEGOCIO_EMPRESA_PRINCIPAL),
        "contato_id": _associacao(contatos),
        "modificado_em": _data(props.get("hs_lastmodifieddate")),
        "sincronizado_em": agora,
    }


# ---- sincronização ------------------------------------------------------------


class SincronizadorFunil:
    def __init__(
        self, sessoes: sessionmaker[Session], hubspot: ClienteHubSpot, settings: Settings
    ) -> None:
        self.sessoes = sessoes
        self.hubspot = hubspot
        self.settings = settings
        self.pipelines = settings.pipelines_funil
        # Campo calculado -> propriedade do contato (só os mapeados).
        self.nomes_fit = {
            campo: settings.mapa_propriedades[campo]
            for campo in ("faixa_porte", "fit_score", "faixa_fit")
            if campo in settings.mapa_propriedades
        }
        self.prop_fit_negocio = (
            self.nomes_fit.get("faixa_fit") if settings.funil_gravar_fit_no_negocio else None
        )
        self._preparado = False

    async def preparar(self) -> None:
        """Cria no negócio a propriedade de faixa de fit, se for gravá-la."""
        if self._preparado or not self.prop_fit_negocio:
            self._preparado = True
            return
        if self.prop_fit_negocio not in await self.hubspot.listar_propriedades_negocio():
            definicao = definicoes_propriedades_fit({"faixa_fit": self.prop_fit_negocio})[0]
            await self.hubspot.criar_propriedade_negocio(
                {**definicao, "groupName": "dealinformation"}
            )
            logger.info(
                "propriedade de negócio criada", extra={"propriedade": self.prop_fit_negocio}
            )
        self._preparado = True

    def _filtro_pipelines(self) -> list[dict]:
        if not self.pipelines:
            return []
        # Na busca, valores de texto em IN precisam estar em minúsculas
        # (Settings.pipelines_funil já normaliza).
        return [{"propertyName": "pipeline", "operator": "IN", "values": self.pipelines}]

    async def sincronizar_etapas(self) -> dict[str, str]:
        """Grava as etapas e devolve etapa_id -> tipo."""
        linhas = etapas_dos_pipelines(
            await self.hubspot.listar_pipelines_negocios(), self.pipelines
        )
        agora = _agora()
        with self.sessoes() as sessao, sessao.begin():
            if linhas:
                stmt = insert(FunilEtapa).values(
                    [{**linha, "arquivada": False, "atualizado_em": agora} for linha in linhas]
                )
                sessao.execute(
                    stmt.on_conflict_do_update(
                        index_elements=["pipeline_id", "etapa_id"],
                        set_={
                            c: stmt.excluded[c]
                            for c in (
                                "pipeline_nome",
                                "etapa_nome",
                                "ordem",
                                "probabilidade",
                                "tipo",
                                "arquivada",
                                "atualizado_em",
                            )
                        },
                    )
                )
            atuais = {(linha["pipeline_id"], linha["etapa_id"]) for linha in linhas}
            for etapa in sessao.scalars(select(FunilEtapa).where(FunilEtapa.arquivada.is_(False))):
                if (etapa.pipeline_id, etapa.etapa_id) not in atuais:
                    etapa.arquivada = True
                    etapa.atualizado_em = agora
        return {linha["etapa_id"]: linha["tipo"] for linha in linhas}

    def _estado(self) -> FunilSincronizacao:
        with self.sessoes() as sessao, sessao.begin():
            estado = sessao.get(FunilSincronizacao, NOME_ESTADO)
            if estado is None:
                estado = FunilSincronizacao(nome=NOME_ESTADO)
                sessao.add(estado)
                sessao.flush()
            sessao.expunge(estado)
            return estado

    def _salvar_estado(self, **campos) -> None:
        with self.sessoes() as sessao, sessao.begin():
            estado = sessao.get(FunilSincronizacao, NOME_ESTADO)
            for chave, valor in campos.items():
                setattr(estado, chave, valor)

    async def _gravar(
        self, ids: list[str], tipos: dict[str, str], limite_retencao: datetime
    ) -> tuple[int, int, datetime | None]:
        """Lê e grava um lote de negócios. Devolve gravados, removidos e o maior
        hs_lastmodifieddate visto."""
        if not ids:
            return 0, 0, None
        propriedades = PROPRIEDADES_NEGOCIO + (
            [self.prop_fit_negocio] if self.prop_fit_negocio else []
        )
        resultados = await self.hubspot.ler_negocios(ids, propriedades, ["dealstage"])
        lidos = [str(r["id"]) for r in resultados]
        empresas = await self.hubspot.ler_associacoes("deals", "companies", lidos)
        contatos = await self.hubspot.ler_associacoes("deals", "contacts", lidos)
        ids_contatos = sorted(
            {c for c in (_associacao(contatos.get(d, [])) for d in lidos) if c is not None}
        )
        fit_contatos = (
            await self.hubspot.ler_contatos(ids_contatos, sorted(set(self.nomes_fit.values())))
            if ids_contatos and self.nomes_fit
            else {}
        )
        agora = _agora()
        gravados = removidos = 0
        maior: datetime | None = None
        gravar_no_hubspot: dict[str, dict[str, str]] = {}
        with self.sessoes() as sessao, sessao.begin():
            anteriores = dict(
                sessao.execute(
                    select(FunilNegocio.hubspot_deal_id, FunilNegocio.faixa_fit).where(
                        FunilNegocio.hubspot_deal_id.in_(lidos)
                    )
                ).all()
            )
            for resultado in resultados:
                deal_id = str(resultado["id"])
                historico = resultado.get("propertiesWithHistory", {}).get("dealstage", [])
                movimentos = movimentos_do_historico(historico)
                linha = linha_negocio(
                    resultado,
                    empresas.get(deal_id, []),
                    contatos.get(deal_id, []),
                    movimentos,
                    agora,
                )
                linha.update(
                    fit_do_contato(fit_contatos.get(linha["contato_id"] or "", {}), self.nomes_fit)
                )
                linha["faixa_fit_inicial"] = linha["faixa_fit"]
                if linha["modificado_em"] and (maior is None or linha["modificado_em"] > maior):
                    maior = linha["modificado_em"]
                fechado_ha_muito = (
                    tipos.get(linha["etapa_id"], "aberta") != "aberta"
                    and linha["fechado_em"] is not None
                    and linha["fechado_em"] < limite_retencao
                )
                if fechado_ha_muito or not linha["pipeline_id"] or not linha["etapa_id"]:
                    removidos += sessao.execute(
                        delete(FunilNegocio).where(FunilNegocio.hubspot_deal_id == deal_id)
                    ).rowcount
                    continue
                stmt = insert(FunilNegocio).values(linha)
                atualizar = {c: stmt.excluded[c] for c in linha if c != "hubspot_deal_id"}
                # A faixa inicial é a primeira que aparecer; depois não muda.
                atualizar["faixa_fit_inicial"] = func.coalesce(
                    FunilNegocio.faixa_fit_inicial, stmt.excluded.faixa_fit_inicial
                )
                sessao.execute(
                    stmt.on_conflict_do_update(index_elements=["hubspot_deal_id"], set_=atualizar)
                )
                if self.prop_fit_negocio and linha["faixa_fit"]:
                    no_negocio = (
                        resultado.get("properties", {}).get(self.prop_fit_negocio) or ""
                    ).strip()
                    # Só grava se o negócio está vazio ou ainda tem o valor que o
                    # serviço gravou: valor mudado à mão é preservado.
                    if no_negocio != linha["faixa_fit"] and no_negocio in (
                        "",
                        anteriores.get(deal_id) or "",
                    ):
                        gravar_no_hubspot[deal_id] = {self.prop_fit_negocio: linha["faixa_fit"]}
                # O histórico vem inteiro a cada leitura: substitui os movimentos.
                sessao.execute(
                    delete(FunilMovimento).where(FunilMovimento.hubspot_deal_id == deal_id)
                )
                if movimentos:
                    sessao.execute(
                        insert(FunilMovimento).values(
                            [
                                {
                                    "hubspot_deal_id": deal_id,
                                    "etapa_id": m.etapa_id[:64],
                                    "entrou_em": m.entrou_em,
                                    "saiu_em": m.saiu_em,
                                }
                                for m in movimentos
                            ]
                        )
                    )
                gravados += 1
            # Dentro da transação: se o HubSpot falhar, a cópia não é gravada e
            # o lote é relido no próximo ciclo.
            if gravar_no_hubspot:
                await self.hubspot.atualizar_negocios(gravar_no_hubspot)
        return gravados, removidos, maior

    async def _incremental(
        self, cursor: datetime | None, tipos: dict[str, str], limite: datetime, resumo: Resumo
    ) -> datetime | None:
        while True:
            filtros = self._filtro_pipelines()
            if cursor is not None:
                filtros.append(
                    {
                        "propertyName": "hs_lastmodifieddate",
                        "operator": "GTE",
                        "value": _ms(cursor - SOBREPOSICAO_CURSOR),
                    }
                )
            depois: str | None = None
            inicio = cursor
            while True:
                pagina, depois = await self.hubspot.buscar_negocios(
                    filtros, "hs_lastmodifieddate", ["hs_lastmodifieddate"], depois
                )
                gravados, removidos, maior = await self._gravar(
                    [str(r["id"]) for r in pagina], tipos, limite
                )
                resumo.negocios_gravados += gravados
                resumo.negocios_removidos += removidos
                if maior and (cursor is None or maior > cursor):
                    cursor = maior
                    self._salvar_estado(cursor_modificado_em=cursor)
                if depois is None:
                    return cursor
                if int(depois) >= LIMITE_PAGINACAO_BUSCA:
                    break
            if cursor == inicio:
                # Mais de 10 mil negócios com a mesma data de modificação: a
                # reconciliação completa cobre o resto.
                logger.warning("busca incremental sem avanço; aguardando reconciliação")
                return cursor

    async def _todos_os_ids(self) -> list[str]:
        ids: list[str] = []
        ultimo: str | None = None
        while True:
            filtros = self._filtro_pipelines()
            if ultimo is not None:
                filtros.append({"propertyName": "hs_object_id", "operator": "GT", "value": ultimo})
            depois: str | None = None
            while True:
                pagina, depois = await self.hubspot.buscar_negocios(
                    filtros, "hs_object_id", ["hs_object_id"], depois
                )
                ids.extend(str(r["id"]) for r in pagina)
                if depois is None:
                    return ids
                if int(depois) >= LIMITE_PAGINACAO_BUSCA:
                    ultimo = ids[-1]
                    break

    async def _reconciliar(
        self, tipos: dict[str, str], limite: datetime, resumo: Resumo
    ) -> datetime | None:
        ids = await self._todos_os_ids()
        maior: datetime | None = None
        for i in range(0, len(ids), 200):
            gravados, removidos, maior_lote = await self._gravar(ids[i : i + 200], tipos, limite)
            resumo.negocios_gravados += gravados
            resumo.negocios_removidos += removidos
            if maior_lote and (maior is None or maior_lote > maior):
                maior = maior_lote
        existentes = set(ids)
        with self.sessoes() as sessao, sessao.begin():
            locais = set(sessao.scalars(select(FunilNegocio.hubspot_deal_id)))
            sumidos = sorted(locais - existentes)
            for i in range(0, len(sumidos), 1000):
                resumo.negocios_removidos += sessao.execute(
                    delete(FunilNegocio).where(
                        FunilNegocio.hubspot_deal_id.in_(sumidos[i : i + 1000])
                    )
                ).rowcount
        return maior

    async def sincronizar(self) -> Resumo:
        resumo = Resumo()
        await self.preparar()
        tipos = await self.sincronizar_etapas()
        resumo.etapas = len(tipos)
        estado = self._estado()
        agora = _agora()
        limite = agora - timedelta(days=self.settings.retencao_dias)
        reconciliar = estado.ultima_reconciliacao_em is None or (
            agora - estado.ultima_reconciliacao_em
            >= timedelta(hours=self.settings.funil_reconciliacao_horas)
        )
        if reconciliar:
            resumo.reconciliacao = True
            maior = await self._reconciliar(tipos, limite, resumo)
            cursor = estado.cursor_modificado_em
            if maior and (cursor is None or maior > cursor):
                cursor = maior
            self._salvar_estado(
                cursor_modificado_em=cursor, ultima_reconciliacao_em=agora, ultima_execucao_em=agora
            )
        else:
            await self._incremental(estado.cursor_modificado_em, tipos, limite, resumo)
            self._salvar_estado(ultima_execucao_em=agora)
        logger.info(
            "funil sincronizado",
            extra={
                "etapas": resumo.etapas,
                "negocios_gravados": resumo.negocios_gravados,
                "negocios_removidos": resumo.negocios_removidos,
                "reconciliacao": resumo.reconciliacao,
            },
        )
        return resumo


async def executar(settings: Settings, *, uma_vez: bool = False) -> None:
    from app.db.session import get_sessionmaker

    async with httpx.AsyncClient() as http:
        hubspot = ClienteHubSpot(
            http, settings.hubspot_token.get_secret_value(), settings.hubspot_url_base
        )
        sincronizador = SincronizadorFunil(get_sessionmaker(), hubspot, settings)
        while True:
            try:
                await sincronizador.sincronizar()
            except Exception:
                if uma_vez:
                    raise
                logger.exception("sincronização do funil falhou; nova tentativa no próximo ciclo")
            if uma_vez:
                return
            await asyncio.sleep(settings.funil_intervalo_minutos * 60)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--uma-vez", action="store_true", help="um ciclo e sai")
    args = parser.parse_args(argv)
    settings = get_settings()
    configurar_logging(settings.log_level)
    if not settings.funil_ativo:
        logger.warning("FUNIL_ATIVO=false; sincronização do funil desligada")
        return 0
    asyncio.run(executar(settings, uma_vez=args.uma_vez))
    return 0


if __name__ == "__main__":
    sys.exit(main())
