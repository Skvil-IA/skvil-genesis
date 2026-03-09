"""Telemetry cache: fetches agent metrics from Docker + activity from logs."""

from __future__ import annotations

import asyncio
import json as _json
import logging
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Optional

from .docker_manager import DockerManager

log = logging.getLogger(__name__)

# Log patterns for inferring agent activity status
_STATUS_PATTERNS = [
    # Study phase
    (re.compile(r"\[study\].*Studying\s+(\S+)", re.I), "studying"),
    (re.compile(r"\[study\].*Memorizing\s+(.+)", re.I), "studying"),
    (re.compile(r"\[study\].*Resolving\s+(\S+)", re.I), "studying"),
    (re.compile(r"\[study\].*Fetching docs", re.I), "studying"),
    (re.compile(r"\[study\].*Study complete", re.I), "idle"),
    (re.compile(r"\[study\].*Starting study", re.I), "studying"),
    (re.compile(r"\[study\].*Context7 MCP", re.I), "studying"),
    (re.compile(r"\[seed-memories\].*Seeding", re.I), "studying"),
    # Post-task reflection
    (re.compile(r"\[reflection\].*Analyzing", re.I), "reflecting"),
    (re.compile(r"\[reflection\].*Saving", re.I), "reflecting"),
    (re.compile(r"\[reflection\].*Calling", re.I), "reflecting"),
    (re.compile(r"\[reflection\].*Complete", re.I), "idle"),
    # Task lifecycle
    (re.compile(r"\[task-lifecycle\]\s*delegated:", re.I), "executing"),
    (re.compile(r"\[task-lifecycle\]\s*in_progress:", re.I), "executing"),
    (re.compile(r"\[task-lifecycle\]\s*completed:", re.I), "idle"),
    (re.compile(r"\[task-lifecycle\]\s*blocked:", re.I), "error"),
    # Message processing
    (re.compile(r"Processing message from", re.I), "thinking"),
    (re.compile(r"Rate limited.*retrying", re.I), "thinking"),
    (re.compile(r"Generating response", re.I), "executing"),
    # Connection states
    (re.compile(r"Reconnecting in", re.I), "reconnecting"),
    (re.compile(r"WebSocket error|Unexpected server response", re.I), "error"),
    (re.compile(r"WebSocket closed", re.I), "reconnecting"),
    (re.compile(r"WebSocket open|Connected", re.I), "idle"),
    # Boot
    (re.compile(r"openclaw gateway|Starting gateway|Gateway started", re.I), "booting"),
    (re.compile(r"Installing|npm|plugin", re.I), "booting"),
]

# Strip Docker/OpenClaw log prefixes: "2026-02-16T01:53:32.255Z [channel] [default] ..."
_LOG_PREFIX = re.compile(
    r"^\d{4}-\d{2}-\d{2}T[\d:.]+Z\s*"  # ISO timestamp
    r"(?:\[[^\]]*\]\s*)*"               # [channel] [default] etc.
)

# Extract ISO timestamp from start of log line
_LOG_TIMESTAMP = re.compile(r"^(\d{4}-\d{2}-\d{2}T[\d:.]+Z)")

# Non-idle statuses become stale after this many seconds
_ACTIVITY_STALE_SECONDS = 60

# Parse progress counters: "(3/12)" and elapsed time "[45s]"
_PROGRESS_RE = re.compile(r"\((\d+)/(\d+)\)")
_ELAPSED_RE = re.compile(r"\[(\d+)s\]")

# Mem0 log patterns: "auto-captured 5 memories", "injecting 3 memories into context (3 long-term, 0 session)"
_MEM0_CAPTURED_RE = re.compile(r"auto-captured\s+(\d+)\s+memor", re.I)
_MEM0_INJECTING_RE = re.compile(
    r"injecting\s+(\d+)\s+memor.*?\((\d+)\s+long-term,\s*(\d+)\s+session\)", re.I
)

