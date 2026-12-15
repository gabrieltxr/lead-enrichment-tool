"""Alertas de negócios parados.

Uso:
    python -m app.servicos.alertas                    # roda a cada ALERTAS_INTERVALO_MINUTOS
    python -m app.servicos.alertas --uma-vez          # um ciclo e sai
    python -m app.servicos.alertas --sugerir-limites  # limites sugeridos pelo histórico

Lê só as tabelas do funil (app.servicos.funil). Um negócio está parado quando:
- está numa etapa aberta há mais dias que o limite da etapa, ajustado pela
  faixa de fit (ALERTAS_FATORES_FIT: fit alto alerta antes);
- não tem atividade registrada nos últimos ALERTAS_ATIVIDADE_DIAS; e
- não tem atividade futura agendada.

Limite de cada etapa, nesta ordem: LIMITES_ETAPA; sugestão pelo histórico
(percentil ALERTAS_PERCENTIL do tempo que os negócios já passaram na etapa,
com pelo menos ALERTAS_MINIMO_AMOSTRAS passagens); ALERTAS_LIMITE_PADRAO_DIAS.

Cada alerta vira uma tarefa no HubSpot para o dono do negócio. A tabela
alerta_negocio garante no máximo um alerta por negócio e etapa a cada
ALERTAS_JANELA_DIAS. Fit baixo não gera tarefa: entra só no resumo de segunda.

O resumo diário vai por e-mail para RESUMO_DESTINATARIOS a partir de
RESUMO_HORA (no fuso RESUMO_FUSO). Nem a tarefa nem o e-mail levam nome do
negócio ou dado de contato: só etapa, dias, faixa e link.
"""

import argparse
import asyncio
import json
import logging
import math
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings, get_settings
from app.db.models import (
    AlertaNegocio,
    FunilEtapa,
    FunilMovimento,
    FunilNegocio,
    FunilSincronizacao,
)
from app.hubspot.client import ClienteHubSpot
from app.utils.logging import configurar_logging

logger = logging.getLogger(__name__)

NOME_ESTADO_RESUMO = "resumo_alertas"
# Estado gravado pela sincronização do funil (app.servicos.funil.NOME_ESTADO).
NOME_ESTADO_FUNIL = "negocios"
UM_DIA = timedelta(days=1)


@dataclass(frozen=True)
class Sugestao:
    dias: int
    amostras: int


@dataclass(frozen=True)
class Limite:
    dias: int
    origem: str  # configurado, historico ou padrao


@dataclass(frozen=True)
class Parado:
    hubspot_deal_id: str
    etapa_id: str
    etapa_nome: str
    entrou_na_etapa_em: datetime
    dias_parado: int
    limite_dias: int
    ciclo: int
    faixa_fit: str | None
    dono_id: str | None
    gera_tarefa: bool


@dataclass
class ResumoCiclo:
    parados: int = 0
    alertas_criados: int = 0
    falhas: int = 0
    resumo_enviado: bool = False
    # Funil sem sincronizar há mais de ALERTAS_FUNIL_ATRASO_MAXIMO_MINUTOS: as
    # tarefas ficam suspensas, porque o negócio pode já ter andado no HubSpot.
    funil_desatualizado: bool = False


def _agora() -> datetime:
    return datetime.now(UTC)


# ---- limites ------------------------------------------------------------------


def percentil(valores: Sequence[float], p: int) -> int:
    """Percentil pelo método do posto mais próximo, arredondado para cima (dias)."""
    ordenados = sorted(valores)
    posto = max(math.ceil(p / 100 * len(ordenados)), 1)
    return max(math.ceil(ordenados[posto - 1]), 1)


def sugerir_limites(sessao: Session, p: int) -> dict[str, Sugestao]:
    """Percentil do tempo (dias) das passagens já encerradas em cada etapa aberta."""
    abertas = select(FunilEtapa.etapa_id).where(FunilEtapa.tipo == "aberta")
    stmt = select(FunilMovimento.etapa_id, FunilMovimento.entrou_em, FunilMovimento.saiu_em).where(
        FunilMovimento.saiu_em.is_not(None), FunilMovimento.etapa_id.in_(abertas)
    )
    duracoes: dict[str, list[float]] = {}
    for etapa_id, entrou, saiu in sessao.execute(stmt):
        duracoes.setdefault(etapa_id, []).append(max((saiu - entrou) / UM_DIA, 0))
    return {e: Sugestao(percentil(v, p), len(v)) for e, v in duracoes.items()}


