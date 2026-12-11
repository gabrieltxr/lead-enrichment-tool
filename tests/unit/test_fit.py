from decimal import Decimal

import pytest
from pydantic import ValidationError

from app.config import Settings
from app.fontes.base import CampoEncontrado
from app.servicos.fit import (
    FIT_REGRAS_EXEMPLO,
    FitRegras,
    calcular_fit,
    campos_calculados,
    definicoes_propriedades_fit,
    faixa_fit,
    faixa_porte,
    nota_setor,
)

REGRAS = FitRegras.model_validate(FIT_REGRAS_EXEMPLO)


@pytest.mark.parametrize(
    ("porte", "funcionarios", "esperado"),
    [
        ("MICRO EMPRESA", None, "micro"),
        ("ME", "300", "micro"),
        ("EMPRESA DE PEQUENO PORTE", None, "pequena"),
        ("DEMAIS", None, "media"),
        ("DEMAIS", "5", "pequena"),
        ("DEMAIS", "60", "media"),
        ("DEMAIS", "100", "grande"),
        (None, "3", "micro"),
        (None, "49", "pequena"),
        (None, "250.0", "grande"),
        (None, None, None),
        (None, "lixo", None),
    ],
)
def test_faixa_porte(porte, funcionarios, esperado):
    assert faixa_porte(porte, funcionarios) == esperado


def test_nota_setor_ignora_acento_e_usa_padrao():
    assert nota_setor(
        REGRAS, "Desenvolvimento de programas de computador sob encomenda"
    ) == Decimal("1.0")
    assert nota_setor(REGRAS, "Comércio varejista de mercadorias") == Decimal("0.4")
    assert nota_setor(
        REGRAS, "Tratamento de dados, provedores de serviços de aplicação; Tecnologia"
    ) == Decimal("1.0")
    assert nota_setor(REGRAS, "Atividades de consultoria em gestão empresarial") == Decimal("0.8")
    assert nota_setor(REGRAS, "Tecnologia da Informação") == Decimal("1.0")
    assert nota_setor(REGRAS, None) is None


def test_calcular_fit_media_ponderada_das_dimensoes_conhecidas():
    # 0.5*1.0 + 0.3*1.0 + 0.2*1.0
    assert calcular_fit(REGRAS, "grande", "software", "SP") == Decimal("1.00")
    # Sem UF: (0.5*0.2 + 0.3*0.4) / 0.8
    assert calcular_fit(REGRAS, "micro", "padaria", None) == Decimal("0.28")
    # UF fora da lista usa o padrão
    assert calcular_fit(REGRAS, "media", None, "BA") == Decimal("0.71")


def test_calcular_fit_exige_porte_ou_setor():
    assert calcular_fit(REGRAS, None, None, "SP") is None
    assert calcular_fit(REGRAS, None, None, None) is None


def test_faixa_fit_pelos_cortes():
    assert faixa_fit(REGRAS, Decimal("0.70")) == "alto"
    assert faixa_fit(REGRAS, Decimal("0.45")) == "medio"
    assert faixa_fit(REGRAS, Decimal("0.44")) == "baixo"


def test_campos_calculados_usam_a_menor_confianca_dos_campos_usados():
    encontrados = [
        CampoEncontrado("porte", "DEMAIS", Decimal("1.00")),
        CampoEncontrado("num_funcionarios", "120", Decimal("0.85")),
        CampoEncontrado("cnae_principal", "Consultoria em TI", Decimal("1.00")),
        CampoEncontrado("setor", "information technology", Decimal("0.85")),
        CampoEncontrado("uf", "SP", Decimal("1.00")),
        CampoEncontrado("uf", "Sao Paulo", Decimal("0.85")),
    ]
    campos = {c.campo: c for c in campos_calculados(REGRAS, encontrados)}
    assert campos["faixa_porte"] == CampoEncontrado("faixa_porte", "grande", Decimal("0.85"))
    # Setor e UF vêm da fonte de maior confiança (CNAE e "SP").
    assert campos["fit_score"].valor == "0.94"
    assert campos["fit_score"].confianca == Decimal("0.85")
    assert campos["faixa_fit"].valor == "alto"


def test_campos_calculados_sem_dados_de_empresa():
    assert campos_calculados(REGRAS, [CampoEncontrado("uf", "SP", Decimal("1"))]) == []


def test_campos_calculados_so_setor():
    campos = campos_calculados(REGRAS, [CampoEncontrado("setor", "Software", Decimal("0.85"))])
    assert [c.campo for c in campos] == ["fit_score", "faixa_fit"]


@pytest.mark.parametrize(
    "regras",
    [
        {**FIT_REGRAS_EXEMPLO, "pesos": {"porte": 0, "setor": 0}},
        {**FIT_REGRAS_EXEMPLO, "pesos": {"receita": 1}},
        {**FIT_REGRAS_EXEMPLO, "porte": {"enorme": 1}},
        {**FIT_REGRAS_EXEMPLO, "uf": {"SP": 2}},
        {**FIT_REGRAS_EXEMPLO, "cortes": {"alto": 0.3, "medio": 0.5}},
    ],
)
def test_fit_regras_invalidas_impedem_a_inicializacao(regras):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, database_url="x", fit_regras=regras)


def test_fit_regras_por_variavel_de_ambiente(monkeypatch):
    monkeypatch.setenv(
        "FIT_REGRAS",
        '{"pesos":{"porte":1},"porte":{"grande":1},"setor":{},'
        '"uf":{},"cortes":{"alto":0.9,"medio":0.5}}',
    )
    regras = Settings(_env_file=None, database_url="x").regras_fit
    assert calcular_fit(regras, "grande", None, None) == Decimal("1.00")


def test_definicoes_so_para_campos_mapeados():
    nomes = [d["name"] for d in definicoes_propriedades_fit({"faixa_fit": "icp_faixa"})]
    assert nomes == ["icp_faixa"]
    definicao = definicoes_propriedades_fit({"faixa_porte": "faixa_porte"})[0]
    assert definicao["type"] == "enumeration"
    assert [o["value"] for o in definicao["options"]] == ["micro", "pequena", "media", "grande"]
