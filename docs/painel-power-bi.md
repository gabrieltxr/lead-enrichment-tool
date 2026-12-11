# Painel de funil no Power BI: passo a passo

Este guia monta o painel no Power BI Desktop a partir das views do schema `painel`, criadas pela migração 0007. Toda a regra de negócio (tempo na etapa, situação, fit, alertas) já vem pronta nas views, então o Power BI só desenha.

Começamos no Power BI Desktop, que é gratuito e não precisa de gateway. A publicação para o time está no fim do guia.

## 1. O que você precisa

- Power BI Desktop instalado (Windows, gratuito, na Microsoft Store ou no site da Microsoft).
- O serviço rodando com `FUNIL_ATIVO=true` há pelo menos um ciclo, para as tabelas terem dados.
- Acesso ao Postgres a partir do computador do Power BI. No `docker compose`, o banco escuta em `127.0.0.1:5432`, ou seja, só na própria máquina.

## 2. Criar o usuário só de leitura

O Power BI não usa o usuário dono do banco. O usuário `painel_leitura` só enxerga as views do schema `painel`, e não a auditoria nem a fila de eventos.

```bash
# fora do Docker
psql "$DATABASE_URL" -v senha="'troque-esta-senha'" -f docs/sql/usuario_painel.sql

# com docker compose
docker compose exec -T db psql -U leads -d leads -v senha="'troque-esta-senha'" < docs/sql/usuario_painel.sql
```

As aspas simples dentro das duplas fazem parte da senha que o `psql` recebe. Rode de novo para trocar a senha.

## 3. Conectar o Power BI ao banco

1. **Página Inicial > Obter dados > Mais... > Banco de dados PostgreSQL > Conectar.**
2. **Servidor:** `localhost:5432`. **Banco de dados:** `leads`. **Modo:** Importar. OK.
3. Na tela de credenciais, escolha **Banco de dados**, informe `painel_leitura` e a senha.
4. Se aparecer um erro de criptografia, é porque o Postgres do compose não usa SSL. Para o banco local, desmarque **Criptografar conexões** e conecte de novo. Com um banco em outra máquina, configure SSL no servidor em vez de desmarcar.
5. No Navegador, marque as oito views do schema `painel` e clique em **Carregar**:

| View | O que tem |
|---|---|
| `dim_etapa` | Etapas dos pipelines: nome, ordem, tipo (aberta, ganha, perdida) |
| `fato_negocio` | Um negócio por linha: situação, valor, dias na etapa, faixa de porte e de fit, se já foi alertado |
| `fato_movimento` | Cada passagem de um negócio por uma etapa, com a duração em dias |
| `fato_alerta` | Alertas criados, com dias parado e limite |
| `funil_por_etapa` | Quantos negócios passaram por cada etapa e quantos estão nela agora |
| `fit_resultado` | Ganhos, perdidos e taxa de ganho por faixa de fit inicial e porte |
| `enriquecimento_por_dia` | Consultas por dia, fonte e resultado |
| `campos_por_dia` | Campos encontrados por dia, fonte e motivo (gravado, manual, confiança baixa) |

Nenhuma view tem nome do negócio, ID de contato ou valor de campo enriquecido.

## 4. Relacionamentos

Abra a **Exibição de modelo** (ícone à esquerda). O Power BI pode criar relacionamentos sozinho: apague os que não estão nesta lista e crie os que faltarem, arrastando uma coluna sobre a outra.

| De (lado 1) | Para (lado muitos) |
|---|---|
| `dim_etapa[chave_etapa]` | `fato_negocio[chave_etapa]` |
| `dim_etapa[chave_etapa]` | `fato_movimento[chave_etapa]` |
| `dim_etapa[chave_etapa]` | `fato_alerta[chave_etapa]` |

Não ligue `negocio_id` entre as tabelas de fato. Isso cria dois caminhos de filtro e o Power BI desativa um deles.

Para as etapas aparecerem na ordem do pipeline, selecione `dim_etapa[etapa_nome]` e use **Ferramentas de coluna > Classificar por coluna > ordem**. Faça o mesmo com `funil_por_etapa[etapa_nome]`.

## 5. Medidas

Na Exibição de relatório, clique com o botão direito em `fato_negocio` e escolha **Nova medida**. Cole uma medida de cada vez:

