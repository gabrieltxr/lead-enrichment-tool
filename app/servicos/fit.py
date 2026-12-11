"""Porte e fit calculados a partir dos campos enriquecidos.

O Starter do HubSpot não tem propriedade calculada, então o serviço calcula e
grava três campos no contato, pelo mesmo caminho dos demais (auditoria,
confiança mínima e proteção de campo manual):

- `faixa_porte`: micro, pequena, media ou grande;
- `fit_score`: nota de 0 a 1, média ponderada de porte, setor e UF;
- `faixa_fit`: alto, medio ou baixo, por cortes sobre o `fit_score`.

Os pesos são do negócio, não técnicos: `FIT_REGRAS` traz um exemplo genérico
e cada empresa ajusta o seu perfil de cliente ideal.
"""

import unicodedata
from decimal import ROUND_HALF_UP, Decimal

from pydantic import BaseModel, Field, field_validator, model_validator

from app.fontes.base import CampoEncontrado

FONTE_CALCULO = "calculo"
FAIXAS_PORTE = ("micro", "pequena", "media", "grande")
FAIXAS_FIT = ("alto", "medio", "baixo")
# Chave de valor padrão em setor e uf.
PADRAO = "*"


def _sem_acento(texto: str) -> str:
    normal = unicodedata.normalize("NFKD", texto)
    return "".join(c for c in normal if not unicodedata.combining(c)).lower().strip()


class Cortes(BaseModel):
    alto: Decimal = Field(ge=0, le=1)
    medio: Decimal = Field(ge=0, le=1)

    @model_validator(mode="after")
    def _ordem(self) -> "Cortes":
        if self.medio > self.alto:
            raise ValueError("o corte de medio não pode ser maior que o de alto")
        return self


class FitRegras(BaseModel):
    """Formato de FIT_REGRAS. Notas de 0 a 1; pesos relativos (não precisam somar 1)."""

    pesos: dict[str, Decimal]
    porte: dict[str, Decimal]
    # Termo (sem acento, minúsculo) procurado no CNAE ou no setor -> nota. "*" = padrão.
    setor: dict[str, Decimal]
    # Sigla da UF -> nota. "*" = padrão.
    uf: dict[str, Decimal]
    cortes: Cortes

    @field_validator("pesos")
    @classmethod
    def _pesos(cls, valor: dict[str, Decimal]) -> dict[str, Decimal]:
        if not set(valor) <= {"porte", "setor", "uf"} or not any(v > 0 for v in valor.values()):
            raise ValueError("pesos aceita porte, setor e uf, com pelo menos um maior que 0")
        if any(v < 0 for v in valor.values()):
            raise ValueError("pesos não podem ser negativos")
        return valor

    @field_validator("porte", "setor", "uf")
    @classmethod
    def _notas(cls, valor: dict[str, Decimal]) -> dict[str, Decimal]:
        if any(not 0 <= v <= 1 for v in valor.values()):
            raise ValueError("notas devem ficar entre 0 e 1")
        return valor

    @field_validator("porte")
    @classmethod
    def _faixas_porte(cls, valor: dict[str, Decimal]) -> dict[str, Decimal]:
        if not set(valor) <= set(FAIXAS_PORTE):
            raise ValueError(f"porte aceita {', '.join(FAIXAS_PORTE)}")
        return valor

    @field_validator("setor")
    @classmethod
    def _setor_sem_acento(cls, valor: dict[str, Decimal]) -> dict[str, Decimal]:
        return {(_sem_acento(k) if k != PADRAO else k): v for k, v in valor.items()}

    @field_validator("uf")
    @classmethod
    def _uf_maiuscula(cls, valor: dict[str, Decimal]) -> dict[str, Decimal]:
        return {(k.strip().upper() if k != PADRAO else k): v for k, v in valor.items()}


# Exemplo genérico (decisão de 2026-12-11): porte maior e setores de tecnologia
# pesam mais. Troque pelo perfil de cliente ideal da empresa.
FIT_REGRAS_EXEMPLO: dict = {
    "pesos": {"porte": 0.5, "setor": 0.3, "uf": 0.2},
    "porte": {"micro": 0.2, "pequena": 0.5, "media": 0.8, "grande": 1.0},
    # Procura no CNAE (BrasilAPI, em português) e no setor (Apollo, em inglês).
    "setor": {
        "software": 1.0,
        "programas de computador": 1.0,
        "tecnologia": 1.0,
        "technology": 1.0,
        "informacao": 0.9,
        "consultoria": 0.8,
        "consulting": 0.8,
        PADRAO: 0.4,
    },
    "uf": {"SP": 1.0, "RJ": 0.8, "MG": 0.8, "PR": 0.8, "SC": 0.8, "RS": 0.8, PADRAO: 0.5},
    "cortes": {"alto": 0.7, "medio": 0.45},
}


def faixa_porte(porte: str | None, num_funcionarios: str | None) -> str | None:
    """Porte da BrasilAPI (ME, EPP, DEMAIS) e, para "DEMAIS" ou sem CNPJ, o
    número de funcionários pelas faixas do Sebrae para comércio e serviços."""
    funcionarios = _inteiro(num_funcionarios)
    texto = _sem_acento(porte or "")
    if "micro" in texto or texto in {"me", "01"}:
        return "micro"
    if "pequeno" in texto or texto in {"epp", "03"}:
        return "pequena"
    if funcionarios is not None:
        if funcionarios < 10:
            # "DEMAIS" fatura acima do limite de EPP: não é micro pela receita.
            return "pequena" if texto else "micro"
        if funcionarios < 50:
            return "pequena"
        if funcionarios < 100:
            return "media"
        return "grande"
    if texto:
        # DEMAIS sem número de funcionários: acima de EPP, no mínimo média.
        return "media"
    return None


