# Enriquecimento de leads e painel de funil (HubSpot)

Projeto que enriquece automaticamente os contatos criados no HubSpot com dados de empresa (CNPJ e domínio) e acompanha o funil de vendas com alertas de negócios parados em um painel Power BI.

Este README é o material de apoio para o Claude Code. Ele descreve o que já existe, o que está planejado e as regras que não devem ser alteradas sem revisão.

> Os blocos marcados com **TODO** dependem de informações de cada empresa (responsáveis LGPD, contrato com a Apollo, perfil de cliente ideal). Preencha antes de colocar em produção.

---

## 1. Visão geral

O sistema tem dois componentes que se completam:

| Componente | Função | Estado |
|---|---|---|
| **Serviço de enriquecimento** (este repositório) | Recebe contatos novos do HubSpot, consulta fontes externas, grava os dados de volta no CRM e registra auditoria | Fase 3 concluída (BrasilAPI + fonte paga opcional por domínio + observabilidade) |
| **Painel de funil com alertas** (este repositório) | Copia os negócios do HubSpot para o Postgres, cria tarefas para negócios parados, manda um resumo diário ao gestor e alimenta o painel no Power BI | Implementado: sincronização, fit e porte, alertas e views do painel (seção 4) |

Ponto de ligação: o enriquecimento grava no contato porte, setor, região e as faixas de porte e fit. A sincronização leva essas faixas para cada negócio, e elas segmentam o funil e ajustam o limite de cada alerta.

---

## 2. Arquitetura

```
HubSpot (contact.creation)
   │  webhook assinado
   ▼
POST /webhooks/hubspot ──► PostgreSQL (fila de eventos + auditoria)
                               │  SELECT ... FOR UPDATE SKIP LOCKED
                               ▼
                         Worker (python -m app.servicos.worker)
                               │
              ┌────────────────┼──────────────────────┐
              ▼                ▼                      ▼
         BrasilAPI        Fonte por domínio      Lê/grava contato
         (CNPJ, grátis)   (opcional, paga)       no HubSpot + nota
                               │
                               ▼
                   Regras de confiança → propriedades no HubSpot
                   (inclui faixa_porte, fit_score e faixa_fit)
                               │
                               ▼
              HubSpot (pipelines, negócios, contatos)
                               │  API a cada 15 min (python -m app.servicos.funil)
                               ▼
              PostgreSQL (funil_*: cópia mínima, etapas, fit e porte)
                     │                                │
                     ▼                                ▼
       Alertas (app.servicos.alertas)       Views do schema painel
          │                  │                        │  usuário só de leitura
          ▼                  ▼                        ▼
   Tarefa no HubSpot   Resumo por e-mail    Painel de funil (Power BI)
```

O painel lê só o Postgres e não dispara alertas: o Power BI só alerta sobre números agregados, não sobre um negócio específico.

Princípios:
- **Nada é processado de forma síncrona na ingestão.** O webhook só grava na fila e responde.
- **Idempotência em todas as escritas.** Reprocessar um evento não duplica dados.
- **Escrita no HubSpot e auditoria na mesma transação lógica.** Se a escrita falhar, a auditoria é desfeita.

---

## 3. Serviço de enriquecimento

### 3.1 Ingestão

`POST /webhooks/hubspot`
- Valida a assinatura do HubSpot. Falha: 401.
- Valida o corpo (lista de 1 a 1000 eventos com `eventId`, `subscriptionType` e `objectId`). Falha: 422.
- Grava eventos `contact.creation` (um por contato: reenvios não duplicam) e, com `REENRIQUECIMENTO_ATIVO=true`, `contact.propertyChange` de `PROPRIEDADE_CNPJ` e `PROPRIEDADE_EMAIL` (seção 3.9). O resto é ignorado.
- No máximo um evento aberto (`pendente` ou `processando`) por contato, garantido por índice único parcial.
- Responde 200 com `{"recebidos", "gravados", "duplicados", "ignorados"}`.

`GET /health`: 200 se o banco responde, 503 caso contrário.

Atrás de proxy (Cloud Run, load balancer), defina `WEBHOOK_URL_PUBLICA` com a URL exata cadastrada no app do HubSpot. A assinatura inclui essa URL.

### 3.2 Assinatura

| Versão | Headers | Quem envia |
|---|---|---|
| v3 | `X-HubSpot-Signature-v3`, `X-HubSpot-Request-Timestamp` | Versão atual (padrão) |
| v1 | `X-HubSpot-Signature` | Assinaturas de webhook de apps |
| v2 | `X-HubSpot-Signature` (versão v2) | Ação "Send a webhook" de workflows |

- `ASSINATURAS_ACEITAS` define quais valem (padrão: só v3).
- v1 e v2 não protegem contra replay. Habilite só se o HubSpot não enviar v3.
- Plano Starter: use app com assinatura de webhook para `contact.creation` (e, para o reenriquecimento, `contact.propertyChange` das propriedades de CNPJ e e-mail). A ação de workflow exige Data Hub Professional ou Enterprise.
- Desde 26/10/2026 o HubSpot não cria mais apps privados legados. Crie o app na plataforma de desenvolvedor (projects). O secret é o client secret do app.
- Limites no Starter: 100 requisições a cada 10 s por app e 250.000 por dia por conta.

