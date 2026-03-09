# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What This Project Is

**skvil-genesis** spawns and manages OpenClaw AI agents inside Docker containers. Each agent runs an OpenClaw gateway with Mem0 memory, LLM providers, and MCP tools. Unlike arca-ctl (the parent project), skvil-genesis does NOT use ClawHub or the swarm-connector plugin — agents are standalone and will interact via the web dashboard directly.

**Target environment**: Linux (WSL2 on Windows host).

## Commands

```bash
# Setup (Python 3.11+, venv)
./install.sh                            # Create venv + install deps + copy .env
# or manually:
python3 -m venv .venv && source .venv/bin/activate && pip install -e .

# CLI
skvil-genesis build                             # Build Docker image (openclaw-agent:latest)
skvil-genesis spawn --type ceo                  # Spawn agent by profile type
skvil-genesis spawn --type developer --name "Marko"
skvil-genesis destroy arca-ceo-a1b2c3d4        # Stop + remove container
skvil-genesis list                              # List agents from state/agents.json
skvil-genesis logs arca-ceo-a1b2c3d4 --tail 50
skvil-genesis profiles                          # List available profile types
skvil-genesis web --port 8180                   # Launch FastAPI web dashboard
# or: ./start-web.sh

# No subcommand = launch Textual TUI
skvil-genesis

# Smoke test (validates Docker image after build)
docker run --rm -v $(pwd)/docker/smoke-test.sh:/tmp/smoke-test.sh openclaw-agent:latest bash /tmp/smoke-test.sh
```

No unit test suite exists — the project is integration/script-focused. Use `skvil-genesis build` + smoke test to validate changes.

```bash
# Lint (must pass before pushing — CI blocks on this)
ruff check src/
```

Environment setup: copy `.env.example` → `.env` and fill in real values. See Environment Variables section below.

## Architecture

### Spawn Flow (the core orchestration)
`AgentSpawner.spawn()` in `src/agent_spawner.py` runs this sequence:
1. Load profile YAML (`profiles/{type}.yaml` merged with `profiles/_base.yaml`)
2. Generate agent ID, ws_token, and container name locally (or use `fixed_id` if set)
3. Check port availability if `gateway_port` is defined
4. Spawn Docker container with env vars (AGENT_ID, AGENT_NAME, LLM config, Mem0 config)
5. Persist to `state/agents.json`

On failure, the spawner rolls back: removes the container and its named volume (unless `workspace_path` bind mount was used instead).

### Three Interfaces to the Same Backend
- **CLI** (`src/app.py` argparse) — headless commands
- **TUI** (`src/app.py` Textual, `src/screens/`) — terminal UI with keybindings: `s`=spawn, `d`=destroy, `l`=logs, `enter`=detail, `r`=refresh, `b`=build, `q`=quit
- **Web** (`src/web/`) — FastAPI + Jinja2 + htmx, SSE for logs/build streaming

All three use the same `AgentSpawner` and `DockerManager`.

### Web Dashboard
- `src/web/server.py` — FastAPI app with lifespan context (shared state: env, docker, spawner, telemetry, templates)
- `src/web/routes.py` — Page routes: dashboard `/`, spawn form, agent detail, logs, build, profiles CRUD
- `src/web/api.py` — Action endpoints: spawn, start/stop/destroy agents, SSE streaming, profile save/delete, model list, settings save
- `src/web/auth.py` — API key management (`validate_api_key` FastAPI dependency, `add_api_key`, `revoke_api_key`). Keys stored in `state/settings.json` under `api_keys`. Validation uses `hmac.compare_digest` to prevent timing attacks.
- `src/web/v1.py` — Programmatic REST API at `/api/v1/*`. All routes require `Authorization: Bearer <key>`. Endpoints: `GET /health`, `GET /agents`, `POST /agents/spawn` (accepts `ttl_minutes`), `GET/DELETE /agents/{id}`, `POST /agents/{id}/start`, `POST /agents/{id}/stop`.
- Templates use **htmx** for inline updates (`hx-post` swaps partials, `hx-trigger="every 3s"` for dashboard polling)
- Profile management: create/edit/clone/delete profiles at `/profiles`
- Settings page: saves runtime overrides to `state/settings.json`, which overlays `.env` values without container restart. All providers (including Vertex AI fields `vertex_project`, `vertex_location`, `google_credentials`) are now configurable via the web UI.

