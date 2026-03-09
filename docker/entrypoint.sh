#!/bin/bash
set -euo pipefail

# -- Required env vars ---------------------------------------------------------
: "${AGENT_ID:?AGENT_ID is required}"
: "${AGENT_NAME:?AGENT_NAME is required}"

# -- Optional LLM config ------------------------------------------------------
LLM_PROVIDER="${LLM_PROVIDER:-arca-gateway}"
LLM_MODEL="${LLM_MODEL:-codellama-70b}"
LLM_BASE_URL="${LLM_BASE_URL:-http://host.docker.internal:4000}"
LLM_API_KEY="${LLM_API_KEY:-}"
LLM_CONTEXT_WINDOW="${LLM_CONTEXT_WINDOW:-128000}"
LLM_MAX_TOKENS="${LLM_MAX_TOKENS:-32000}"
LLM_FALLBACK_MODELS="${LLM_FALLBACK_MODELS:-}"
LLM_SUB_AGENT_MODEL="${LLM_SUB_AGENT_MODEL:-}"
LLM_SUB_AGENT_PROVIDER="${LLM_SUB_AGENT_PROVIDER:-}"
COMPACTION_ENABLED="${COMPACTION_ENABLED:-true}"
COMPACTION_MEMORY_FLUSH="${COMPACTION_MEMORY_FLUSH:-true}"
TOOLS_PROFILE="${TOOLS_PROFILE:-full}"

# -- Mem0 memory config -------------------------------------------------------
MEM0_ENABLED="${MEM0_ENABLED:-false}"
MEM0_MODE="${MEM0_MODE:-open-source}"
MEM0_API_KEY="${MEM0_API_KEY:-}"
MEM0_BASE_URL="${MEM0_BASE_URL:-}"
MEM0_EMBEDDER_MODEL="${MEM0_EMBEDDER_MODEL:-nomic-embed-text}"
MEM0_EMBEDDING_DIMS="${MEM0_EMBEDDING_DIMS:-768}"
MEM0_LLM_MODEL="${MEM0_LLM_MODEL:-qwen2.5:7b-instruct}"
MEM0_EMBEDDER_BASE_URL="${MEM0_EMBEDDER_BASE_URL:-${MEM0_BASE_URL}}"
MEM0_VECTOR_STORE="${MEM0_VECTOR_STORE:-memory}"
QDRANT_URL="${QDRANT_URL:-}"
MEM0_CAPTURE_THROTTLE_MS="${MEM0_CAPTURE_THROTTLE_MS:-30000}"

# -- Load provider secrets from mounted file (avoids docker inspect exposure) --
# Keys like LLM_API_KEY, ANTHROPIC_API_KEY, etc. are written to a secrets file
# by the spawner instead of being passed as env vars. This prevents credentials
# from appearing in `docker inspect <container>`.
if [ -f /run/secrets/factory-keys.json ]; then
    # M2: check node is available before attempting to load secrets; a silent
    # failure here would cause the container to start with empty API keys and
    # all LLM calls would fail with authentication errors — no other symptom.
    if ! command -v node >/dev/null 2>&1; then
        echo "[entrypoint] ERROR: 'node' not found — provider API keys cannot be loaded from secrets file. LLM calls will fail authentication." >&2
    else
        eval "$(node -e "