# Bootstrap metrics: [bootstrap-metrics] budget=50000 used=45000 pct=90 truncated=false files={"SOUL.md":16323,...}
_BOOTSTRAP_RE = re.compile(
    r"\[bootstrap-metrics\]\s+"
    r"budget=(\d+)\s+"
    r"used=(\d+)\s+"
    r"pct=(\d+)\s+"
    r"truncated=(true|false)\s+"
    r'files=(\{.*\})'
)

# Internal error detection patterns (for mood / health_issues)
_ERR_MEMORY_RE = re.compile(
    r"Error initializing Qdrant|"
    r"Error getting user ID|"
    r"openclaw-mem0: recall failed|"
    r"openclaw-mem0:.*capture failed",
    re.I,
)
_ERR_LLM_PARSE_RE = re.compile(r"Failed to parse facts from LLM response", re.I)
_ERR_TOOLS_RE = re.compile(
    r"MCP attempt.*failed|"
    r"MCP bootstrap failed|"
    r"Subagent announce failed|"
    r"tools will be unavailable",
    re.I,
)
_ERR_PROTOCOL_RE = re.compile(r"Could not fetch protocol manual", re.I)
_ERR_LLM_API_RE = re.compile(
    r"\[llm-error\] silent_failure|"
    r"LLM silent failure",
    re.I,
)


def _infer_activity(lines: list[str]) -> tuple[str, str, str]:
    """Parse recent log lines to infer activity status, detail, and ETA.

    Returns (status, detail, eta_str).
    eta_str is e.g. "~2m30s remaining" or "" if not calculable.
    """
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc)

    for line in reversed(lines):
        for pattern, status in _STATUS_PATTERNS:
            m = pattern.search(line)
            if m:
                # For non-idle statuses, check if the log line is stale
                if status not in ("idle", ""):
                    ts_match = _LOG_TIMESTAMP.match(line)
                    if ts_match:
                        try:
                            log_dt = datetime.fromisoformat(
                                ts_match.group(1).replace("Z", "+00:00")
                            )
                            age = (now - log_dt).total_seconds()
                            if age > _ACTIVITY_STALE_SECONDS:
                                return "", "", ""
                        except (ValueError, OSError):
                            pass

                detail = _LOG_PREFIX.sub("", line.strip())
                if len(detail) > 120:
                    detail = detail[:117] + "..."

                # Try to extract ETA from progress + elapsed in study logs
                eta_str = ""
                if status == "studying":
                    eta_str = _calc_study_eta(lines)

                return status, detail, eta_str
    return "", "", ""


def _calc_study_eta(lines: list[str]) -> str:
    """Scan log lines for the latest (X/Y) progress + [Ns] elapsed to estimate ETA."""
    # Search from newest to oldest for a line with both progress and elapsed
    for line in reversed(lines):
        pm = _PROGRESS_RE.search(line)
        em = _ELAPSED_RE.search(line)
        if pm and em:
            current = int(pm.group(1))
            total = int(pm.group(2))
            elapsed_s = int(em.group(1))
            if current > 0 and total > current and elapsed_s > 0:
                avg_per_step = elapsed_s / current
                remaining_s = int(avg_per_step * (total - current))
                return _fmt_duration(remaining_s) + " remaining"
            elif current >= total:
                return "finishing..."
            break

    # Fallback: if we have progress but no elapsed, just show fraction
    for line in reversed(lines):
        pm = _PROGRESS_RE.search(line)
        if pm:
            current = int(pm.group(1))
            total = int(pm.group(2))
            if total > 0:
                return f"{current}/{total} steps"
            break

    return ""


def _parse_mem0_logs(lines: list[str]) -> tuple[int, int, int]:
    """Parse mem0 log lines for capture and recall stats.

    Returns (total_captures, recall_events, recall_memories).
    """
    total_captures = 0
    recall_events = 0
    recall_memories = 0
    for line in lines:
        m = _MEM0_CAPTURED_RE.search(line)
        if m:
            total_captures += int(m.group(1))
        m = _MEM0_INJECTING_RE.search(line)
        if m:
            recall_events += 1
            recall_memories += int(m.group(1))
    return total_captures, recall_events, recall_memories


