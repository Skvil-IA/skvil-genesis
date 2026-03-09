import { McpServer } from "@modelcontextprotocol/sdk/server/mcp.js";
import { StdioServerTransport } from "@modelcontextprotocol/sdk/server/stdio.js";
import { z } from "zod";

const SEARXNG_URL = process.env.SEARXNG_URL || "http://host.docker.internal:8888";

const server = new McpServer({ name: "mcp-search", version: "1.0.0" });

server.tool(
  "web_search",
  "Search the web using SearXNG metasearch engine. Returns titles, URLs, and snippets from Google, Bing, DuckDuckGo, and other engines.",
  {
    query: z.string().describe("Search query"),
    max_results: z.number().optional().default(10).describe("Max results (1-20)"),
  },
  async ({ query, max_results }) => {
    const url = `${SEARXNG_URL}/search?q=${encodeURIComponent(query)}&format=json&categories=general`;
    const res = await fetch(url);
    if (!res.ok) throw new Error(`SearXNG error: ${res.status}`);
    const data = await res.json();
    const results = (data.results || []).slice(0, Math.min(max_results, 20));
    const text = results.map((r, i) =>
      `${i + 1}. ${r.title}\n   ${r.url}\n   ${r.content || ""}`
    ).join("\n\n");
    return { content: [{ type: "text", text: text || "No results found." }] };
  }
);

const transport = new StdioServerTransport();
await server.connect(transport);
