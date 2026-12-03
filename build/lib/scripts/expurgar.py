"""Apaga da auditoria os eventos antigos ou de um contato (LGPD).

Uso:
    python -m scripts.expurgar                        # usa RETENCAO_DIAS (padrão 180)
    python -m scripts.expurgar --continuo             # idem, a cada EXPURGO_INTERVALO_HORAS (padrão 168)
    python -m scripts.expurgar --dias 365 --dry-run   # quantos seriam apagados
    python -m scripts.expurgar --dias 365             # concluídos/com erro há mais de 365 dias
    python -m scripts.expurgar --contatos 123 456     # pedido de eliminação do titular

Apagar um evento apaga em cascata seus campos (`enriquecimento_campo`) e
consultas (`enriquecimento_consulta`). Eventos `pendente` ou `processando`
nunca são apagados por idade. `consumo_fonte` não tem dado do lead e fica.

O prazo de retenção é decisão do controlador dos dados (RETENCAO_DIAS). No
docker compose, o serviço `expurgo` roda `--continuo`; em outro ambiente,
agende `python -m scripts.expurgar` (cron, job do orquestrador) na mesma
frequência. Os dados já gravados no HubSpot não são afetados.
"""

import argparse
import logging
import sys
import time
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.db.models import EnriquecimentoEvento


def _filtro(dias: int | None, contatos: Sequence[str] | None) -> list:
    if contatos is not None:
        return [EnriquecimentoEvento.hubspot_contact_id.in_([str(c) for c in contatos])]
    limite = datetime.now(UTC) - timedelta(days=dias)
    return [
        EnriquecimentoEvento.status.in_(("concluido", "erro")),
        EnriquecimentoEvento.processado_em < limite,
    ]


def expurgar(
    sessao: Session,
    *,
    dias: int | None = None,
    contatos: Sequence[str] | None = None,
    dry_run: bool = False,
) -> list[int]:
    if (dias is None) == (contatos is None):
        raise ValueError("informe dias ou contatos")
    if dias is not None and dias < 1:
        raise ValueError("dias deve ser 1 ou mais")
    filtro = _filtro(dias, contatos)
    if dry_run:
        return list(sessao.scalars(select(EnriquecimentoEvento.id).where(*filtro)))
    stmt = delete(EnriquecimentoEvento).where(*filtro).returning(EnriquecimentoEvento.id)
    apagados = list(sessao.scalars(stmt))
    sessao.commit()
    return apagados


logger = logging.getLogger("expurgo")


def _executar(dias: int | None, contatos: Sequence[str] | None, dry_run: bool) -> int:
    from app.db.session import get_sessionmaker

    with get_sessionmaker()() as sessao:
        apagados = expurgar(sessao, dias=dias, contatos=contatos, dry_run=dry_run)
    acao = "seriam apagados" if dry_run else "apagados"
    # Só a contagem: IDs de contato não vão para a saída.
    print(f"{len(apagados)} evento(s) {acao}", flush=True)
    return len(apagados)


def executar_continuo(dias: int, intervalo_segundos: float, *, ciclos: int | None = None) -> None:
    """Expurga agora e depois a cada intervalo. Uma falha não derruba o loop."""
    feitos = 0
    while ciclos is None or feitos < ciclos:
        try:
            _executar(dias, None, dry_run=False)
        except Exception:
            logger.exception("expurgo falhou; nova tentativa no próximo ciclo")
        feitos += 1
        if ciclos is None or feitos < ciclos:
            time.sleep(intervalo_segundos)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    alvo = parser.add_mutually_exclusive_group()
    alvo.add_argument(
        "--dias", type=int,
        help="apaga eventos finalizados há mais de N dias (padrão: RETENCAO_DIAS)",
    )
    alvo.add_argument("--contatos", nargs="+", help="IDs de contato do HubSpot")
    parser.add_argument("--dry-run", action="store_true", help="não apaga nada")
    parser.add_argument(
        "--continuo", action="store_true",
        help="repete a cada EXPURGO_INTERVALO_HORAS (só por idade)",
    )
    args = parser.parse_args(argv)
    if args.dias is not None and args.dias < 1:
        parser.error("--dias deve ser 1 ou mais")
    if args.continuo and (args.contatos or args.dry_run):
        parser.error("--continuo não combina com --contatos nem --dry-run")

    from app.config import get_settings

    settings = get_settings()
    dias = args.dias
    if dias is None and args.contatos is None:
        dias = settings.retencao_dias

    if args.continuo:
        from app.utils.logging import configurar_logging

        configurar_logging(settings.log_level)
        executar_continuo(dias, settings.expurgo_intervalo_horas * 3600)
        return 0
    _executar(dias, args.contatos, args.dry_run)
    return 0


if __name__ == "__main__":
    sys.exit(main())
