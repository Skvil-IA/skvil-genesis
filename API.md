# skvil-genesis — API Reference

Base URL: `https://genesis.skvil.com`

---

## Autenticação

Todos os endpoints `/api/v1/*` exigem um Bearer token no header:

```
Authorization: Bearer <api-key>
```

As API keys têm o formato `ef-<48 hex chars>` e são gerenciadas pelo dashboard (Settings → API Keys). Validação usa `hmac.compare_digest` (constant-time, seguro contra timing attacks).

Endpoints de chat, histórico, pool claim e usage **não exigem autenticação** — ficam expostos pelo dashboard mas protegidos pelo Cloudflare + sessão do dashboard.

---

## REST API v1

### GET /api/v1/health

Health check do serviço.

**Response 200**
```json
{
  "ok": true,
  "agents": 3,
  "running": 2
}
```

---

### GET /api/v1/agents

Lista todos os agentes com status live do Docker.

**Response 200** — array de `AgentResponse`
```json
[
  {
    "agent_id": "arca-ceo-a1b2c3d4",
    "agent_name": "CEO-a1b2",
    "profile_type": "ceo",
    "role_id": "ceo",
    "status": "running",
    "llm_provider": "arca-gateway",
    "llm_model": "qwen2.5:72b",
    "gateway_port": 18790,
    "ws_token": "sk-abc123...",
    "spawned_at": 1740100000.0,
    "ttl_minutes": null,
    "ttl_expires_at": null
  }
]
```

**Valores de `status`**: `running` | `stopped` | `exited` | `lost` | `unknown`

---

### POST /api/v1/agents/spawn

Spawna um novo agente a partir de um profile existente.

**Content-Type**: `application/json`

**Body**
```json
{
  "profile_type": "developer",
  "name": "Marko",
  "llm_provider": "vertex",
  "llm_model": "gemini-2.5-flash",
  "ttl_minutes": 60
}
```

| Campo | Tipo | Obrigatório | Descrição |
|-------|------|-------------|-----------|
| `profile_type` | string | ✅ | Tipo do profile (ex: `ceo`, `developer`) |
| `name` | string | ❌ | Nome customizado. Default: auto-gerado do profile |
| `llm_provider` | string | ❌ | Override do provider LLM |
| `llm_model` | string | ❌ | Override do modelo LLM |
| `ttl_minutes` | int | ❌ | Auto-destruição após N minutos (1–10080). `null` = permanente |

**Response 201** — `AgentResponse`
```json
{
  "agent_id": "arca-dev-f8e3a1b2",
  "agent_name": "Marko",
  "profile_type": "developer",
  "role_id": "developer",
  "status": "running",
  "llm_provider": "vertex",
  "llm_model": "gemini-2.5-flash",
  "gateway_port": null,
  "ws_token": "sk-xyz789...",
  "spawned_at": 1740100500.0,
  "ttl_minutes": 60,
  "ttl_expires_at": 1740104100.0
}
```

**Erros**
| Status | Descrição |
|--------|-----------|
| 400 | Profile inválido ou parâmetro incorreto |
| 404 | Profile não encontrado |
| 500 | Falha ao criar container Docker |

---

### GET /api/v1/agents/{agent_id}

Retorna um agente pelo ID com status live.

**Response 200** — `AgentResponse`

**Response 404**
```json
{"error": "Agent not found"}
```

---

### POST /api/v1/agents/{agent_id}/start

Inicia um container parado (sem re-spawnar).

**Response 200**
```json
{"ok": true, "agent_id": "arca-dev-f8e3a1b2"}
```

**Response 404**
```json
{"error": "Agent not found or already running"}
```

---

### POST /api/v1/agents/{agent_id}/stop

Para um container sem destruí-lo (estado preservado).

**Response 200**
```json
{"ok": true, "agent_id": "arca-dev-f8e3a1b2"}
```

**Response 404**
```json
{"error": "Agent not found or already stopped"}
```

---

### DELETE /api/v1/agents/{agent_id}

Destrói o agente: para o container, remove do estado e apaga o volume Docker.

**Response 200**
```json
{"ok": true, "agent_id": "arca-dev-f8e3a1b2"}
```

**Response 404**
```json
{"error": "Agent not found"}
```

---

## Warm Pool

Pool de agentes pré-aquecidos para spawn instantâneo. Configurado via `WARM_POOL` env var.

### GET /api/pool

Status atual do pool por tipo de profile.

**Response 200**
```json
{
  "developer": {
    "target": 2,
    "available": 1,
    "agents": [
      {"agent_id": "arca-dev-aa11bb22", "status": "running"}
    ]
  }
}
```

---

### POST /api/pool/claim/{profile_type}

Reivindica um agente pré-aquecido do pool. O pool repõe automaticamente em até 30 segundos.

**Response 200**
```json
{
  "agent_id": "arca-dev-aa11bb22",
  "agent_name": "[pool] developer",
  "profile_type": "developer",
  "status": "running",
  "gateway_port": 18790,
  "ws_token": "sk-..."
}
```

**Response 404**
```json
{"error": "No warm pool agent available for type 'developer'"}
```

---

## Operações em Massa

Nenhuma autenticação de API key necessária (protegidos pela sessão do dashboard).

### POST /api/stop-all

Para todos os containers em execução.

**Response 200**
```json
{"stopped": 3, "errors": 0, "total": 3}
```

---

### POST /api/start-all

Inicia todos os containers parados.

**Response 200**
```json
{"started": 2, "errors": 0, "total": 3}
```

---

### POST /api/destroy-all

Destrói todos os agentes.

**Response 200**
```json
{"destroyed": 3, "errors": 0, "total": 3}
```

---

### POST /api/team/spawn

Spawna um time completo conforme preset configurado em Settings.

