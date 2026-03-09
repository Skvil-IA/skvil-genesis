/**
 * seed-memories.mjs — Inject curated knowledge into Mem0 on first boot.
 *
 * Reads MEMORY_SEEDS env var (JSON array of strings) and adds each fact
 * to Mem0 via the mem0ai OSS SDK, using the agent's ID as user_id.
 *
 * Usage: node /app/scripts/seed-memories.mjs
 * Env:   MEMORY_SEEDS, AGENT_ID, OPENCLAW_CONFIG_PATH
 */

import { readFileSync } from "fs";

const agentId = process.env.AGENT_ID;
const seedsJson = process.env.MEMORY_SEEDS;

if (!seedsJson) {
  console.log("[seed-memories] No MEMORY_SEEDS env var — skipping");
  process.exit(0);
}

let seeds;
try {
  seeds = JSON.parse(seedsJson);
} catch (e) {
  console.error("[seed-memories] Failed to parse MEMORY_SEEDS:", e.message);
  process.exit(1);
}

if (!Array.isArray(seeds) || seeds.length === 0) {
  console.log("[seed-memories] Empty seeds array — skipping");
  process.exit(0);
}

// Read openclaw.json to extract mem0 OSS config
const configPath = process.env.OPENCLAW_CONFIG_PATH || "/app/data/.openclaw/openclaw.json";
let mem0Config;
try {
  const cfg = JSON.parse(readFileSync(configPath, "utf8"));
  const mem0Entry = cfg.plugins?.entries?.["openclaw-mem0"];
  if (!mem0Entry?.config?.oss) {
    console.error("[seed-memories] No mem0 OSS config found in openclaw.json — skipping");
    process.exit(0);
  }
  mem0Config = mem0Entry.config.oss;
} catch (e) {
  console.error("[seed-memories] Failed to read openclaw.json:", e.message);
  process.exit(1);
}

// Import Memory from mem0ai (installed in the openclaw-mem0 plugin)
let Memory;
try {
  const mem0Path = "/app/data/.openclaw/extensions/openclaw-mem0/node_modules/mem0ai/dist/oss/index.mjs";
  const mod = await import(mem0Path);
  Memory = mod.Memory;
} catch (e) {
  console.error("[seed-memories] Failed to import mem0ai Memory:", e.message);
  process.exit(1);
}

// Initialize Memory with the same config the plugin uses
const memory = new Memory({
  embedder: mem0Config.embedder,
  vectorStore: mem0Config.vectorStore,
  historyStore: mem0Config.historyStore,
  llm: mem0Config.llm,
});

console.log(`[seed-memories] Seeding ${seeds.length} memories for ${agentId}...`);

let success = 0;
let failed = 0;
const startMs = Date.now();

for (let i = 0; i < seeds.length; i++) {
  const seed = seeds[i];
  if (!seed || typeof seed !== "string") continue;
  const elapsed = Math.floor((Date.now() - startMs) / 1000);
  const progress = `(${i + 1}/${seeds.length})`;
  console.log(`[seed-memories] ${progress} [${elapsed}s] Seeding: "${seed.substring(0, 60)}..."`);
  try {
    await memory.add(seed, { userId: agentId });
    success++;
  } catch (e) {
    failed++;
    console.warn(`[seed-memories] ${progress} Failed: "${seed.substring(0, 60)}..." — ${e.message}`);
  }
}

console.log(`[seed-memories] Done: ${success} seeded, ${failed} failed`);

if (failed > 0 && success === 0) {
  console.error("[seed-memories] All seeds failed — check Mem0/LLM configuration");
  process.exit(1);
}