def _parse_bootstrap_metrics(lines: list[str]) -> tuple[int, int, int, bool, dict]:
    """Parse the most recent [bootstrap-metrics] log line.

    Returns (budget, used, pct, truncated, files_dict).
    Returns (0, 0, 0, False, {}) if no metrics found.
    """
    for line in reversed(lines):
        m = _BOOTSTRAP_RE.search(line)
        if m:
            try:
                files = _json.loads(m.group(5))
            except (ValueError, _json.JSONDecodeError):
                files = {}
            return (
                int(m.group(1)),
                int(m.group(2)),
                int(m.group(3)),
                m.group(4) == "true",
                files,
            )
    return 0, 0, 0, False, {}


def _parse_task_lifecycle_logs(lines: list[str]) -> tuple[str, str, str, int]:
    """Parse [task-lifecycle] logs. Returns (task_id, status, delegator, completed_count).

    Log format (emitted by emitTaskStatus):
      [task-lifecycle] delegated: task_id=abc12345 assignee=Dev-Agent
      [task-lifecycle] in_progress: task_id=abc12345 delegator=CEO-Agent
      [task-lifecycle] completed: task_id=abc12345 delegator=CEO-Agent
    """
    task_id = ""
    status = ""
    delegator = ""
    completed = 0

    # Forward pass: count all completions
    for line in lines:
        if "[task-lifecycle]" in line and "completed:" in line.lower():
            completed += 1

    # Reverse pass: find most recent task — extract ALL fields from same line
    for line in reversed(lines):
        if "[task-lifecycle]" not in line:
            continue
        m = re.search(r"task_id=(\S+)", line)
        if not m:
            continue
        task_id = m.group(1)
        # Status from this same line
        low = line.lower()
        if "completed:" in low:
            status = "completed"
        elif "in_progress:" in low:
            status = "in_progress"
        elif "delegated:" in low:
            status = "delegated"
        elif "blocked:" in low:
            status = "blocked"
        # Delegator from this same line (key=value format)
        dm = re.search(r"delegator=(\S+)", line)
        if dm:
            delegator = dm.group(1)
        break  # All data from the same line — stop
    return task_id, status, delegator, completed


def _parse_internal_errors(lines: list[str]) -> tuple[int, int, int, int, bool]:
    """Count internal errors by category from log lines.

    Returns (memory_errors, llm_parse_errors, tools_errors, llm_api_errors, protocol_missing).
    Categories:
      memory   — Qdrant/Mem0 infrastructure (recall, capture, connection)
      llm_parse — LLM returned unparseable responses (bad JSON from fact extraction)
      tools    — MCP/subagent failures (tools unavailable)
      llm_api  — LLM API silent failures (dispatch OK but 0 text blocks)
      protocol — Protocol manual fetch failed (no shared instructions)
    """
    memory = 0
    llm_parse = 0
    tools = 0
    llm_api = 0
    protocol = False
    for line in lines:
        # Skip stack trace continuation lines
        stripped = line.lstrip()
        if stripped.startswith("at ") or stripped.startswith("[cause]"):
            continue
        # elif prevents double-counting when a single line matches multiple patterns
        if _ERR_MEMORY_RE.search(line):
            memory += 1
        elif _ERR_LLM_PARSE_RE.search(line):
            llm_parse += 1
        elif _ERR_TOOLS_RE.search(line):
            tools += 1
        elif _ERR_LLM_API_RE.search(line):
            llm_api += 1
        if _ERR_PROTOCOL_RE.search(line):
            protocol = True
    return memory, llm_parse, tools, llm_api, protocol


def _fmt_duration(seconds: int) -> str:
    """Format seconds as human-readable: ~1m30s, ~5s, etc."""
    if seconds < 5:
        return "~5s"
    if seconds < 60:
        return f"~{seconds}s"
    m = seconds // 60
    s = seconds % 60
    if s == 0:
        return f"~{m}m"
    return f"~{m}m{s:02d}s"