Formato do preset (um por linha): `profile_type:count`

**Response 200**
```json
{
  "summary": "Spawned 3/3 agents",
  "spawned": [
    {"name": "CEO-a1b2", "type": "ceo", "id": "arca-ceo-a1b2c3d4"},
    {"name": "Dev-c3d4", "type": "developer", "id": "arca-dev-c3d4e5f6"},
    {"name": "Dev-e5f6", "type": "developer", "id": "arca-dev-e5f6g7h8"}
  ],
  "errors": []
}
```

---

## Usage / Métricas

### GET /api/usage/{agent_id}

Retorna métricas de uso de tokens do agente (lidas dos arquivos JSONL de sessão do OpenClaw).

**Query params**
- `refresh=true` — força releitura (ignora cache de 5min)

**Response 200**
```json
{
  "input_tokens": 125000,
  "output_tokens": 48000,
  "total_tokens": 173000,
  "cost_usd": 0.42,
  "sessions": 12,
  "last_updated": 1740100800.0
}
```

---

## Chat com Agentes

Requer que o agente tenha `gateway_port` configurado no profile.

### GET /api/chat-history/{agent_id}

Retorna histórico de mensagens do agente (persistido entre reloads).

**Response 200** — array de mensagens
```json
[
  {"role": "user", "content": "Olá", "ts": "2026-02-21T05:00:00+00:00"},
  {"role": "assistant", "content": "Olá! Como posso ajudar?", "ts": "2026-02-21T05:00:02+00:00", "tools_used": null}
]
```

---

### POST /api/chat/{agent_id}/send

Envia mensagem ao agente e recebe resposta em streaming (SSE).

**Content-Type**: `application/json`

**Body**
```json
{"content": "Qual é o status do projeto?"}
```

**Response** — Server-Sent Events stream

Cada evento tem o formato `data: <json>\n\n`:

| Tipo | Payload | Descrição |
|------|---------|-----------|
| `token` | `{"type": "token", "content": "..."}` | Fragmento de texto da resposta |
| `tool_start` | `{"type": "tool_start", "tool": "web_search"}` | Agente iniciou uma tool |
| `finish` | `{"type": "finish", "reason": "stop"}` | Geração concluída |
| `error` | `{"type": "error", "message": "..."}` | Erro na geração |
| `[DONE]` | literal `[DONE]` | Stream encerrado |

**Exemplo de consumo (Python)**
```python
import httpx, json

with httpx.Client(timeout=300) as client:
    with client.stream("POST", f"{BASE_URL}/api/chat/{agent_id}/send",
                       json={"content": "Olá"}) as resp:
        for line in resp.iter_lines():
            if line.startswith("data: "):
                data = line[6:]
                if data == "[DONE]":
                    break
                msg = json.loads(data)
                if msg["type"] == "token":
                    print(msg["content"], end="", flush=True)
```

---

### POST /api/chat/{agent_id}/clear

Limpa o histórico de chat do agente.

**Response 200**
```json
{"ok": true}
```

---

## Gerenciamento de API Keys

Todos os endpoints abaixo exigem `Authorization: Bearer <api-key>` (key existente).

### GET /api/keys

Lista as keys ativas (mascaradas: mostra apenas prefixo + últimos 4 chars).

**Response 200**
```json
{"keys": ["ef-abc1...ef12", "ef-xyz9...cd34"], "count": 2}
```

---

### POST /api/keys/generate

Gera e persiste uma nova API key.

**Response 200**
```json
{"key": "ef-a1b2c3d4e5f6..."}
```

---

### POST /api/keys/revoke

Revoga uma API key existente.

**Content-Type**: `application/x-www-form-urlencoded`

**Body**: `key=ef-a1b2c3...`

**Response 200**
```json
{"ok": true}
```

Sempre retorna 200 mesmo que a key não exista (evita enumeração).

---

## Schemas

### AgentResponse

```typescript
{
  agent_id: string          // "arca-ceo-a1b2c3d4"
  agent_name: string        // "CEO-a1b2"
  profile_type: string      // "ceo"
  role_id: string           // "ceo"
  status: string            // "running" | "stopped" | "exited" | "lost" | "unknown"
  llm_provider: string      // "arca-gateway" | "vertex" | "anthropic" | ...
  llm_model: string         // "qwen2.5:72b"
  gateway_port: int | null  // porta host mapeada para chat (null se não configurado)
  ws_token: string          // "sk-abc123..." — bearer token para o gateway do agente
  spawned_at: float         // unix timestamp
  ttl_minutes: int | null   // null = permanente
  ttl_expires_at: float | null  // unix timestamp de expiração (null = permanente)
}
```

---

## Exemplos rápidos

### Spawnar agente com TTL e conversar

```bash
# 1. Spawnar com TTL de 30 minutos
curl -s -X POST https://genesis.skvil.com/api/v1/agents/spawn \
  -H "Authorization: Bearer ef-..." \
  -H "Content-Type: application/json" \
  -d '{"profile_type": "developer", "ttl_minutes": 30}' | jq .

# 2. Listar agentes
curl -s https://genesis.skvil.com/api/v1/agents \
  -H "Authorization: Bearer ef-..." | jq '.[].agent_id'

# 3. Parar agente
curl -s -X POST https://genesis.skvil.com/api/v1/agents/arca-dev-f8e3a1b2/stop \
  -H "Authorization: Bearer ef-..."

# 4. Destruir agente
curl -s -X DELETE https://genesis.skvil.com/api/v1/agents/arca-dev-f8e3a1b2 \
  -H "Authorization: Bearer ef-..."
```

### Claim de pool (spawn instantâneo)

```bash
curl -s -X POST https://genesis.skvil.com/api/pool/claim/developer | jq .
```