```DAX
Negócios abertos = CALCULATE(COUNTROWS(fato_negocio), fato_negocio[situacao] = "aberto")

Valor em aberto = CALCULATE(SUM(fato_negocio[valor]), fato_negocio[situacao] = "aberto")

Abertos com alerta =
CALCULATE(
    COUNTROWS(fato_negocio),
    fato_negocio[situacao] = "aberto",
    fato_negocio[alertado_na_etapa_atual] = TRUE()
)

Dias médios na etapa atual =
CALCULATE(AVERAGE(fato_negocio[dias_na_etapa]), fato_negocio[situacao] = "aberto")

Taxa de ganho =
DIVIDE(
    CALCULATE(COUNTROWS(fato_negocio), fato_negocio[situacao] = "ganho"),
    CALCULATE(COUNTROWS(fato_negocio), fato_negocio[situacao] IN {"ganho", "perdido"})
)
```

Em `fato_movimento`:

```DAX
Tempo médio na etapa (dias) =
CALCULATE(AVERAGE(fato_movimento[dias]), fato_movimento[encerrado] = TRUE())
```

Em `fato_alerta`:

```DAX
Alertas nos últimos 30 dias =
CALCULATE(COUNTROWS(fato_alerta), fato_alerta[criado_em] >= NOW() - 30)
```

Formate **Taxa de ganho** como porcentagem (**Ferramentas de medida > Formato > Porcentagem**).

### Link para o HubSpot

Em `fato_negocio`, crie uma **Nova coluna**, trocando `SEU_PORTAL_ID` pelo ID da conta. O ID aparece na URL do HubSpot, depois de `/contacts/`.

```DAX
Abrir no HubSpot = "https://app.hubspot.com/contacts/SEU_PORTAL_ID/record/0-3/" & fato_negocio[negocio_id]
```

Depois, em **Ferramentas de coluna > Categoria de dados**, escolha **URL da Web**. Numa tabela, ative **Ícone de URL** nas opções de formatação para mostrar um link clicável.

## 6. Páginas sugeridas

**Funil**
- Visual **Funil** com `funil_por_etapa[etapa_nome]` em Categoria e `negocios_que_passaram` em Valores.
- **Cartões** com Negócios abertos, Valor em aberto, Abertos com alerta e Taxa de ganho.
- **Segmentação** por `dim_etapa[pipeline_nome]`.

**Negócios parados**
- **Tabela** com `Abrir no HubSpot`, `dim_etapa[etapa_nome]`, `dias_na_etapa`, `faixa_fit`, `faixa_porte`, `valor` e `alertado_na_etapa_atual`, filtrada por `situacao = aberto` e ordenada por `dias_na_etapa` decrescente.
- **Formatação condicional** em `dias_na_etapa` (escala de cores) para destacar os mais antigos.
- **Gráfico de colunas** com Tempo médio na etapa (dias) por `dim_etapa[etapa_nome]`. Serve para comparar com os limites de `LIMITES_ETAPA`.

**Fit e resultado** (feedback loop da seção 4.3 do README)
- **Matriz** com `fit_resultado[faixa_fit_inicial]` nas linhas, `faixa_porte` nas colunas e `taxa_ganho` nos valores. Se o fit alto não ganha mais que o baixo, é hora de rever `FIT_REGRAS`.

**Enriquecimento**
- **Gráfico de linhas** com `enriquecimento_por_dia[dia]` no eixo, `consultas` nos valores e `resultado` na legenda, com segmentação por `fonte`.
- **Gráfico de barras empilhadas** com `campos_por_dia[motivo]` por `campo`.

## 7. Atualizar e salvar

- No Desktop, os dados não se atualizam sozinhos: use **Página Inicial > Atualizar**.
- Salve como `.pbix` para uso próprio. Esse arquivo guarda uma cópia dos dados, então não o coloque no repositório.
- Para outra empresa reaproveitar o painel, use **Arquivo > Exportar > Modelo do Power BI**. O `.pbit` leva as consultas, os relacionamentos, as medidas e as páginas, mas não os dados. Ele pode entrar no repositório em `docs/painel/funil.pbit`.

## 8. Publicar para o time (depois)

Quando o time for usar o painel:

1. Cada pessoa que publica ou vê o painel online precisa de licença **Power BI Pro**. O preço de tabela é US$ 14 por usuário por mês.
2. Para atualizar um Postgres próprio, o serviço do Power BI precisa de um **gateway de dados local**. É um programa num Windows sempre ligado, na mesma rede do banco. Instale no modo padrão e cadastre a fonte PostgreSQL com o usuário `painel_leitura`. Um **Azure Database for PostgreSQL** dispensa o gateway.
3. Publique pelo Desktop (**Página Inicial > Publicar**) e agende a atualização no serviço. O plano Pro permite até 8 atualizações por dia.
4. **LGPD:** no serviço online, a Microsoft passa a ser operadora dos dados do painel, com transferência internacional. Inclua-a na tabela de responsáveis da seção 7 do README. As views não têm dado de contato, mas o painel tem dados comerciais da empresa.