### 3.3 Worker

Ao iniciar:
- Cria no HubSpot as propriedades de controle `origem_enriquecimento` (texto) e `data_enriquecimento` (data), se faltarem.
- Avisa se alguma propriedade de `MAPA_PROPRIEDADES` não existir na conta.

Em loop:
1. Reserva até `WORKER_TAMANHO_LOTE` eventos com `SELECT ... FOR UPDATE SKIP LOCKED`, incrementa `tentativas` e reserva o evento por `WORKER_RESERVA_SEGUNDOS`. Se o worker cair, o evento volta à fila quando a reserva vence. Vários workers podem rodar juntos.
2. Lê o contato. Normaliza o domínio do e-mail, ignorando provedores genéricos (gmail.com, hotmail.com etc.). Lê o CNPJ de `PROPRIEDADE_CNPJ` e confere os dígitos verificadores.
3. Consulta as fontes aplicáveis (ver 3.4 e 3.5).
4. Aplica as regras de gravação (ver 3.6) e grava propriedades e auditoria.
5. Cria uma nota no contato listando campos e fontes, sem os valores.
6. Marca `concluido`.

Falhas: o evento volta a `pendente` com espera de 1, 2, 4... min (até 1 h). Ao atingir `MAX_TENTATIVAS`, ou num erro permanente (contato inexistente, HTTP 4xx), vira `erro` com a mensagem.

### 3.4 Fonte gratuita: BrasilAPI

- Roda só com CNPJ válido.
- Timeout de 10 s, até 4 tentativas com backoff em timeout, falha de rede, 429 e 5xx.
- CNPJ não encontrado (404) não é erro.
- Limite: 3 requisições por segundo.

### 3.5 Fonte paga por domínio (opcional)

Desligada por padrão (`FONTE_DOMINIO_ATIVA=false`). Roda depois da BrasilAPI: se a gratuita falhar, o evento volta à fila sem gastar consulta paga.

Preset padrão: **Apollo** (Organization Enrichment), que cobre empresas de qualquer país.
- Ligar: `FONTE_DOMINIO_ATIVA=true`, `PROVEDOR_DOMINIO_API_KEY`, `LIMITE_CONSUMO_MENSAL_PROVEDOR`.
- Chamada: `GET https://api.apollo.io/api/v1/organizations/enrich?domain={dominio}`, com header `x-api-key`. Custa 1 crédito por consulta.
- Limites observados na conta de teste: 50 por minuto, 200 por hora, 600 por dia. Ajuste com `PROVEDOR_DOMINIO_LIMITE_TAXA` e `PROVEDOR_DOMINIO_JANELA_TAXA_SEGUNDOS`.
- Campos extraídos: `nome_empresa`, `site`, `setor`, `pais`, `municipio`, `uf`, `cep`, `endereco`, além de `linkedin_empresa`, `num_funcionarios`, `receita_anual`, `ano_fundacao` e `descricao` (estes últimos só vão para a auditoria, a menos que sejam mapeados).
- Domínio desconhecido (200 com `{}`, 404 ou 204) é tratado como "sem dados", mas conta no consumo.
- 401 e 403 viram erro permanente do evento, para o problema aparecer logo.

Outro provedor: `PROVEDOR_DOMINIO_PRESET=personalizado` com `PROVEDOR_DOMINIO_URL`, `PROVEDOR_DOMINIO_API_KEY`, `PROVEDOR_DOMINIO_MAPA_CAMPOS` (JSON campo interno → caminho na resposta). Para um preset fixo, inclua uma entrada em `PRESETS` (`app/fontes/provedor_dominio.py`) e no `Literal` de `provedor_dominio_preset`.

### 3.6 Regras de gravação

| Situação | Grava? | Motivo na auditoria |
|---|---|---|
| Confiança abaixo de `CONFIANCA_MINIMA` (0.70) | não | `confianca_baixa` |
| Campo sem propriedade em `MAPA_PROPRIEDADES` | não | `sem_mapeamento` |
| Propriedade vazia no HubSpot | sim | `campo_vazio` |
| Valor atual foi preenchido manualmente | **nunca** | `campo_manual` |
| Valor atual foi gravado pelo serviço e a nova confiança é maior | sim | `confianca_maior` |
| Idem, com confiança igual ou menor | não | `confianca_nao_maior` |
| Valor atual já é o novo valor | não | `ja_aplicado` / `valor_igual_existente` |
| Reenriquecimento: valor atual foi gravado pelo serviço | sim, sem exigir confiança maior | `chave_alterada` |

- CNPJ exato tem confiança 1.00. Domínio exato tem `PROVEDOR_DOMINIO_CONFIANCA` (padrão 0.85).
- Quando duas fontes gravam a mesma propriedade, vence a maior confiança.
- A proteção de campo manual compara por propriedade: valor gravado pelo próprio serviço, por qualquer fonte, não conta como manual.
- `origem_enriquecimento` recebe as fontes que gravaram algo. `data_enriquecimento` recebe a data da gravação.
- Campo só vai para o HubSpot se estiver em `MAPA_PROPRIEDADES`.

