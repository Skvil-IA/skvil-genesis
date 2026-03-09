"""Configuration loader — env vars, profiles, persistent state."""

from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path
from typing import Optional

import yaml
from dotenv import load_dotenv
from filelock import FileLock

from .models import (
    AgentProfile,
    ContainerConfig,
    GitStudyConfig,
    LLMConfig,
    PacingConfig,
    ReflectionConfig,
    RoleConfig,
    SpawnedAgent,
    StudyTopic,
)

log = logging.getLogger(__name__)

# -- Paths ---------------------------------------------------------------------
ROOT_DIR = Path(__file__).resolve().parent.parent
PROFILES_DIR = ROOT_DIR / "profiles"
STATE_FILE = ROOT_DIR / "state" / "agents.json"
STATE_LOCK = STATE_FILE.parent / ".agents.lock"
SETTINGS_FILE = ROOT_DIR / "state" / "settings.json"
SETTINGS_LOCK = STATE_FILE.parent / ".settings.lock"
DOCKER_DIR = ROOT_DIR / "docker"


def _ensure_state_dir() -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)


# -- Environment ---------------------------------------------------------------

class EnvConfig:
    """Resolved environment configuration."""

    def __init__(self) -> None:
        load_dotenv(ROOT_DIR / ".env")
        self.dashboard_password: str = os.getenv("DASHBOARD_PASSWORD", "")
        self.arca_gateway_base_url: str = os.getenv("ARCA_GATEWAY_BASE_URL", "http://host.docker.internal:4000")
        self.arca_gateway_api_key: str = os.getenv("ARCA_GATEWAY_API_KEY", "")
        self.google_credentials: str = os.getenv("GOOGLE_APPLICATION_CREDENTIALS", "")
        self.vertex_project: str = os.getenv("VERTEX_PROJECT", "")
        self.vertex_location: str = os.getenv("VERTEX_LOCATION", "us-central1")
        self.docker_image: str = os.getenv("DOCKER_IMAGE", "openclaw-agent:latest")
        # Anthropic direct API
        self.anthropic_api_key: str = os.getenv("ANTHROPIC_API_KEY", "")
        # OpenAI direct API
        self.openai_api_key: str = os.getenv("OPENAI_API_KEY", "")
        # Z.AI (GLM) direct API
        self.zai_api_key: str = os.getenv("ZAI_API_KEY", "")
        # Hugging Face Inference API
        self.hf_token: str = os.getenv("HF_TOKEN", "")
        # DeepSeek direct API
        self.deepseek_api_key: str = os.getenv("DEEPSEEK_API_KEY", "")
        # Web search (SearXNG)
        self.web_search_enabled: bool = False
        self.searxng_url: str = "http://127.0.0.1:8888"
        # Mem0 memory plugin
        self.mem0_enabled: bool = os.getenv("MEM0_ENABLED", "false").lower() == "true"
        self.mem0_mode: str = os.getenv("MEM0_MODE", "open-source")
        self.mem0_api_key: str = os.getenv("MEM0_API_KEY", "")
        self.mem0_base_url: str = os.getenv("MEM0_BASE_URL", "")
        self.mem0_embedder_model: str = os.getenv("MEM0_EMBEDDER_MODEL", "nomic-embed-text")
        self.mem0_embedding_dims: str = os.getenv("MEM0_EMBEDDING_DIMS", "768")
        self.mem0_llm_model: str = os.getenv("MEM0_LLM_MODEL", "")
        # Separate URL for embeddings (CPU offload) — falls back to mem0_base_url
        self.mem0_embedder_base_url: str = os.getenv("MEM0_EMBEDDER_BASE_URL", "")
        self.mem0_poll_interval: int = int(os.getenv("MEM0_POLL_INTERVAL", "10"))
        self.telemetry_interval: int = int(os.getenv("TELEMETRY_INTERVAL", "3"))
        self.mem0_vector_store: str = os.getenv("MEM0_VECTOR_STORE", "memory")
        # Qdrant (centralized vector store for Mem0)
        self.qdrant_url: str = os.getenv("QDRANT_URL", "")
        # Context7 documentation study
        self.context7_api_key: str = os.getenv("CONTEXT7_API_KEY", "")
        # Warm pool: pre-spawned agents per profile type
        # Format: "harold:2,developer:1"
        self.warm_pool: dict[str, int] = self._parse_warm_pool(os.getenv("WARM_POOL", ""))

        # Overlay with web settings (state/settings.json overrides .env)
        self._apply_web_settings()

    def _apply_web_settings(self) -> None:
        """Override env values with settings from state/settings.json."""
        settings = load_settings()
        if not settings:
            return
        _MAP = {
            "anthropic_api_key": "anthropic_api_key",
            "openai_api_key": "openai_api_key",
            "zai_api_key": "zai_api_key",
            "hf_token": "hf_token",
            "deepseek_api_key": "deepseek_api_key",
            "arca_gateway_base_url": "arca_gateway_base_url",
            "arca_gateway_api_key": "arca_gateway_api_key",
            "mem0_embedder_base_url": "mem0_embedder_base_url",
            "mem0_vector_store": "mem0_vector_store",
            "qdrant_url": "qdrant_url",
            "context7_api_key": "context7_api_key",
            # Vertex AI — overridable without restart
            "vertex_project": "vertex_project",
            "vertex_location": "vertex_location",
            "google_credentials": "google_credentials",
        }
        for key, attr in _MAP.items():
            val = settings.get(key, "").strip()
            if val:
                setattr(self, attr, val)

        # Web search (SearXNG)
        if settings.get("web_search_enabled", "").strip().lower() in ("true", "1"):
            self.web_search_enabled = True
        searxng_url = settings.get("searxng_url", "").strip()
        if searxng_url:
            self.searxng_url = searxng_url

        # Default to qdrant when URL is available (user can override to "memory")
        if self.mem0_vector_store == "memory" and self.qdrant_url:
            self.mem0_vector_store = "qdrant"

        # Warm pool override from web settings
        warm_pool_setting = settings.get("warm_pool", "").strip()
        if warm_pool_setting:
            self.warm_pool = self._parse_warm_pool(warm_pool_setting)

    @staticmethod
    def _parse_warm_pool(raw: str) -> dict[str, int]:
        """Parse WARM_POOL env var: 'harold:2,developer:1' → {'harold': 2, 'developer': 1}."""
        result: dict[str, int] = {}
        for part in raw.split(","):
            part = part.strip()
            if ":" not in part:
                continue
            ptype, count_str = part.split(":", 1)
            ptype = ptype.strip()
            try:
                count = int(count_str.strip())
                if ptype and count > 0:
                    result[ptype] = count
            except ValueError:
                pass
        return result

    def validate(self) -> list[str]:
        """Return list of missing required config items."""
        return []