def limite_da_etapa(etapa_id: str, settings: Settings, sugestoes: dict[str, Sugestao]) -> Limite:
    if etapa_id in settings.limites_etapa:
        return Limite(settings.limites_etapa[etapa_id], "configurado")
    sugestao = sugestoes.get(etapa_id)
    if sugestao and sugestao.amostras >= settings.alertas_minimo_amostras:
        return Limite(sugestao.dias, "historico")
    return Limite(settings.alertas_limite_padrao_dias, "padrao")


# ---- regra --------------------------------------------------------------------


def avaliar(
    negocio: FunilNegocio,
    etapa_nome: str,
    limite: int,
    settings: Settings,
    agora: datetime,
) -> Parado | None:
    """Parado ou None. Fit sem fator (null) fica parado mas sem tarefa."""
    if negocio.entrou_na_etapa_em is None:
        return None
    chave = negocio.faixa_fit or "sem_fit"
    fator = settings.alertas_fatores_fit.get(chave, settings.alertas_fatores_fit.get("sem_fit"))
    limite_efetivo = max(math.ceil(limite * (fator or 1)), 1)
    dias = int((agora - negocio.entrou_na_etapa_em) / UM_DIA)
    if dias <= limite_efetivo:
        return None
    recente = agora - timedelta(days=settings.alertas_atividade_dias)
    if negocio.ultima_atividade_em and negocio.ultima_atividade_em >= recente:
        return None
    if negocio.proxima_atividade_em and negocio.proxima_atividade_em >= agora:
        return None
    return Parado(
        hubspot_deal_id=negocio.hubspot_deal_id,
        etapa_id=negocio.etapa_id,
        etapa_nome=etapa_nome,
        entrou_na_etapa_em=negocio.entrou_na_etapa_em,
        dias_parado=dias,
        limite_dias=limite_efetivo,
        ciclo=(dias - limite_efetivo - 1) // settings.alertas_janela_dias,
        faixa_fit=negocio.faixa_fit,
        dono_id=negocio.dono_id,
        gera_tarefa=fator is not None,
    )


def texto_tarefa(parado: Parado) -> tuple[str, str]:
    """Assunto e corpo da tarefa. Sem nome do negócio nem dado de contato."""
    assunto = f"Negócio parado há {parado.dias_parado} dias em {parado.etapa_nome}"
    fit = f" (limite para fit {parado.faixa_fit})" if parado.faixa_fit else ""
    corpo = (
        f"<p>Este negócio está há {parado.dias_parado} dias na etapa "
        f"<strong>{parado.etapa_nome}</strong>, acima do limite de {parado.limite_dias} "
        f"dias{fit}, sem atividade recente nem agendada.</p>"
        "<p>Registre o próximo passo ou mova o negócio de etapa. "
        "Alerta automático do serviço de enriquecimento.</p>"
    )
    return assunto, corpo


def link_negocio(settings: Settings, deal_id: str) -> str:
    if settings.hubspot_portal_id:
        return f"https://app.hubspot.com/contacts/{settings.hubspot_portal_id}/record/0-3/{deal_id}"
    return f"negócio {deal_id}"


# ---- job ----------------------------------------------------------------------