### 3.7 Idempotência e reprocessamento

- Auditoria com chave única `(evento_id, campo, fonte)`, com upsert.
- Nota criada só se `hubspot_nota_id` estiver vazio.
- Valores já gravados não são regravados.

Reprocessar eventos com erro:
```bash
python -m scripts.reprocessar --todos --dry-run
python -m scripts.reprocessar --ids 12 15
```
Os eventos voltam a `pendente` com `tentativas` zerado. Só volta o evento mais recente de cada contato, e só se o contato não tiver outro evento aberto.

### 3.8 Controle de consumo mensal

A tabela `consumo_fonte` guarda um contador por fonte e mês (UTC). Antes de cada consulta paga, o worker incrementa o contador com uma única instrução `INSERT ... ON CONFLICT DO UPDATE ... WHERE consultas < limite`. Assim, vários workers nunca ultrapassam o limite.
- Cada consulta feita conta, com ou sem dados, inclusive novas tentativas.
- Se o evento falhar depois que a fonte paga respondeu (na gravação no HubSpot ou na nota), a nova tentativa reaproveita os campos guardados em `enriquecimento_consulta.campos` e não gasta outro crédito. Uma consulta que falhou não é reaproveitada.
- Ao atingir o limite, a fonte é pulada e o motivo `limite_atingido` vai para a auditoria e o log. O evento segue com as outras fontes.
- O contador zera na virada do mês.

### 3.9 Reenriquecimento (CNPJ ou e-mail alterado)

Desligado por padrão (`REENRIQUECIMENTO_ATIVO=false`). Para ligar, assine no app do HubSpot `contact.propertyChange` das propriedades `PROPRIEDADE_CNPJ` e `PROPRIEDADE_EMAIL`, e defina `REENRIQUECIMENTO_ATIVO=true`.

- **Quando entra na fila:** a mudança abre um evento novo (gatilho `cnpj` ou `email`) só se a chave normalizada (CNPJ válido ou domínio corporativo) for diferente da que o último evento do contato consultou. Mesmo CNPJ com outra máscara, outro e-mail do mesmo domínio, CNPJ inválido, valor apagado ou e-mail pessoal (Gmail, Outlook etc.) são ignorados e não gastam consulta paga. Contato sem evento nenhum (criado antes do serviço, ou que só recebeu o CNPJ depois) entra direto.
- **Evento aberto:** se o contato já tem evento pendente ou em processamento, a mudança não abre outro; o worker lê os valores atuais ao processar. Uma mudança que chega depois que o worker leu o contato não é vista; use `scripts.reprocessar` se precisar.
- **O que é regravado:** valores que o próprio serviço gravou antes são trocados pelos novos (motivo `chave_alterada`), mesmo sem confiança maior, porque descreviam a empresa antiga. Valor manual continua intocável. Numa troca de e-mail, um dado vindo do CNPJ que não mudou é mantido e não é trocado pelo dado do domínio. Se a fonte não trouxer nada para a chave nova, o valor antigo fica.
- **Nota:** cada reenriquecimento cria uma nota nova ("Reenriquecimento automático (CNPJ alterado)"), sem valores.
- **Custo:** troca de e-mail para outro domínio corporativo gasta 1 consulta da fonte paga, dentro do limite mensal.

---

## 4. Painel de funil com alertas

Decisões de 10 e 11/12/2026 (análise completa no documento "Painel de funil com alertas: opções e recomendações"):

| Ponto | Decisão | Por quê |
|---|---|---|
| Fonte dos dados | O serviço copia pipelines, negócios e o histórico de etapas para o Postgres (4.0) | Não há conector oficial do HubSpot no Power BI, e no Starter o tempo na etapa só existe no histórico da API |
| Stack do painel | Power BI lendo views prontas do schema `painel` (4.4); no começo só no Desktop, sem gateway | A regra fica em Python, testada, e o Power BI só desenha |
| Negócio parado | Dias na etapa acima do limite, ajustado pela faixa de fit, sem atividade recente nem agendada (4.2) | Pega negócio que tem atividade mas não avança, e ignora quem tem próximo passo marcado |
| Limite por etapa | Sugestão pelo histórico (percentil 75), ajustada em `LIMITES_ETAPA` antes de ligar | Parte de dados reais de cada empresa |
| Canal | Tarefa no HubSpot para o dono do negócio e resumo diário por e-mail para o gestor | O dado não sai do CRM, e e-mail é o canal que qualquer empresa tem |
| Automação | Job `alertas` no próprio serviço | Testado, versionado e idempotente; os alertas do Power BI não funcionam por negócio |
| Fit e porte | Calculados pelo serviço com `FIT_REGRAS` (exemplo genérico, cada empresa ajusta) (4.1) | O Starter não tem propriedade calculada |
| Nome do negócio | Não é copiado; o painel mostra o ID com link para o HubSpot | Razão social de MEI é dado pessoal |

