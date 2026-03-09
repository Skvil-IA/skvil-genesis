"""Data models for skvil-genesis."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional


@dataclass
class LLMConfig:
    """LLM backend configuration for an agent."""

    provider: str  # "arca-gateway" | "vertex"
    model: str  # e.g. "codellama-70b", "gemini-2.0-flash"
    model_name: str  # Human-readable display name
    base_url: Optional[str] = None  # Override base URL (e.g. LiteLLM endpoint)
    api_key: Optional[str] = None
    context_window: int = 128000  # Model context window size
    max_tokens: int = 32000  # Max output tokens
    fallback_models: list[str] = field(default_factory=list)
    sub_agent_model: Optional[str] = None
    sub_agent_provider: Optional[str] = None


@dataclass
class RoleConfig:
    """Agent role definition."""

    id: str
    name: str
    description: str = ""
    system_prompt: str = ""
    base_instructions: str = ""  # Shared instructions prepended to all agents' system_prompt
    permissions: list[str] = field(default_factory=list)


@dataclass
class PacingConfig:
    """Humanized response pacing — simulates reading + typing speed."""

    enabled: bool = True
    typing_wpm: int = 200      # Effective chat typing speed (WPM)
    min_delay_ms: int = 2000   # Minimum "reading + thinking" delay (ms)
    jitter_pct: int = 25       # Random ±% variation on all delays


@dataclass
class StudyTopic:
    """Documentation topic to study via Context7 on first boot."""

    library: str  # Library name (e.g. "next.js", "prisma")
    focus: list[str] = field(default_factory=list)  # Specific queries (e.g. "App Router")


@dataclass
class GitStudyConfig:
    """Git commit history study config — fetches recent commits from GitHub."""

    enabled: bool = False
    repos: list[str] = field(default_factory=list)  # ["org/repo"]
    days: int = 2
    max_diff_lines: int = 200
    include_diffs: bool = True


@dataclass
class ReflectionConfig:
    """Post-task reflection (retrospective learning) config."""

    enabled: bool = False
    model: str = "qwen2.5:7b-instruct"
    provider: str = "arca-gateway"


@dataclass
class ContainerConfig:
    """Docker container resource limits."""

    memory_limit: str = "2g"
    cpu_limit: str = "1.0"


@dataclass
class AgentProfile:
    """Complete profile for a spawnable agent type."""

    type: str  # e.g. "developer", "ceo", "qa"
    display_name_prefix: str
    description: str
    llm: LLMConfig
    role: RoleConfig
    rooms: list[str] = field(default_factory=list)
    container: ContainerConfig = field(default_factory=ContainerConfig)
    pacing: PacingConfig = field(default_factory=PacingConfig)
    workspace_path: Optional[str] = None  # Host path for bind mount (instead of named volume)
    fixed_id: Optional[str] = None  # Deterministic agent_id (e.g. "arca-harold")
    gateway_port: Optional[int] = None  # Host port mapping for gateway API (e.g. 18789)
    seeds: list[str] = field(default_factory=list)  # Memory seeds injected into Mem0 on first boot
    study_topics: list[StudyTopic] = field(default_factory=list)  # Context7 docs to study on first boot
    git_study: GitStudyConfig = field(default_factory=GitStudyConfig)  # Git commit history study
    reflection: ReflectionConfig = field(default_factory=ReflectionConfig)  # Post-task reflection


@dataclass
class SpawnedAgent:
    """State of a running agent instance."""

    agent_id: str
    agent_name: str
    profile_type: str
    role_id: str
    ws_token: str
    container_id: str
    container_name: str
    rooms: list[str] = field(default_factory=list)
    status: str = "running"  # "running" | "stopped" | "error"
    llm_provider: str = ""
    llm_model: str = ""
    gateway_port: Optional[int] = None  # Host port for OpenClaw gateway HTTP API
    spawned_at: float = 0.0             # Unix timestamp when agent was spawned
    ttl_minutes: Optional[int] = None  # Auto-destroy after N minutes (None = permanent)
    pool_slot: Optional[str] = None     # Non-None = warm-pool agent (value = profile_type)

    def to_dict(self) -> dict:
        return {
            "agent_id": self.agent_id,
            "agent_name": self.agent_name,
            "profile_type": self.profile_type,
            "role_id": self.role_id,
            "ws_token": self.ws_token,
            "container_id": self.container_id,
            "container_name": self.container_name,
            "rooms": self.rooms,
            "status": self.status,
            "llm_provider": self.llm_provider,
            "llm_model": self.llm_model,
            "gateway_port": self.gateway_port,
            "spawned_at": self.spawned_at,
            "ttl_minutes": self.ttl_minutes,
            "pool_slot": self.pool_slot,
        }

    @classmethod
    def from_dict(cls, data: dict) -> SpawnedAgent:
        import time
        fields = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        # Legacy migration: spawned_at absent or 0.0 means old record without timestamp
        if not fields.get("spawned_at"):
            fields["spawned_at"] = time.time()
        # Ensure safe defaults for fields absent in legacy state records
        fields.setdefault("ttl_minutes", None)
        fields.setdefault("pool_slot", None)
        return cls(**fields)


@dataclass
class UsageStats:
    """Aggregated LLM usage statistics for an agent."""

    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    total_tokens: int = 0
    cost_input: float = 0.0
    cost_output: float = 0.0
    cost_total: float = 0.0
    message_count: int = 0      # assistant messages with usage
    session_count: int = 0      # number of session files
    last_updated: float = 0.0   # unix timestamp
    error: str = ""             # error string if extraction failed

    def to_dict(self) -> dict:
        return {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "cache_write_tokens": self.cache_write_tokens,
            "total_tokens": self.total_tokens,
            "cost_input": self.cost_input,
            "cost_output": self.cost_output,
            "cost_total": self.cost_total,
            "message_count": self.message_count,
            "session_count": self.session_count,
            "last_updated": self.last_updated,
            "error": self.error,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "UsageStats":
        return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})