### Inside the Docker Container
`docker/entrypoint.sh` is the most complex file — it:
- Generates `openclaw.json` (OpenClaw gateway config) from env vars
- Writes `SOUL.md` (system prompt / persona)
- Configures LLM provider (Vertex AI, Google AI Studio, Arca Gateway, or 5+ others)
- Configures Mem0 plugin with vectorStore (Qdrant or SQLite), embedder, and LLM settings
- Sets context window to 75% of model max; bootstrap budget from SOUL.md size
- **Runtime patches** mem0ai's source to fix OpenAI SDK bugs (see Known Workarounds)
- **Patches** autoCapture with 60s throttle to prevent excessive LLM calls
- Starts `openclaw gateway`

### Docker Image
`docker/Dockerfile` — Node 22 base with OpenClaw CLI, mem0 plugin, Qdrant client, and Context7 MCP server pre-installed. Image build uses `docker` CLI subprocess (not Python SDK) — see `DockerManager.build_image()`.

Additional docker components:
- `docker/seed-memories.mjs` — Node script that injects profile `seeds` into Mem0 on first boot
- `docker/mcp-search/` — MCP server for web search (SearXNG backend)
- `docker/mcp-arcaoffice/` — MCP HTTP bridge exposing ArcaOffice tools as native OpenClaw tools
- `docker/searxng/` — SearXNG search engine config (settings.yml)

### Telemetry & Monitoring
`src/telemetry_cache.py` — Polls running containers every 1s for:
- Docker stats (CPU, RAM, disk, network, uptime)
- Activity inference from container logs (patterns → status: studying/thinking/executing/error/idle)
- Study phase ETA from progress counters `(3/12)` and elapsed `[45s]`
- Mem0 memory count via Qdrant HTTP API (preferred) or SQLite docker exec (legacy)
- Mem0 capture/recall stats parsed from container logs
- Mood derivation from metrics (focused/productive/relaxed/bored/stressed/critical/curious/waking)
- Health issue categories parsed from logs: `amnesia` (Qdrant failure), `confused` (LLM parse errors), `isolated` (MCP failures), `frustrated` (silent API failures)
- Task lifecycle tracking: task_id, delegator, status (delegated/in_progress/completed/blocked)

### Usage Tracking
`src/usage_tracker.py` — Reads OpenClaw session JSONL files (`/app/data/.openclaw/agents/main/sessions/*.jsonl`) via `docker exec` to aggregate token usage and costs. Baselines stored at `state/usage_baselines.json` enable per-agent usage reset.

### State Files
- `state/agents.json` — all spawned agents (atomic write with FileLock via `.agents.lock`)
- `state/settings.json` — runtime `.env` overrides saved from the web settings page
- `state/secrets/{agent_id}.json` — API keys extracted from container env vars at spawn time (chmod 0600, dir chmod 0700). Mounted into container at `/run/secrets/factory-keys.json` so keys never appear in `docker inspect`. Deleted on destroy or spawn rollback.
- `state/chat/{agent_id}.json` — chat history per agent (persisted across page reloads)
- `state/usage_baselines.json` — usage tare snapshots for reset functionality

## Key Conventions

- **Agent ID**: `arca-{type_prefix_3chars}-{uuid_8chars}` (e.g. `arca-ceo-a1b2c3d4`)
- **Fixed ID**: profiles with `fixed_id: arca-harold` use that string as both agent_id and container_name (deterministic, no UUID)
- **Container name**: `arca-{type}-{uuid_8chars}` (or `fixed_id` if set)
- **Named volume**: `arca-data-{agent_id}` — removed on destroy unless `workspace_path` bind mount was used
- **WS token**: `sk-{24 random lowercase alnum}`
- **Qdrant collection**: `mem0-{agent_id}` (e.g. `mem0-arca-dev-a1b2c3d4`)
- **Profile merging**: `_base.yaml` provides defaults, per-type yaml overrides via recursive deep merge
- **Study flags**: `/app/data/mem0/.studied_docs` and `.studied_git` — idempotency flags written after first boot study
- **Line endings**: `.gitattributes` enforces LF for all `.sh` files — critical for WSL/Linux execution

