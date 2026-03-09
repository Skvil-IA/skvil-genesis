"""HTML page routes for the skvil-genesis web dashboard."""

from __future__ import annotations

import hmac
import logging
import re
import time

import httpx
from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from ..config import list_profiles, load_profile, load_settings, load_state, _load_base_profile, DOCKER_DIR
from ..models import UsageStats

log = logging.getLogger(__name__)

router = APIRouter()


# ── OpenClaw version check (cached) ─────────────────────────────
_version_cache: dict = {}  # {"latest": str, "ts": float}
_CACHE_TTL = 3600  # 1 hour


def _parse_dockerfile_version() -> str:
    """Extract pinned openclaw version from Dockerfile (e.g. '2026.2.9')."""
    try:
        text = (DOCKER_DIR / "Dockerfile").read_text()
        m = re.search(r"npm install -g openclaw@([\d.]+)", text)
        return m.group(1) if m else ""
    except OSError:
        return ""


async def _fetch_latest_openclaw_version() -> str:
    """Fetch latest openclaw version from npm registry (cached 1h)."""
    now = time.monotonic()
    if _version_cache.get("latest") and now - _version_cache.get("ts", 0) < _CACHE_TTL:
        return _version_cache["latest"]
    try:
        async with httpx.AsyncClient(timeout=4) as client:
            resp = await client.get("https://registry.npmjs.org/openclaw/latest")
            resp.raise_for_status()
            ver = resp.json().get("version", "")
            _version_cache["latest"] = ver
            _version_cache["ts"] = now
            return ver
    except Exception:
        return _version_cache.get("latest", "")


def _get_container_statuses(request: Request, agents) -> dict[str, str]:
    """Get real Docker status for each agent's container."""
    docker_mgr = request.app.state.docker
    statuses = {}
    for agent in agents:
        status = docker_mgr.get_container_status(agent.container_name)
        statuses[agent.container_name] = status or "unknown"
    return statuses


def _get_usage_map(request: Request, agents) -> dict[str, UsageStats]:
    """Load cached usage stats for all agents (fast — serves from cache)."""
    usage_tracker = request.app.state.usage
    usage_map: dict[str, UsageStats] = {}
    for agent in agents:
        profile = None
        try:
            profile = load_profile(agent.profile_type)
        except FileNotFoundError:
            pass
        usage_map[agent.agent_id] = usage_tracker.get_usage(agent, profile)
    return usage_map


def _get_telemetry_map(request: Request, agents) -> dict:
    """Build telemetry_map from the cached TelemetryCache."""
    cache = request.app.state.telemetry
    telemetry_map = {}
    for agent in agents:
        t = cache.get(agent.agent_id)
        if t is not None:
            telemetry_map[agent.agent_id] = t
    return telemetry_map


@router.get("/", response_class=HTMLResponse)
async def dashboard(request: Request):
    templates = request.app.state.templates
    agents = load_state()
    container_statuses = _get_container_statuses(request, agents)
    usage_map = _get_usage_map(request, agents)
    telemetry_map = _get_telemetry_map(request, agents)
    return templates.TemplateResponse("dashboard.html", {
        "request": request,
        "agents": agents,
        "container_statuses": container_statuses,
        "usage_map": usage_map,
        "telemetry_map": telemetry_map,
        "flash": None,
    })


@router.get("/partial/agents", response_class=HTMLResponse)
async def partial_agents(request: Request):
    templates = request.app.state.templates
    agents = load_state()
    container_statuses = _get_container_statuses(request, agents)
    usage_map = _get_usage_map(request, agents)
    telemetry_map = _get_telemetry_map(request, agents)
    return templates.TemplateResponse("_agents_table.html", {
        "request": request,
        "agents": agents,
        "container_statuses": container_statuses,
        "usage_map": usage_map,
        "telemetry_map": telemetry_map,
    })


@router.get("/partial/dashboard", response_class=HTMLResponse)
async def partial_dashboard(request: Request):
    templates = request.app.state.templates
    agents = load_state()
    container_statuses = _get_container_statuses(request, agents)
    usage_map = _get_usage_map(request, agents)
    telemetry_map = _get_telemetry_map(request, agents)
    return templates.TemplateResponse("_dashboard_live.html", {
        "request": request,
        "agents": agents,
        "container_statuses": container_statuses,
        "usage_map": usage_map,
        "telemetry_map": telemetry_map,
    })