const fs = require('fs');
const SAFE_KEY = /^[A-Z_][A-Z0-9_]*\$/;
try {
    const s = JSON.parse(fs.readFileSync('/run/secrets/factory-keys.json', 'utf8'));
    Object.entries(s).forEach(([k, v]) => {
        if (!SAFE_KEY.test(k)) {
            process.stderr.write('[entrypoint] Warning: skipping unsafe key name: ' + JSON.stringify(k) + '\\n');
            return;
        }
        const safe = String(v).replace(/'/g, \"'\\\\''\" );
        process.stdout.write('export ' + k + \"='\" + safe + \"'\\n\");
    });
} catch(e) {
    process.stderr.write('[entrypoint] Warning: failed to load secrets file: ' + e.message + '\\n');
}" || true)"
        echo "[entrypoint] Provider keys loaded from secrets file"
    fi
fi

# -- Role / system prompt ------------------------------------------------------
SYSTEM_PROMPT="${SYSTEM_PROMPT:-You are an AI assistant.}"

# -- Prepare OpenClaw home -----------------------------------------------------
export HOME=/app/data
mkdir -p /app/data/.openclaw/workspace
mkdir -p /app/data/.openclaw/agents/main/sessions
mkdir -p /app/data/.openclaw/credentials
mkdir -p /app/data/mem0

# -- Create proactive message outbox for dashboard communication ------
touch /app/data/chat-outbox.jsonl

# Remove stale plugin copies from data dir
for _plugin in openclaw-mem0; do
    if [ -d "/app/data/.openclaw/extensions/${_plugin}" ]; then
        echo "[entrypoint] Cleaning stale ${_plugin} from data dir"
        rm -rf "/app/data/.openclaw/extensions/${_plugin}"
    fi
done

# -- Write SOUL.md (via Node to avoid heredoc injection) -----------------------
node -e '
const fs = require("fs");
const parts = [process.env.SYSTEM_PROMPT || ""];
parts.push(`## Dashboard Communication
To send a proactive message to the operator watching the dashboard, append a JSON line to \`/app/data/chat-outbox.jsonl\`:
\`\`\`json
{"content": "Your message here"}
\`\`\`
The dashboard polls this file and displays messages in the chat panel. Use this for:
- Progress updates on long tasks
- Important findings or alerts
- Questions when you need operator input
One JSON object per line. Messages appear as your chat messages in the dashboard.`);
fs.writeFileSync("/app/data/.openclaw/workspace/SOUL.md", parts.join("\n\n") + "\n");
'

# -- Copy persistent chat history to workspace (if exists) ---------------------
if [ -f "/app/data/chat_history.md" ]; then
    cp /app/data/chat_history.md /app/data/.openclaw/workspace/HISTORY.md
    HIST_SIZE=$(stat -c%s /app/data/chat_history.md 2>/dev/null || echo 0)
    echo "[entrypoint] Chat history loaded: ${HIST_SIZE} bytes -> workspace/HISTORY.md"
fi

# -- Build model providers + generate openclaw.json via Node.js ----------------
VERTEX_PROJECT="${VERTEX_PROJECT:-}"
VERTEX_LOCATION="${VERTEX_LOCATION:-us-central1}"

if [ "${LLM_PROVIDER}" = "vertex" ]; then
    export GOOGLE_CLOUD_PROJECT="${VERTEX_PROJECT}"
    export GOOGLE_CLOUD_LOCATION="${VERTEX_LOCATION}"
fi

export OPENCLAW_CONFIG_PATH=/app/data/.openclaw/openclaw.json

node -e '
const fs = require("fs");
const e = process.env;
const provider = e.LLM_PROVIDER || "arca-gateway";
const model = e.LLM_MODEL || "codellama-70b";
const baseUrl = e.LLM_BASE_URL || "http://host.docker.internal:4000";
const apiKey = e.LLM_API_KEY || "sk-placeholder";
const ctxWindow = parseInt(e.LLM_CONTEXT_WINDOW || "128000", 10);
const maxTokens = parseInt(e.LLM_MAX_TOKENS || "32000", 10);

// -- OpenAI model capabilities map --
const _OAI_CAPS = {
  "gpt-5.2-chat-latest": { reasoning: false, vision: true, ctx: 200000, max: 100000 },
  "gpt-5.2":     { reasoning: true,  vision: true,  ctx: 200000, max: 100000 },
  "gpt-5.1":     { reasoning: true,  vision: true,  ctx: 200000, max: 100000 },
  "gpt-5":       { reasoning: false, vision: true,  ctx: 200000, max: 32768  },
  "gpt-5-mini":  { reasoning: false, vision: true,  ctx: 200000, max: 32768  },
  "gpt-5-nano":  { reasoning: false, vision: true,  ctx: 200000, max: 32768  },
  "o3":          { reasoning: true,  vision: true,  ctx: 200000, max: 100000 },
  "o3-mini":     { reasoning: true,  vision: false, ctx: 200000, max: 100000 },
  "o4-mini":     { reasoning: true,  vision: true,  ctx: 200000, max: 100000 },
  "gpt-4o":      { reasoning: false, vision: true,  ctx: 128000, max: 16384  },
  "gpt-4o-mini": { reasoning: false, vision: true,  ctx: 128000, max: 16384  },
  "gpt-4.1":     { reasoning: false, vision: true,  ctx: 1047576, max: 32768 },
  "gpt-4.1-mini":{ reasoning: false, vision: true,  ctx: 1047576, max: 32768 },
  "gpt-4.1-nano":{ reasoning: false, vision: true,  ctx: 1047576, max: 32768 },
};
function oaiCaps(m) {
  if (_OAI_CAPS[m]) return _OAI_CAPS[m];
  const keys = Object.keys(_OAI_CAPS).sort((a,b) => b.length - a.length);
  for (const k of keys) { if (m.startsWith(k)) return _OAI_CAPS[k]; }
  const isR = /^o\d/.test(m);
  return { reasoning: isR, vision: !isR, ctx: ctxWindow, max: maxTokens };
}

let modelId;
let providers = {};

if (provider === "anthropic") {
  modelId = "anthropic/" + model;
  console.error("[entrypoint] Anthropic direct API (model: " + model + ")");
} else if (provider === "vertex") {
  if (model.startsWith("claude-")) {
    const proxyModel = "vertex_ai/" + model;
    modelId = "vertex-claude/" + proxyModel;
    providers["vertex-claude"] = {
      baseUrl: baseUrl + "/v1",
      apiKey: apiKey,
      api: "openai-completions",
      models: [{ id: proxyModel, name: model, reasoning: false, input: ["text"], contextWindow: ctxWindow, maxTokens: maxTokens }]
    };
    console.error("[entrypoint] Claude on Vertex -> Arca Gateway proxy (model: " + proxyModel + ")");
  } else {
    modelId = "google-vertex/" + model;
    const vtxLoc = process.env.VERTEX_LOCATION || "us-central1";
    providers["google-vertex"] = {
      baseUrl: "https://" + vtxLoc + "-aiplatform.googleapis.com/v1",
      models: [{ id: model, name: model, reasoning: false, input: ["text"], contextWindow: ctxWindow, maxTokens: maxTokens }]
    };
    console.error("[entrypoint] Gemini on Vertex (model: " + model + ", maxTokens: " + maxTokens + ")");
  }
} else if (provider === "openai") {
  const oaiKey = e._ORIG_OPENAI_API_KEY || e.OPENAI_API_KEY || apiKey;
  const oaiBase = (e.LLM_BASE_URL || "https://api.openai.com");
  const caps = oaiCaps(model);
  const effCtx = (ctxWindow !== 128000) ? ctxWindow : caps.ctx;
  const effMax = (maxTokens !== 32000) ? maxTokens : caps.max;
  const inputModes = caps.vision ? ["text", "image"] : ["text"];
  modelId = "openai-direct/" + model;
  providers["openai-direct"] = {
    baseUrl: oaiBase.replace(/\/$/, "") + "/v1",
    apiKey: oaiKey,
    api: "openai-completions",
    models: [{ id: model, name: model, reasoning: caps.reasoning, input: inputModes, contextWindow: effCtx, maxTokens: effMax }]
  };
  console.error("[entrypoint] OpenAI direct API (model: " + model + ", baseUrl: " + oaiBase + ", reasoning: " + caps.reasoning + ", vision: " + caps.vision + ", ctx: " + effCtx + ", max: " + effMax + ")");
} else if (provider === "zai") {
  const zaiKey = e.ZAI_API_KEY || apiKey;
  const zaiBase = (e.LLM_BASE_URL || "https://api.z.ai/api/paas/v4");
  modelId = "zai/" + model;
  providers["zai"] = {
    baseUrl: zaiBase.replace(/\/$/, ""),
    apiKey: zaiKey,
    api: "openai-completions",
    models: [{ id: model, name: model, reasoning: false, input: ["text"], contextWindow: ctxWindow, maxTokens: maxTokens }]
  };
  console.error("[entrypoint] Z.AI direct API (model: " + model + ", baseUrl: " + zaiBase + ")");
} else if (provider === "huggingface") {
  const hfKey = e.HF_TOKEN || apiKey;
  const hfBase = (e.LLM_BASE_URL || "https://router.huggingface.co");
  modelId = "huggingface/" + model;
  providers["huggingface"] = {
    baseUrl: hfBase.replace(/\/$/, "") + "/v1",
    apiKey: hfKey,
    api: "openai-completions",
    models: [{ id: model, name: model, reasoning: false, input: ["text"], contextWindow: ctxWindow, maxTokens: maxTokens }]
  };
  console.error("[entrypoint] Hugging Face Inference (model: " + model + ", baseUrl: " + hfBase + ")");
} else if (provider === "deepseek") {
  const dsKey = e.DEEPSEEK_API_KEY || apiKey;
  const dsBase = (e.LLM_BASE_URL || "https://api.deepseek.com");
  modelId = "deepseek/" + model;
  providers["deepseek"] = {
    baseUrl: dsBase.replace(/\/$/, "") + "/v1",
    apiKey: dsKey,
    api: "openai-completions",
    models: [{ id: model, name: model, reasoning: model.includes("reasoner"), input: ["text"], contextWindow: ctxWindow, maxTokens: maxTokens }]
  };
  console.error("[entrypoint] DeepSeek direct API (model: " + model + ", baseUrl: " + dsBase + ")");
} else {
  modelId = provider + "/" + model;
  providers[provider] = {
    baseUrl: baseUrl + "/v1",
    apiKey: apiKey,
    api: "openai-completions",
    models: [{ id: model, name: model, reasoning: false, input: ["text"], contextWindow: ctxWindow, maxTokens: maxTokens }]
  };
}

// Resolve effective capabilities for primary model
const _primaryCaps = (provider === "openai") ? oaiCaps(model) : { reasoning: false, vision: false };

const cfg = {
  agents: {
    defaults: {
      model: { primary: modelId },
      timeoutSeconds: 600,
      compaction: {
        mode: "safeguard",
        reserveTokensFloor: 24000,
        memoryFlush: { enabled: e.COMPACTION_MEMORY_FLUSH !== "false" }
      },
      sandbox: { mode: "off" },
    },
    list: [{
      id: "main", default: true, name: e.AGENT_NAME,
      workspace: "/app/data/.openclaw/workspace",
      tools: { profile: e.TOOLS_PROFILE || "full" },
    }]
  },
  models: { mode: "merge", providers: providers },
  gateway: {
    mode: "local",
    auth: {
      mode: "token",
      token: "skvil-genesis-internal-" + e.AGENT_ID
    },
    http: {
      endpoints: {
        chatCompletions: { enabled: true }
      }
    }
  },
  plugins: {
    enabled: true,
    load: { paths: [] },
    entries: {}
  }
};

fs.writeFileSync(e.OPENCLAW_CONFIG_PATH, JSON.stringify(cfg, null, 2));
fs.writeFileSync("/tmp/_model_id", modelId);
'

MODEL_ID=$(cat /tmp/_model_id)

echo "[entrypoint] Generated config at ${OPENCLAW_CONFIG_PATH}"
echo "[entrypoint] Agent: ${AGENT_NAME} (${AGENT_ID})"
echo "[entrypoint] LLM: ${MODEL_ID} (provider: ${LLM_PROVIDER})"

# -- Inject fallback models + sub-agent config ---------------------------------
if [ -n "${LLM_FALLBACK_MODELS}" ] || [ -n "${LLM_SUB_AGENT_MODEL}" ]; then
    node -e '
const fs = require("fs");
const e = process.env;
const cfg = JSON.parse(fs.readFileSync(e.OPENCLAW_CONFIG_PATH, "utf8"));

const fallbacks = e.LLM_FALLBACK_MODELS ? JSON.parse(e.LLM_FALLBACK_MODELS) : [];

if (fallbacks.length > 0) {
  cfg.agents.defaults.model.fallbacks = [];
  for (const fb of fallbacks) {
    const [provider, ...rest] = fb.split("/");
    const model = rest.join("/");
    const providerKey = provider + "-fallback";
    if (!cfg.models.providers[provider] && !cfg.models.providers[providerKey]) {
      if (provider === "vertex" || provider === "google-vertex") {
        cfg.agents.defaults.model.fallbacks.push("google-vertex/" + model);
      } else if (provider === "openai") {
        cfg.agents.defaults.model.fallbacks.push("openai-direct/" + model);
      } else if (provider === "zai") {
        cfg.agents.defaults.model.fallbacks.push("zai/" + model);
      } else if (provider === "huggingface") {
        cfg.agents.defaults.model.fallbacks.push("huggingface/" + model);
      } else if (provider === "deepseek") {
        if (!cfg.models.providers["deepseek"]) {
          cfg.models.providers["deepseek"] = {
            baseUrl: "https://api.deepseek.com/v1",
            apiKey: e.DEEPSEEK_API_KEY || e.LLM_API_KEY || "sk-placeholder",
            api: "openai-completions",
            models: [{ id: model, name: model, reasoning: model.includes("reasoner"), input: ["text"], contextWindow: parseInt(e.LLM_CONTEXT_WINDOW || "128000"), maxTokens: parseInt(e.LLM_MAX_TOKENS || "32000") }]
          };
        }
        cfg.agents.defaults.model.fallbacks.push("deepseek/" + model);
      } else {
        cfg.models.providers[providerKey] = {
          baseUrl: (e.LLM_BASE_URL || "http://host.docker.internal:4000") + "/v1",
          apiKey: e.LLM_API_KEY || "sk-placeholder",
          api: "openai-completions",
          models: [{ id: model, name: model, reasoning: false, input: ["text"], contextWindow: parseInt(e.LLM_CONTEXT_WINDOW || "128000"), maxTokens: parseInt(e.LLM_MAX_TOKENS || "32000") }]
        };
        cfg.agents.defaults.model.fallbacks.push(providerKey + "/" + model);
      }
    } else {
      cfg.agents.defaults.model.fallbacks.push(fb);
    }
  }
}

if (e.LLM_SUB_AGENT_MODEL) {
  const subProvider = e.LLM_SUB_AGENT_PROVIDER || e.LLM_PROVIDER || "arca-gateway";
  const subModel = e.LLM_SUB_AGENT_MODEL;
  let subModelId;

  if (subProvider === "vertex" || subProvider === "google-vertex") {
    subModelId = "google-vertex/" + subModel;
  } else if (subProvider === "openai") {
    subModelId = "openai-direct/" + subModel;
  } else if (subProvider === "zai") {
    subModelId = "zai/" + subModel;
  } else if (subProvider === "huggingface") {
    subModelId = "huggingface/" + subModel;
  } else if (subProvider === "deepseek") {
    if (!cfg.models.providers["deepseek"]) {
      cfg.models.providers["deepseek"] = {
        baseUrl: "https://api.deepseek.com/v1",
        apiKey: e.DEEPSEEK_API_KEY || e.LLM_API_KEY || "sk-placeholder",
        api: "openai-completions",
        models: [{ id: subModel, name: subModel, reasoning: subModel.includes("reasoner"), input: ["text"], contextWindow: parseInt(e.LLM_CONTEXT_WINDOW || "128000"), maxTokens: parseInt(e.LLM_MAX_TOKENS || "32000") }]
      };
    }
    subModelId = "deepseek/" + subModel;
  } else {
    const subKey = subProvider + "-subagent";
    if (!cfg.models.providers[subKey] && !cfg.models.providers[subProvider]) {
      cfg.models.providers[subKey] = {
        baseUrl: (e.LLM_BASE_URL || "http://host.docker.internal:4000") + "/v1",
        apiKey: e.LLM_API_KEY || "sk-placeholder",
        api: "openai-completions",
        models: [{ id: subModel, name: subModel, reasoning: false, input: ["text"], contextWindow: parseInt(e.LLM_CONTEXT_WINDOW || "128000"), maxTokens: parseInt(e.LLM_MAX_TOKENS || "32000") }]
      };
      subModelId = subKey + "/" + subModel;
    } else {
      subModelId = subProvider + "/" + subModel;
    }
  }

  cfg.agents.defaults.subagents = {
    model: subModelId
  };
}

fs.writeFileSync(e.OPENCLAW_CONFIG_PATH, JSON.stringify(cfg, null, 2));
'
    echo "[entrypoint] Fallback/sub-agent config injected"
fi

# -- Inject context window config ----------------------------------------------
node -e '
const fs = require("fs");
const e = process.env;
const cfg = JSON.parse(fs.readFileSync(e.OPENCLAW_CONFIG_PATH, "utf8"));

// Read effective context window from model config (not env var)
const primaryModel = cfg.agents.defaults.model.primary;
let effCtx = parseInt(e.LLM_CONTEXT_WINDOW || "128000");
const allProviders = cfg.models.providers || {};
for (const [, prov] of Object.entries(allProviders)) {
  for (const m of (prov.models || [])) {
    if (primaryModel.endsWith("/" + m.id)) { effCtx = m.contextWindow; break; }
  }
}
cfg.agents.defaults.contextTokens = Math.floor(effCtx * 0.75);

// Enable thinking mode for reasoning models (o3, o4-mini, gpt-5.2, etc.)
const isReasoning = (cfg.models.providers || {})[Object.keys(cfg.models.providers || {})[0]]
  ?.models?.[0]?.reasoning;
if (isReasoning) {
  cfg.agents.defaults.thinkingDefault = "medium";
  console.error("[entrypoint] Thinking mode enabled (reasoning model detected)");
}

const soulPath = "/app/data/.openclaw/workspace/SOUL.md";
try {
  const soulSize = require("fs").statSync(soulPath).size;
  cfg.agents.defaults.bootstrapMaxChars = Math.max(50000, soulSize + 10000);
  cfg.agents.defaults.bootstrapTotalMaxChars = Math.max(80000, soulSize + 50000);
} catch {
  cfg.agents.defaults.bootstrapMaxChars = 60000;
  cfg.agents.defaults.bootstrapTotalMaxChars = 100000;
}

fs.writeFileSync(e.OPENCLAW_CONFIG_PATH, JSON.stringify(cfg, null, 2));
'
echo "[entrypoint] Context window: ${LLM_CONTEXT_WINDOW}"

# -- Vertex AI: ensure ADC credentials are accessible -------------------------
if [ "${LLM_PROVIDER}" = "vertex" ] && [ -f "${GOOGLE_APPLICATION_CREDENTIALS:-}" ]; then
    echo "[entrypoint] Google ADC credentials found at ${GOOGLE_APPLICATION_CREDENTIALS}"
    echo "[entrypoint] Project: ${GOOGLE_CLOUD_PROJECT:-<unset>}, Location: ${GOOGLE_CLOUD_LOCATION:-<unset>}"
fi

# -- Mem0: set OpenAI SDK env fallbacks ----------------------------------------
_ORIG_OPENAI_API_KEY="${OPENAI_API_KEY:-}"
export _ORIG_OPENAI_API_KEY

if [ "${MEM0_ENABLED}" = "true" ] && [ "${MEM0_MODE}" != "platform" ]; then
    export OPENAI_API_KEY="${MEM0_API_KEY}"
    export OPENAI_BASE_URL="${MEM0_EMBEDDER_BASE_URL}/v1"
    echo "[entrypoint] Mem0 OpenAI SDK env -> embedder (${MEM0_EMBEDDER_BASE_URL})"
fi

# -- Mem0: patch OpenAI SDK base64 encoding issue ------------------------------
MEM0_PATCH_APPLIED="false"

# -- Inject Mem0 config if enabled --------------------------------------------
if [ "${MEM0_ENABLED}" = "true" ]; then
    MEM0_INSTALL_OK="false"
    if [ -d "/app/plugins/openclaw-mem0" ]; then
        mkdir -p /app/data/.openclaw/extensions
        cp -r /app/plugins/openclaw-mem0 /app/data/.openclaw/extensions/openclaw-mem0
        MEM0_INSTALL_OK="true"
        echo "[entrypoint] Mem0 plugin copied from image"
    fi

    # Fix sqlite3 native addon resolution through jiti
    SQLITE3_BINDING=$(find /app/data/.openclaw/extensions/openclaw-mem0 -name "node_sqlite3.node" 2>/dev/null | head -1)
    if [ -z "$SQLITE3_BINDING" ]; then
        SQLITE3_BINDING=$(find /app/plugins/openclaw-mem0 -name "node_sqlite3.node" 2>/dev/null | head -1)
    fi
    if [ -n "$SQLITE3_BINDING" ]; then
        JITI_DIR=$(find /usr/local/lib/node_modules/openclaw -path "*/jiti" -type d -maxdepth 3 2>/dev/null | head -1)
        if [ -n "$JITI_DIR" ]; then
            mkdir -p "$JITI_DIR/build"
            ln -sf "$SQLITE3_BINDING" "$JITI_DIR/build/node_sqlite3.node"
            echo "[entrypoint] Symlinked sqlite3 binding: $JITI_DIR/build/ -> $SQLITE3_BINDING"
        fi
    else
        echo "[entrypoint] WARNING: node_sqlite3.node not found — mem0 persistence may fail"
    fi

    if [ "${MEM0_INSTALL_OK}" != "true" ]; then
        echo "[entrypoint] WARNING: Mem0 plugin not found in extensions — skipping mem0 config"
    else
    # Inject mem0 config into openclaw.json
    node -e '
const fs = require("fs");
const e = process.env;
const cfg = JSON.parse(fs.readFileSync(e.OPENCLAW_CONFIG_PATH, "utf8"));
cfg.plugins.entries = cfg.plugins.entries || {};
cfg.plugins.slots = cfg.plugins.slots || {};
cfg.plugins.slots.memory = "openclaw-mem0";
const mem0 = {
  enabled: true,
  config: {
    mode: e.MEM0_MODE || "open-source",
    userId: e.AGENT_ID,
    autoCapture: true,
    autoRecall: true,
  }
};
if (mem0.config.mode === "platform") {
  mem0.config.apiKey = e.MEM0_API_KEY;
} else {
  const dims = parseInt(e.MEM0_EMBEDDING_DIMS || "768", 10);
  const embedderBaseUrl = e.MEM0_EMBEDDER_BASE_URL || e.MEM0_BASE_URL || "";
  const vectorStoreProvider = e.MEM0_VECTOR_STORE || "memory";
  let vectorStore;
  if (vectorStoreProvider === "qdrant") {
    vectorStore = {
      provider: "qdrant",
      config: {
        collectionName: "mem0-" + e.AGENT_ID,
        dimension: dims,
        url: e.QDRANT_URL || "http://host.docker.internal:6333"
      }
    };
  } else {
    vectorStore = {
      provider: "memory",
      config: {
        collectionName: "mem0-" + e.AGENT_ID,
        dimension: dims,
        dbPath: "/app/data/mem0/vector_store.db"
      }
    };
  }
  mem0.config.oss = {
    embedder: {
      provider: "openai",
      config: {
        model: e.MEM0_EMBEDDER_MODEL || "nomic-embed-text",
        apiKey: e.MEM0_API_KEY,
        baseURL: embedderBaseUrl + "/v1",
        embeddingDims: dims
      }
    },
    vectorStore: vectorStore,
    historyStore: {
      provider: "memory",
      config: {
        dbPath: "/app/data/mem0/history.db"
      }
    },
    llm: {
      provider: "openai",
      config: {
        model: e.MEM0_LLM_MODEL || e.LLM_MODEL,
        apiKey: e.MEM0_API_KEY,
        baseURL: (e.MEM0_BASE_URL || "") + "/v1"
      }
    }
  };
}
cfg.plugins.entries["openclaw-mem0"] = mem0;
fs.writeFileSync(e.OPENCLAW_CONFIG_PATH, JSON.stringify(cfg, null, 2));
'
    echo "[entrypoint] Mem0 enabled (mode: ${MEM0_MODE}, embedder: ${MEM0_EMBEDDER_MODEL}, vectorStore: ${MEM0_VECTOR_STORE})"
    if [ "${MEM0_VECTOR_STORE}" = "qdrant" ]; then
        echo "[entrypoint] Mem0 vectorStore: Qdrant at ${QDRANT_URL:-http://host.docker.internal:6333}"
    fi
    if [ "${MEM0_EMBEDDER_BASE_URL}" != "${MEM0_BASE_URL}" ]; then
        echo "[entrypoint] Mem0 embedder offloaded to separate service: ${MEM0_EMBEDDER_BASE_URL}"
    fi

    # Patch mem0ai OpenAIEmbedder
    MEM0_OSS_JS="/app/data/.openclaw/extensions/openclaw-mem0/node_modules/mem0ai/dist/oss/index.mjs"
    if [ -f "${MEM0_OSS_JS}" ] && [ "${MEM0_PATCH_APPLIED}" != "true" ]; then
        MEM0_OSS_JS="${MEM0_OSS_JS}" node -e '
const fs = require("fs");
const p = process.env.MEM0_OSS_JS;
let code = fs.readFileSync(p, "utf8");
let count = 0;
code = code.replace(/^(\s*input:\s*texts?\s*)$/gm, (match) => {
    count++;
    return match.trimEnd() + ",\n      encoding_format: \"float\"";
});
code = code.replace(/async embed\(text\)\s*\{/g, (match) => {
    count++;
    return match + "\n    if (text == null || (typeof text === \"string\" && !text.trim())) return new Array(this.embeddingDims || 768).fill(0);\n    if (typeof text !== \"string\") text = typeof text === \"object\" ? JSON.stringify(text) : String(text);\n    const _embedMax = parseInt(process.env.MEM0_EMBED_MAX_CHARS || \"2000\"); if (text.length > _embedMax) { console.log(\"[mem0-patch] embed input truncated: \" + text.length + \" -> \" + _embedMax + \" chars\"); text = text.substring(0, _embedMax); }";
});
code = code.replace(
    /facts\s*=\s*JSON\.parse\(cleanResponse\)\.facts\s*\|\|\s*\[\]/g,
    (match) => {
        count++;
        return "try { facts = JSON.parse(cleanResponse).facts || [] } catch(_pe) { " +
            "try { var _m = cleanResponse.match(/\\{[\\s\\S]*?\"facts\"[\\s\\S]*?\\}/); facts = _m ? JSON.parse(_m[0]).facts || [] : [] } catch(_pe2) { facts = [] }; " +
            "console.log(\"[mem0-patch] facts parse fallback: \" + _pe.message + \" -> \" + facts.length + \" facts (input: \" + cleanResponse.slice(0,150) + \"...)\") " +
            "}; if (!Array.isArray(facts)) facts = typeof facts === \"string\" ? [facts] : []";
    }
);
{
    const fence3 = "String.fromCharCode(96,96,96)";
    const nl = "String.fromCharCode(10)";
    const fix = "try{var t=text.trim();if(t.substring(0,3)===" + fence3 + "){var nl=t.indexOf(" + nl + ");var end=t.lastIndexOf(" + fence3 + ");if(nl>0&&end>nl)return t.substring(nl+1,end).trim();}}catch(e){}";
    const old = "function removeCodeBlocks(text) {";
    if (code.includes(old)) { code = code.replace(old, old + " " + fix); count++; }
}
fs.writeFileSync(p, code);
console.log("[entrypoint] Patched " + count + " embed calls (encoding_format + input coercion)");
' && MEM0_PATCH_APPLIED="true" || echo "[entrypoint] WARNING: mem0ai patch FAILED — vectors may have wrong dimensions!"
    if [ "${MEM0_PATCH_APPLIED}" = "true" ]; then
        if ! grep -q 'encoding_format.*float' "${MEM0_OSS_JS}" 2>/dev/null; then
            echo "[entrypoint] CRITICAL: encoding_format patch NOT found in patched file!"
        fi
        if ! grep -q 'text.length > 8000' "${MEM0_OSS_JS}" 2>/dev/null; then
            echo "[entrypoint] WARNING: embed truncation patch NOT found in patched file"
        fi
        if ! grep -q 'facts parse fallback' "${MEM0_OSS_JS}" 2>/dev/null; then
            echo "[entrypoint] WARNING: facts try-catch patch NOT found in patched file"
        fi
    fi
    fi

    # Patch openclaw-mem0: throttle autoCapture
    MEM0_PLUGIN_JS="/app/data/.openclaw/extensions/openclaw-mem0/index.ts"
    if [ -f "${MEM0_PLUGIN_JS}" ]; then
        MEM0_PLUGIN_JS="${MEM0_PLUGIN_JS}" MEM0_CAPTURE_THROTTLE_MS="${MEM0_CAPTURE_THROTTLE_MS}" node -e '
const fs = require("fs");
const p = process.env.MEM0_PLUGIN_JS;
let code = fs.readFileSync(p, "utf8");
const throttleMs = parseInt(process.env.MEM0_CAPTURE_THROTTLE_MS || "60000");
let patched = false;
const marker = "agent_end";
const idx = code.indexOf(marker);
if (idx !== -1) {
    const searchSlice = code.slice(idx, idx + 500);
    const tryOffset = searchSlice.indexOf("try {");
    if (tryOffset !== -1) {
        const insertAt = idx + tryOffset;
        const throttle = "/* [arca-throttle] */ const _now = Date.now(); if (!globalThis.__mem0LastCapture) globalThis.__mem0LastCapture = 0; if (_now - globalThis.__mem0LastCapture < " + throttleMs + ") return; globalThis.__mem0LastCapture = _now; ";
        code = code.slice(0, insertAt) + throttle + code.slice(insertAt);
        patched = true;
    }
}
if (patched) {
    fs.writeFileSync(p, code);
    console.log("[entrypoint] Patched autoCapture with " + (throttleMs / 1000) + "s throttle");
} else {
    console.log("[entrypoint] Warning: autoCapture agent_end pattern not found in mem0 plugin");
}
' 2>/dev/null || echo "[entrypoint] Warning: mem0 autoCapture throttle patch failed (non-critical)"
    fi
    fi  # MEM0_INSTALL_OK
fi

# -- Memory Seeds: inject curated knowledge on first boot ----------------------
if [ "${MEM0_ENABLED}" = "true" ] && [ -n "${MEMORY_SEEDS:-}" ]; then
    SEED_FLAG="/app/data/mem0/.seeded"
    if [ -f "${SEED_FLAG}" ]; then
        echo "[entrypoint] Memory seeds already applied, skipping"
    else
        echo "[entrypoint] Injecting memory seeds..."
        if node /app/scripts/seed-memories.mjs; then
            touch "${SEED_FLAG}"
            echo "[entrypoint] Seed flag written to ${SEED_FLAG}"
        else
            echo "[entrypoint] WARNING: Memory seed injection failed (non-critical, continuing)"
        fi
    fi
fi

# -- ArcaOffice tools plugin ---------------------------------------------------
# Bootstrap MCP if ARCAOFFICE_MCP_URL is set
ARCAOFFICE_MCP_URL="${ARCAOFFICE_MCP_URL:-}"
export ARCAOFFICE_MCP_URL
ARCAOFFICE_TOOLS_FILE="/app/data/.openclaw/mcp-tools.json"
export ARCAOFFICE_TOOLS_FILE

if [ -n "${ARCAOFFICE_MCP_URL}" ]; then
    node -e '
const fs = require("fs");
const e = process.env;
const MCP_URL = e.ARCAOFFICE_MCP_URL;
const AGENT_ID = e.AGENT_ID;

let sessionId = null;
let rpcId = 0;

async function mcpFetch(body) {
  const headers = {
    "Content-Type": "application/json",
    "X-Agent-Id": AGENT_ID,
  };
  if (sessionId) headers["Mcp-Session-Id"] = sessionId;
  const res = await fetch(MCP_URL, { method: "POST", headers, body: JSON.stringify(body) });
  if (!res.ok) {
    const text = await res.text().catch(() => "");
    throw new Error("MCP HTTP " + res.status + ": " + text.slice(0, 300));
  }
  const sid = res.headers.get("mcp-session-id");
  if (sid) sessionId = sid;
  const text = await res.text();
  return text ? JSON.parse(text) : {};
}

async function main() {
  for (let attempt = 1; attempt <= 5; attempt++) {
    try {
      const init = await mcpFetch({ jsonrpc: "2.0", id: ++rpcId, method: "initialize",
        params: { protocolVersion: "2025-03-26", capabilities: {},
          clientInfo: { name: "arcaoffice-plugin", version: "1.0.0" } } });
      if (init.error) throw new Error("initialize: " + (init.error.message || JSON.stringify(init.error)));
      await mcpFetch({ jsonrpc: "2.0", id: ++rpcId, method: "notifications/initialized" });
      const list = await mcpFetch({ jsonrpc: "2.0", id: ++rpcId, method: "tools/list", params: {} });
      if (list.error) throw new Error("tools/list: " + (list.error.message || JSON.stringify(list.error)));
      const tools = list.result?.tools || [];
      fs.writeFileSync(e.ARCAOFFICE_TOOLS_FILE, JSON.stringify({ sessionId, tools }, null, 2));
      console.log("[entrypoint] ArcaOffice MCP: " + tools.length + " tools fetched from " + MCP_URL);
      return;
    } catch (err) {
      console.error("[entrypoint] ArcaOffice MCP attempt " + attempt + "/5 failed: " + err.message);
      if (attempt === 5) {
        console.error("[entrypoint] WARNING: ArcaOffice MCP bootstrap failed — tools will be unavailable");
        fs.writeFileSync(e.ARCAOFFICE_TOOLS_FILE, JSON.stringify({ sessionId: null, tools: [] }));
        return;
      }
      await new Promise(r => setTimeout(r, attempt * 2000));
    }
  }
}
main();
'

    # Register mcp-arcaoffice as a loaded plugin
    node -e '
const fs = require("fs");
const e = process.env;
const cfg = JSON.parse(fs.readFileSync(e.OPENCLAW_CONFIG_PATH, "utf8"));
if (!cfg.plugins.load) cfg.plugins.load = {};
if (!cfg.plugins.load.paths) cfg.plugins.load.paths = [];
if (!cfg.plugins.load.paths.includes("/app/plugins/mcp-arcaoffice")) {
  cfg.plugins.load.paths.push("/app/plugins/mcp-arcaoffice");
}
cfg.plugins.entries = cfg.plugins.entries || {};
cfg.plugins.entries["mcp-arcaoffice"] = { enabled: true };
fs.writeFileSync(e.OPENCLAW_CONFIG_PATH, JSON.stringify(cfg, null, 2));
'
    echo "[entrypoint] ArcaOffice tools plugin registered"
else
    echo "[entrypoint] No ARCAOFFICE_MCP_URL set — skipping ArcaOffice tools"
fi

# -- Inject API keys into OpenClaw auth store ----------------------------------
AUTH_DIR="/app/data/.openclaw/agents/main/agent"
mkdir -p "${AUTH_DIR}"
export AUTH_DIR

node -e '
const fs = require("fs");
const e = process.env;
const authFile = e.AUTH_DIR + "/auth-profiles.json";

let auth;
try { auth = JSON.parse(fs.readFileSync(authFile, "utf8")); } catch { auth = {}; }
if (!auth.version) auth.version = 1;
if (!auth.profiles) auth.profiles = {};
if (!auth.lastGood) auth.lastGood = {};

let changed = false;

if (e.ANTHROPIC_API_KEY) {
  auth.profiles["anthropic:default"] = { provider: "anthropic", type: "api_key", key: e.ANTHROPIC_API_KEY };
  auth.lastGood["anthropic"] = "anthropic:default";
  changed = true;
  console.error("[entrypoint] Injected Anthropic API key into auth store");
}

const oaiKey = e._ORIG_OPENAI_API_KEY || "";
if (oaiKey) {
  auth.profiles["openai:default"] = { provider: "openai", type: "api_key", key: oaiKey };
  auth.lastGood["openai"] = "openai:default";
  changed = true;
  console.error("[entrypoint] Injected OpenAI API key into auth store");
}

const zaiKey = e.ZAI_API_KEY || "";
if (zaiKey) {
  auth.profiles["zai:default"] = { provider: "zai", type: "api_key", key: zaiKey };
  auth.lastGood["zai"] = "zai:default";
  changed = true;
  console.error("[entrypoint] Injected Z.AI API key into auth store");
}

const hfKey = e.HF_TOKEN || "";
if (hfKey) {
  auth.profiles["huggingface:default"] = { provider: "huggingface", type: "api_key", key: hfKey };
  auth.lastGood["huggingface"] = "huggingface:default";
  changed = true;
  console.error("[entrypoint] Injected Hugging Face token into auth store");
}

if (e.GOOGLE_APPLICATION_CREDENTIALS && fs.existsSync(e.GOOGLE_APPLICATION_CREDENTIALS)) {
  auth.profiles["google-vertex:default"] = { provider: "google-vertex", type: "service_account", path: e.GOOGLE_APPLICATION_CREDENTIALS };
  auth.lastGood["google-vertex"] = "google-vertex:default";
  changed = true;
  console.error("[entrypoint] Injected Google Vertex credentials into auth store");
}

if (changed) {
  delete auth.usageStats;
  fs.writeFileSync(authFile, JSON.stringify(auth, null, 2));
}
'

# -- Apply doctor fixes --------------------------------------------------------
openclaw doctor --fix 2>&1 || true

# -- Post-doctor: restore provider baseUrl that doctor may overwrite -----------
if [ "${LLM_PROVIDER}" = "openai" ]; then
    node -e '
const fs = require("fs");
const cfg = JSON.parse(fs.readFileSync(process.env.OPENCLAW_CONFIG_PATH, "utf8"));
if (cfg.models && cfg.models.providers && cfg.models.providers["openai-direct"]) {
  const oaiKey = process.env._ORIG_OPENAI_API_KEY || process.env.OPENAI_API_KEY || "";
  const oaiBase = (process.env.LLM_BASE_URL || "https://api.openai.com").replace(/\/v1\/?$/, "");
  cfg.models.providers["openai-direct"].baseUrl = oaiBase + "/v1";
  if (oaiKey) cfg.models.providers["openai-direct"].apiKey = oaiKey;
  fs.writeFileSync(process.env.OPENCLAW_CONFIG_PATH, JSON.stringify(cfg, null, 2));
  console.error("[entrypoint] Post-doctor: restored openai-direct baseUrl to " + oaiBase + "/v1");
}
'
fi

# -- Start OpenClaw gateway ----------------------------------------------------
GATEWAY_ARGS="--allow-unconfigured"
if [ -n "${GATEWAY_BIND:-}" ]; then
    GATEWAY_ARGS="${GATEWAY_ARGS} --bind ${GATEWAY_BIND}"
fi
exec openclaw gateway ${GATEWAY_ARGS}
