# Finance OS

Protótipo local com marca, tipografia e espaçamento próprios. Usa Python 3, SQLite e HTML/CSS renderizados no servidor. Foi desenvolvido para testar regras com dados sintéticos em uma única máquina.

## Rodar e testar

A partir desta pasta, execute:

```powershell
python app.py
```

Abra [Finance OS local](http://127.0.0.1:8765). O aplicativo cria o banco finance-local.sqlite3 na mesma pasta. Em outro terminal, execute:

```powershell
python -B test_app.py -v
```

Não há dependências Python de terceiros. A execução de verificação usou o Python 3.12 incluído no runtime do Codex.

## O que foi verificado no módulo Finanças da Omie

| Fluxo | Observação direta | Limite do teste |
|---|---|---|
| A pagar | O assistente oferece NF-e, código de barras e inserção manual. O formulário manual expõe fornecedor, vencimento, valor, categoria, previsão e conta. Há abas para retenções, departamentos, repetição, pagamentos e CNAB. | Abri o formulário vazio e saí sem salvar. |
| A receber | O assistente oferece as mesmas três entradas. O formulário manual expõe cliente, vencimento, valor, previsão, nota fiscal, projeto e vendedor. | Abri o formulário vazio e saí sem salvar. |
| Baixas | A fila de pagamentos mostra pendências, simulação, aprovação e confirmação. A de recebimentos mostra pendências, simulação e confirmação. | As filas exibiam estados vazios. Nenhum pagamento, recebimento ou estorno real foi executado. |
| Resumo | O atalho abriu o painel com saldo previsto e maiores atrasos a pagar. | Conferi a navegação e os componentes, sem validar totais da empresa. |
| Contas correntes | O atalho abriu a lista e a ação Incluir abriu o formulário, com tipo, nome, agência, conta e saldo inicial com data. | Nenhuma conta criada ou alterada. |
| Conciliação | A tela mostrou filtro de período, importação de extrato e acesso ao extrato de conta corrente. | Nenhum extrato importado e nenhum movimento conciliado. |

## Como as regras do protótipo foram reconstruídas

O título representa a obrigação ou o direito. Cada baixa adiciona um movimento positivo vinculado ao título. Um estorno registra um movimento negativo que aponta para a baixa original. O saldo vem do valor do título menos a soma líquida dos movimentos. Uma transação SQLite serializa as escritas concorrentes, registra a chave de repetição e impede operações acima do saldo. Reapresentar a mesma chave e o mesmo conteúdo é seguro. Reutilizar a chave com conteúdo diferente retorna HTTP 409.

O painel usa a competência para o resultado simplificado e a data da baixa ou do estorno para a movimentação de caixa. O indicador de vencido é derivado da data e do saldo. O cancelamento fica disponível quando todas as baixas foram revertidas. O cálculo atual assume reais e trabalha em centavos inteiros.

## Evidência de testes do protótipo

**17 testes automatizados passaram** em Python 3.12, com um banco temporário por cenário.

- Receita de R$ 1.000 em janeiro, recebimentos de R$ 400 em fevereiro e R$ 600 em março, saldo parcial e estado liquidado.
- Sinal de despesas no resultado e no caixa, estornos parciais e limite de estorno por baixa.
- Cancelamento após estorno, retenção do histórico e bloqueio de nova baixa em título cancelado.
- Repetição idêntica, rollback de tentativa inválida e HTTP 409 para a mesma chave com conteúdo alterado.
- Duas baixas concorrentes de R$ 700 sobre saldo de R$ 1.000. Uma operação foi rejeitada.
- Estorno de outro título, de baixa inexistente ou com data anterior à baixa rejeitado.
- Validação de centavos, valor, tipo, descrição e datas.
- Filtro a receber, estado vazio e escape de descrição no HTML.
- Servidor HTTP real com criação, redirecionamento, leitura filtrada, validação e verificação de origem.

A inspeção da Omie foi pela interface. As regras acima foram verificadas no código próprio e não comprovam regras internas da Omie. Não houve teste visual automatizado ou homologação em produção.

## Escopo pendente

O PRD inclui uma plataforma em Java 21/Spring e PostgreSQL. Python e SQLite foram escolhidos para este protótipo local. Estão pendentes a fundação Java/PostgreSQL, login e permissões, isolamento por organização, recorrências automáticas, integração do saldo inicial ao cálculo de caixa, projeção e DRE gerencial, câmbio, calendário e notificações, API, auditoria, backups e deploy. NF-e, CNAB, Pix e conciliação pertencem ao levantamento da Omie e ficam fora do recorte manual da primeira versão descrita no PRD. Testes operacionais completos da Omie exigem um ambiente com registros de homologação.

## Contas correntes e navegação

No Windows, o Iniciar.cmd abre o servidor na porta 56219. Use http://127.0.0.1:56219/?view=home. A tela de contas permite criar, editar, inativar e reativar contas manuais. O saldo inicial é armazenado no cadastro. A aba Movimentações lista baixas e estornos gerais. As abas Pagamentos e Recebimentos filtram despesas e receitas, respectivamente.


## Design system

Os tokens de cor, tipografia e espaçamento ficam em assets/design-system.css. Poppins está incluída para títulos e Open Sans para texto e controles, com as respectivas licenças OFL na pasta assets.





## Clientes e fornecedores

A tela permite incluir, editar, inativar e reativar cadastros, buscar por nome ou contato e filtrar por tipo e situação. CPF e CNPJ são opcionais, com validação de formato e unicidade.



## Lançamentos e categorias

O formulário de lançamento permite vincular clientes ou fornecedores, selecionar categorias, registrar observações e gerar até 60 parcelas mensais. A distribuição mantém o total original, aplica os centavos restantes à última parcela e preserva o dia de referência quando possível. As parcelas compartilham a competência informada. A edição preserva o histórico financeiro e bloqueia valores abaixo das baixas já registradas. Categorias podem ser arquivadas sem remover vínculos antigos. O banco existente é atualizado na inicialização.


## Navegação e relatórios

A visão financeira é a Home e tem filtro mensal e gráficos por competência, caixa, categoria e vencimento. A sidebar abre Extratos, Entradas e saídas, Clientes, Categorias, DRE, Relatórios e Configurações. Contas correntes saiu da navegação. Relatórios exporta CSV do extrato e da DRE simplificada. Os perfis em Configurações são cadastrados localmente e descrevem a matriz de acesso. Login e autorização por perfil ainda não foram implementados.


