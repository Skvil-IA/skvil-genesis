"""Orchestration: spawn Docker container -> persist state."""

from __future__ import annotations

import json
import logging
import os
import secrets
import socket
import time
import uuid
from pathlib import Path
from typing import Optional

from .config import (
    ROOT_DIR,
    EnvConfig,
    add_agent_to_state,
    load_profile,
    load_state,
    remove_agent_from_state,
    update_agent_status,
)
from .docker_manager import DockerManager
from .models import AgentProfile, SpawnedAgent

log = logging.getLogger(__name__)

# API key env vars extracted to a secrets file on spawn to avoid
# exposing credentials via `docker inspect`.
_SECRET_ENV_KEYS: frozenset[str] = frozenset({
    "LLM_API_KEY",
    "ANTHROPIC_API_KEY",
    "OPENAI_API_KEY",
    "ZAI_API_KEY",
    "HF_TOKEN",
    "DEEPSEEK_API_KEY",
    "MEM0_API_KEY",
    "CONTEXT7_API_KEY",
    "REFLECTION_LLM_API_KEY",
    "ARCA_GATEWAY_API_KEY",  # explicit — protects future direct injection
})

_SECRETS_DIR: Path = ROOT_DIR / "state" / "secrets"


_AUTO_PORT_RANGE = range(19000, 20000)


def _short_id() -> str:
    return uuid.uuid4().hex[:8]


def _generate_ws_token() -> str:
    """Generate a cryptographically secure ws_token."""
    return "sk-" + secrets.token_urlsafe(18)


def _find_free_gateway_port() -> int:
    """Find the first free TCP port in the auto-assignment range.

    Skips ports already claimed by agents in state, then verifies the
    candidate is not bound by any other process on the host.
    """
    from .config import load_state
    used = {a.gateway_port for a in load_state() if a.gateway_port}
    for port in _AUTO_PORT_RANGE:
        if port in used:
            continue
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if s.connect_ex(("localhost", port)) != 0:
                return port
    raise RuntimeError(f"No free gateway port available in range {_AUTO_PORT_RANGE.start}-{_AUTO_PORT_RANGE.stop - 1}")