@dataclass
class AgentTelemetry:
    """Snapshot of a single agent's telemetry from Docker + logs."""

    online: bool = False
    idle_seconds: int = 0
    uptime_s: int = 0
    reconnect_count: int = 0
    cpu_pct: float = 0.0
    ram_mb: float = 0.0
    ram_limit_mb: float = 0.0
    avg_latency_ms: float = 0.0
    net_rx_bytes: int = 0
    net_tx_bytes: int = 0
    error_count: int = 0
    # Agent internal activity (inferred from container logs)
    activity_status: str = ""   # idle, thinking, studying, executing, error
    activity_detail: str = ""   # e.g. "(3/12) Studying lua: tables..."
    activity_eta: str = ""      # e.g. "~2m30s remaining"
    last_updated: float = 0.0

    # ── LLM telemetry ──
    # Cumulative (from llm_stats)
    llm_model: str = ""
    llm_provider: str = ""
    total_tokens_in: int = 0
    total_tokens_out: int = 0
    total_cost_usd: float = 0.0
    total_messages_in: int = 0
    total_messages_out: int = 0
    p95_latency_ms: float = 0.0
    total_errors: int = 0
    total_retries: int = 0
    # Last call (from recent_llm_usage[-1])
    last_call_model: str = ""
    last_call_latency_ms: float = 0.0
    last_call_tokens_in: int = 0
    last_call_tokens_out: int = 0
    last_call_cost_usd: float = 0.0
    last_call_timestamp: float = 0.0
    last_call_is_retry: bool = False
    last_call_preview: str = ""

    # Mem0
    mem0_enabled: bool = False
    mem0_memory_count: int = 0       # unique memories in SQLite (deduplicated)
    mem0_delta: int = 0              # change since last poll
    mem0_total_captures: int = 0     # sum of "auto-captured N" from logs
    mem0_total_recalls: int = 0      # count of "injecting N memories" events
    mem0_recall_memories: int = 0    # total memories injected into context

    # Skills
    skills_count: int = 0
    skills_names: list = field(default_factory=list)
    skills_details: list = field(default_factory=list)

    # Task lifecycle tracking
    current_task_id: str = ""
    current_task_status: str = ""       # "delegated"|"in_progress"|"completed"|"blocked"
    current_task_delegator: str = ""
    tasks_completed: int = 0

    # Internal health tracking (parsed from container logs)
    errors_memory: int = 0       # Qdrant/Mem0 infrastructure failures
    errors_llm_parse: int = 0    # LLM returned unparseable responses
    errors_tools: int = 0        # MCP/subagent failures
    errors_llm_api: int = 0      # LLM API silent failures (dispatch OK, 0 text blocks)
    errors_protocol: bool = False  # Protocol manual unavailable

    # Bootstrap / prompt overflow detection
    bootstrap_budget: int = 0        # bootstrapTotalMaxChars value (total across all files)
    bootstrap_used: int = 0          # total bytes of workspace .md files
    bootstrap_pct: int = 0           # usage percentage (used/budget * 100)
    bootstrap_truncated: bool = False  # True if used > budget
    bootstrap_files: dict = field(default_factory=dict)  # {"SOUL.md": 16323, ...}

    @property
    def mood(self) -> str:
        """Derive agent mood from current metrics.

        Priority: catastrophic → multi-failure → single-subsystem → activity-based.
        Error moods map to subsystem categories for quick visual diagnosis:
          amnesia  — memory/Qdrant broken (agent can't remember)
          confused — LLM returning garbage (agent can't think clearly)
          isolated — tools/MCP unavailable (agent can't act)
          degraded — 2+ subsystems broken simultaneously
        """
        # Thresholds: infrastructure errors are deterministic (1 = broken),
        # but LLM parse errors are probabilistic (LLMs occasionally return
        # truncated JSON during autoCapture — 1-2 is normal noise).
        _LLM_PARSE_THRESHOLD = 3

        # Count broken subsystems
        broken = (
            (1 if self.errors_memory > 0 else 0)
            + (1 if self.errors_tools > 0 else 0)
            + (1 if self.errors_llm_parse >= _LLM_PARSE_THRESHOLD else 0)
            + (1 if self.errors_llm_api > 0 else 0)
        )

        # Catastrophic: high CPU + Docker-level errors
        if self.error_count > 0 and self.cpu_pct > 80:
            return "critical"
        # Multiple subsystems down
        if broken >= 2:
            return "degraded"
        # Single subsystem failures (mood names hint at WHAT is broken)
        if self.errors_memory > 0:
            return "amnesia"
        if self.errors_llm_parse >= _LLM_PARSE_THRESHOLD:
            return "confused"
        if self.errors_tools > 0:
            return "isolated"
        if self.errors_llm_api > 0:
            return "frustrated"

        # Existing error checks (Docker/LLM-API level)
        if self.error_count > 3 or self.total_errors > 5:
            return "stressed"
        if self.activity_status == "reconnecting":
            return "stressed"
        if self.activity_status == "error":
            return "stressed"

        # Normal activity moods
        if self.activity_status == "studying":
            return "curious"
        if self.activity_status == "reflecting":
            return "curious"
        if self.activity_status == "thinking":
            return "focused"
        if self.activity_status == "executing":
            return "productive"
        if self.activity_status == "booting":
            return "waking"
        if self.activity_status == "idle" and self.uptime_s > 600:
            return "bored"
        if self.activity_status == "idle":
            return "relaxed"
        return "relaxed"

    @property
    def mood_emoji(self) -> str:
        """Emoji for current mood."""
        return {
            "focused": "\U0001f9e0",     # 🧠
            "productive": "\u26a1",       # ⚡
            "relaxed": "\U0001f60c",      # 😌
            "bored": "\U0001f4a4",        # 💤
            "stressed": "\U0001f630",     # 😰
            "critical": "\U0001f525",     # 🔥
            "curious": "\U0001f50d",      # 🔍
            "waking": "\U0001f305",       # 🌅
            # Error moods (subsystem-specific)
            "amnesia": "\U0001f635",      # 😵  memory/Qdrant broken
            "confused": "\U0001f616",     # 😖  LLM parse errors
            "isolated": "\U0001f507",     # 🔇  tools/MCP unavailable
            "frustrated": "\U0001f624",   # 😤  LLM API silent failures
            "degraded": "\u26a0\ufe0f",   # ⚠️  multiple subsystems down
        }.get(self.mood, "\U0001f60c")

    @property
    def health_issues(self) -> list[str]:
        """Active health issues for dashboard display.

        Returns human-readable strings describing each broken subsystem.
        Empty list = all subsystems healthy.
        """
        issues: list[str] = []
        if self.errors_memory > 0:
            issues.append(f"Memory offline ({self.errors_memory} errors)")
        if self.errors_llm_parse >= 3:
            issues.append(f"LLM parse errors ({self.errors_llm_parse})")
        if self.errors_tools > 0:
            issues.append(f"Tools unavailable ({self.errors_tools} errors)")
        if self.errors_llm_api > 0:
            issues.append(f"LLM API failures ({self.errors_llm_api} silent errors)")
        if self.errors_protocol:
            issues.append("Protocol manual missing")
        return issues

    def merge_external_status(self, status: dict) -> None:
        """Merge external agent status data into this telemetry snapshot."""
        # Cumulative stats from llm_stats
        stats = status.get("llm_stats") or {}
        if stats:
            self.llm_model = stats.get("model", "")
            self.llm_provider = stats.get("provider", "")
            self.total_tokens_in = stats.get("total_tokens_in", 0)
            self.total_tokens_out = stats.get("total_tokens_out", 0)
            self.total_cost_usd = stats.get("total_cost_usd", 0.0)
            self.total_messages_in = stats.get("total_messages_in", 0)
            self.total_messages_out = stats.get("total_messages_out", 0)
            self.p95_latency_ms = stats.get("p95_latency_ms", 0.0)
            self.avg_latency_ms = stats.get("avg_latency_ms", self.avg_latency_ms)
            self.total_errors = stats.get("total_errors", 0)
            self.total_retries = stats.get("total_retries", 0)

        # Mem0 + Skills from llm_stats (cumulative passthrough)
        if stats:
            self.mem0_enabled = stats.get("mem0_enabled", False)
            self.mem0_memory_count = stats.get("mem0_memory_count", 0)
            self.skills_count = stats.get("skills_count", 0)
            self.skills_names = stats.get("skills_names", [])
            self.skills_details = stats.get("skills_details", [])

        # Last call from recent_llm_usage[-1]
        recent = status.get("recent_llm_usage") or []
        if recent:
            last = recent[-1]
            self.last_call_model = last.get("model", "")
            self.last_call_latency_ms = last.get("latency_ms", 0.0)
            self.last_call_tokens_in = last.get("tokens_in", 0)
            self.last_call_tokens_out = last.get("tokens_out", 0)
            self.last_call_cost_usd = last.get("cost_usd", 0.0)
            self.last_call_timestamp = last.get("timestamp", 0.0)
            self.last_call_is_retry = last.get("is_retry", False)
            self.last_call_preview = last.get("preview", "")


