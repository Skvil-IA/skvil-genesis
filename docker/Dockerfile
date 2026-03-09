FROM node:22-bookworm

# Build tools for native addons (sharp, etc)
RUN apt-get update && apt-get install -y --no-install-recommends \
    python3 make g++ procps \
    && rm -rf /var/lib/apt/lists/*

# Install OpenClaw CLI globally
RUN npm install -g openclaw@2026.2.21

# Create working directory
WORKDIR /app

# Install Mem0 memory plugin via OpenClaw CLI
RUN mkdir -p /app/plugins \
    && HOME=/tmp openclaw plugins install @mem0/openclaw-mem0 \
    && cp -r /tmp/.openclaw/extensions/openclaw-mem0 /app/plugins/openclaw-mem0 \
    && rm -rf /tmp/.openclaw

# Ensure sqlite3 native addon is compiled for mem0 persistence (historyStore dbPath)
RUN cd /app/plugins/openclaw-mem0 && npm rebuild 2>&1 \
    && test -f node_modules/sqlite3/build/Release/node_sqlite3.node \
    || echo "WARN: sqlite3 native addon not found (non-fatal, Qdrant preferred)"

# Install Qdrant client for mem0 vectorStore (peer dependency of mem0ai, not bundled)
RUN cd /app/plugins/openclaw-mem0 && npm install @qdrant/js-client-rest@1.16.0 --save 2>&1

# Install Context7 MCP server (documentation retrieval for agent study phase)
RUN npm install -g @upstash/context7-mcp@1.0.8

# Copy MCP search tool and install deps
COPY docker/mcp-search/ /app/plugins/mcp-search/
RUN cd /app/plugins/mcp-search && npm install --production

# Copy ArcaOffice tools plugin (MCP HTTP bridge → native OpenClaw tools)
COPY docker/mcp-arcaoffice/ /app/plugins/mcp-arcaoffice/

# Copy entrypoint, healthcheck, and seed script
COPY docker/entrypoint.sh /app/entrypoint.sh
COPY docker/healthcheck.sh /app/healthcheck.sh
COPY docker/seed-memories.mjs /app/scripts/seed-memories.mjs
RUN chmod +x /app/entrypoint.sh /app/healthcheck.sh

# OpenClaw data directory (persisted via named volume)
RUN mkdir -p /app/data
VOLUME /app/data

HEALTHCHECK --interval=30s --timeout=10s --start-period=15s --retries=3 \
    CMD /app/healthcheck.sh

ENV NODE_ENV=production

ENTRYPOINT ["/app/entrypoint.sh"]