@router.get("/spawn", response_class=HTMLResponse)
async def spawn_form(request: Request):
    templates = request.app.state.templates
    profiles = list_profiles()
    return templates.TemplateResponse("spawn.html", {
        "request": request,
        "profiles": profiles,
    })


@router.get("/partial/profile-preview/{profile_type}", response_class=HTMLResponse)
async def profile_preview(request: Request, profile_type: str):
    templates = request.app.state.templates
    try:
        profile = load_profile(profile_type)
    except FileNotFoundError:
        return HTMLResponse("<p>Profile not found.</p>")
    return templates.TemplateResponse("_profile_preview.html", {
        "request": request,
        "profile": profile,
    })


@router.get("/agents/{agent_id}", response_class=HTMLResponse)
async def agent_detail(request: Request, agent_id: str):
    templates = request.app.state.templates
    docker_mgr = request.app.state.docker

    agents = load_state()
    agent = next((a for a in agents if a.agent_id == agent_id), None)
    if not agent:
        return HTMLResponse("<h2>Agent not found</h2><p><a href='/'>Back to dashboard</a></p>", status_code=404)

    status = docker_mgr.get_container_status(agent.container_name) or "unknown"

    return templates.TemplateResponse("detail.html", {
        "request": request,
        "agent": agent,
        "status": status,
    })


@router.get("/chat/{agent_id}", response_class=HTMLResponse)
async def chat_page(request: Request, agent_id: str):
    templates = request.app.state.templates

    agents = load_state()
    agent = next((a for a in agents if a.agent_id == agent_id), None)
    if not agent:
        return HTMLResponse("<h2>Agent not found</h2><p><a href='/'>Back to dashboard</a></p>", status_code=404)

    # Resolve gateway_port: prefer stored value, fall back to profile
    gateway_port = agent.gateway_port
    if not gateway_port:
        try:
            profile = load_profile(agent.profile_type)
            gateway_port = profile.gateway_port
        except FileNotFoundError:
            pass

    return templates.TemplateResponse("chat.html", {
        "request": request,
        "agent": agent,
        "gateway_port": gateway_port,
    })


@router.get("/logs/{agent_id}", response_class=HTMLResponse)
async def logs_page(request: Request, agent_id: str):
    templates = request.app.state.templates

    agents = load_state()
    agent = next((a for a in agents if a.agent_id == agent_id), None)
    if not agent:
        return HTMLResponse("<h2>Agent not found</h2><p><a href='/'>Back to dashboard</a></p>", status_code=404)

    return templates.TemplateResponse("logs.html", {
        "request": request,
        "agent": agent,
    })


@router.get("/settings", response_class=HTMLResponse)
async def settings_page(request: Request):
    templates = request.app.state.templates
    env = request.app.state.env
    docker_mgr = request.app.state.docker
    settings = load_settings()
    saved = request.query_params.get("saved")
    error = request.query_params.get("error")
    return templates.TemplateResponse("settings.html", {
        "request": request,
        "env": env,
        "settings": settings,
        "saved": saved,
        "error": error,
        "agent_count": len(load_state()),
        "searxng_status": docker_mgr.searxng_status(),
        "available_profiles": list_profiles(),
    })


@router.get("/build", response_class=HTMLResponse)
async def build_page(request: Request):
    templates = request.app.state.templates
    docker_mgr = request.app.state.docker
    settings = load_settings()
    current_ver = _parse_dockerfile_version()
    latest_ver = await _fetch_latest_openclaw_version()
    prev_ver = settings.get("openclaw_prev_version", "")
    return templates.TemplateResponse("build.html", {
        "request": request,
        "image_name": docker_mgr.image_name,
        "image_exists": docker_mgr.image_exists(),
        "current_version": current_ver,
        "latest_version": latest_ver,
        "update_available": bool(current_ver and latest_ver and current_ver != latest_ver),
        "prev_version": prev_ver,
    })


# ── Profile management routes ───────────────────────────────────