Para ligar tudo, na ordem:
1. No app do HubSpot, adicione os escopos de leitura de negócios, empresas e contatos, e o de criação de tarefas (4.2). Para `FUNIL_GRAVAR_FIT_NO_NEGOCIO=true`, adicione também o de escrita em negócios.
2. Ligue `FUNIL_ATIVO=true` e espere a primeira sincronização (leitura completa).
3. Rode `python -m app.servicos.alertas --sugerir-limites`, ajuste a linha `LIMITES_ETAPA` com o time comercial e copie para o `.env`.
4. Preencha `RESUMO_DESTINATARIOS`, `SMTP_*` e `HUBSPOT_PORTAL_ID`, e ligue `ALERTAS_ATIVO=true`.
5. Crie o usuário `painel_leitura` e monte o painel seguindo `docs/painel-power-bi.md`.

### 4.0 Sincronização dos negócios (implementada)

`python -m app.servicos.funil` (serviço `funil` no compose) copia pipelines e negócios do HubSpot para o Postgres a cada `FUNIL_INTERVALO_MINUTOS`. O painel e os alertas leem só essas tabelas. Fica desligado até `FUNIL_ATIVO=true`.

- **Etapas:** lidas de `GET /crm/v3/pipelines/deals`. Etapa que some do pipeline fica marcada como arquivada. O tipo (aberta, ganha, perdida) vem de `isClosed` e da probabilidade.
- **Negócios:** busca incremental por `hs_lastmodifieddate` a partir do último valor visto, com 5 minutos de folga por causa do atraso de indexação da busca. A cada `FUNIL_RECONCILIACAO_HORAS`, uma leitura completa apaga daqui os negócios removidos no HubSpot ou que saíram de `FUNIL_PIPELINES`.
- **Tempo na etapa:** o Starter não tem as propriedades "Data de entrada na etapa". A data vem do histórico de `dealstage` (`propertiesWithHistory`), disponível em todos os planos, e cada entrada em etapa vira uma linha em `funil_movimento`.
- **Associações:** empresa principal (tipo 5) e, para quando não houver empresa, o contato de menor ID. Servem para segmentar por fit e porte.
- **Mínimo de dados:** só IDs, etapa, datas, valor, moeda e ID do dono. O nome do negócio e os dados de contato não são copiados. O painel mostra o ID com link para o HubSpot.
- **Retenção:** negócio ganho ou perdido com data de fechamento anterior a `RETENCAO_DIAS` é apagado e não volta a ser copiado.
- **Limites da API:** a busca respeita 5 requisições por segundo por conta, refaz a consulta antes do teto de 10.000 resultados e lê o histórico em lotes de 50.
- **Escopos do app no HubSpot:** `crm.objects.deals.read`, `crm.objects.companies.read` e `crm.objects.contacts.read`.

Rodar um ciclo à mão: `python -m app.servicos.funil --uma-vez`.

### 4.1 Campos enriquecidos usados pelo painel

Propriedades que o enriquecimento grava no contato (ver `MAPA_PROPRIEDADES`): `origem_enriquecimento`, `data_enriquecimento`, e as que forem mapeadas. Com o mapa padrão: `company`, `industry`, `city`, `state`, `zip`, `address`, `website`, `country`, e as três calculadas abaixo.

O Starter não tem propriedade calculada, então o serviço calcula porte e fit (`app/servicos/fit.py`) a partir do que as fontes trouxeram. Os três campos passam pelas mesmas regras dos demais: auditoria com fonte `calculo`, confiança mínima e proteção de campo manual. A confiança de cada um é a menor entre as dos campos usados. O worker cria as propriedades no contato se faltarem.

| Propriedade | Tipo | Como é calculada |
|---|---|---|
| `faixa_porte` | Seleção: micro, pequena, media, grande | `porte` da BrasilAPI (ME = micro, EPP = pequena). Para DEMAIS ou sem CNPJ, `num_funcionarios` da Apollo pelas faixas do Sebrae para comércio e serviços (até 9, 10 a 49, 50 a 99, 100 ou mais). DEMAIS sem número de funcionários = media. |
| `fit_score` | Número de 0 a 1 | Média ponderada das notas de porte, setor (termos procurados no CNAE ou no setor, sem acento) e UF, conforme `FIT_REGRAS`. Só a UF não basta: exige porte ou setor. |
| `faixa_fit` | Seleção: alto, medio, baixo | Cortes de `FIT_REGRAS` sobre o `fit_score`. |

`FIT_REGRAS` é o perfil de cliente ideal e é de cada empresa. O padrão é só um exemplo genérico (porte maior e setores de tecnologia pesam mais):

```json
{"pesos": {"porte": 0.5, "setor": 0.3, "uf": 0.2},
 "porte": {"micro": 0.2, "pequena": 0.5, "media": 0.8, "grande": 1.0},
 "setor": {"software": 1.0, "programas de computador": 1.0, "tecnologia": 1.0, "technology": 1.0,
           "informacao": 0.9, "consultoria": 0.8, "consulting": 0.8, "*": 0.4},
 "uf": {"SP": 1.0, "RJ": 0.8, "MG": 0.8, "PR": 0.8, "SC": 0.8, "RS": 0.8, "*": 0.5},
 "cortes": {"alto": 0.7, "medio": 0.45}}
```

