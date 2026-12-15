"""Ingestão: decide quais eventos do webhook entram na fila.

- contact.creation: entra se o contato ainda não tem evento nenhum. Reenvios
  do HubSpot não duplicam.
- contact.propertyChange (com REENRIQUECIMENTO_ATIVO=true), na propriedade de
  CNPJ ou de e-mail: entra se a chave nova (CNPJ válido ou domínio corporativo)
  for diferente da que o último evento do contato consultou. Mudança para um
  valor inválido, vazio, e-mail pessoal ou para a mesma chave é ignorada, e não
  gasta consulta paga.

Em qualquer caso, se o contato já tem um evento aberto (pendente ou
processando), nada entra: o worker lê os valores atuais do contato quando
processa. Uma mudança que chega enquanto o evento está em processamento, depois
de o worker ler o contato, não é vista; reprocessar resolve.
"""

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.config import Settings
from app.db.models import EnriquecimentoEvento
from app.hubspot.schemas import (
    TIPO_CONTATO_ALTERADO,
    TIPO_CONTATO_CRIADO,
    EventoWebhook,
)
from app.servicos.normalizacao import dominio_do_email, normalizar_cnpj

STATUS_ABERTOS = ("pendente", "processando")


@dataclass
class ResultadoIngestao:
    gravados: int = 0
    duplicados: int = 0
    ignorados: int = 0


def gatilho_do_evento(evento: EventoWebhook, settings: Settings) -> tuple[str, str] | None:
    """(gatilho, chave normalizada) de um evento que pode entrar na fila, ou None."""
    if evento.subscription_type == TIPO_CONTATO_CRIADO:
        return "criacao", ""
    if evento.subscription_type != TIPO_CONTATO_ALTERADO or not settings.reenriquecimento_ativo:
        return None
    if evento.property_name == settings.propriedade_cnpj:
        chave = normalizar_cnpj(evento.property_value)
        return ("cnpj", chave) if chave else None
    if evento.property_name == settings.propriedade_email:
        chave = dominio_do_email(evento.property_value)
        return ("email", chave) if chave else None
    return None


def _ultimo_evento(sessao: Session, contact_id: str) -> EnriquecimentoEvento | None:
    return sessao.scalar(
        select(EnriquecimentoEvento)
        .where(EnriquecimentoEvento.hubspot_contact_id == contact_id)
        .order_by(EnriquecimentoEvento.id.desc())
        .limit(1)
    )


def _inserir(sessao: Session, contact_id: str, gatilho: str) -> bool:
    stmt = (
        insert(EnriquecimentoEvento)
        .values(hubspot_contact_id=contact_id, gatilho=gatilho)
        .on_conflict_do_nothing(
            index_elements=["hubspot_contact_id"],
            index_where=EnriquecimentoEvento.status.in_(STATUS_ABERTOS),
        )
        .returning(EnriquecimentoEvento.id)
    )
    return sessao.execute(stmt).first() is not None


def enfileirar(
    sessao: Session, eventos: list[EventoWebhook], settings: Settings
) -> ResultadoIngestao:
    resultado = ResultadoIngestao()
    for evento in eventos:
        alvo = gatilho_do_evento(evento, settings)
        if alvo is None:
            resultado.ignorados += 1
            continue
        gatilho, chave = alvo
        contact_id = str(evento.object_id)
        ultimo = _ultimo_evento(sessao, contact_id)
        if ultimo is not None:
            consultada = {
                "cnpj": ultimo.cnpj_consultado, "email": ultimo.dominio_consultado,
            }.get(gatilho)
            if gatilho == "criacao" or ultimo.status in STATUS_ABERTOS or consultada == chave:
                resultado.duplicados += 1
                continue
        if _inserir(sessao, contact_id, gatilho):
            resultado.gravados += 1
        else:
            resultado.duplicados += 1
    sessao.commit()
    return resultado