# -- Profile loader ------------------------------------------------------------

_SAFE_PROFILE_TYPE = re.compile(r"^[a-z0-9_-]{1,64}$")


def _validate_profile_type(profile_type: str) -> None:
    """Raise ValueError if profile_type is not a safe identifier."""
    if not _SAFE_PROFILE_TYPE.match(profile_type):
        raise ValueError(f"Invalid profile type: {profile_type!r}")


def _load_base_profile() -> dict:
    """Load _base.yaml defaults."""
    base_path = PROFILES_DIR / "_base.yaml"
    if base_path.exists():
        with open(base_path) as f:
            return yaml.safe_load(f) or {}
    return {}


def _merge_dicts(base: dict, override: dict) -> dict:
    """Deep merge override into base."""
    result = base.copy()
    for key, value in override.items():
        if key in result and isinstance(result[key], dict) and isinstance(value, dict):
            result[key] = _merge_dicts(result[key], value)
        else:
            result[key] = value
    return result


def _parse_git_study(data) -> GitStudyConfig:
    """Parse git_study section from merged profile YAML."""
    if not isinstance(data, dict):
        return GitStudyConfig()
    raw_repos = data.get("repos", [])
    if isinstance(raw_repos, str):
        raw_repos = [raw_repos]
    elif not isinstance(raw_repos, list):
        raw_repos = [str(raw_repos)] if raw_repos else []
    repos = [str(r) for r in raw_repos]
    try:
        days = int(data.get("days", 2))
    except (ValueError, TypeError):
        days = 2
    try:
        max_diff_lines = int(data.get("max_diff_lines", 200))
    except (ValueError, TypeError):
        max_diff_lines = 200
    return GitStudyConfig(
        enabled=bool(data.get("enabled", False)),
        repos=repos,
        days=days,
        max_diff_lines=max_diff_lines,
        include_diffs=bool(data.get("include_diffs", True)),
    )


def _parse_reflection(data) -> ReflectionConfig:
    """Parse reflection section from merged profile YAML."""
    if not isinstance(data, dict):
        return ReflectionConfig()
    return ReflectionConfig(
        enabled=bool(data.get("enabled", False)),
        model=str(data.get("model", "qwen2.5:7b-instruct")),
        provider=str(data.get("provider", "arca-gateway")),
    )