`*` é a nota padrão de setor e UF. Os pesos não precisam somar 1. Uma regra inválida impede a inicialização.

No funil, cada negócio recebe `faixa_porte`, `fit_score` e `faixa_fit` do contato associado, e guarda em `faixa_fit_inicial` a primeira faixa vista, para o feedback loop da seção 4.3. Com `FUNIL_GRAVAR_FIT_NO_NEGOCIO=true`, a faixa também é gravada no próprio negócio do HubSpot (propriedade criada se faltar), para filtrar o quadro do pipeline. Isso exige o escopo `crm.objects.deals.write`. Se alguém mudar a faixa à mão no negócio, o serviço não sobrescreve.

O número de funcionários (`num_funcionarios`) continua só na auditoria e entra no cálculo da faixa de porte. A propriedade de contato `numemployees` do HubSpot é uma lista de faixas fixas, que não bate com essas faixas.

### 4.2 Alertas de negócios parados (implementados)

`python -m app.servicos.alertas` (serviço `alertas` no compose) roda a cada `ALERTAS_INTERVALO_MINUTOS` sobre as tabelas do funil. Fica desligado até `ALERTAS_ATIVO=true` e depende da sincronização (`FUNIL_ATIVO=true`).

**Negócio parado** é o que está numa etapa aberta há mais dias que o limite, sem atividade registrada nos últimos `ALERTAS_ATIVIDADE_DIAS` (`notes_last_updated`) e sem atividade futura agendada (`notes_next_activity_date`).

**Limite de cada etapa**, nesta ordem:
1. `LIMITES_ETAPA`, se a etapa estiver lá;
2. sugestão pelo histórico: percentil `ALERTAS_PERCENTIL` (75) do tempo que os negócios já passaram na etapa, se houver pelo menos `ALERTAS_MINIMO_AMOSTRAS` (10) passagens encerradas;
3. `ALERTAS_LIMITE_PADRAO_DIAS` (14).

Antes de ligar os alertas, veja a sugestão com `python -m app.servicos.alertas --sugerir-limites`. Ele lista cada etapa aberta com a sugestão e o limite em uso, e imprime uma linha `LIMITES_ETAPA=...` para ajustar e copiar para o `.env`.

**Segmento:** o limite é multiplicado pelo fator da faixa de fit do negócio (`ALERTAS_FATORES_FIT`). No padrão, fit alto alerta na metade do limite, fit médio e negócio sem fit no limite, e fit baixo não gera tarefa: aparece só no relatório semanal do resumo de segunda-feira.

**Canal:** cada alerta vira uma tarefa no HubSpot, associada ao negócio e atribuída ao dono, com prazo de `ALERTAS_PRAZO_TAREFA_DIAS` e prioridade alta para fit alto. O vendedor recebe a notificação do próprio HubSpot. O app precisa do escopo de criação de tarefas (no HubSpot, atividades como tarefas costumam exigir `crm.objects.contacts.write`; confirme na tela de escopos do app).

**Sem reenvio:** `alerta_negocio` aceita um alerta por negócio, etapa e janela de `ALERTAS_JANELA_DIAS`. O registro e a tarefa ficam na mesma transação: se o HubSpot falhar, o alerta volta no próximo ciclo. Negócio que muda de etapa começa a contar de novo.

**Resumo do gestor:** um e-mail por dia para `RESUMO_DESTINATARIOS`, a partir de `RESUMO_HORA` no fuso `RESUMO_FUSO`, por SMTP (`SMTP_*`). Traz os alertas novos desde o último resumo (etapa, dias, limite, faixa e link para o negócio, se `HUBSPOT_PORTAL_ID` estiver preenchido) e quantos negócios estão parados. Na segunda, inclui os parados de fit baixo.

**Funil desatualizado:** se a sincronização do funil não roda há mais de `ALERTAS_FUNIL_ATRASO_MAXIMO_MINUTOS` (60), nenhuma tarefa é criada, porque o negócio pode já ter andado no HubSpot. O log avisa a cada ciclo e o resumo do gestor abre com um aviso. Quando a sincronização volta, os alertas saem no ciclo seguinte.

Nem a tarefa nem o e-mail levam nome do negócio ou dado de contato.

### 4.3 Feedback loop

Cruzar negócios parados e fechados por faixa de fit e porte mostra se o score de enriquecimento prevê conversão. Use isso para ajustar as regras de confiança e o score.

### 4.4 Painel no Power BI

O Power BI lê só as views do schema `painel` (migração 0007), com o usuário `painel_leitura`, que não enxerga a auditoria nem a fila (`docs/sql/usuario_painel.sql`). As views já trazem a regra pronta: situação do negócio, dias na etapa, faixas de fit e porte, alertas, funil por etapa, fit × resultado e saúde do enriquecimento. Nenhuma tem nome do negócio, ID de contato ou valor de campo enriquecido.

