/**
 * ArcaOffice Tools — OpenClaw plugin that registers server-side tools
 * fetched by the entrypoint during container startup.
 *
 * The entrypoint.sh bootstraps the MCP session (initialize → tools/list)
 * and writes the tool catalog + session ID to ARCAOFFICE_TOOLS_FILE.
 * This plugin reads that file SYNCHRONOUSLY at register() time (OpenClaw
 * ignores async register() calls) and registers each tool as a native
 * AgentTool. Tool execution (tools/call) is async and proxied to the
 * ArcaOffice MCP HTTP endpoint.
 *
 * Env vars (set by entrypoint.sh):
 *   ARCAOFFICE_MCP_URL    — e.g. https://<INTERNAL_MCP_URL>/mcp
 *   ARCAOFFICE_TOOLS_FILE — path to pre-fetched tool catalog JSON
 *   WS_TOKEN              — Bearer token for auth
 *   AGENT_ID              — X-Agent-Id header
 */
import { readFileSync } from "node:fs";

const MCP_URL = process.env.ARCAOFFICE_MCP_URL;
const TOOLS_FILE = process.env.ARCAOFFICE_TOOLS_FILE;
const WS_TOKEN = process.env.WS_TOKEN;
const AGENT_ID = process.env.AGENT_ID;

let sessionId = null;
let _rpcId = 100;

async function mcpFetch(body, signal) {
  const headers = {
    "Content-Type": "application/json",
    Authorization: `Bearer ${WS_TOKEN}`,
    "X-Agent-Id": AGENT_ID,
  };
  if (sessionId) headers["Mcp-Session-Id"] = sessionId;

  const opts = { method: "POST", headers, body: JSON.stringify(body) };
  if (signal) opts.signal = signal;

  const res = await fetch(MCP_URL, opts);

  if (!res.ok) {
    const text = await res.text().catch(() => "");
    throw new Error(`MCP HTTP ${res.status}: ${text.slice(0, 500)}`);
  }

  const sid = res.headers.get("mcp-session-id");
  if (sid) sessionId = sid;

  const text = await res.text();
  return text ? JSON.parse(text) : {};
}

async function rebootstrap() {
  sessionId = null;
  const init = await mcpFetch({
    jsonrpc: "2.0",
    id: ++_rpcId,
    method: "initialize",
    params: {
      protocolVersion: "2025-03-26",
      capabilities: {},
      clientInfo: { name: "arcaoffice-plugin", version: "1.0.0" },
    },
  });
  if (init.error) throw new Error(`initialize: ${init.error.message}`);
  await mcpFetch({
    jsonrpc: "2.0",
    id: ++_rpcId,
    method: "notifications/initialized",
  });
}

function createAgentTool(remoteTool) {
  const schema = remoteTool.inputSchema || { type: "object", properties: {} };
  if (!schema.type) schema.type = "object";
  if (!schema.properties) schema.properties = {};

  return {
    name: remoteTool.name,
    description: remoteTool.description || remoteTool.name,
    parameters: schema,
    label: remoteTool.name,
    execute: async (_toolCallId, params, signal) => {
      try {
        const resp = await mcpFetch(
          {
            jsonrpc: "2.0",
            id: ++_rpcId,
            method: "tools/call",
            params: { name: remoteTool.name, arguments: params || {} },
          },
          signal,
        );

        if (resp.error) {
          return {
            content: [
              {
                type: "text",
                text: resp.error.message || JSON.stringify(resp.error),
              },
            ],
            details: { isError: true },
          };
        }

        const result = resp.result || {};
        const content = result.content || [{ type: "text", text: "OK" }];
        return {
          content: content.map((c) =>
            c.type === "text" ? { type: "text", text: c.text } : c,
          ),
          details: { isError: result.isError || false },
        };
      } catch (e) {
        // Session expired — re-bootstrap and retry once
        if (e.message && /MCP HTTP (401|403|404)/.test(e.message) && sessionId) {
          try {
            await rebootstrap();
            return createAgentTool(remoteTool).execute(
              _toolCallId,
              params,
              signal,
            );
          } catch {
            // Fall through to error return
          }
        }
        return {
          content: [{ type: "text", text: `ArcaOffice error: ${e.message}` }],
          details: { isError: true },
        };
      }
    },
  };
}

const arcaofficePlugin = {
  id: "mcp-arcaoffice",
  name: "ArcaOffice Tools",
  description:
    "Server-side tools (workspace, board, GitHub, project, agent) via MCP bridge.",

  // MUST be synchronous — OpenClaw ignores async register() return values
  register(api) {
    if (!MCP_URL || !TOOLS_FILE || !WS_TOKEN || !AGENT_ID) {
      api.logger.warn(
        "[mcp-arcaoffice] Missing env vars — skipping tool registration",
      );
      return;
    }

    let catalog;
    try {
      catalog = JSON.parse(readFileSync(TOOLS_FILE, "utf8"));
    } catch (e) {
      api.logger.error(
        `[mcp-arcaoffice] Failed to read tool catalog from ${TOOLS_FILE}: ${e.message}`,
      );
      return;
    }

    // Restore session ID from entrypoint bootstrap
    if (catalog.sessionId) {
      sessionId = catalog.sessionId;
    }

    const tools = catalog.tools || [];
    if (tools.length === 0) {
      api.logger.warn("[mcp-arcaoffice] No tools in catalog — skipping");
      return;
    }

    for (const tool of tools) {
      api.registerTool(createAgentTool(tool));
    }

    api.logger.info(
      `[mcp-arcaoffice] Registered ${tools.length} tools from ${MCP_URL}`,
    );
  },
};

export default arcaofficePlugin;
