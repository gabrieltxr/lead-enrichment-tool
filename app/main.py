"""API: webhook do HubSpot, healthcheck e métricas.

O endpoint do webhook só valida e grava o evento como `pendente`. Todo o
processamento acontece no worker. `GET /metricas` expõe só contagens.
"""

import hmac
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.db.session import get_session
from app.hubspot.assinatura import requisicao_autentica
from app.hubspot.schemas import LoteWebhook
from app.servicos.ingestao import enfileirar
from app.servicos.metricas import calcular_metricas
from app.utils.logging import configurar_logging

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    configurar_logging(get_settings().log_level)
    yield


# Sem /docs, /redoc e /openapi.json: o serviço não tem API pública para documentar.
app = FastAPI(
    title="Enriquecimento de leads", lifespan=lifespan,
    docs_url=None, redoc_url=None, openapi_url=None,
)

# Um lote do HubSpot tem no máximo 100 eventos (~30 KB); o schema aceita até
# 1000. 1 MiB cobre com folga e impede que um corpo gigante seja lido para a
# memória antes de a assinatura ser conferida.
TAMANHO_MAXIMO_CORPO = 1024 * 1024

SessaoDep = Annotated[Session, Depends(get_session)]
SettingsDep = Annotated[Settings, Depends(get_settings)]


def _uri_assinada(request: Request, settings: Settings) -> str:
    """URI que o HubSpot usou ao assinar. Atrás de proxy, use WEBHOOK_URL_PUBLICA."""
    if not settings.webhook_url_publica:
        return str(request.url)
    query = request.url.query
    return settings.webhook_url_publica + (f"?{query}" if query else "")


async def _ler_corpo_limitado(request: Request, limite: int = TAMANHO_MAXIMO_CORPO) -> bytes:
    excedeu = HTTPException(status_code=413, detail="corpo grande demais")
    declarado = request.headers.get("content-length")
    if declarado and declarado.isdigit() and int(declarado) > limite:
        raise excedeu
    partes, total = [], 0
    async for parte in request.stream():
        total += len(parte)
        if total > limite:
            raise excedeu
        partes.append(parte)
    return b"".join(partes)


@app.post("/webhooks/hubspot")
async def receber_webhook(request: Request, sessao: SessaoDep, settings: SettingsDep) -> dict:
    corpo = await _ler_corpo_limitado(request)
    if not requisicao_autentica(
        segredo=settings.hubspot_webhook_secret.get_secret_value(),
        metodo=request.method,
        uri=_uri_assinada(request, settings),
        corpo=corpo,
        headers=request.headers,
        janela_segundos=settings.janela_assinatura_segundos,
        versoes_aceitas=settings.versoes_assinatura,
    ):
        logger.warning("webhook com assinatura invalida")
        raise HTTPException(status_code=401, detail="assinatura inválida")

    try:
        lote = LoteWebhook.model_validate_json(corpo)
    except ValidationError as exc:
        raise RequestValidationError(exc.errors(include_input=False)) from exc

    resultado = await run_in_threadpool(enfileirar, sessao, lote.root, settings)
    logger.info("lote recebido", extra={
        "recebidos": len(lote.root), "gravados": resultado.gravados,
        "duplicados": resultado.duplicados, "ignorados": resultado.ignorados,
    })
    return {
        "recebidos": len(lote.root),
        "gravados": resultado.gravados,
        "duplicados": resultado.duplicados,
        "ignorados": resultado.ignorados,
    }


@app.get("/health")
def health(sessao: SessaoDep) -> JSONResponse:
    try:
        sessao.execute(text("SELECT 1"))
    except Exception:
        logger.exception("healthcheck: banco indisponivel")
        return JSONResponse(status_code=503, content={"status": "erro", "banco": "indisponivel"})
    return JSONResponse(content={"status": "ok", "banco": "ok"})


def _autorizar_metricas(settings: Settings, authorization: str | None) -> None:
    esperado = f"Bearer {settings.metricas_token.get_secret_value()}"
    if not authorization or not hmac.compare_digest(authorization.encode(), esperado.encode()):
        raise HTTPException(status_code=401, detail="token inválido")


@app.get("/metricas")
def metricas(
    sessao: SessaoDep,
    settings: SettingsDep,
    authorization: Annotated[str | None, Header()] = None,
) -> dict:
    _autorizar_metricas(settings, authorization)
    limites = {}
    if settings.fonte_dominio_ativa:
        limites[settings.provedor_dominio_nome] = settings.limite_consumo_mensal_provedor
    return calcular_metricas(sessao, limites)