class TelemetryCache:
    """In-memory cache of agent telemetry, refreshed from Docker directly."""

    def __init__(
        self,
        docker: DockerManager,
        mem0_poll_interval: int = 10,
        qdrant_url: str = "",
        mem0_vector_store: str = "memory",
    ) -> None:
        self._docker = docker
        self._data: dict[str, AgentTelemetry] = {}
        self._mem0_last_refresh: dict[str, float] = {}  # agent_id -> timestamp
        self._mem0_poll_interval = mem0_poll_interval
        self._qdrant_url = qdrant_url.rstrip("/") if qdrant_url else ""
        self._mem0_vector_store = mem0_vector_store

    async def refresh(self, agent_container_map: dict[str, str]) -> None:
        """Fetch stats for all running agents from Docker.

        Runs blocking Docker API calls in a thread to avoid blocking the event loop.

        Args:
            agent_container_map: {agent_id: container_name} for running agents
        """
        if not agent_container_map:
            return
        await asyncio.to_thread(self._refresh_sync, agent_container_map)

    def _refresh_sync(self, agent_container_map: dict[str, str]) -> None:
        """Synchronous refresh — runs in a thread pool."""
        for agent_id, container_name in agent_container_map.items():
            try:
                stats = self._docker.get_container_stats(container_name)
                if not stats:
                    self._data.pop(agent_id, None)
                    continue

                log_lines = self._docker.get_recent_log_lines(container_name, tail=20)
                activity_status, activity_detail, activity_eta = _infer_activity(log_lines)

                # Update existing entry to preserve LLM data
                existing = self._data.get(agent_id)
                if existing is None:
                    existing = AgentTelemetry()
                    self._data[agent_id] = existing

                existing.online = True
                existing.uptime_s = stats["uptime_s"]
                existing.cpu_pct = stats["cpu_pct"]
                existing.ram_mb = stats["ram_mb"]
                existing.ram_limit_mb = stats["ram_limit_mb"]
                existing.net_rx_bytes = stats["net_rx_bytes"]
                existing.net_tx_bytes = stats["net_tx_bytes"]
                existing.activity_status = activity_status
                existing.activity_detail = activity_detail
                existing.activity_eta = activity_eta
                existing.last_updated = time.time()

                # Mem0 stats (throttled): vector count + log parsing
                now = time.time()
                last = self._mem0_last_refresh.get(agent_id, 0.0)
                if now - last >= self._mem0_poll_interval:
                    self._mem0_last_refresh[agent_id] = now
                    existing.mem0_enabled = True

                    # 1) Count memories: Qdrant HTTP API or SQLite docker exec
                    prev_count = existing.mem0_memory_count
                    if self._mem0_vector_store == "qdrant" and self._qdrant_url:
                        try:
                            count = self._qdrant_count(agent_id)
                            if count >= 0:
                                existing.mem0_memory_count = count
                                existing.mem0_delta = count - prev_count
                        except Exception:
                            log.debug("qdrant count failed for %s", agent_id, exc_info=True)
                    else:
                        try:
                            container = self._docker.client.containers.get(
                                container_name
                            )
                            result = container.exec_run(
                                [
                                    "node", "-e",
                                    'const p=require("/app/data/.openclaw/extensions/openclaw-mem0/node_modules/sqlite3/lib/sqlite3.js");'
                                    'const db=new p.Database("/app/data/mem0/vector_store.db");'
                                    'db.get("SELECT COUNT(*) as n FROM vectors",(e,r)=>{console.log(e?-1:(r?r.n:0));db.close();});',
                                ],
                                demux=True,
                            )
                            if result.exit_code == 0 and result.output[0]:
                                val = int(result.output[0].decode().strip())
                                if val >= 0:
                                    existing.mem0_memory_count = val
                                    existing.mem0_delta = val - prev_count
                        except Exception:
                            log.debug("mem0 sqlite count failed for %s", container_name, exc_info=True)

                    # 2) Parse ALL logs for capture/recall totals + bootstrap metrics
                    try:
                        mem0_lines = self._docker.get_recent_log_lines(
                            container_name, tail=500
                        )
                        caps, revts, rmems = _parse_mem0_logs(mem0_lines)
                        existing.mem0_total_captures = caps
                        existing.mem0_total_recalls = revts
                        existing.mem0_recall_memories = rmems

                        # Bootstrap / prompt overflow metrics
                        b_budget, b_used, b_pct, b_trunc, b_files = (
                            _parse_bootstrap_metrics(mem0_lines)
                        )
                        if b_budget > 0:
                            existing.bootstrap_budget = b_budget
                            existing.bootstrap_used = b_used
                            existing.bootstrap_pct = b_pct
                            existing.bootstrap_truncated = b_trunc
                            existing.bootstrap_files = b_files

                        # Task lifecycle
                        t_id, t_status, t_deleg, t_done = (
                            _parse_task_lifecycle_logs(mem0_lines)
                        )
                        if t_id:
                            existing.current_task_id = t_id
                            existing.current_task_status = t_status
                            existing.current_task_delegator = t_deleg
                            existing.tasks_completed = t_done

                        # Internal health / error tracking
                        e_mem, e_parse, e_tools, e_llm_api, e_proto = (
                            _parse_internal_errors(mem0_lines)
                        )
                        existing.errors_memory = e_mem
                        existing.errors_llm_parse = e_parse
                        existing.errors_tools = e_tools
                        existing.errors_llm_api = e_llm_api
                        existing.errors_protocol = e_proto
                    except Exception:
                        log.debug("log parse failed for %s", container_name, exc_info=True)
            except Exception:
                log.debug("Failed to get stats for %s", container_name, exc_info=True)

    def _qdrant_count(self, agent_id: str) -> int:
        """Count points in a Qdrant collection via HTTP API.

        Returns count or -1 on error. Runs in a thread (sync context).
        """
        collection = f"mem0-{agent_id}"
        url = f"{self._qdrant_url}/collections/{collection}/points/count"
        req = urllib.request.Request(
            url,
            data=_json.dumps({"exact": True}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                data = _json.loads(resp.read())
                return data.get("result", {}).get("count", 0)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return 0  # collection doesn't exist yet
            raise
        except urllib.error.URLError:
            return -1  # network error (connection refused, DNS, timeout)

    def merge_external_statuses(self, statuses: dict[str, dict]) -> None:
        """Merge external status data into existing telemetry for each agent."""
        for agent_id, status in statuses.items():
            entry = self._data.get(agent_id)
            if entry:
                entry.merge_external_status(status)

    def update_qdrant_config(self, qdrant_url: str, mem0_vector_store: str) -> bool:
        """Update Qdrant config if changed. Returns True if config was updated."""
        url = qdrant_url.rstrip("/") if qdrant_url else ""
        if self._qdrant_url == url and self._mem0_vector_store == mem0_vector_store:
            return False
        self._qdrant_url = url
        self._mem0_vector_store = mem0_vector_store
        return True

    def get(self, agent_id: str) -> Optional[AgentTelemetry]:
        """Return cached telemetry for an agent, or None."""
        return self._data.get(agent_id)
