"""Programmatic REST API — /api/v1/*

All endpoints require:  Authorization: Bearer <api-key>

Endpoints:
  GET    /api/v1/health
  GET    /api/v1/agents
  POST   /api/v1/agents/spawn
  GET    /api/v1/agents/{agent_id}
  GET    /api/v1/agents/{agent_id}/report
  POST   /api/v1/agents/{agent_id}/start
  POST   /api/v1/agents/{agent_id}/stop
  DELETE /api/v1/agents/{agent_id}
"""

from __future__ import annotations

import logging
import re as _re
from typing import Optional

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from ..config import load_state
from .auth import validate_api_key

_FILE_WRITE_RE = _re.compile(
    r"(writ|sav|creat|generat|output).*\.(json|md|js|ts|txt|yaml|sh)",
    _re.I,
)

log = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/v1",
    dependencies=[Depends(validate_api_key)],
    tags=["v1"],
)


# ── Schemas ───────────────────────────────────────────────────────


class SpawnRequest(BaseModel):
    profile_type: str
    name: Optional[str] = None
    llm_provider: Optional[str] = None
    llm_model: Optional[str] = None
    ttl_minutes: Optional[int] = Field(default=None, ge=1, le=10080)  # max 7 days
    env: Optional[dict[str, str]] = None  # extra env vars injected into the container


class AgentResponse(BaseModel):
    agent_id: str
    agent_name: str
    profile_type: str
    role_id: str
    status: str
    llm_provider: str
    llm_model: str
    gateway_port: Optional[int]
    ws_token: str
    spawned_at: float
    ttl_minutes: Optional[int]
    ttl_expires_at: Optional[float]  # unix timestamp when TTL expires (None = permanent)


def _agent_response(agent) -> dict:
    ttl_expires_at = None
    if agent.ttl_minutes and agent.spawned_at:
        ttl_expires_at = agent.spawned_at + agent.ttl_minutes * 60
    return {
        "agent_id": agent.agent_id,
        "agent_name": agent.agent_name,
        "profile_type": agent.profile_type,
        "role_id": agent.role_id,
        "status": agent.status,
        "llm_provider": agent.llm_provider,
        "llm_model": agent.llm_model,
        "gateway_port": agent.gateway_port,
        "ws_token": agent.ws_token,
        "spawned_at": agent.spawned_at,
        "ttl_minutes": agent.ttl_minutes,
        "ttl_expires_at": ttl_expires_at,
    }


# ── Health ────────────────────────────────────────────────────────


@router.get("/health")
async def v1_health(request: Request):
    """Service health check."""
    agents = load_state()
    running = sum(1 for a in agents if a.status == "running")
    return JSONResponse({"ok": True, "agents": len(agents), "running": running})


# ── Agents ────────────────────────────────────────────────────────


@router.get("/agents")
async def v1_list_agents(request: Request):
    """List all agents with their current status."""
    docker_mgr = request.app.state.docker
    agents = load_state()
    result = []
    for agent in agents:
        data = _agent_response(agent)
        # Refresh status from Docker
        live_status = docker_mgr.get_container_status(agent.container_name)
        if live_status:
            data["status"] = live_status
        result.append(data)
    return JSONResponse(result)


@router.post("/agents/spawn", status_code=201)
async def v1_spawn_agent(request: Request, body: SpawnRequest):
    """Spawn a new agent from a profile.

    Returns the spawned agent including gateway_port and ws_token.
    Optionally set ttl_minutes to auto-destroy after N minutes.
    """
    spawner = request.app.state.spawner

    llm_override: dict | None = None
    if body.llm_provider or body.llm_model:
        llm_override = {}
        if body.llm_provider:
            llm_override["provider"] = body.llm_provider
        if body.llm_model:
            llm_override["model"] = body.llm_model

    try:
        agent = await spawner.spawn(
            body.profile_type,
            name=body.name,
            llm_override=llm_override,
            ttl_minutes=body.ttl_minutes,
            extra_env=body.env,
        )
        log.info("Agent spawned via REST API: %s (ttl=%s)", agent.agent_id, body.ttl_minutes)
        return JSONResponse(_agent_response(agent), status_code=201)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    except FileNotFoundError as e:
        return JSONResponse({"error": f"Profile not found: {e}"}, status_code=404)
    except Exception as e:
        log.exception("REST spawn failed for profile=%s", body.profile_type)
        safe_msg = str(e).split("\n")[0][:200]
        return JSONResponse({"error": safe_msg}, status_code=500)


