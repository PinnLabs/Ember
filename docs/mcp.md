# MCP para tarefas dos Boards

O Ember expõe as tarefas dos quadros em `/api/mcp` pelo transporte HTTP do MCP e também por stdio (`python -m ember.mcp`). Os dois usam tokens pessoais revogáveis. Cada operação respeita os workspaces dos quais o usuário é membro.

## Preparação

1. Aplique as migrações do backend: `cd core && uv run alembic upgrade head`.
2. Configure `MCP_PUBLIC_URL=https://SEU_EMBER/api/mcp` no backend. A URL deve ser a origem HTTPS pública usada pelos clientes. O frontend encaminha `/api/mcp`, `/api/oauth/*` e os documentos `/.well-known/*` necessários ao backend.

## ChatGPT e outros clientes com OAuth

No ChatGPT, adicione um servidor MCP personalizado com URL `https://SEU_EMBER/api/mcp` e escolha OAuth. O Ember publica descoberta OAuth, registro dinâmico de cliente e PKCE S256. O ChatGPT abrirá a página de autorização do Ember; entre com sua conta e confirme a conexão. O cliente receberá tokens de acesso de 15 minutos e tokens de renovação de 30 dias. A [documentação do ChatGPT](https://developers.openai.com/api/docs/guides/custom-mcp-server) descreve a configuração da conexão.

Outros clientes MCP que suportam OAuth podem usar a mesma URL. Os escopos `boards:read` e `boards:write` autorizam consultas e alterações nos quadros; `calendar:read` e `calendar:write` autorizam consultas e alterações no calendário. Se o cliente já estava conectado antes de o Ember oferecer as ferramentas de calendário, atualize ou recrie a conexão para que ele busque os escopos atuais e autorize novamente. A página do Ember mostra o nome do cliente e o domínio de retorno antes de pedir a senha.

## Token pessoal para clientes com Bearer manual

Faça login pela API e guarde o `access_token` retornado. Crie um token MCP; o valor `token` aparece uma única vez:

```bash
curl -X POST https://SEU_EMBER/api/mcp/tokens \
  -H "Authorization: Bearer SEU_ACCESS_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"name":"Meu cliente MCP"}'
```

O token começa com `ember_mcp_`. Guarde-o no gerenciador de segredos do cliente. `GET /api/mcp/tokens` lista os tokens sem revelar seus valores. `DELETE /api/mcp/tokens/{id}` revoga um token imediatamente.

### Cliente MCP remoto

Use a URL `https://SEU_EMBER/api/mcp` e o cabeçalho `Authorization: Bearer SEU_TOKEN_MCP`. O cliente deve aceitar o transporte Streamable HTTP e permitir um cabeçalho Bearer personalizado. A URL precisa ser acessível pelo cliente; para serviços hospedados, use HTTPS público ou um túnel seguro.

Exemplo de configuração para clientes que aceitam servidores HTTP e cabeçalhos:

```json
{
  "mcpServers": {
    "ember": {
      "url": "https://SEU_EMBER/api/mcp",
      "headers": {"Authorization": "Bearer SEU_TOKEN_MCP"}
    }
  }
}
```

### Cliente MCP local (stdio)

Execute no ambiente do backend, com as variáveis normais de banco de dados e `JWT_SECRET_KEY` carregadas:

```json
{
  "mcpServers": {
    "ember": {
      "command": "uv",
      "args": ["run", "--directory", "/caminho/para/Ember/core", "python", "-m", "ember.mcp"],
      "env": {"EMBER_MCP_TOKEN": "SEU_TOKEN_MCP"}
    }
  }
}
```

O processo stdio precisa alcançar o mesmo banco de dados do Ember. A configuração exata de `command`, `args` e `env` depende do cliente.

## Ferramentas

Comece com `list_workspaces`, depois `list_boards` e `list_calendars` para descobrir os IDs de workspace, quadro, coluna e calendário. Use `list_tasks` e `list_events` para consultar os dados; `list_events` recebe uma janela `[start, end)` com timestamps que incluem fuso horário. `create_task`, `update_task`, `move_task` e `complete_task` alteram cartões. `update_task` aceita título, descrição, vencimento, prioridades, recorrência diária, labels, responsáveis e a lista completa do checklist. Itens do checklist usam `{ "id": "…", "text": "…", "done": false }`; use `add_checklist_item`, `edit_checklist_item`, `toggle_checklist_item` e `remove_checklist_item` para alterá-los individualmente. `create_event` aceita recorrência e convidados. `update_event` altera horário, título ou cor e permite escolher o alcance de uma alteração em série. `delete_event` exclui evento ou ocorrências da série.

`move_task` muda a coluna e a propriedade `status`. `complete_task` grava as propriedades `completed`, `completed_at`, `closed` e `closed_at` usadas pela interface. Tarefas diárias continuam no quadro e podem ser concluídas novamente no dia seguinte. A data de vencimento é armazenada no cartão; a integração opcional com eventos do calendário, feita hoje pela interface web, não é acionada por esta ferramenta.

O endpoint aceita mensagens JSON-RPC do MCP 2025-11-25 em POST e não mantém sessão. Mensagens de notificação recebem HTTP 202; GET recebe HTTP 405.

O endpoint sempre exige OAuth ou um token pessoal. Nunca selecione “sem autenticação” em um cliente. OAuth usa `boards:read`/`boards:write` para quadros e `calendar:read`/`calendar:write` para calendário.