class Alertas:
    def __init__(
        self,
        sessoes: sessionmaker[Session],
        hubspot: ClienteHubSpot,
        settings: Settings,
        enviar_email: Callable[[list[str], str, str], None] | None = None,
    ) -> None:
        self.sessoes = sessoes
        self.hubspot = hubspot
        self.settings = settings
        self.enviar_email = enviar_email

    def ultima_sincronizacao_funil(self) -> datetime | None:
        with self.sessoes() as sessao:
            estado = sessao.get(FunilSincronizacao, NOME_ESTADO_FUNIL)
            return estado.ultima_execucao_em if estado else None

    def funil_desatualizado(self, agora: datetime) -> bool:
        ultima = self.ultima_sincronizacao_funil()
        atraso = timedelta(minutes=self.settings.alertas_funil_atraso_maximo_minutos)
        return ultima is None or agora - ultima > atraso

    def parados(self, agora: datetime) -> list[Parado]:
        s = self.settings
        with self.sessoes() as sessao:
            sugestoes = sugerir_limites(sessao, s.alertas_percentil)
            stmt = (
                select(FunilNegocio, FunilEtapa.etapa_nome)
                .join(
                    FunilEtapa,
                    (FunilEtapa.pipeline_id == FunilNegocio.pipeline_id)
                    & (FunilEtapa.etapa_id == FunilNegocio.etapa_id),
                )
                .where(
                    FunilEtapa.tipo == "aberta",
                    FunilEtapa.arquivada.is_(False),
                    FunilNegocio.entrou_na_etapa_em.is_not(None),
                )
                .order_by(FunilNegocio.hubspot_deal_id)
            )
            resultado = []
            for negocio, etapa_nome in sessao.execute(stmt):
                limite = limite_da_etapa(negocio.etapa_id, s, sugestoes)
                parado = avaliar(negocio, etapa_nome, limite.dias, s, agora)
                if parado:
                    resultado.append(parado)
            return resultado

    async def _alertar(self, parado: Parado, agora: datetime) -> bool:
        """Registra o alerta e cria a tarefa na mesma transação. False se já existia."""
        stmt = (
            insert(AlertaNegocio)
            .values(
                hubspot_deal_id=parado.hubspot_deal_id,
                etapa_id=parado.etapa_id,
                entrou_na_etapa_em=parado.entrou_na_etapa_em,
                ciclo=parado.ciclo,
                dias_parado=parado.dias_parado,
                limite_dias=parado.limite_dias,
                faixa_fit=parado.faixa_fit,
                criado_em=agora,
            )
            .on_conflict_do_nothing(constraint="uq_alerta_negocio_negocio_etapa_ciclo")
            .returning(AlertaNegocio.id)
        )
        with self.sessoes() as sessao, sessao.begin():
            alerta_id = sessao.scalar(stmt)
            if alerta_id is None:
                return False
            assunto, corpo = texto_tarefa(parado)
            # Se o HubSpot falhar, o alerta não é gravado e volta no próximo ciclo.
            tarefa_id = await self.hubspot.criar_tarefa_negocio(
                parado.hubspot_deal_id,
                assunto,
                corpo,
                agora + timedelta(days=self.settings.alertas_prazo_tarefa_dias),
                parado.dono_id,
                "HIGH" if parado.faixa_fit == "alto" else "MEDIUM",
            )
            sessao.get(AlertaNegocio, alerta_id).hubspot_tarefa_id = tarefa_id
        return True

    async def executar_ciclo(self, agora: datetime | None = None) -> ResumoCiclo:
        agora = agora or _agora()
        resumo = ResumoCiclo()
        parados = self.parados(agora)
        resumo.parados = len(parados)
        resumo.funil_desatualizado = self.funil_desatualizado(agora)
        if resumo.funil_desatualizado:
            logger.warning(
                "funil desatualizado; tarefas suspensas até a sincronização voltar",
                extra={"ultima_sincronizacao": str(self.ultima_sincronizacao_funil())},
            )
        for parado in parados:
            if not parado.gera_tarefa or resumo.funil_desatualizado:
                continue
            try:
                if await self._alertar(parado, agora):
                    resumo.alertas_criados += 1
            except Exception as exc:  # noqa: BLE001 - um negócio não para os outros
                resumo.falhas += 1
                logger.warning(
                    "alerta não criado; nova tentativa no próximo ciclo",
                    extra={
                        "hubspot_deal_id": parado.hubspot_deal_id,
                        "erro": type(exc).__name__,
                    },
                )
        resumo.resumo_enviado = await self.enviar_resumo_se_for_hora(
            agora, parados, resumo.funil_desatualizado
        )
        logger.info(
            "alertas verificados",
            extra={
                "parados": resumo.parados,
                "alertas_criados": resumo.alertas_criados,
                "falhas": resumo.falhas,
                "resumo_enviado": resumo.resumo_enviado,
                "funil_desatualizado": resumo.funil_desatualizado,
            },
        )
        return resumo

    # ---- resumo diário ----------------------------------------------------------

    def _ultimo_resumo(self) -> datetime | None:
        with self.sessoes() as sessao:
            estado = sessao.get(FunilSincronizacao, NOME_ESTADO_RESUMO)
            return estado.ultima_execucao_em if estado else None

    def _marcar_resumo(self, agora: datetime) -> None:
        stmt = insert(FunilSincronizacao).values(nome=NOME_ESTADO_RESUMO, ultima_execucao_em=agora)
        stmt = stmt.on_conflict_do_update(
            index_elements=["nome"], set_={"ultima_execucao_em": agora}
        )
        with self.sessoes() as sessao, sessao.begin():
            sessao.execute(stmt)

    def montar_resumo(
        self,
        desde: datetime,
        agora: datetime,
        parados: list[Parado],
        funil_desatualizado: bool = False,
    ) -> tuple[str, str]:
        s = self.settings
        local = agora.astimezone(ZoneInfo(s.resumo_fuso))
        with self.sessoes() as sessao:
            stmt = (
                select(AlertaNegocio, FunilEtapa.etapa_nome)
                .join(FunilNegocio, FunilNegocio.hubspot_deal_id == AlertaNegocio.hubspot_deal_id)
                .join(
                    FunilEtapa,
                    (FunilEtapa.pipeline_id == FunilNegocio.pipeline_id)
                    & (FunilEtapa.etapa_id == AlertaNegocio.etapa_id),
                )
                .where(AlertaNegocio.criado_em > desde, AlertaNegocio.criado_em <= agora)
                .order_by(AlertaNegocio.dias_parado.desc())
            )
            novos = sessao.execute(stmt).all()
        linhas = [f"Resumo de negócios parados, {local:%d/%m/%Y}.", ""]
        if funil_desatualizado:
            ultima = self.ultima_sincronizacao_funil()
            quando = (
                f"{ultima.astimezone(ZoneInfo(s.resumo_fuso)):%d/%m %H:%M}" if ultima else "nunca"
            )
            linhas += [
                f"ATENÇÃO: a sincronização do funil não roda desde {quando}. "
                "Nenhuma tarefa foi criada e a lista abaixo pode estar desatualizada. "
                "Verifique o job funil (logs e token do HubSpot).",
                "",
            ]
        if novos:
            linhas.append(f"{len(novos)} alerta(s) novo(s), cada um com tarefa para o dono:")
            for alerta, etapa_nome in novos:
                fit = alerta.faixa_fit or "sem fit"
                linhas.append(
                    f"- {etapa_nome}: {alerta.dias_parado} dias (limite {alerta.limite_dias}), "
                    f"fit {fit}. {link_negocio(s, alerta.hubspot_deal_id)}"
                )
        else:
            linhas.append("Nenhum alerta novo desde o último resumo.")
        com_tarefa = sum(p.gera_tarefa for p in parados)
        linhas += [
            "",
            f"Parados agora: {com_tarefa} com alerta e "
            f"{len(parados) - com_tarefa} sem alerta (fit fora dos alertas).",
        ]
        if local.weekday() == 0:
            sem_alerta = [p for p in parados if not p.gera_tarefa]
            linhas += ["", "Relatório semanal: parados sem alerta (fit baixo)"]
            if sem_alerta:
                for p in sorted(sem_alerta, key=lambda p: p.dias_parado, reverse=True):
                    linhas.append(
                        f"- {p.etapa_nome}: {p.dias_parado} dias (limite {p.limite_dias}). "
                        f"{link_negocio(s, p.hubspot_deal_id)}"
                    )
            else:
                linhas.append("Nenhum.")
        linhas += ["", "Enviado automaticamente pelo serviço de enriquecimento de leads."]
        assunto = f"Negócios parados: {len(novos)} alerta(s) novo(s) em {local:%d/%m}"
        return assunto, "\n".join(linhas)

    async def enviar_resumo_se_for_hora(
        self, agora: datetime, parados: list[Parado], funil_desatualizado: bool = False
    ) -> bool:
        s = self.settings
        destinatarios = s.destinatarios_resumo
        if not destinatarios or self.enviar_email is None:
            return False
        fuso = ZoneInfo(s.resumo_fuso)
        local = agora.astimezone(fuso)
        ultimo = self._ultimo_resumo()
        if local.hour < s.resumo_hora:
            return False
        if ultimo and ultimo.astimezone(fuso).date() >= local.date():
            return False
        desde = ultimo or agora - UM_DIA
        assunto, texto = self.montar_resumo(desde, agora, parados, funil_desatualizado)
        await asyncio.to_thread(self.enviar_email, destinatarios, assunto, texto)
        self._marcar_resumo(agora)
        return True


