"""LLM usage tracking — extracts token/cost stats from OpenClaw session JSONL files."""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path

from .docker_manager import DockerManager
from .models import AgentProfile, SpawnedAgent, UsageStats

log = logging.getLogger(__name__)

SESSIONS_PATH = "/app/data/.openclaw/agents/main/sessions"

# Inline Node.js script for docker exec — aggregates usage from all session JSONL files
_NODE_SCRIPT = r"""
const fs=require('fs');const path=require('path');
const dir='""" + SESSIONS_PATH + r"""';
let s={i:0,o:0,cr:0,cw:0,ci:0,co:0,ct:0,m:0,sc:0};
try{if(!fs.existsSync(dir)){console.log(JSON.stringify(s));process.exit(0);}
const files=fs.readdirSync(dir).filter(f=>f.endsWith('.jsonl'));
s.sc=files.length;
for(const f of files){const lines=fs.readFileSync(path.join(dir,f),'utf8').split('\n');
for(const l of lines){if(!l)continue;try{const o=JSON.parse(l);
if(o.type==='message'&&o.message&&o.message.role==='assistant'&&o.message.usage){
const u=o.message.usage;s.i+=u.input||0;s.o+=u.output||0;
s.cr+=u.cacheRead||0;s.cw+=u.cacheWrite||0;
if(u.cost){s.ci+=u.cost.input||0;s.co+=u.cost.output||0;s.ct+=u.cost.total||0;}
s.m++;}}catch(e){}}}}catch(e){s.err=e.message;}
console.log(JSON.stringify(s));
""".strip()

# Baselines file — stores the "tare" snapshot per agent for reset functionality
_BASELINES_FILE = Path(__file__).resolve().parent.parent / "state" / "usage_baselines.json"