def _inteiro(valor: str | None) -> int | None:
    if not valor:
        return None
    try:
        numero = int(Decimal(valor))
    except ArithmeticError:
        return None
    return numero if numero >= 0 else None


def nota_setor(regras: FitRegras, texto: str | None) -> Decimal | None:
    if not texto:
        return None
    alvo = _sem_acento(texto)
    notas = [nota for termo, nota in regras.setor.items() if termo != PADRAO and termo in alvo]
    if notas:
        return max(notas)
    return regras.setor.get(PADRAO)


def nota_uf(regras: FitRegras, uf: str | None) -> Decimal | None:
    if not uf:
        return None
    return regras.uf.get(uf.strip().upper(), regras.uf.get(PADRAO))


def calcular_fit(
    regras: FitRegras, porte: str | None, setor: str | None, uf: str | None
) -> Decimal | None:
    """Média ponderada das dimensões conhecidas. None sem porte nem setor."""
    notas = {
        "porte": regras.porte.get(porte) if porte else None,
        "setor": nota_setor(regras, setor),
        "uf": nota_uf(regras, uf),
    }
    usadas = {d: n for d, n in notas.items() if n is not None and regras.pesos.get(d, 0) > 0}
    # Só a UF não diz nada sobre a empresa: exige porte ou setor.
    if not usadas.keys() & {"porte", "setor"}:
        return None
    total = sum(regras.pesos[d] for d in usadas)
    nota = sum(regras.pesos[d] * n for d, n in usadas.items()) / total
    return nota.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def faixa_fit(regras: FitRegras, score: Decimal) -> str:
    if score >= regras.cortes.alto:
        return "alto"
    if score >= regras.cortes.medio:
        return "medio"
    return "baixo"


def _melhor(encontrados: list[CampoEncontrado], *campos: str) -> CampoEncontrado | None:
    candidatos = [c for c in encontrados if c.campo in campos and c.valor.strip()]
    return max(candidatos, key=lambda c: c.confianca, default=None)


def campos_calculados(
    regras: FitRegras, encontrados: list[CampoEncontrado]
) -> list[CampoEncontrado]:
    """faixa_porte, fit_score e faixa_fit a partir do que as fontes trouxeram.

    A confiança de cada campo calculado é a menor entre as dos campos usados.
    """
    porte = _melhor(encontrados, "porte")
    funcionarios = _melhor(encontrados, "num_funcionarios")
    setor = _melhor(encontrados, "cnae_principal", "setor")
    uf = _melhor(encontrados, "uf")

    resultado: list[CampoEncontrado] = []
    faixa = faixa_porte(
        porte.valor if porte else None, funcionarios.valor if funcionarios else None
    )
    usados_porte = [c for c in (porte, funcionarios) if c is not None]
    if faixa:
        resultado.append(
            CampoEncontrado("faixa_porte", faixa, min(c.confianca for c in usados_porte))
        )
    score = calcular_fit(regras, faixa, setor.valor if setor else None, uf.valor if uf else None)
    if score is not None:
        usados = [*(usados_porte if faixa else []), *(c for c in (setor, uf) if c is not None)]
        confianca = min(c.confianca for c in usados)
        resultado.append(CampoEncontrado("fit_score", str(score), confianca))
        resultado.append(CampoEncontrado("faixa_fit", faixa_fit(regras, score), confianca))
    return resultado


def definicoes_propriedades_fit(mapa: dict[str, str]) -> list[dict]:
    """Propriedades de contato para os campos calculados que estiverem mapeados."""
    opcoes_porte = [
        ("micro", "Micro"),
        ("pequena", "Pequena"),
        ("media", "Média"),
        ("grande", "Grande"),
    ]
    opcoes_fit = [("alto", "Alto"), ("medio", "Médio"), ("baixo", "Baixo")]

    def _selecao(nome: str, rotulo: str, descricao: str, opcoes: list[tuple[str, str]]) -> dict:
        return {
            "name": nome,
            "label": rotulo,
            "description": descricao,
            "groupName": "contactinformation",
            "type": "enumeration",
            "fieldType": "select",
            "options": [
                {"label": r, "value": v, "displayOrder": i} for i, (v, r) in enumerate(opcoes)
            ],
        }

    definicoes = {
        "faixa_porte": lambda nome: _selecao(
            nome, "Faixa de porte", "Porte da empresa, calculado pelo enriquecimento.", opcoes_porte
        ),
        "faixa_fit": lambda nome: _selecao(
            nome, "Faixa de fit", "Aderência ao perfil de cliente ideal (FIT_REGRAS).", opcoes_fit
        ),
        "fit_score": lambda nome: {
            "name": nome,
            "label": "Fit score",
            "description": "Nota de 0 a 1 de aderência ao perfil de cliente ideal.",
            "groupName": "contactinformation",
            "type": "number",
            "fieldType": "number",
        },
    }
    return [definicoes[campo](mapa[campo]) for campo in definicoes if campo in mapa]