def load_profile(profile_type: str) -> AgentProfile:
    """Load a profile YAML, merged with _base.yaml defaults."""
    _validate_profile_type(profile_type)
    base = _load_base_profile()
    profile_path = PROFILES_DIR / f"{profile_type}.yaml"
    if not profile_path.exists():
        raise FileNotFoundError(f"Profile not found: {profile_path}")

    with open(profile_path) as f:
        raw = yaml.safe_load(f) or {}

    merged = _merge_dicts(base, raw)

    if "type" not in merged:
        raise ValueError(f"Profile '{profile_type}' is missing required field: 'type'")

    llm_data = merged.get("llm", {})
    role_data = merged.get("role", {})
    container_data = merged.get("container", {})
    pacing_data = merged.get("pacing", {})

    return AgentProfile(
        type=merged["type"],
        display_name_prefix=merged.get("display_name_prefix", merged["type"].capitalize()),
        description=merged.get("description", ""),
        llm=LLMConfig(
            provider=llm_data.get("provider", "arca-gateway"),
            model=llm_data.get("model", ""),
            model_name=llm_data.get("model_name", llm_data.get("model", "")),
            base_url=llm_data.get("base_url"),
            api_key=llm_data.get("api_key"),
            context_window=int(llm_data.get("context_window", 128000)),
            max_tokens=int(llm_data.get("max_tokens", 32000)),
            fallback_models=llm_data.get("fallback_models", []),
            sub_agent_model=llm_data.get("sub_agent_model"),
            sub_agent_provider=llm_data.get("sub_agent_provider"),
        ),
        role=RoleConfig(
            id=role_data.get("id", merged["type"]),
            name=role_data.get("name", merged["type"].capitalize()),
            description=role_data.get("description", ""),
            system_prompt=role_data.get("system_prompt", ""),
            base_instructions=role_data.get("base_instructions", ""),
            permissions=role_data.get("permissions", []),
        ),
        rooms=merged.get("rooms", ["general"]),
        container=ContainerConfig(
            memory_limit=container_data.get("memory_limit", "2g"),
            cpu_limit=container_data.get("cpu_limit", "1.0"),
        ),
        pacing=PacingConfig(
            enabled=bool(pacing_data.get("enabled", True)),
            typing_wpm=int(pacing_data.get("typing_wpm", 45)),
            min_delay_ms=int(pacing_data.get("min_delay_ms", 2000)),
            jitter_pct=int(pacing_data.get("jitter_pct", 25)),
        ),
        workspace_path=merged.get("workspace_path"),
        fixed_id=merged.get("fixed_id"),
        gateway_port=merged.get("gateway_port"),
        seeds=merged.get("seeds", []),
        study_topics=[
            StudyTopic(
                library=t["library"],
                focus=t.get("focus", []),
            )
            for t in merged.get("study_topics", [])
            if isinstance(t, dict) and t.get("library")
        ],
        git_study=_parse_git_study(merged.get("git_study", {})),
        reflection=_parse_reflection(merged.get("reflection", {})),
    )


def list_profiles() -> list[str]:
    """Return available profile type names (without _base)."""
    if not PROFILES_DIR.exists():
        return []
    return sorted(
        p.stem
        for p in PROFILES_DIR.glob("*.yaml")
        if p.stem != "_base"
    )


def load_profile_raw(profile_type: str) -> dict:
    """Load raw YAML data for a profile (without merging _base)."""
    _validate_profile_type(profile_type)
    profile_path = PROFILES_DIR / f"{profile_type}.yaml"
    if not profile_path.exists():
        raise FileNotFoundError(f"Profile not found: {profile_path}")
    with open(profile_path) as f:
        return yaml.safe_load(f) or {}


def save_profile(profile_type: str, data: dict) -> None:
    """Save profile data as YAML to profiles/{type}.yaml."""
    if profile_type == "_base":
        raise ValueError("Cannot overwrite _base profile")
    _validate_profile_type(profile_type)
    PROFILES_DIR.mkdir(parents=True, exist_ok=True)
    profile_path = PROFILES_DIR / f"{profile_type}.yaml"
    data["type"] = profile_type
    with open(profile_path, "w") as f:
        yaml.dump(data, f, default_flow_style=False, sort_keys=False, allow_unicode=True)


