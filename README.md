# A Ponte: um agente A2A com MCP por dentro

*Onde termina a profundidade e começa o alcance*

Implementação do desafio técnico do MBA em Engenharia de Software com IA da Full Cycle, curso de MCP e A2A.

**Cenário:** a Hill Valley Tech tem cinco salas de reunião e uma planilha compartilhada que ninguém respeita. O time decidiu expor as salas como capacidade de agente, para que qualquer assistente da empresa consiga reservar sem abrir a planilha. A decisão de arquitetura já foi tomada e não está em discussão: as ferramentas de sala viram um servidor MCP, e a capacidade de reservar vira um agente A2A que qualquer outro agente da empresa possa descobrir e chamar. Falta construir.

## Como rodar

Requisitos: Python 3.10 ou superior. Na raiz de um clone limpo, crie ambiente virtual e instale as dependências travadas:

```bash
python -m venv .venv
.venv\Scripts\Activate # Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt
```

Gere um segredo aleatório local uma vez no terminal do servidor (não o publique). Se reiniciar o processo na mesma janela do PowerShell, mantenha a variável definida; para um novo terminal, recupere o mesmo segredo do seu gerenciador de segredos:

```powershell
$env:REQUEST_STATE_SECRET = python -c "import secrets; print(secrets.token_hex(32))"
python .\servidor-mcp\server.py
```

Em outro terminal, com o mesmo ambiente:

```powershell
.venv\Scripts\Activate # Linux/macOS: source .venv/bin/activate
python agente/server.py
```

O MCP fica em `http://localhost:7301/mcp`; o agente publica o card em `http://localhost:7300/.well-known/agent-card.json` e atende A2A em `/a2a`. Para validar (com os processos recém-iniciados e estado limpo):

```bash
.venv\Scripts\Activate # Linux/macOS: source .venv/bin/activate
python validador/validar.py --agente http://localhost:7300 --mcp http://localhost:7301
```

## Onde a ponte acontece

Em `agente/server.py`, `consume()` converte a resposta MCP `resultType=input_required` no estado `TASK_STATE_INPUT_REQUIRED`, mantendo `requestState`, a chave de elicitation e os argumentos selados no objeto da Task. A continuação entra em `send_message()`; a escolha válida é enviada em novo `tools/call`, com id JSON-RPC novo, `inputResponses` e o `requestState` ecoado sem alteração. O valor nunca é incluído na resposta A2A.

## Decisões técnicas

- As reservas e Tasks vivem em memória, sem ORM ou banco. Reinicie os processos antes de cada execução completa do validador para recomeçar com `dados/reservas.json`.
- O `requestState` é um token versionado com payload JSON e HMAC-SHA256, comparado em tempo constante. Inclui argumentos originais, alternativas e expiração de 15 minutos. O segredo vem exclusivamente de `REQUEST_STATE_SECRET` e precisa ter ao menos 32 bytes. Use `python -c "import secrets; print(secrets.token_hex(32))"` para gerar um valor; mantenha-o em um gerenciador de segredos/variável de ambiente e não o registre no Git.
- O agente descobre as tools via `tools/list`, lê `politica://uso`, envia os metadados/capability MCP por request e propaga o trace-id A2A em todos os requests MCP da Task.
- O agente interpreta apenas o formato de texto fixo do desafio; não usa LLM.
- O projeto fixa a dependência do SDK oficial MCP v2 (`mcp==2.0.0`).

## Saída do validador

Execução final com ambos os processos reiniciados e dados de reserva limpos:

```text
trace-id desta execucao: 90237c1cafdbe8ad145f44f390044fcb
procure esse valor no stderr do servidor MCP para conferir a propagacao do traceparent.

PASS 01 tools/list traz as tres tools
PASS 02 toda tool tem inputSchema de objeto
PASS 03 listar_salas devolve structuredContent e o mesmo JSON em texto
PASS 04 _meta sem protocolVersion devolve -32602 e HTTP 400
PASS 05 _meta sem clientCapabilities devolve -32602 e HTTP 400
PASS 06 tool inexistente e recusada, por -32602 ou por isError
PASS 07 resources/read de politica://uso devolve a politica
PASS 08 resources/read de URI inexistente devolve -32602
PASS 09 sala inexistente devolve isError com a mensagem exata
PASS 10 fora da janela devolve isError com a mensagem exata
PASS 11 duracao acima de 2h devolve isError com a mensagem exata
PASS 12 intervalo invertido devolve isError com a mensagem exata
PASS 13 conflito devolve input_required com inputRequests e requestState
PASS 14 a elicitation e form mode e oferece as alternativas na ordem certa
PASS 15 conflito sem a capability elicitation devolve -32021 e HTTP 400
PASS 16 retry com inputResponses e requestState conclui a reserva
PASS 17 requestState adulterado e rejeitado com -32602
PASS 18 argumentos adulterados no retry nao tomam efeito
PASS 19 recusa conclui sem reservar e sem isError
PASS 20 conflito sem alternativa possivel devolve isError com a mensagem exata

PASS 21 agent card responde 200 no well-known com JSON
PASS 22 o card declara a interface JSON-RPC com url e versao 1.0
PASS 23 o card declara a skill reservar-sala
PASS 24 SendMessage com sala livre conclui a Task
PASS 25 o artifact chama reserva e traz a versao da politica
PASS 26 GetTask devolve id, contextId e estado corrente
PASS 27 SendMessage com sala ocupada pausa a Task
PASS 28 a Task pausada lista as alternativas na ordem certa
PASS 29 escolha fora do enum mantem a Task pausada
PASS 30 a continuacao conclui a Task na sala escolhida
PASS 31 SendMessage em Task terminal e recusado
PASS 32 a recusa termina a Task em CANCELED
PASS 33 duas Tasks pausadas ao mesmo tempo concluem cada uma com a sua reserva
PASS 34 nenhuma resposta A2A carrega o requestState
PASS 35 sala inexistente termina a Task em FAILED com a mensagem da tool
PASS 36 o agente e deterministico: o mesmo pedido produz a mesma pausa

resumo: 36 passaram, 0 falharam, de 36 verificacoes
```
