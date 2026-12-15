# Fixtures

Respostas das APIs externas usadas nos testes unitários, no formato
documentado de cada API.

- `brasilapi/cnpj_19131243000197.json`: formato de `GET /api/cnpj/v1/{cnpj}`.
  CNPJ público usado nos exemplos da BrasilAPI. Os dados do sócio (QSA) foram
  substituídos por valores fictícios.
- `brasilapi/cnpj_11222333000181.json`: mesmo formato, com dados fictícios
  (CNPJ de exemplo com dígitos válidos). Usada no teste de reenriquecimento
  por troca de CNPJ.
- `hubspot/*.json`: formato das respostas da API CRM v3 (contato, nota e
  lista de propriedades), com dados fictícios.
- `hubspot/pipelines_negocios.json`, `negocio_com_historico.json` e
  `associacoes_negocio_empresa.json`: formato documentado de
  `GET /crm/v3/pipelines/deals`, `POST /crm/v3/objects/deals/batch/read` (com
  `propertiesWithHistory`) e `POST /crm/v4/associations/deals/companies/batch/read`,
  com dados fictícios. Montadas a partir da documentação; regrave com uma
  conta de teste quando houver uma.

Para regravar a fixture da BrasilAPI com a resposta real:

    curl -s https://brasilapi.com.br/api/cnpj/v1/19131243000197 \
      | python -m json.tool > tests/fixtures/brasilapi/cnpj_19131243000197.json

Não grave aqui respostas com dados pessoais reais (nomes, e-mails, telefones).

- `provedor_dominio/empresa_por_dominio.json`: resposta **fictícia** de um
  provedor genérico de dados por domínio (o provedor ainda não foi escolhido).
  Serve para testar o mapeamento por caminho (`PROVEDOR_DOMINIO_MAPA_CAMPOS`).
  Quando o provedor for definido, grave aqui uma resposta real (sem dados
  pessoais) e ajuste o mapa nos testes.
- `provedor_dominio/apollo_organizacao.json`: resposta **real** de
  `GET https://api.apollo.io/api/v1/organizations/enrich?domain=apollo.io`,
  gravada em 27/11/2026, com `account`, telefones e dados de pessoas removidos.
- `provedor_dominio/apollo_nao_encontrado.json`: resposta real para um domínio
  que não existe (HTTP 200, corpo `{}`).

  Para regravar (gasta 1 crédito; remova `account` e telefones antes de salvar):

      curl -s -H "x-api-key: $PROVEDOR_DOMINIO_API_KEY" \
        "https://api.apollo.io/api/v1/organizations/enrich?domain=apollo.io" \
        | python -m json.tool > tests/fixtures/provedor_dominio/apollo_organizacao.json