def _empty_profile():
    """Return a dict-like object with empty defaults for the new profile form."""
    from types import SimpleNamespace
    return SimpleNamespace(
        type="",
        display_name_prefix="",
        description="",
        llm=SimpleNamespace(provider="arca-gateway", model="", model_name="", base_url=None, api_key=None, context_window=128000, max_tokens=32000, fallback_models=[], sub_agent_model=None, sub_agent_provider=None),
        role=SimpleNamespace(id="", name="", description="", system_prompt="", base_instructions="", permissions=[]),
        rooms=["general"],
        container=SimpleNamespace(memory_limit="2g", cpu_limit="1.0"),
        pacing=SimpleNamespace(enabled=True, typing_wpm=200, min_delay_ms=2000, jitter_pct=25),
        seeds=[],
        study_topics=[],
        git_study=SimpleNamespace(enabled=False, repos=[], days=2, max_diff_lines=200, include_diffs=True),
    )


@router.get("/profiles", response_class=HTMLResponse)
async def profiles_list(request: Request):
    templates = request.app.state.templates
    profile_names = list_profiles()
    profile_data = []
    for name in profile_names:
        try:
            profile_data.append(load_profile(name))
        except Exception:
            log.warning("Failed to load profile: %s", name)
    base_profile = _load_base_profile()
    return templates.TemplateResponse("profiles.html", {
        "request": request,
        "profiles": profile_names,
        "profile_data": profile_data,
        "base_profile": base_profile,
    })


@router.get("/profiles/new", response_class=HTMLResponse)
async def profile_new(request: Request):
    templates = request.app.state.templates
    base_profile = _load_base_profile()
    return templates.TemplateResponse("profile_edit.html", {
        "request": request,
        "profile": _empty_profile(),
        "editing": False,
        "cloning": False,
        "clone_source": "",
        "base_profile": base_profile,
    })


@router.get("/profiles/{profile_type}/edit", response_class=HTMLResponse)
async def profile_edit(request: Request, profile_type: str):
    templates = request.app.state.templates
    try:
        profile = load_profile(profile_type)
    except FileNotFoundError:
        return HTMLResponse("<h2>Profile not found</h2><p><a href='/profiles'>Back</a></p>", status_code=404)
    base_profile = _load_base_profile()
    return templates.TemplateResponse("profile_edit.html", {
        "request": request,
        "profile": profile,
        "editing": True,
        "cloning": False,
        "clone_source": "",
        "base_profile": base_profile,
    })


@router.get("/profiles/{profile_type}/clone", response_class=HTMLResponse)
async def profile_clone(request: Request, profile_type: str):
    templates = request.app.state.templates
    try:
        profile = load_profile(profile_type)
    except FileNotFoundError:
        return HTMLResponse("<h2>Profile not found</h2><p><a href='/profiles'>Back</a></p>", status_code=404)
    # Clear the type so user must enter a new one
    profile.type = ""
    base_profile = _load_base_profile()
    return templates.TemplateResponse("profile_edit.html", {
        "request": request,
        "profile": profile,
        "editing": False,
        "cloning": True,
        "clone_source": profile_type,
        "base_profile": base_profile,
    })


# ── Auth routes ──────────────────────────────────────────────────────────────

@router.get("/login", response_class=HTMLResponse)
async def login_page(request: Request, next: str = "/"):
    templates = request.app.state.templates
    password = getattr(request.app.state, "dashboard_password", "")
    if not password:
        return RedirectResponse("/", status_code=302)
    return templates.TemplateResponse("login.html", {
        "request": request,
        "next": next,
        "error": None,
    })


@router.post("/login")
async def login_submit(
    request: Request,
    password: str = Form(...),
    next: str = Form(default="/"),
):
    from .auth import SESSION_COOKIE, create_session_token
    templates = request.app.state.templates
    dashboard_password = getattr(request.app.state, "dashboard_password", "")
    if not dashboard_password:
        return RedirectResponse("/", status_code=302)

    if not hmac.compare_digest(password, dashboard_password):
        return templates.TemplateResponse("login.html", {
            "request": request,
            "next": next,
            "error": "Incorrect password.",
        }, status_code=401)

    # Validate next to prevent open redirect
    safe_next = next if next.startswith("/") else "/"
    token = create_session_token(dashboard_password)
    response = RedirectResponse(safe_next, status_code=302)
    response.set_cookie(
        SESSION_COOKIE,
        token,
        httponly=True,
        samesite="lax",
        max_age=86400 * 7,
    )
    return response


@router.post("/logout")
async def logout(request: Request):
    from .auth import SESSION_COOKIE
    response = RedirectResponse("/login", status_code=302)
    response.delete_cookie(SESSION_COOKIE)
    return response
