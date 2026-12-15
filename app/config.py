"""Configuração da aplicação, lida de variáveis de ambiente (ou do arquivo .env)."""

from decimal import Decimal
from functools import lru_cache
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.fontes.provedor_dominio import PRESETS
from app.servicos.fit import FIT_REGRAS_EXEMPLO, FitRegras


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    hubspot_token: SecretStr
    hubspot_webhook_secret: SecretStr
    webhook_url_publica: str | None = None
    janela_assinatura_segundos: int = Field(default=300, gt=0)
    # Versões de assinatura aceitas, separadas por vírgula (v1, v2, v3).
    # Padrão só v3: é a única com timestamp (protege contra replay).
    assinaturas_aceitas: str = "v3"

    database_url: str

    hubspot_url_base: str = "https://api.hubapi.com"
    brasilapi_url_base: str = "https://brasilapi.com.br/api/cnpj/v1"

    # Nomes das propriedades no HubSpot (blueprint: ajuste por conta).
    propriedade_email: str = "email"
    propriedade_cnpj: str = "cnpj"
    propriedade_origem: str = "origem_enriquecimento"
    propriedade_data: str = "data_enriquecimento"
    # Campo interno -> propriedade de contato. Campos fora do mapa são só auditados.
    mapa_propriedades: dict[str, str] = {
        "razao_social": "company",
        "municipio": "city",
        "uf": "state",
        "cep": "zip",
        "endereco": "address",
        "cnae_principal": "industry",
        # Campos do preset apollo (empresas de qualquer país)
        "nome_empresa": "company",
        "site": "website",
        "setor": "industry",
        "pais": "country",
        # Calculados pelo serviço (app/servicos/fit.py); criados no HubSpot se faltarem.
        "faixa_porte": "faixa_porte",
        "fit_score": "fit_score",
        "faixa_fit": "faixa_fit",
    }
    # Perfil de cliente ideal (JSON). O padrão é só um exemplo: ajuste por empresa.
    fit_regras: dict = Field(default_factory=lambda: dict(FIT_REGRAS_EXEMPLO))
    confianca_minima: Decimal = Field(default=Decimal("0.70"), ge=0, le=1)
    # Reenriquece quando PROPRIEDADE_CNPJ ou PROPRIEDADE_EMAIL mudam no contato.
    # Exige assinar contact.propertyChange dessas duas propriedades no app.
    reenriquecimento_ativo: bool = False

    # Fonte paga por domínio (Fase 3). Parte de um preset (apollo ou
    # personalizado); qualquer PROVEDOR_DOMINIO_* definido sobrescreve o preset.
    fonte_dominio_ativa: bool = False
    provedor_dominio_preset: Literal["apollo", "personalizado"] = "apollo"
    provedor_dominio_api_key: SecretStr | None = None
    limite_consumo_mensal_provedor: int = Field(default=1000, ge=0)
    provedor_dominio_nome: str | None = Field(default=None, min_length=1, max_length=50)
    # URL com o marcador {dominio}. Ex.: https://api.exemplo.com/v1/empresas?dominio={dominio}
    provedor_dominio_url: str | None = None
    provedor_dominio_header_auth: str | None = None
    provedor_dominio_prefixo_auth: str | None = None
    # Campo interno -> caminho na resposta JSON (com pontos). Ex.: {"setor": "empresa.setor"}
    provedor_dominio_mapa_campos: dict[str, str] | None = None
    # Confiança fixa dos campos do provedor (domínio exato, abaixo do CNPJ exato).
    provedor_dominio_confianca: Decimal = Field(default=Decimal("0.85"), ge=0, le=1)
    # Opcional: caminho na resposta com a confiança do próprio provedor (0 a 1).
    # Quando presente, vale o menor valor entre ela e PROVEDOR_DOMINIO_CONFIANCA.
    provedor_dominio_caminho_confianca: str | None = None
    # Limite de taxa: no máximo LIMITE_TAXA chamadas a cada JANELA_TAXA_SEGUNDOS.
    provedor_dominio_limite_taxa: int | None = Field(default=None, ge=1)
    provedor_dominio_janela_taxa_segundos: float | None = Field(default=None, gt=0)

    # Token exigido em GET /metricas (Authorization: Bearer ...). Obrigatório.
    metricas_token: SecretStr

    # Retenção da auditoria (LGPD): eventos finalizados há mais de RETENCAO_DIAS
    # são apagados pelo expurgo, que roda a cada EXPURGO_INTERVALO_HORAS.
    retencao_dias: int = Field(default=180, ge=1)
    expurgo_intervalo_horas: float = Field(default=168, gt=0)

    # Funil de vendas (seção 4 do README): cópia mínima dos negócios no Postgres.
    # Exige os escopos crm.objects.deals.read, crm.objects.companies.read e
    # crm.objects.contacts.read no app do HubSpot.
    funil_ativo: bool = False
    # IDs de pipelines a sincronizar, separados por vírgula. Vazio = todos.
    funil_pipelines: str = ""
    funil_intervalo_minutos: float = Field(default=15, gt=0)
    # Releitura completa (pega negócios apagados ou que mudaram de pipeline).
    funil_reconciliacao_horas: float = Field(default=24, gt=0)
    # Copia a faixa de fit do contato para o negócio no HubSpot (filtro no quadro
    # do pipeline). Exige o escopo crm.objects.deals.write.
    funil_gravar_fit_no_negocio: bool = False

    # Alertas de negócios parados (job app.servicos.alertas). Exige o escopo de
    # criação de tarefas no app do HubSpot.
    alertas_ativo: bool = False
    alertas_intervalo_minutos: float = Field(default=60, gt=0)
    # Limite em dias por etapa (etapa_id -> dias). Etapa fora daqui usa a
    # sugestão pelo histórico (percentil abaixo) ou ALERTAS_LIMITE_PADRAO_DIAS.
    # Veja a sugestão com: python -m app.servicos.alertas --sugerir-limites
    limites_etapa: dict[str, int] = {}
    alertas_limite_padrao_dias: int = Field(default=14, ge=1)
    alertas_percentil: int = Field(default=75, ge=1, le=99)
    # Mínimo de passagens já encerradas por uma etapa para sugerir pelo histórico.
    alertas_minimo_amostras: int = Field(default=10, ge=1)
    # Multiplicador do limite por faixa de fit. null = não alerta (só no resumo
    # semanal). Negócio sem fit usa "sem_fit".
    alertas_fatores_fit: dict[str, float | None] = {
        "alto": 0.5, "medio": 1.0, "baixo": None, "sem_fit": 1.0,
    }
    # Atividade registrada nos últimos N dias tira o negócio da lista de parados.
    alertas_atividade_dias: int = Field(default=7, ge=0)
    # Um alerta por negócio e etapa a cada N dias.
    alertas_janela_dias: int = Field(default=7, ge=1)
    # Prazo da tarefa criada no HubSpot, em dias a partir do alerta.
    alertas_prazo_tarefa_dias: int = Field(default=1, ge=0)
    # Sem sincronização do funil há mais que isto, nenhuma tarefa é criada (os
    # dados podem estar velhos) e o resumo avisa. Use algumas vezes
    # FUNIL_INTERVALO_MINUTOS.
    alertas_funil_atraso_maximo_minutos: float = Field(default=60, gt=0)
    # ID da conta (portal) no HubSpot, só para montar links no e-mail.
    hubspot_portal_id: str | None = None

    # Resumo diário por e-mail para o gestor.
    resumo_destinatarios: str = ""
    resumo_hora: int = Field(default=8, ge=0, le=23)
    resumo_fuso: str = "America/Sao_Paulo"
    smtp_host: str | None = None
    smtp_porta: int = Field(default=587, ge=1, le=65535)
    smtp_usuario: str | None = None
    smtp_senha: SecretStr | None = None
    smtp_remetente: str | None = None
    # starttls (porta 587), ssl (porta 465) ou nenhum (só para testes locais).
    smtp_seguranca: Literal["starttls", "ssl", "nenhum"] = "starttls"

    max_tentativas: int = Field(default=5, ge=1)
    worker_intervalo_segundos: float = Field(default=5.0, gt=0)
    worker_tamanho_lote: int = Field(default=10, ge=1)
    # Tempo que um evento fica reservado para um worker antes de poder ser retomado.
    worker_reserva_segundos: int = Field(default=600, ge=30)
    log_level: str = "INFO"

    @field_validator("hubspot_token", "hubspot_webhook_secret", "metricas_token")
    @classmethod
    def _exigir_segredo(cls, valor: SecretStr) -> SecretStr:
        # Com o client secret vazio, qualquer um calcula uma assinatura válida;
        # com o token de métricas vazio, o endpoint ficaria aberto.
        if not valor.get_secret_value().strip():
            raise ValueError("não pode ser vazio")
        return valor

    @field_validator("fit_regras")
    @classmethod
    def _validar_fit_regras(cls, valor: dict) -> dict:
        FitRegras.model_validate(valor)
        return valor

    @field_validator("alertas_fatores_fit")
    @classmethod
    def _validar_fatores(cls, valor: dict[str, float | None]) -> dict[str, float | None]:
        if not set(valor) <= {"alto", "medio", "baixo", "sem_fit"}:
            raise ValueError("ALERTAS_FATORES_FIT aceita alto, medio, baixo e sem_fit")
        if any(v is not None and v <= 0 for v in valor.values()):
            raise ValueError("fatores devem ser maiores que 0 (ou null para não alertar)")
        return valor

    @field_validator("limites_etapa")
    @classmethod
    def _validar_limites(cls, valor: dict[str, int]) -> dict[str, int]:
        if any(v < 1 for v in valor.values()):
            raise ValueError("LIMITES_ETAPA: cada limite deve ser de 1 dia ou mais")
        return valor

    @field_validator("resumo_fuso")
    @classmethod
    def _validar_fuso(cls, valor: str) -> str:
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

        try:
            ZoneInfo(valor)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"RESUMO_FUSO desconhecido: {valor}") from exc
        return valor

    @field_validator("assinaturas_aceitas")
    @classmethod
    def _validar_assinaturas(cls, valor: str) -> str:
        versoes = {v.strip().lower() for v in valor.split(",") if v.strip()}
        if not versoes or not versoes <= {"v1", "v2", "v3"}:
            raise ValueError("ASSINATURAS_ACEITAS deve listar v1, v2 e/ou v3")
        return ",".join(sorted(versoes))

    @model_validator(mode="after")
    def _aplicar_preset_e_validar_fonte_dominio(self) -> "Settings":
        for chave, valor in PRESETS[self.provedor_dominio_preset].items():
            if getattr(self, f"provedor_dominio_{chave}") is None:
                setattr(self, f"provedor_dominio_{chave}", valor)
        if not self.fonte_dominio_ativa:
            return self
        faltando = [
            nome for nome, valor in (
                ("PROVEDOR_DOMINIO_URL", self.provedor_dominio_url),
                ("PROVEDOR_DOMINIO_API_KEY", self.provedor_dominio_api_key),
                ("PROVEDOR_DOMINIO_MAPA_CAMPOS", self.provedor_dominio_mapa_campos),
            ) if not valor
        ]
        if faltando:
            raise ValueError(f"FONTE_DOMINIO_ATIVA=true exige {', '.join(faltando)}")
        if "{dominio}" not in self.provedor_dominio_url:
            raise ValueError("PROVEDOR_DOMINIO_URL deve conter o marcador {dominio}")
        # O domínio vem do e-mail do lead (dado externo). Se ele pudesse cair no
        # host, um lead poderia direcionar a chamada (com a chave da API) para
        # qualquer servidor. E a chave só trafega com TLS.
        partes = urlsplit(self.provedor_dominio_url)
        if partes.scheme != "https" or not partes.hostname:
            raise ValueError("PROVEDOR_DOMINIO_URL deve usar https://")
        if "{dominio}" in partes.netloc:
            raise ValueError("PROVEDOR_DOMINIO_URL não pode ter {dominio} no host")
        return self

    @property
    def destinatarios_resumo(self) -> list[str]:
        return [e.strip() for e in self.resumo_destinatarios.split(",") if e.strip()]

    @model_validator(mode="after")
    def _validar_resumo(self) -> "Settings":
        if self.destinatarios_resumo and not (self.smtp_host and self.smtp_remetente):
            raise ValueError("RESUMO_DESTINATARIOS exige SMTP_HOST e SMTP_REMETENTE")
        return self

    @property
    def regras_fit(self) -> FitRegras:
        return FitRegras.model_validate(self.fit_regras)

    @property
    def pipelines_funil(self) -> list[str]:
        # IDs de pipeline do HubSpot são minúsculos, e a busca exige minúsculas em IN.
        return sorted({p.strip().lower() for p in self.funil_pipelines.split(",") if p.strip()})

    @property
    def versoes_assinatura(self) -> frozenset[str]:
        return frozenset(self.assinaturas_aceitas.split(","))


@lru_cache
def get_settings() -> Settings:
    return Settings()