O passo a passo de conexão, relacionamentos, medidas DAX, páginas sugeridas e publicação está em [`docs/painel-power-bi.md`](docs/painel-power-bi.md).

---

## 5. Configuração

### 5.1 Variáveis principais

Ver `.env.example`. Obrigatórias: `HUBSPOT_TOKEN`, `HUBSPOT_WEBHOOK_SECRET`, `METRICAS_TOKEN`, `DATABASE_URL`. Vazias, as três primeiras impedem a inicialização.

| Variável | Para quê | Padrão |
|---|---|---|
| `PROPRIEDADE_CNPJ` | Propriedade do HubSpot com o CNPJ | `cnpj` (TODO: confirmar o nome na conta) |
| `MAPA_PROPRIEDADES` | Campo interno → propriedade do HubSpot (JSON) | `razao_social`/`nome_empresa`→`company`, `municipio`→`city`, `uf`→`state`, `cep`→`zip`, `endereco`→`address`, `cnae_principal`/`setor`→`industry`, `site`→`website`, `pais`→`country`, e `faixa_porte`, `fit_score` e `faixa_fit` com o mesmo nome |
| `FIT_REGRAS` | Perfil de cliente ideal para o fit (JSON, seção 4.1) | exemplo genérico |
| `CONFIANCA_MINIMA` | Confiança mínima para gravar | 0.70 |
| `ASSINATURAS_ACEITAS` | Versões de assinatura aceitas | v3 |
| `JANELA_ASSINATURA_SEGUNDOS` | Tolerância do timestamp da v3 | ver `.env.example` |
| `WEBHOOK_URL_PUBLICA` | URL exata cadastrada no app (atrás de proxy) | vazio |
| `WORKER_TAMANHO_LOTE` / `WORKER_RESERVA_SEGUNDOS` | Tamanho do lote e reserva do evento | ver `.env.example` |
| `MAX_TENTATIVAS` | Tentativas antes de virar `erro` | ver `.env.example` |
| `FONTE_DOMINIO_ATIVA` | Liga a fonte paga | false |
| `LIMITE_CONSUMO_MENSAL_PROVEDOR` | Créditos por mês que se aceita gastar | ver `.env.example` |
| `RETENCAO_DIAS` | Dias até apagar eventos finalizados | 180 |
| `EXPURGO_INTERVALO_HORAS` | Intervalo do expurgo automático | 168 |
| `FUNIL_ATIVO` | Liga a sincronização do funil | false |
| `FUNIL_PIPELINES` | IDs dos pipelines sincronizados, separados por vírgula | vazio (todos) |
| `FUNIL_INTERVALO_MINUTOS` | Intervalo da sincronização incremental | 15 |
| `FUNIL_RECONCILIACAO_HORAS` | Intervalo da leitura completa | 24 |
| `FUNIL_GRAVAR_FIT_NO_NEGOCIO` | Grava a faixa de fit no negócio do HubSpot | false |
| `ALERTAS_ATIVO` | Liga os alertas de negócios parados | false |
| `LIMITES_ETAPA` | Limite em dias por etapa (JSON, etapa_id → dias) | vazio (histórico ou padrão) |
| `ALERTAS_LIMITE_PADRAO_DIAS` / `ALERTAS_PERCENTIL` / `ALERTAS_MINIMO_AMOSTRAS` | Limite sem histórico; percentil e mínimo de passagens da sugestão | 14 / 75 / 10 |
| `ALERTAS_FATORES_FIT` | Multiplicador do limite por faixa de fit (`null` = sem tarefa) | alto 0.5, medio 1.0, baixo null, sem_fit 1.0 |
| `ALERTAS_ATIVIDADE_DIAS` / `ALERTAS_JANELA_DIAS` / `ALERTAS_PRAZO_TAREFA_DIAS` | Atividade recente, janela sem reenvio e prazo da tarefa | 7 / 7 / 1 |
| `HUBSPOT_PORTAL_ID` | ID da conta, para os links do e-mail | vazio |
| `RESUMO_DESTINATARIOS` / `RESUMO_HORA` / `RESUMO_FUSO` | Resumo diário por e-mail | vazio / 8 / America/Sao_Paulo |
| `SMTP_HOST` / `SMTP_PORTA` / `SMTP_USUARIO` / `SMTP_SENHA` / `SMTP_REMETENTE` / `SMTP_SEGURANCA` | Servidor de envio do resumo | vazio / 587 / vazio / vazio / vazio / starttls |

### 5.2 Métricas

`GET /metricas` exige `Authorization: Bearer <METRICAS_TOKEN>`. Retorna somente contagens, sem dado de lead:
- `eventos_por_status`: pendente, processando, concluido, erro.
- `fontes`: consultas, com dados, sem dados, erro, limite atingido e taxa de sucesso por fonte.
- `leads_com_pelo_menos_3_campos`: percentual de concluídos com três ou mais campos preenchidos.
- `consumo_mensal`: consultas, limite e restante da fonte paga no mês.

Taxa de sucesso = consultas que trouxeram pelo menos um campo ÷ consultas feitas (com dados + sem dados + erro). Pulos por limite não entram na conta.

---

## 6. Execução local