# ---- linha de comando -----------------------------------------------------------


def imprimir_sugestao(sessoes: sessionmaker[Session], settings: Settings) -> dict[str, int]:
    """Tabela das etapas abertas com a sugestão e o limite em uso; devolve a sugestão."""
    with sessoes() as sessao:
        sugestoes = sugerir_limites(sessao, settings.alertas_percentil)
        etapas = sessao.scalars(
            select(FunilEtapa)
            .where(FunilEtapa.tipo == "aberta", FunilEtapa.arquivada.is_(False))
            .order_by(FunilEtapa.pipeline_nome, FunilEtapa.ordem)
        ).all()
    print(
        f"Percentil {settings.alertas_percentil}, mínimo de "
        f"{settings.alertas_minimo_amostras} passagens por etapa.\n"
    )
    sugerido: dict[str, int] = {}
    for etapa in etapas:
        sugestao = sugestoes.get(etapa.etapa_id)
        em_uso = limite_da_etapa(etapa.etapa_id, settings, sugestoes)
        if sugestao:
            sugerido[etapa.etapa_id] = sugestao.dias
            texto = f"{sugestao.dias} dias ({sugestao.amostras} passagens)"
        else:
            texto = "sem histórico"
        print(
            f"{etapa.pipeline_nome} / {etapa.etapa_nome} [{etapa.etapa_id}]: "
            f"sugestão {texto}; em uso {em_uso.dias} dias ({em_uso.origem})"
        )
    print("\nPara fixar os limites, ajuste e copie para o .env:")
    print("LIMITES_ETAPA=" + json.dumps(sugerido, separators=(",", ":")))
    return sugerido