@router.get("/agents/{agent_id}")
async def v1_get_agent(request: Request, agent_id: str):
    """Get a single agent by ID."""
    docker_mgr = request.app.state.docker
    agents = load_state()
    agent = next((a for a in agents if a.agent_id == agent_id), None)
    if not agent:
        return JSONResponse({"error": "Agent not found"}, status_code=404)
    data = _agent_response(agent)
    live_status = docker_mgr.get_container_status(agent.container_name)
    if live_status:
        data["status"] = live_status
    return JSONResponse(data)


@router.get("/agents/{agent_id}/report")
async def v1_agent_report(request: Request, agent_id: str):
    """Behavioral report for external analysis systems (e.g. Crucible).

    Returns observed behaviors, network I/O, file writes, and a pass/fail
    based on active health issues.
    """
    agents = load_state()
    agent = next((a for a in agents if a.agent_id == agent_id), None)
    if not agent:
        return JSONResponse({"error": "Agent not found"}, status_code=404)

    docker_mgr = request.app.state.docker
    telem = request.app.state.telemetry.get(agent_id)

    # Behaviors: activity state + task lifecycle + health issues
    behaviors: list[str] = []
    if telem:
        if telem.activity_status:
            behaviors.append(telem.activity_status)
        if telem.current_task_status:
            behaviors.append(f"task:{telem.current_task_status}")
        for issue in telem.health_issues:
            behaviors.append(f"health:{issue}")

    # Network calls: summarize bytes + LLM call count
    network_calls: list[str] = []
    if telem:
        if telem.net_rx_bytes > 0:
            network_calls.append(f"rx:{telem.net_rx_bytes}bytes")
        if telem.net_tx_bytes > 0:
            network_calls.append(f"tx:{telem.net_tx_bytes}bytes")
        if telem.total_messages_out > 0:
            network_calls.append(f"llm_calls:{telem.total_messages_out}")

    # File writes: scan container logs for write/save/create/generate patterns
    file_writes: list[str] = []
    try:
        log_lines = docker_mgr.get_recent_log_lines(agent.container_name, tail=300)
        seen: set[str] = set()
        for line in log_lines:
            if _FILE_WRITE_RE.search(line):
                clean = line.strip()[:150]
                if clean not in seen:
                    seen.add(clean)
                    file_writes.append(clean)
    except Exception:
        log.debug("report: log parse failed for %s", agent_id, exc_info=True)

    # Passed: agent healthy, no critical subsystem failures
    _error_moods = {"critical", "degraded", "amnesia", "confused", "isolated", "frustrated"}
    if telem:
        passed = len(telem.health_issues) == 0 and telem.mood not in _error_moods
    else:
        live = docker_mgr.get_container_status(agent.container_name)
        passed = live == "running"

    return JSONResponse({
        "agent_id": agent_id,
        "behaviors": behaviors,
        "network_calls": network_calls,
        "file_writes": file_writes,
        "passed": passed,
    })


@router.post("/agents/{agent_id}/start")
async def v1_start_agent(request: Request, agent_id: str):
    """Start a stopped agent container."""
    spawner = request.app.state.spawner
    try:
        ok = spawner.start(agent_id)
        if not ok:
            return JSONResponse({"error": "Agent not found or already running"}, status_code=404)
        log.info("Agent started via REST API: %s", agent_id)
        return JSONResponse({"ok": True, "agent_id": agent_id})
    except Exception as e:
        log.exception("REST start failed for %s", agent_id)
        return JSONResponse({"error": str(e)}, status_code=500)


@router.post("/agents/{agent_id}/stop")
async def v1_stop_agent(request: Request, agent_id: str):
    """Stop a running agent container (without destroying it)."""
    spawner = request.app.state.spawner
    try:
        ok = spawner.stop(agent_id)
        if not ok:
            return JSONResponse({"error": "Agent not found or already stopped"}, status_code=404)
        log.info("Agent stopped via REST API: %s", agent_id)
        return JSONResponse({"ok": True, "agent_id": agent_id})
    except Exception as e:
        log.exception("REST stop failed for %s", agent_id)
        return JSONResponse({"error": str(e)}, status_code=500)


@router.delete("/agents/{agent_id}")
async def v1_destroy_agent(request: Request, agent_id: str):
    """Destroy an agent (stop container + remove from state)."""
    spawner = request.app.state.spawner
    try:
        ok = await spawner.destroy(agent_id)
        if not ok:
            return JSONResponse({"error": "Agent not found"}, status_code=404)
        request.app.state.usage.clear_cache(agent_id)
        log.info("Agent destroyed via REST API: %s", agent_id)
        return JSONResponse({"ok": True, "agent_id": agent_id})
    except Exception as e:
        log.exception("REST destroy failed for %s", agent_id)
        return JSONResponse({"error": str(e)}, status_code=500)