Pré-requisitos: Docker com Compose, ou Python 3.12 e PostgreSQL 16.

```bash
cp .env.example .env          # preencha HUBSPOT_WEBHOOK_SECRET, HUBSPOT_TOKEN e METRICAS_TOKEN
docker compose up --build     # sobe db, migrações, API em :8080, worker, expurgo, funil e alertas
curl localhost:8080/health
```

Sem Docker:
```bash
python3.12 -m venv .venv && . .venv/bin/activate
pip install --require-hashes -r requirements-dev.lock
pip install --no-deps -e .
alembic upgrade head          # usa DATABASE_URL
uvicorn app.main:app --reload --port 8080
```

Worker em separado: `python -m app.servicos.worker`. Sincronização do funil: `python -m app.servicos.funil`. Alertas: `python -m app.servicos.alertas`.

### Testes

Testes unitários não precisam de banco. Os de integração usam um PostgreSQL real apontado por `TEST_DATABASE_URL` e recriam o schema a cada execução. Use um banco só para testes.

```bash
docker compose up -d db
TEST_DATABASE_URL=postgresql+psycopg2://leads:leads@localhost:5432/leads_test pytest
# ou tudo em container:
docker compose --profile tests run --rm tests
```

Cobertura mínima de 80%. O `pytest` puro não mede cobertura; para conferir (com `TEST_DATABASE_URL` definida, já que sem banco os testes de integração são pulados):

```bash
pytest --cov=app --cov-fail-under=80
```

No GitHub, o workflow `.github/workflows/ci.yml` roda a cada push e pull request: testes com PostgreSQL 16 e cobertura mínima de 80%, lint (`ruff`) e auditoria das dependências travadas (`pip-audit`).

### Migrações

```bash
alembic upgrade head
alembic revision -m "descrição"   # nova migração em app/db/migrations/versions/
```

Um teste compara os modelos SQLAlchemy com o schema gerado pelas migrações e falha se divergirem.

### Dependências

`pyproject.toml` declara as faixas aceitas. `requirements.lock` e `requirements-dev.lock` fixam versão e hash. A imagem instala com `--require-hashes`.

```bash
uv pip compile pyproject.toml --universal --python-version 3.12 --generate-hashes -o requirements.lock
uv pip compile pyproject.toml --extra dev --universal --python-version 3.12 --generate-hashes -o requirements-dev.lock
pip-audit -r requirements.lock   # opcional
```

---

## 7. Dados, tabelas e LGPD

### Tabelas

- `enriquecimento_evento` (fila): status (`pendente`, `processando`, `concluido`, `erro`) com CHECK no banco, `tentativas`, reserva e mensagem de erro. `gatilho` (`criacao`, `cnpj`, `email`) e as chaves usadas na consulta (`cnpj_consultado`, `dominio_consultado`, dados de empresa), que evitam reenriquecer sem mudança real.
- `enriquecimento_campo` (auditoria): uma linha por campo e fonte, com confiança `NUMERIC(3,2)` entre 0 e 1, motivo e flag `aplicado`.
- `enriquecimento_consulta`: resultado de cada fonte por evento. Necessária para a taxa de sucesso, porque a auditoria de campos não registra consultas vazias ou com falha. Para a fonte paga, guarda também os campos devolvidos (dados da empresa), para a nova tentativa não gastar outro crédito; somem com o evento no expurgo.
- `consumo_fonte`: contador mensal atômico da fonte paga.
- `funil_etapa`, `funil_negocio`, `funil_movimento` e `funil_sincronizacao`: cópia mínima dos pipelines e negócios para o painel e os alertas (seção 4.0). `funil_sincronizacao` também guarda a data do último resumo de alertas.
- `alerta_negocio`: alertas criados, com o ID da tarefa no HubSpot. Apagados junto com o negócio.
- Schema `painel`: views de leitura para o Power BI (seção 4.4).

### LGPD

- Logs contêm somente IDs. O formatador substitui por `[removido]` campos como e-mail, nome, telefone e token, e mascara e-mails, telefones, CPF/CNPJ e tokens Bearer que aparecerem em mensagens.
- A nota no HubSpot não contém valores.
- Sócios (QSA) e telefones da BrasilAPI são descartados.
- O provedor por domínio recebe apenas o domínio corporativo, nunca o e-mail. Não mapeie campos de pessoas (contatos, executivos) em `PROVEDOR_DOMINIO_MAPA_CAMPOS`. Só dados de empresa.
- Razão social de MEI costuma conter nome ou CPF do titular, ou seja, é dado pessoal.
- **Retenção:** eventos finalizados há mais de `RETENCAO_DIAS` são apagados em cascata. O serviço `expurgo` faz isso no compose. Em outro ambiente, agende `python -m scripts.expurgar` semanalmente.
- **Pedido de eliminação de titular:** `python -m scripts.expurgar --contatos ID...`. Os dados já gravados no HubSpot seguem o processo do próprio HubSpot.
- **Funil:** a cópia dos negócios guarda só IDs, etapas, datas e valores, sem nome do negócio nem dados de contato. Se a associação ou o contato for removido no HubSpot, o ID do contato some daqui na próxima leitura completa (até `FUNIL_RECONCILIACAO_HORAS`). Negócios fechados há mais de `RETENCAO_DIAS` são apagados.
- **Alertas:** a tarefa no HubSpot e o resumo por e-mail levam só etapa, dias, limite, faixa de fit e link. O provedor de SMTP recebe esse conteúdo: se for um serviço externo, inclua-o na tabela de responsáveis abaixo.