def delete_profile(profile_type: str) -> bool:
    """Delete a profile YAML file. Cannot delete _base. Returns True if deleted."""
    if profile_type == "_base":
        raise ValueError("Cannot delete _base profile")
    _validate_profile_type(profile_type)
    profile_path = PROFILES_DIR / f"{profile_type}.yaml"
    if profile_path.exists():
        profile_path.unlink()
        return True
    return False


# -- Persistent state ----------------------------------------------------------

def _read_state_json() -> list:
    """Read and parse state JSON file."""
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except FileNotFoundError:
        return []
    except json.JSONDecodeError as exc:
        backup = STATE_FILE.with_suffix(".json.corrupt")
        log.error("Corrupt state file %s: %s — backing up to %s", STATE_FILE, exc, backup)
        try:
            STATE_FILE.rename(backup)
        except OSError as rename_err:
            log.error("Failed to rename corrupt state file: %s", rename_err)
        return []


def _atomic_write_json(data: list) -> None:
    """Write JSON data to STATE_FILE atomically via temp file + rename."""
    import tempfile
    fd, tmp = tempfile.mkstemp(dir=STATE_FILE.parent, prefix=".agents.tmp.", suffix=".json")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, STATE_FILE)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def load_state() -> list[SpawnedAgent]:
    """Load spawned agents from state file."""
    _ensure_state_dir()
    with FileLock(STATE_LOCK, timeout=10):
        data = _read_state_json()
        return [SpawnedAgent.from_dict(a) for a in data]


def save_state(agents: list[SpawnedAgent]) -> None:
    """Persist spawned agents to state file (atomic write)."""
    _ensure_state_dir()
    with FileLock(STATE_LOCK, timeout=10):
        _atomic_write_json([a.to_dict() for a in agents])


def add_agent_to_state(agent: SpawnedAgent) -> None:
    """Append a new agent to state (atomic read-modify-write)."""
    _ensure_state_dir()
    with FileLock(STATE_LOCK, timeout=10):
        agents = [SpawnedAgent.from_dict(a) for a in _read_state_json()]
        agents.append(agent)
        _atomic_write_json([a.to_dict() for a in agents])


def remove_agent_from_state(agent_id: str) -> Optional[SpawnedAgent]:
    """Remove an agent from state by ID (atomic read-modify-write)."""
    _ensure_state_dir()
    with FileLock(STATE_LOCK, timeout=10):
        agents = [SpawnedAgent.from_dict(a) for a in _read_state_json()]
        removed = None
        remaining = []
        for a in agents:
            if a.agent_id == agent_id:
                removed = a
            else:
                remaining.append(a)
        if removed:
            _atomic_write_json([a.to_dict() for a in remaining])
        return removed


def update_agent_status(agent_id: str, status: str) -> None:
    """Update an agent's status in state (atomic read-modify-write)."""
    _ensure_state_dir()
    with FileLock(STATE_LOCK, timeout=10):
        data = _read_state_json()
        if not data:
            return
        agents = [SpawnedAgent.from_dict(a) for a in data]
        for a in agents:
            if a.agent_id == agent_id:
                a.status = status
                break
        _atomic_write_json([a.to_dict() for a in agents])


def claim_pool_agent(profile_type: str) -> Optional[SpawnedAgent]:
    """Atomically claim a pre-warmed pool agent (read-modify-write under lock).

    Holds the state lock for the entire read→modify→write cycle to prevent
    two concurrent requests from claiming the same pool agent.
    Returns the claimed agent (with pool_slot cleared), or None if unavailable.
    """
    _ensure_state_dir()
    with FileLock(STATE_LOCK, timeout=10):
        data = _read_state_json()
        agents = [SpawnedAgent.from_dict(a) for a in data]
        for agent in agents:
            if agent.pool_slot == profile_type and agent.status == "running":
                agent.pool_slot = None
                _atomic_write_json([a.to_dict() for a in agents])
                return agent
    return None


# -- Web settings --------------------------------------------------------------

def load_settings() -> dict:
    """Load web dashboard settings from state/settings.json."""
    try:
        with open(SETTINGS_FILE) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}
    except json.JSONDecodeError as exc:
        log.error("Corrupt settings.json (returning defaults): %s", exc)
        return {}


def save_settings(settings: dict) -> None:
    """Save web dashboard settings to state/settings.json (atomic, locked)."""
    _ensure_state_dir()
    with FileLock(SETTINGS_LOCK, timeout=10):
        tmp = SETTINGS_FILE.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(settings, f, indent=2)
        os.replace(tmp, SETTINGS_FILE)