class AgentSpawner:
    """Full spawn/destroy lifecycle for OpenClaw agents."""

    def __init__(
        self,
        env: EnvConfig,
        docker_mgr: DockerManager,
    ) -> None:
        self.env = env
        self.docker = docker_mgr

    def claim_from_pool(self, profile_type: str) -> Optional[SpawnedAgent]:
        """Claim a pre-warmed agent from the pool, if available.

        Delegates to claim_pool_agent() which holds the state lock for the
        full read→modify→write cycle to prevent concurrent double-claims.
        Returns None if no running pool agent exists for this profile type.
        """
        from .config import claim_pool_agent
        agent = claim_pool_agent(profile_type)
        if agent:
            log.info("Pool claim: %s claimed from pool (type=%s)", agent.agent_id, profile_type)
        return agent

    async def spawn(
        self,
        profile_type: str,
        name: Optional[str] = None,
        llm_override: Optional[dict] = None,
        ttl_minutes: Optional[int] = None,
        pool_slot: Optional[str] = None,
        extra_env: Optional[dict[str, str]] = None,
    ) -> SpawnedAgent:
        """Full spawn flow:
        1. Load profile
        2. Generate local ws_token
        3. Spawn Docker container
        4. Persist to state
        """
        profile = load_profile(profile_type)
        short = _short_id()

        # Fixed ID agents use deterministic IDs and names
        if profile.fixed_id:
            agent_id = profile.fixed_id
            container_name = profile.fixed_id
            agent_name = name or profile.display_name_prefix
            # Duplicate protection: query Docker directly — avoids any FileLock
            # contention before the container is created. load_state() acquires
            # STATE_LOCK, which can time out if background tasks hold it briefly
            # when the spawn starts. Docker is the source of truth for "running".
            existing = self.docker.get_container(container_name)
            if existing is not None:
                existing.reload()
                if existing.status == "running":
                    raise ValueError(f"Agent {agent_id} is already running. Stop or destroy it first to re-spawn.")
        else:
            agent_id = f"arca-{profile.type[:3]}-{short}"
            container_name = f"arca-{profile.type}-{short}"
            agent_name = name or f"{profile.display_name_prefix}-{short}"

        log.info("Spawning agent: %s (%s)", agent_name, agent_id)

        ws_token = _generate_ws_token()

        # Spawn Docker container
        container_created = False
        try:
            # Clean up orphan container: exists in Docker but not in state (failed previous spawn)
            orphan = self.docker.get_container(container_name)
            if orphan is not None:
                log.warning("Orphan container found: %s — removing before re-spawn", container_name)
                self.docker.remove_container(container_name, force=True)

            # Resolve gateway port: use profile's fixed port or auto-assign a free one
            effective_gateway_port = profile.gateway_port or _find_free_gateway_port()

            # Check port availability before attempting container creation
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as _s:
                _s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                if _s.connect_ex(("localhost", effective_gateway_port)) == 0:
                    raise ValueError(
                        f"Port {effective_gateway_port} is already in use. "
                        "Stop the conflicting container before spawning."
                    )

            env_vars = self._build_env_vars(profile, agent_id, agent_name, ws_token, llm_override)
            env_vars["GATEWAY_BIND"] = "lan"
            if extra_env:
                env_vars.update(extra_env)
            volumes = self._build_volumes(profile, agent_id, llm_override)

            # Move API keys to a secrets file to hide them from `docker inspect`
            env_vars, secrets_path = self._write_secrets_file(agent_id, env_vars)
            if secrets_path:
                volumes[secrets_path] = {"bind": "/run/secrets/factory-keys.json", "mode": "ro"}

            ports = {"18789/tcp": effective_gateway_port}
            container = self.docker.spawn_container(
                container_name=container_name,
                env_vars=env_vars,
                memory_limit=profile.container.memory_limit,
                cpu_limit=profile.container.cpu_limit,
                volumes=volumes,
                ports=ports,
            )
            container_created = True
            log.info("Container spawned: %s (%s)", container_name, container.short_id)

            # Persist state
            llm_cfg = llm_override or {}
            agent = SpawnedAgent(
                agent_id=agent_id,
                agent_name=agent_name,
                profile_type=profile.type,
                role_id=profile.role.id,
                ws_token=ws_token,
                container_id=container.short_id,
                container_name=container_name,
                rooms=profile.rooms,
                status="running",
                llm_provider=llm_cfg.get("provider", profile.llm.provider),
                llm_model=llm_cfg.get("model", profile.llm.model),
                gateway_port=effective_gateway_port,
                spawned_at=time.time(),
                ttl_minutes=ttl_minutes,
                pool_slot=pool_slot,
            )
            add_agent_to_state(agent)
            log.info("Agent spawned successfully: %s", agent_id)
            return agent

        except BaseException:
            log.warning("Spawn failed for %s, rolling back...", agent_id)
            # Rollback: always attempt to remove the container — it may have been partially
            # created even if container_created is False (e.g. failed on .start())
            try:
                removed = self.docker.remove_container(container_name, force=True)
                if removed:
                    log.warning("Rollback: removed container %s", container_name)
            except Exception as cleanup_err:
                log.warning("Rollback: failed to remove container %s: %s", container_name, cleanup_err)
            # Rollback: remove named volume only if it was fully created
            if container_created and not profile.workspace_path:
                try:
                    self.docker.client.volumes.get(f"arca-data-{agent_id}").remove(force=True)
                    log.warning("Rollback: removed volume arca-data-%s", agent_id)
                except Exception as cleanup_err:
                    if "not found" not in str(cleanup_err).lower():
                        log.warning("Rollback: failed to remove volume arca-data-%s: %s", agent_id, cleanup_err)
            # Rollback: remove secrets file — it was written before container creation
            # and would be orphaned since the agent is never saved to state
            try:
                secrets_file = _SECRETS_DIR / f"{agent_id}.json"
                if secrets_file.exists():
                    secrets_file.unlink()
                    log.warning("Rollback: removed secrets file for %s", agent_id)
            except Exception as cleanup_err:
                log.warning("Rollback: failed to remove secrets file for %s: %s", agent_id, cleanup_err)
            raise

    async def destroy(self, agent_id: str) -> bool:
        """Destroy an agent: stop+remove container, remove from state."""
        agents = load_state()
        agent = None
        for a in agents:
            if a.agent_id == agent_id:
                agent = a
                break
        if not agent:
            log.warning("Agent not found in state: %s", agent_id)
            return False

        # Remove Docker container
        try:
            self.docker.remove_container(agent.container_name, force=True)
            log.info("Container removed: %s", agent.container_name)
        except Exception as err:
            log.warning("Failed to remove container %s: %s", agent.container_name, err)

        # Remove secrets file
        secrets_file = _SECRETS_DIR / f"{agent_id}.json"
        if secrets_file.exists():
            secrets_file.unlink()
            log.debug("Secrets file removed for %s", agent_id)

        # Remove from state
        remove_agent_from_state(agent_id)
        return True

    def start(self, agent_id: str) -> bool:
        """Start a stopped container."""
        for a in load_state():
            if a.agent_id == agent_id:
                started = self.docker.start_container(a.container_name)
                if started:
                    update_agent_status(agent_id, "running")
                return started
        return False

    def stop(self, agent_id: str) -> bool:
        """Stop container without deleting from state."""
        stopped = False
        for a in load_state():
            if a.agent_id == agent_id:
                stopped = self.docker.stop_container(a.container_name)
                if stopped:
                    update_agent_status(agent_id, "stopped")
                break
        return stopped

    def get_logs(self, agent_id: str, tail: int = 100) -> Optional[str]:
        """Get container logs for an agent."""
        for a in load_state():
            if a.agent_id == agent_id:
                return self.docker.get_logs(a.container_name, tail=tail)
        return None

    @staticmethod
    def _container_url(url: str) -> str:
        """Translate localhost URLs for Docker containers."""
        import re
        return re.sub(r'^(https?://)(?:127\.0\.0\.1|localhost)', r'\1host.docker.internal', url)

    def _build_env_vars(
        self,
        profile: AgentProfile,
        agent_id: str,
        agent_name: str,
        ws_token: str,
        llm_override: Optional[dict] = None,
    ) -> dict[str, str]:
        """Build environment variables dict for the container."""
        llm = llm_override or {}
        provider = llm.get("provider", profile.llm.provider)
        model = llm.get("model", profile.llm.model)

        # Resolve base_url and api_key per provider.
        _PROVIDER_DEFAULTS = {
            "openai": ("https://api.openai.com/v1", self.env.openai_api_key),
            "anthropic": ("https://api.anthropic.com", self.env.anthropic_api_key),
            "zai": ("https://api.z.ai/api/paas/v4", self.env.zai_api_key),
            "huggingface": ("https://router.huggingface.co", self.env.hf_token),
            "deepseek": ("https://api.deepseek.com", self.env.deepseek_api_key),
        }
        default_url, default_key = _PROVIDER_DEFAULTS.get(
            provider, (self.env.arca_gateway_base_url, self.env.arca_gateway_api_key)
        )
        base_url = llm.get("base_url") or profile.llm.base_url or default_url
        api_key = llm.get("api_key") or profile.llm.api_key or default_key

        env = {
            "AGENT_ID": agent_id,
            "AGENT_NAME": agent_name,
            "WS_TOKEN": ws_token,
            "LLM_PROVIDER": provider,
            "LLM_MODEL": model,
            "LLM_BASE_URL": base_url,
            "LLM_API_KEY": api_key,
            "SYSTEM_PROMPT": (
                profile.role.base_instructions + "\n\n" + profile.role.system_prompt
                if profile.role.base_instructions
                else profile.role.system_prompt
            ),
            "LLM_CONTEXT_WINDOW": str(profile.llm.context_window),
            "LLM_MAX_TOKENS": str(profile.llm.max_tokens),
        }

        # Fallback models + sub-agent config
        if profile.llm.fallback_models:
            env["LLM_FALLBACK_MODELS"] = json.dumps(profile.llm.fallback_models)
        if profile.llm.sub_agent_model:
            env["LLM_SUB_AGENT_MODEL"] = profile.llm.sub_agent_model
        if profile.llm.sub_agent_provider:
            env["LLM_SUB_AGENT_PROVIDER"] = profile.llm.sub_agent_provider

        # Context management
        env["COMPACTION_ENABLED"] = "true"
        env["COMPACTION_MEMORY_FLUSH"] = "true"
        env["TOOLS_PROFILE"] = "full"

        # Provider API keys — inject for primary provider AND any fallbacks
        _fallbacks = profile.llm.fallback_models or []
        _all_providers = {provider}
        for f in _fallbacks:
            if "/" in f:
                _all_providers.add(f.split("/", 1)[0])
        if profile.llm.sub_agent_provider:
            _all_providers.add(profile.llm.sub_agent_provider)

        if "anthropic" in _all_providers and self.env.anthropic_api_key:
            env["ANTHROPIC_API_KEY"] = self.env.anthropic_api_key

        if "openai" in _all_providers and self.env.openai_api_key:
            env["OPENAI_API_KEY"] = self.env.openai_api_key

        if "zai" in _all_providers and self.env.zai_api_key:
            env["ZAI_API_KEY"] = self.env.zai_api_key

        if "huggingface" in _all_providers and self.env.hf_token:
            env["HF_TOKEN"] = self.env.hf_token

        if "deepseek" in _all_providers and self.env.deepseek_api_key:
            env["DEEPSEEK_API_KEY"] = self.env.deepseek_api_key

        # Vertex AI / Google credentials
        _needs_vertex = "vertex" in _all_providers
        if _needs_vertex and self.env.vertex_project:
            env["VERTEX_PROJECT"] = self.env.vertex_project
            env["VERTEX_LOCATION"] = self.env.vertex_location
            env["GOOGLE_CLOUD_PROJECT"] = self.env.vertex_project
            env["GOOGLE_CLOUD_LOCATION"] = self.env.vertex_location
            if self.env.google_credentials:
                env["GOOGLE_APPLICATION_CREDENTIALS"] = "/app/auth/google-creds.json"
        # Humanized response pacing
        if profile.pacing.enabled:
            env["PACING_ENABLED"] = "true"
            env["PACING_TYPING_WPM"] = str(profile.pacing.typing_wpm)
            env["PACING_MIN_DELAY_MS"] = str(profile.pacing.min_delay_ms)
            env["PACING_JITTER_PCT"] = str(profile.pacing.jitter_pct)

        # Web search (SearXNG)
        if self.env.web_search_enabled:
            env["WEB_SEARCH_ENABLED"] = "true"
            env["SEARXNG_URL"] = self._container_url(self.env.searxng_url)

        # Mem0 memory plugin
        if self.env.mem0_enabled:
            env["MEM0_ENABLED"] = "true"
            env["MEM0_MODE"] = self.env.mem0_mode
            env["MEM0_API_KEY"] = self.env.mem0_api_key
            env["MEM0_BASE_URL"] = self.env.mem0_base_url
            env["MEM0_EMBEDDER_MODEL"] = self.env.mem0_embedder_model
            env["MEM0_EMBEDDING_DIMS"] = self.env.mem0_embedding_dims
            env["MEM0_LLM_MODEL"] = self.env.mem0_llm_model or "qwen2.5:7b-instruct"
            if self.env.mem0_embedder_base_url:
                env["MEM0_EMBEDDER_BASE_URL"] = self.env.mem0_embedder_base_url
            # Qdrant centralized vector store
            env["MEM0_VECTOR_STORE"] = self.env.mem0_vector_store
            if self.env.qdrant_url:
                env["QDRANT_URL"] = self._container_url(self.env.qdrant_url)

        # Memory seeds (pre-loaded knowledge for Mem0)
        if profile.seeds:
            env["MEMORY_SEEDS"] = json.dumps(profile.seeds)

        # Context7 study topics (documentation ingestion on first boot)
        if profile.study_topics:
            env["STUDY_TOPICS"] = json.dumps([
                {"library": t.library, "focus": t.focus}
                for t in profile.study_topics
            ])
        if self.env.context7_api_key:
            env["CONTEXT7_API_KEY"] = self.env.context7_api_key

        # Git study (commit history ingestion on first boot)
        if profile.git_study and profile.git_study.enabled and profile.git_study.repos:
            env["GIT_STUDY"] = json.dumps({
                "enabled": True,
                "repos": profile.git_study.repos,
                "days": profile.git_study.days,
                "max_diff_lines": profile.git_study.max_diff_lines,
                "include_diffs": profile.git_study.include_diffs,
            })

        # Post-task reflection (retrospective learning)
        if profile.reflection.enabled:
            env["REFLECTION_ENABLED"] = "true"
            env["REFLECTION_LLM_MODEL"] = profile.reflection.model
            env["REFLECTION_LLM_BASE_URL"] = self._container_url(
                self.env.arca_gateway_base_url
            )
            env["REFLECTION_LLM_API_KEY"] = self.env.arca_gateway_api_key or ""

        return env

    def _write_secrets_file(
        self, agent_id: str, env_vars: dict[str, str]
    ) -> tuple[dict[str, str], Optional[str]]:
        """Extract sensitive env vars to a JSON file mounted into the container.

        Keys in _SECRET_ENV_KEYS are removed from the env dict and written to
        state/secrets/{agent_id}.json (chmod 0o600). The container mounts this
        file at /run/secrets/factory-keys.json, so they never appear in
        `docker inspect`.

        Returns (cleaned_env, secrets_file_path) — path is None if no secrets.
        """
        secrets = {k: v for k, v in env_vars.items() if k in _SECRET_ENV_KEYS and v}
        if not secrets:
            return env_vars, None

        clean_env = {k: v for k, v in env_vars.items() if k not in _SECRET_ENV_KEYS}
        _SECRETS_DIR.mkdir(parents=True, exist_ok=True)
        # H1: restrict directory listing to owner only
        _SECRETS_DIR.chmod(0o700)
        secrets_file = _SECRETS_DIR / f"{agent_id}.json"
        # C2: atomic creation with correct permissions — avoids TOCTTOU window
        # between write_text() and chmod() where a concurrent process could read it
        fd = os.open(str(secrets_file), os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
        try:
            os.write(fd, json.dumps(secrets).encode())
        finally:
            os.close(fd)
        log.debug("Secrets file written for %s (%d keys)", agent_id, len(secrets))
        return clean_env, str(secrets_file)

    def _build_volumes(
        self,
        profile: AgentProfile,
        agent_id: str,
        llm_override: Optional[dict] = None,
    ) -> dict:
        """Build Docker volume mounts for the container."""
        volumes = {}
        llm = llm_override or {}
        provider = llm.get("provider", profile.llm.provider)

        # Bind mount host workspace if configured, otherwise use named Docker volume
        if profile.workspace_path:
            volumes[profile.workspace_path] = {
                "bind": "/app/data",
                "mode": "rw",
            }
        else:
            volumes[f"arca-data-{agent_id}"] = {
                "bind": "/app/data",
                "mode": "rw",
            }

        # Mount Google credentials for Vertex AI
        if provider == "vertex" and self.env.google_credentials:
            volumes[self.env.google_credentials] = {
                "bind": "/app/auth/google-creds.json",
                "mode": "ro",
            }

        return volumes

    def reconcile(self) -> dict:
        """Reconcile state file with actual Docker container statuses."""
        agents = load_state()
        updated = []
        lost = []

        for agent in agents:
            docker_status = self.docker.get_container_status(agent.container_name)

            if docker_status is None:
                if agent.status != "lost":
                    updated.append({
                        "agent_id": agent.agent_id,
                        "old_status": agent.status,
                        "new_status": "lost",
                    })
                    update_agent_status(agent.agent_id, "lost")
                lost.append(agent.agent_id)
            elif docker_status != agent.status:
                updated.append({
                    "agent_id": agent.agent_id,
                    "old_status": agent.status,
                    "new_status": docker_status,
                })
                update_agent_status(agent.agent_id, docker_status)

        log.info("Reconciliation complete: %d updated, %d lost", len(updated), len(lost))
        return {"updated": updated, "lost": lost}