### Responsáveis (preencher antes de produção)

| Papel | Preencher |
|---|---|
| Controladora (razão social e CNPJ) | TODO |
| Encarregado (DPO) | TODO |
| Canal de contato dos titulares | TODO |
| Base legal do tratamento (com teste de balanceamento, se for legítimo interesse) | TODO |
| Contrato com a Apollo (operador e transferência internacional) | TODO, antes de `FONTE_DOMINIO_ATIVA=true` |
| Microsoft (Power BI online), se o painel for publicado | TODO, antes de publicar (operador e transferência internacional) |
| Provedor de SMTP do resumo, se externo | TODO, antes de preencher `RESUMO_DESTINATARIOS` |

Microempresas, EPPs e startups podem ser dispensadas de nomear encarregado (Resolução CD/ANPD nº 2/2022), mas continuam obrigadas a manter canal com os titulares. A dispensa não vale para tratamento de alto risco. O enriquecimento com dados de terceiros pode se enquadrar nisso: confirme com a assessoria jurídica.

---

## 8. Segurança

- O webhook só aceita requisições assinadas pelo HubSpot, com corpo de até 1 MiB (acima disso, 413).
- Por padrão só a v3 é aceita.
- `PROVEDOR_DOMINIO_URL` precisa ser `https://` e não pode ter `{dominio}` no host. O domínio vem do e-mail do lead, e a chave vai em cada chamada.
- `/docs`, `/redoc` e `/openapi.json` estão desligados.
- Postgres do compose escuta só em `127.0.0.1`. A senha vem de `POSTGRES_PASSWORD` (padrão `leads`, só para desenvolvimento).
- A API escuta em HTTP na porta 8080. Em produção, exponha só por proxy com TLS.
- Container roda como usuário não root (uid 10001) e respeita `$PORT`.

---

## 9. Decisões de projeto (não reverter sem revisão)

1. **Idempotência de ingestão por contato e chave.** Criação entra uma vez por contato; mudança de CNPJ ou e-mail só entra se a chave normalizada mudou; no máximo um evento aberto por contato (índice único parcial). O `eventId` do HubSpot não garante unicidade e não é usado. Revisto em 2026-12-15 para o reenriquecimento (seção 3.9).
2. **Campo manual é intocável.** Valor não gravado pelo serviço nunca é sobrescrito.
3. **Webhook não processa síncrono.** A ingestão só grava na fila.
4. **Assinatura v3 por padrão.** v1 e v2 são exceções, com justificativa documentada.
5. **Fonte paga só depois da gratuita**, com contador mensal atômico.
6. **Nada de valor de lead em log ou nota.**
7. **Fonte paga só com dados de empresa.** Nunca endpoints de pessoas.

---

## 10. Para o Claude Code

Ao trabalhar neste repositório:
- Leia a seção 9 antes de mudar a lógica de regras, idempotência ou assinatura.
- Qualquer mudança em modelo SQLAlchemy exige migração Alembic. O teste de paridade falha caso contrário.
- Nunca adicione dado pessoal a log, nota do HubSpot ou mapeamento de fonte paga.
- Novas fontes entram por preset ou por classe em `app/fontes/`, nunca com `if` espalhado pelo worker.
- Propriedade nova do HubSpot: criar no HubSpot, incluir em `MAPA_PROPRIEDADES` e atualizar a seção 4.1 deste README.
- Testes: rodar unitários sempre. Integração só com `TEST_DATABASE_URL` apontando para um banco descartável.
- Não rodar nada que chame a Apollo sem confirmação: cada consulta consome crédito.

---

## 11. Pendências

- [ ] Confirmar numa conta real o escopo de criação de tarefas e o tipo de associação tarefa → negócio (216).
- [ ] Ajustar `LIMITES_ETAPA` com o time comercial antes de ligar os alertas.
- [ ] Montar o painel no Power BI Desktop e exportar o modelo para `docs/painel/funil.pbit`.
- [ ] Regravar as fixtures de pipelines, negócios e associações com uma conta de teste.
- [ ] Ajustar `FIT_REGRAS` ao perfil de cliente ideal de cada empresa.
- [ ] Confirmar o valor de `PROPRIEDADE_CNPJ` na conta.
- [ ] Assinar contrato com a Apollo antes de ligar a fonte paga.
- [ ] Preencher a tabela de responsáveis (seção 7).
- [ ] Validar com a assessoria jurídica a base legal e a dispensa de DPO.
- [ ] Configurar o proxy com TLS e `WEBHOOK_URL_PUBLICA` no ambiente de produção.
- [ ] Agendar o expurgo fora do compose, se o deploy não usar o serviço.