def _load_baselines() -> dict:
    try:
        with open(_BASELINES_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _save_baselines(baselines: dict) -> None:
    _BASELINES_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(_BASELINES_FILE, "w", encoding="utf-8") as f:
        json.dump(baselines, f, indent=2)


class UsageTracker:
    """Tracks LLM token usage per agent by parsing session JSONL files."""

    def __init__(self, docker_mgr: DockerManager):
        self._docker = docker_mgr
        self._cache: dict[str, UsageStats] = {}
        self._cache_ts: dict[str, float] = {}

    def get_usage(
        self,
        agent: SpawnedAgent,
        profile: AgentProfile | None,
        max_age: int = 300,
    ) -> UsageStats:
        """Return usage stats for an agent, using cache if fresh enough."""
        now = time.time()
        cached_ts = self._cache_ts.get(agent.agent_id, 0)

        if agent.agent_id in self._cache and (now - cached_ts) < max_age:
            return self._cache[agent.agent_id]

        try:
            if profile and profile.workspace_path:
                # Bind-mount agent — read from host filesystem
                sessions_dir = Path(profile.workspace_path) / ".openclaw/agents/main/sessions"
                raw_stats = self._read_from_host(sessions_dir)
            else:
                # Volume-based agent — docker exec into container
                raw_stats = self._read_from_container(agent.container_name)
        except Exception as e:
            log.warning("Usage extraction failed for %s: %s", agent.agent_id, e)
            # Return cached stats with error if available, else empty
            if agent.agent_id in self._cache:
                stats = self._cache[agent.agent_id]
                stats.error = str(e)
                return stats
            stats = UsageStats(error=str(e), last_updated=now)
            return stats

        # Subtract baseline if a reset was performed
        stats = self._apply_baseline(agent.agent_id, raw_stats)
        stats.last_updated = now
        self._cache[agent.agent_id] = stats
        self._cache_ts[agent.agent_id] = now
        return stats

    def _apply_baseline(self, agent_id: str, raw: UsageStats) -> UsageStats:
        """Subtract stored baseline from raw stats (implements reset-as-tare)."""
        baselines = _load_baselines()
        bl = baselines.get(agent_id)
        if not bl:
            return raw

        return UsageStats(
            input_tokens=max(0, raw.input_tokens - bl.get("input_tokens", 0)),
            output_tokens=max(0, raw.output_tokens - bl.get("output_tokens", 0)),
            cache_read_tokens=max(0, raw.cache_read_tokens - bl.get("cache_read_tokens", 0)),
            cache_write_tokens=max(0, raw.cache_write_tokens - bl.get("cache_write_tokens", 0)),
            total_tokens=max(0, raw.total_tokens - bl.get("total_tokens", 0)),
            cost_input=max(0.0, raw.cost_input - bl.get("cost_input", 0)),
            cost_output=max(0.0, raw.cost_output - bl.get("cost_output", 0)),
            cost_total=max(0.0, raw.cost_total - bl.get("cost_total", 0)),
            message_count=max(0, raw.message_count - bl.get("message_count", 0)),
            session_count=raw.session_count,  # session count is not subtracted
            error=raw.error,
        )

    def _read_from_host(self, sessions_dir: Path) -> UsageStats:
        """Parse JSONL files from host filesystem (bind-mount agents)."""
        stats = UsageStats()

        if not sessions_dir.exists():
            return stats

        jsonl_files = sorted(sessions_dir.glob("*.jsonl"))
        stats.session_count = len(jsonl_files)

        for fpath in jsonl_files:
            try:
                with open(fpath, "r", encoding="utf-8", errors="replace") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            obj = json.loads(line)
                            self._accumulate(stats, obj)
                        except (json.JSONDecodeError, KeyError):
                            continue
            except OSError:
                continue

        return stats

    def _read_from_container(self, container_name: str) -> UsageStats:
        """Extract usage via docker exec with inline Node.js script."""
        container = self._docker.get_container(container_name)
        if not container:
            return UsageStats(error="Container not found")

        container.reload()
        if container.status != "running":
            return UsageStats(error=f"Container {container.status}")

        exit_code, output = container.exec_run(
            ["node", "-e", _NODE_SCRIPT],
            demux=False,
        )

        if exit_code != 0:
            raw = output.decode("utf-8", errors="replace") if isinstance(output, bytes) else str(output)
            return UsageStats(error=f"exec failed (exit {exit_code}): {raw[:200]}")

        raw = output.decode("utf-8", errors="replace") if isinstance(output, bytes) else str(output)
        raw = raw.strip()

        # Find the last JSON line in output (skip any node warnings)
        json_line = ""
        for candidate in reversed(raw.splitlines()):
            candidate = candidate.strip()
            if candidate.startswith("{"):
                json_line = candidate
                break

        if not json_line:
            return UsageStats(error="No JSON output from container")

        data = json.loads(json_line)

        stats = UsageStats(
            input_tokens=data.get("i", 0),
            output_tokens=data.get("o", 0),
            cache_read_tokens=data.get("cr", 0),
            cache_write_tokens=data.get("cw", 0),
            total_tokens=data.get("i", 0) + data.get("o", 0),
            cost_input=data.get("ci", 0),
            cost_output=data.get("co", 0),
            cost_total=data.get("ct", 0),
            message_count=data.get("m", 0),
            session_count=data.get("sc", 0),
            error=data.get("err", ""),
        )
        return stats

    @staticmethod
    def _accumulate(stats: UsageStats, obj: dict) -> None:
        """Accumulate usage from a single JSONL entry into stats."""
        if obj.get("type") != "message":
            return
        msg = obj.get("message")
        if not msg or msg.get("role") != "assistant":
            return
        usage = msg.get("usage")
        if not usage:
            return

        stats.input_tokens += usage.get("input", 0)
        stats.output_tokens += usage.get("output", 0)
        stats.cache_read_tokens += usage.get("cacheRead", 0)
        stats.cache_write_tokens += usage.get("cacheWrite", 0)
        stats.total_tokens += usage.get("input", 0) + usage.get("output", 0)

        cost = usage.get("cost")
        if cost:
            stats.cost_input += cost.get("input", 0)
            stats.cost_output += cost.get("output", 0)
            stats.cost_total += cost.get("total", 0)

        stats.message_count += 1

    def reset_usage(
        self,
        agent: SpawnedAgent,
        profile: AgentProfile | None,
    ) -> None:
        """Reset usage metrics by saving current totals as a baseline.

        Does NOT delete session files — stores a 'tare' snapshot so future
        readings show only the delta since reset.
        """
        # Read raw (un-baselined) stats
        if profile and profile.workspace_path:
            sessions_dir = Path(profile.workspace_path) / ".openclaw/agents/main/sessions"
            raw_stats = self._read_from_host(sessions_dir)
        else:
            raw_stats = self._read_from_container(agent.container_name)

        # Save as baseline
        baselines = _load_baselines()
        baselines[agent.agent_id] = raw_stats.to_dict()
        _save_baselines(baselines)

        self.clear_cache(agent.agent_id)
        log.info("Usage baseline saved for %s", agent.agent_id)

    def clear_cache(self, agent_id: str) -> None:
        """Remove cached stats for an agent."""
        self._cache.pop(agent_id, None)
        self._cache_ts.pop(agent_id, None)