### Profile YAML Structure
Profiles live in `profiles/`. `_base.yaml` sets defaults; per-type files override via deep merge.
```yaml
type: developer                    # Must match filename
display_name_prefix: Dev           # Auto-name: "{prefix}-{short_id}"
description: Software developer
fixed_id: arca-harold              # Optional: deterministic agent_id (no UUID)
gateway_port: 18790                # Optional: host port mapped to container 18789 (enables Chat button)
workspace_path: /host/path/data    # Optional: bind mount instead of named volume
llm:
  provider: arca-gateway|vertex     # LLM backend (8+ providers supported)
  model: codellama-70b             # Model ID
  model_name: CodeLlama 70B        # Display name (dashboard)
  fallback_models: [vertex/gemini-2.5-flash, arca-gateway/qwen2.5:7b]
  sub_agent_model: qwen2.5:7b      # Sub-agent model (lighter)
  sub_agent_provider: arca-gateway
role:
  id: developer
  name: Developer
  system_prompt: "..."             # Injected into SOUL.md
  base_instructions: "..."         # Communication discipline (from _base.yaml)
  permissions: []
rooms: [general, dev]
container:
  memory_limit: 2g
  cpu_limit: "1.0"
pacing:
  enabled: true
  typing_wpm: 200                  # Simulated typing speed
  min_delay_ms: 2000               # Minimum thinking delay
  jitter_pct: 25                   # ±% variation
reflection:
  enabled: true                    # Post-task retrospective learning
  provider: arca-gateway
  model: qwen2.5:7b
seeds:                             # Pre-loaded knowledge → Mem0 on first boot
  - "Always check for nil values before accessing table fields in Lua"
study_topics:                      # Context7 doc study on first boot
  - library: Lua 5.4
    focus: [tables, error handling]
git_study:                         # Git commit history study on first boot
  enabled: true
  repos: [org/repo-name]
  days: 2
  max_diff_lines: 200
  include_diffs: true
```

## Environment Variables (.env)

See `.env.example` for template. Key groups:

- **Arca Gateway**: `ARCA_GATEWAY_BASE_URL`, `ARCA_GATEWAY_API_KEY`
- **Vertex**: `GOOGLE_APPLICATION_CREDENTIALS`, `VERTEX_PROJECT`, `VERTEX_LOCATION`
- **Mem0**: `MEM0_ENABLED=true`, `MEM0_BASE_URL`, `MEM0_EMBEDDER_MODEL`, `MEM0_EMBEDDING_DIMS=768`, `MEM0_LLM_MODEL=qwen2:1.5b`
- **Qdrant**: `QDRANT_URL` (e.g. `http://localhost:6333`), `MEM0_VECTOR_STORE=qdrant|memory`
- **Study**: `CONTEXT7_API_KEY`
- **Dashboard**: `MEM0_POLL_INTERVAL=10` (seconds between Mem0 count polls)
- **Docker**: `DOCKER_IMAGE=openclaw-agent:latest` (image name for build/spawn)

Runtime overrides: the web settings page writes to `state/settings.json`, which takes precedence over `.env` values loaded at startup.

## Mem0 Memory Persistence

Mem0 supports two vector store backends, configured via `MEM0_VECTOR_STORE`:

**Qdrant (preferred, centralized)**: Collections named `mem0-{agent_id}` on a shared Qdrant server. TelemetryCache counts via HTTP POST to `/collections/{name}/points/count`. No container-side dependencies needed.

**SQLite (legacy, per-container)**: Stores at `/app/data/mem0/vector_store.db` (table: `vectors`). sqlite3 CLI is NOT installed in the container — use Node.js sqlite3 module via `createRequire`. TelemetryCache counts via `docker exec`.

`QDRANT_URL` must be set explicitly in `.env`. The jiti workaround (symlink `node_sqlite3.node`) is still needed for SQLite historyStore.

## Known Workarounds

**OpenAI SDK base64 embedding bug**: The OpenAI Node SDK v4.x sends `encoding_format: "base64"` by default. Arca Gateway/Ollama ignores this and returns float arrays. The SDK misinterprets floats as base64, producing 768/4=192 dimensions. The entrypoint patches mem0ai's source at runtime to force `encoding_format: "float"`.

**mem0ai OpenAIEmbedder ignores baseURL**: The embedder constructor only passes `apiKey` to the OpenAI SDK, not `baseURL`. Workaround: export `OPENAI_BASE_URL` env var in entrypoint.

**Entrypoint runtime patches are fragile**: The entrypoint uses regex to patch `mem0ai/dist/oss/index.mjs` and `openclaw-mem0/dist/index.js`. Any version bump of these packages can silently break the patches. All npm packages in the Dockerfile should be pinned to exact versions.

**autoCapture throttle**: The entrypoint patches mem0's autoCapture to enforce a 60s cooldown between LLM calls (`MEM0_CAPTURE_THROTTLE_MS`, default 60000). Without this, every processed message triggers an LLM call for memory extraction.

## npm Version Pinning

All npm packages in `docker/Dockerfile` are pinned to exact versions (e.g. `openclaw@2026.2.15`, `@upstash/context7-mcp@1.0.8`, `@qdrant/js-client-rest@1.16.0`). This is intentional — the entrypoint's runtime patches use regex against specific source files and will silently break on version bumps. Always pin new packages and verify patches still apply after any upgrade.