async def executar(settings: Settings, *, uma_vez: bool = False) -> None:
    from app.db.session import get_sessionmaker
    from app.servicos.email import enviar_email

    def _enviar(destinatarios: list[str], assunto: str, texto: str) -> None:
        enviar_email(settings, destinatarios, assunto, texto)

    async with httpx.AsyncClient() as http:
        hubspot = ClienteHubSpot(
            http, settings.hubspot_token.get_secret_value(), settings.hubspot_url_base
        )
        alertas = Alertas(get_sessionmaker(), hubspot, settings, _enviar)
        while True:
            try:
                await alertas.executar_ciclo()
            except Exception:
                if uma_vez:
                    raise
                logger.exception("verificação de alertas falhou; nova tentativa no próximo ciclo")
            if uma_vez:
                return
            await asyncio.sleep(settings.alertas_intervalo_minutos * 60)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    grupo = parser.add_mutually_exclusive_group()
    grupo.add_argument("--uma-vez", action="store_true", help="um ciclo e sai")
    grupo.add_argument(
        "--sugerir-limites",
        action="store_true",
        help="mostra os limites sugeridos pelo histórico e sai",
    )
    args = parser.parse_args(argv)
    settings = get_settings()
    configurar_logging(settings.log_level)
    if args.sugerir_limites:
        from app.db.session import get_sessionmaker

        imprimir_sugestao(get_sessionmaker(), settings)
        return 0
    if not settings.alertas_ativo:
        logger.warning("ALERTAS_ATIVO=false; alertas desligados")
        return 0
    asyncio.run(executar(settings, uma_vez=args.uma_vez))
    return 0


if __name__ == "__main__":
    sys.exit(main())
