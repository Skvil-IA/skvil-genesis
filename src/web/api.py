"""API/action routes for the skvil-genesis web dashboard."""

from __future__ import annotations

import asyncio
import hashlib
import html
import json
import logging
import os
import subprocess
import threading
import time
import urllib.parse
from datetime import datetime, timezone
from typing import AsyncGenerator, Optional

import httpx
from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sse_starlette.sse import EventSourceResponse

from ..config import DOCKER_DIR, ROOT_DIR, delete_profile, load_profile, load_settings, load_state, save_profile, save_settings
from .auth import add_api_key, revoke_api_key, validate_api_key

log = logging.getLogger(__name__)

router = APIRouter()

# ── Outbox flush throttle (per agent) ────────────────────────────
_outbox_last_check: dict[str, float] = {}
_OUTBOX_COOLDOWN = 5.0  # seconds

# ── Chat history helpers ─────────────────────────────────────────
_CHAT_DIR = ROOT_DIR / "state" / "chat"


def _load_chat_history(agent_id: str) -> list:
    path = _CHAT_DIR / f"{agent_id}.json"
    if not path.exists():
        return []
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return []


def _save_chat_history(agent_id: str, history: list) -> None:
    _CHAT_DIR.mkdir(parents=True, exist_ok=True)
    path = _CHAT_DIR / f"{agent_id}.json"
    path.write_text(json.dumps(history, ensure_ascii=False, indent=2), encoding="utf-8")


def _log_line(text: str) -> str:
    """Wrap a log line in a span for consistent rendering."""
    return f'<span class="log-line">{html.escape(text)}</span>'


def _build_usage_map(request: Request, agents) -> dict:
    """Build usage_map dict for agents table template."""
    usage_tracker = request.app.state.usage
    usage_map = {}
    for a in agents:
        profile = None
        try:
            profile = load_profile(a.profile_type)
        except FileNotFoundError:
            pass
        usage_map[a.agent_id] = usage_tracker.get_usage(a, profile)
    return usage_map


def _build_telemetry_map(request: Request, agents) -> dict:
    """Build telemetry_map dict from the TelemetryCache."""
    cache = request.app.state.telemetry
    telemetry_map = {}
    for a in agents:
        t = cache.get(a.agent_id)
        if t is not None:
            telemetry_map[a.agent_id] = t
    return telemetry_map

# Static model lists per provider
_VERTEX_MODELS = [
    # Anthropic (Claude)
    "claude-opus-4-6",
    "claude-sonnet-4-5@20250929",
    # Google (Gemini)
    "gemini-3-pro-preview",
    "gemini-3-flash-preview",
    "gemini-2.5-pro",
    "gemini-2.5-flash",
    "gemini-2.5-flash-lite",
    "gemini-2.0-flash",
    "gemini-2.0-flash-lite",
]

_ANTHROPIC_MODELS = [
    "claude-opus-4-6",
    "claude-sonnet-4-5-20250929",
    "claude-haiku-4-5-20251001",
]

_OPENAI_MODELS = [
    "gpt-5.2",
    "gpt-5.2-chat-latest",
    "gpt-5.1",
    "gpt-5",
    "gpt-5-mini",
    "gpt-5-nano",
    "gpt-4.1",
    "gpt-4.1-mini",
    "gpt-4.1-nano",
    "gpt-4o",
    "gpt-4o-mini",
    "o3",
    "o3-mini",
    "o4-mini",
]

_ZAI_MODELS = [
    "glm-5",
    "glm-5-code",
    "glm-4.7",
    "glm-4.7-flashx",
    "glm-4.7-flash",
    "glm-4.6",
    "glm-4.5",
    "glm-4.5-air",
    "glm-4.5-flash",
]

_DEEPSEEK_MODELS = [
    "DeepSeek-V3-0324",
    "DeepSeek-R1",
    "DeepSeek-V3",
    "DeepSeek-R1-0528",
]

_HUGGINGFACE_MODELS = [
    "deepseek-ai/DeepSeek-V3-0324",
    "deepseek-ai/DeepSeek-R1",
    "meta-llama/Llama-3.3-70B-Instruct",
    "meta-llama/Llama-3.1-8B-Instruct",
    "Qwen/Qwen3-235B-A22B",
    "Qwen/Qwen3-32B",
    "Qwen/Qwen3-8B",
    "mistralai/Mistral-Small-24B-Instruct-2501",
    "mistralai/Mixtral-8x7B-Instruct-v0.1",
    "openai/gpt-oss-120b",
    "openai/gpt-oss-20b",
    "google/gemma-3-27b-it",
    "MiniMaxAI/MiniMax-M2.5",
]


@router.get("/api/models")
async def api_models(request: Request, provider: str = Query("")):
    """Return available models for a given LLM provider."""
    provider = provider.strip().lower()

    if provider == "vertex":
        return JSONResponse({"models": _VERTEX_MODELS})

    if provider == "anthropic":
        return JSONResponse({"models": _ANTHROPIC_MODELS})

    if provider == "openai":
        env = request.app.state.env
        oai_key = env.openai_api_key or load_settings().get("openai_api_key", "")
        if oai_key:
            try:
                async with httpx.AsyncClient(timeout=10) as client:
                    resp = await client.get(
                        "https://api.openai.com/v1/models",
                        headers={"Authorization": f"Bearer {oai_key}"},
                    )
                    resp.raise_for_status()
                    data = resp.json()
                # Filter to chat-capable models only (exclude Responses API-only)
                chat_prefixes = ("gpt-", "o1-", "o3-", "o4-", "chatgpt-")
                skip_keywords = ("realtime", "audio", "transcri", "search", "codex", "-pro")
                models = sorted(
                    m["id"] for m in data.get("data", [])
                    if any(m["id"].startswith(p) for p in chat_prefixes)
                    and not any(k in m["id"] for k in skip_keywords)
                )
                if models:
                    return JSONResponse({"models": models})
            except Exception as e:
                log.warning("Failed to fetch OpenAI models: %s", e)
        return JSONResponse({"models": _OPENAI_MODELS})

    if provider == "deepseek":
        return JSONResponse({"models": _DEEPSEEK_MODELS})

    if provider == "zai":
        # Always return the curated static list — Z.AI's /models endpoint
        # may not list all models (e.g. free-tier flash variants).
        return JSONResponse({"models": _ZAI_MODELS})

    if provider == "huggingface":
        # Try fetching from HF router, fall back to curated list
        env = request.app.state.env
        hf_key = env.hf_token or load_settings().get("hf_token", "")
        if hf_key:
            try:
                async with httpx.AsyncClient(timeout=10) as client:
                    resp = await client.get(
                        "https://router.huggingface.co/v1/models",
                        headers={"Authorization": f"Bearer {hf_key}"},
                    )
                    resp.raise_for_status()
                    data = resp.json()
                models = sorted(
                    m["id"] for m in data.get("data", [])
                    if m.get("object") == "model"
                )
                if models:
                    return JSONResponse({"models": models})
            except Exception as e:
                log.warning("Failed to fetch HuggingFace models: %s", e)
        return JSONResponse({"models": _HUGGINGFACE_MODELS})

    if provider == "arca-gateway":
        env = request.app.state.env
        base_url = env.arca_gateway_base_url.rstrip("/")
        headers = {}
        if env.arca_gateway_api_key:
            headers["Authorization"] = f"Bearer {env.arca_gateway_api_key}"
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                resp = await client.get(f"{base_url}/v1/models", headers=headers)
                resp.raise_for_status()
                data = resp.json()
            models = sorted(m["id"] for m in data.get("data", []))
            return JSONResponse({"models": models})
        except Exception as e:
            log.warning("Failed to fetch arca-gateway models: %s", e)
            return JSONResponse({"models": [], "error": str(e)}, status_code=502)

    return JSONResponse({"models": []})


@router.post("/api/spawn")
async def api_spawn(
    request: Request,
    profile_type: str = Form(...),
    name: str = Form(""),
    llm_provider: str = Form(""),
    llm_model: str = Form(""),
):
    spawner = request.app.state.spawner

    llm_override = {}
    if llm_provider:
        llm_override["provider"] = llm_provider
    if llm_model:
        llm_override["model"] = llm_model

    try:
        agent = await spawner.spawn(
            profile_type,
            name or None,
            llm_override or None,
        )
        log.info("Agent spawned via web: %s", agent.agent_id)
    except Exception as e:
        log.exception("Spawn failed via web")
        # Sanitize error message to avoid leaking credentials/tokens
        safe_msg = str(e).split("\n")[0][:200]
        return HTMLResponse(
            f'<div class="flash flash-error">Spawn failed: {safe_msg}</div>',
            status_code=500,
        )

    return RedirectResponse(url="/", status_code=303)


@router.post("/api/start/{agent_id}", response_class=HTMLResponse)
async def api_start(request: Request, agent_id: str):
    spawner = request.app.state.spawner
    templates = request.app.state.templates
    docker_mgr = request.app.state.docker

    try:
        started = spawner.start(agent_id)
        if not started:
            log.warning("Agent not found or already running: %s", agent_id)
    except Exception:
        log.exception("Start failed: %s", agent_id)

    agents = load_state()
    statuses = {}
    for a in agents:
        status = docker_mgr.get_container_status(a.container_name)
        statuses[a.container_name] = status or "unknown"

    usage_map = _build_usage_map(request, agents)
    telemetry_map = _build_telemetry_map(request, agents)
    return templates.TemplateResponse("_agents_table.html", {
        "request": request,
        "agents": agents,
        "container_statuses": statuses,
        "usage_map": usage_map,
        "telemetry_map": telemetry_map,
    })


@router.post("/api/stop/{agent_id}", response_class=HTMLResponse)
async def api_stop(request: Request, agent_id: str):
    spawner = request.app.state.spawner
    templates = request.app.state.templates
    docker_mgr = request.app.state.docker

    try:
        stopped = spawner.stop(agent_id)
        if not stopped:
            log.warning("Agent not found or already stopped: %s", agent_id)
    except Exception:
        log.exception("Stop failed: %s", agent_id)

    # Return updated agents table partial
    agents = load_state()
    statuses = {}
    for a in agents:
        status = docker_mgr.get_container_status(a.container_name)
        statuses[a.container_name] = status or "unknown"

    usage_map = _build_usage_map(request, agents)
    telemetry_map = _build_telemetry_map(request, agents)
    return templates.TemplateResponse("_agents_table.html", {
        "request": request,
        "agents": agents,
        "container_statuses": statuses,
        "usage_map": usage_map,
        "telemetry_map": telemetry_map,
    })


@router.post("/api/destroy/{agent_id}", response_class=HTMLResponse)
async def api_destroy(request: Request, agent_id: str):
    spawner = request.app.state.spawner
    templates = request.app.state.templates
    docker_mgr = request.app.state.docker

    try:
        ok = await spawner.destroy(agent_id)
        if not ok:
            log.warning("Agent not found: %s", agent_id)
        request.app.state.usage.clear_cache(agent_id)
    except Exception:
        log.exception("Destroy failed: %s", agent_id)

    # Return updated agents table partial
    agents = load_state()
    statuses = {}
    for a in agents:
        status = docker_mgr.get_container_status(a.container_name)
        statuses[a.container_name] = status or "unknown"

    usage_map = _build_usage_map(request, agents)
    telemetry_map = _build_telemetry_map(request, agents)
    return templates.TemplateResponse("_agents_table.html", {
        "request": request,
        "agents": agents,
        "container_statuses": statuses,
        "usage_map": usage_map,
        "telemetry_map": telemetry_map,
    })


@router.post("/api/usage/{agent_id}/reset", response_class=HTMLResponse)
async def api_reset_usage(request: Request, agent_id: str):
    """Reset usage metrics by saving current totals as a baseline."""
    usage_tracker = request.app.state.usage
    templates = request.app.state.templates
    agents = load_state()
    agent = next((a for a in agents if a.agent_id == agent_id), None)
    if not agent:
        return HTMLResponse("<p>Agent not found</p>", status_code=404)

    profile = None
    try:
        profile = load_profile(agent.profile_type)
    except FileNotFoundError:
        pass

    try:
        usage_tracker.reset_usage(agent, profile)
        log.info("Usage metrics reset for %s", agent_id)
    except Exception as e:
        log.exception("Usage reset failed for %s", agent_id)
        return HTMLResponse(
            f'<div class="card"><div class="card-header">LLM Usage</div>'
            f'<div class="card-body"><p style="color: var(--danger);">Reset failed: {html.escape(str(e))}</p></div></div>',
            status_code=500,
        )

    # Return fresh (zeroed) usage card
    stats = usage_tracker.get_usage(agent, profile, max_age=0)
    return templates.TemplateResponse("_usage_card.html", {
        "request": request,
        "agent": agent,
        "usage": stats,
    })


@router.get("/api/usage/{agent_id}")
async def api_usage(request: Request, agent_id: str, refresh: str = "false"):
    """Return JSON usage stats for an agent."""
    usage_tracker = request.app.state.usage
    agents = load_state()
    agent = next((a for a in agents if a.agent_id == agent_id), None)
    if not agent:
        return JSONResponse({"error": "Agent not found"}, status_code=404)

    profile = None
    try:
        profile = load_profile(agent.profile_type)
    except FileNotFoundError:
        pass

    max_age = 0 if refresh.lower() == "true" else 300
    stats = usage_tracker.get_usage(agent, profile, max_age=max_age)
    return JSONResponse(stats.to_dict())


@router.get("/partial/usage/{agent_id}", response_class=HTMLResponse)
async def partial_usage(request: Request, agent_id: str, refresh: str = "false"):
    """Return HTML partial for usage card on detail page."""
    usage_tracker = request.app.state.usage
    templates = request.app.state.templates
    agents = load_state()
    agent = next((a for a in agents if a.agent_id == agent_id), None)
    if not agent:
        return HTMLResponse("<p>Agent not found</p>", status_code=404)

    profile = None
    try:
        profile = load_profile(agent.profile_type)
    except FileNotFoundError:
        pass

    max_age = 0 if refresh.lower() == "true" else 300
    stats = usage_tracker.get_usage(agent, profile, max_age=max_age)
    return templates.TemplateResponse("_usage_card.html", {
        "request": request,
        "agent": agent,
        "usage": stats,
    })


@router.get("/api/logs-stream/{agent_id}")
async def api_logs_stream(request: Request, agent_id: str):
    docker_mgr = request.app.state.docker

    agents = load_state()
    agent = next((a for a in agents if a.agent_id == agent_id), None)
    if not agent:
        return HTMLResponse("Agent not found", status_code=404)

    async def log_generator() -> AsyncGenerator[dict, None]:
        container = docker_mgr.get_container(agent.container_name)
        if not container:
            yield {"event": "log", "data": _log_line("[Container not found]")}
            return

        # Poll logs with `since` instead of blocking `follow=True` to avoid
        # thread leak when the SSE client disconnects.
        seen_count = 0  # lines seen from current `since` timestamp

        def _parse_ts(ts_str: str) -> float | None:
            """Parse Docker RFC3339Nano timestamp to unix float."""
            if not ts_str:
                return None
            try:
                # Docker timestamps: "2026-02-12T03:09:23.456789012Z"
                # Python can't parse nanoseconds, truncate to microseconds
                clean = ts_str.rstrip("Z")
                if "." in clean:
                    base, frac = clean.split(".", 1)
                    frac = frac[:6]  # truncate to microseconds
                    clean = f"{base}.{frac}"
                dt = datetime.fromisoformat(clean).replace(tzinfo=timezone.utc)
                return dt.timestamp()
            except (ValueError, OSError):
                return None

        def _parse_logs(raw: bytes | str) -> list[tuple[str, float | None, str]]:
            """Parse timestamped log output into (raw_ts, unix_ts, text) triples."""
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8", errors="replace")
            result = []
            for line in raw.splitlines():
                ts_sep = line.find(" ")
                if ts_sep > 0:
                    raw_ts = line[:ts_sep]
                    result.append((raw_ts, _parse_ts(raw_ts), line[ts_sep + 1:]))
                else:
                    result.append(("", None, line))
            return result

        # Emit initial tail
        since = None  # unix float timestamp for Docker SDK
        try:
            parsed = _parse_logs(container.logs(tail=100, timestamps=True))
            for raw_ts, unix_ts, text in parsed:
                yield {"event": "log", "data": _log_line(text)}
            if parsed:
                since = parsed[-1][1]
                # seen_count = lines at 'since' timestamp — these will be
                # re-returned by container.logs(since=T) on the next poll
                # (Docker includes the boundary timestamp), so we skip them.
                seen_count = sum(1 for _, ts, _ in parsed if ts == since) if since else len(parsed)
        except Exception as e:
            yield {"event": "log", "data": _log_line(f"[Log error: {e}]")}
            return

        # Poll for new lines every 2 seconds
        try:
            while True:
                await asyncio.sleep(2)
                try:
                    container.reload()
                    if container.status != "running":
                        yield {"event": "log", "data": _log_line(f"[Container {container.status}]")}
                        break
                    kwargs = {"timestamps": True}
                    if since:
                        kwargs["since"] = since
                    parsed = _parse_logs(container.logs(**kwargs))
                    # Skip lines already emitted from the previous poll
                    new_lines = parsed[seen_count:]
                    if new_lines:
                        for raw_ts, unix_ts, text in new_lines:
                            yield {"event": "log", "data": _log_line(text)}
                        # Update cursor: if timestamp changed, reset counter
                        last_ts = new_lines[-1][1]
                        if last_ts and last_ts != since:
                            since = last_ts
                            # Count how many lines share this new timestamp
                            seen_count = sum(1 for _, ts, _ in parsed if ts == last_ts)
                        else:
                            seen_count = len(parsed)
                except Exception as e:
                    yield {"event": "log", "data": _log_line(f"[Stream error: {e}]")}
                    break
        except asyncio.CancelledError:
            pass

    return EventSourceResponse(log_generator())


@router.post("/api/update-openclaw-version")
async def api_update_openclaw_version(request: Request, version: str = Form(...)):
    """Update the pinned openclaw version in docker/Dockerfile."""
    import re
    from ..config import DOCKER_DIR, load_settings, save_settings
    # Validate version format (digits and dots only)
    if not re.fullmatch(r"[\d.]+", version):
        return JSONResponse({"error": "Invalid version format"}, status_code=400)
    dockerfile = DOCKER_DIR / "Dockerfile"
    try:
        text = dockerfile.read_text()
        # Extract current version before overwriting
        m = re.search(r"npm install -g openclaw@([\d.]+)", text)
        prev_version = m.group(1) if m else ""
        new_text, count = re.subn(
            r"(npm install -g openclaw@)[\d.]+",
            rf"\g<1>{version}",
            text,
        )
        if count == 0:
            return JSONResponse({"error": "Could not find openclaw version in Dockerfile"}, status_code=400)
        dockerfile.write_text(new_text)
        # Save previous version for rollback
        if prev_version and prev_version != version:
            settings = load_settings()
            settings["openclaw_prev_version"] = prev_version
            save_settings(settings)
        log.info("Updated Dockerfile openclaw version: %s -> %s", prev_version, version)
        return JSONResponse({"ok": True, "version": version, "prev_version": prev_version})
    except Exception as e:
        log.exception("Failed to update Dockerfile version")
        return JSONResponse({"error": str(e)}, status_code=500)


@router.get("/api/build-stream")
async def api_build_stream(request: Request, nocache: str = "false", prune: str = "false"):
    docker_mgr = request.app.state.docker
    use_nocache = nocache.lower() == "true"
    use_prune = prune.lower() == "true"

    async def build_generator() -> AsyncGenerator[dict, None]:
        # Prune build cache if requested
        if use_prune:
            yield {"event": "log", "data": "Pruning Docker build cache..."}
            try:
                prune_result = subprocess.run(
                    ["docker", "builder", "prune", "-f", "--all"],
                    capture_output=True, text=True, timeout=60,
                )
                for line in prune_result.stdout.splitlines():
                    if line.strip():
                        yield {"event": "log", "data": html.escape(line.strip())}
                if prune_result.returncode == 0:
                    yield {"event": "log", "data": "Build cache pruned."}
                else:
                    yield {"event": "log", "data": html.escape(f"Prune warning (exit {prune_result.returncode}): {prune_result.stderr.strip()}")}
            except Exception as e:
                yield {"event": "log", "data": html.escape(f"Prune failed: {e}")}

        yield {"event": "log", "data": html.escape(f"Starting build (nocache={use_nocache})...")}

        queue: asyncio.Queue[tuple[str, str] | None] = asyncio.Queue(maxsize=500)
        # Store subprocess ref so we can terminate on cancel
        proc_ref: list[subprocess.Popen | None] = [None]

        def _run_build():
            proc = docker_mgr.build_image_streaming_proc(nocache=use_nocache)
            proc_ref[0] = proc
            try:
                for line in proc.stdout:
                    stripped = line.rstrip()
                    if stripped:
                        try:
                            queue.put_nowait(("log", stripped))
                        except asyncio.QueueFull:
                            pass
                proc.wait()
                if proc.returncode != 0:
                    try:
                        queue.put_nowait(("done", f"Build FAILED (exit {proc.returncode})"))
                    except asyncio.QueueFull:
                        pass
                else:
                    try:
                        queue.put_nowait(("done", "Build completed successfully"))
                    except asyncio.QueueFull:
                        pass
            except Exception as e:
                try:
                    queue.put_nowait(("done", f"Build FAILED: {e}"))
                except asyncio.QueueFull:
                    pass
            finally:
                try:
                    queue.put_nowait(None)
                except asyncio.QueueFull:
                    pass

        thread = threading.Thread(target=_run_build, daemon=True)
        thread.start()
        try:
            while True:
                item = await queue.get()
                if item is None:
                    break
                event, data = item
                yield {"event": event, "data": html.escape(data)}
        except asyncio.CancelledError:
            # Terminate the build subprocess if client disconnects
            proc = proc_ref[0]
            if proc and proc.poll() is None:
                proc.terminate()

    return EventSourceResponse(build_generator())


@router.get("/api/smoke-test-stream")
async def api_smoke_test_stream(request: Request):
    """Run post-build smoke test in a temporary container, streaming output via SSE."""
    docker_mgr = request.app.state.docker

    async def smoke_generator() -> AsyncGenerator[dict, None]:
        yield {"event": "log", "data": ""}
        yield {"event": "log", "data": "Running smoke test..."}
        yield {"event": "log", "data": ""}

        queue: asyncio.Queue[tuple[str, str] | None] = asyncio.Queue(maxsize=200)
        proc_ref: list[subprocess.Popen | None] = [None]

        def _run_test():
            try:
                proc = docker_mgr.smoke_test_proc()
                proc_ref[0] = proc
                for line in proc.stdout:
                    stripped = line.rstrip()
                    if stripped:
                        try:
                            queue.put_nowait(("log", stripped))
                        except asyncio.QueueFull:
                            pass
                proc.wait()
                if proc.returncode != 0:
                    try:
                        queue.put_nowait(("fail", "Smoke test FAILED — consider rolling back."))
                    except asyncio.QueueFull:
                        pass
                else:
                    try:
                        queue.put_nowait(("pass", "Smoke test PASSED"))
                    except asyncio.QueueFull:
                        pass
            except Exception as e:
                try:
                    queue.put_nowait(("fail", f"Smoke test error: {e}"))
                except asyncio.QueueFull:
                    pass
            finally:
                try:
                    queue.put_nowait(None)
                except asyncio.QueueFull:
                    pass

        thread = threading.Thread(target=_run_test, daemon=True)
        thread.start()
        try:
            while True:
                item = await queue.get()
                if item is None:
                    break
                event, data = item
                yield {"event": event, "data": html.escape(data)}
        except asyncio.CancelledError:
            proc = proc_ref[0]
            if proc and proc.poll() is None:
                proc.terminate()

    return EventSourceResponse(smoke_generator())


# ── Profile management API ──────────────────────────────────────

@router.post("/api/profiles")
async def api_save_profile(
    request: Request,
    type: str = Form(...),
    display_name_prefix: str = Form(""),
    description: str = Form(""),
    llm_provider: str = Form("arca-gateway"),
    llm_model: str = Form(""),
    llm_model_name: str = Form(""),
    llm_base_url: str = Form(""),
    llm_api_key: str = Form(""),
    llm_fallback_models: str = Form(""),
    llm_sub_agent_model: str = Form(""),
    llm_sub_agent_provider: str = Form(""),
    role_id: str = Form(""),
    role_name: str = Form(""),
    role_description: str = Form(""),
    role_system_prompt: str = Form(""),
    role_permissions: str = Form(""),
    rooms: str = Form(""),
    container_memory_limit: str = Form("2g"),
    container_cpu_limit: str = Form("1.0"),
    pacing_enabled: str = Form(""),
    pacing_typing_wpm: str = Form(""),
    pacing_min_delay_ms: str = Form(""),
    pacing_jitter_pct: str = Form(""),
    memory_seeds: str = Form(""),
    study_topics: str = Form(""),
    git_study_enabled: str = Form(""),
    git_study_repos: str = Form(""),
    git_study_days: str = Form("2"),
    git_study_max_diff_lines: str = Form("200"),
    git_study_include_diffs: str = Form(""),
    original_type: str = Form(""),
):
    profile_type = type.strip().lower()

    data = {
        "type": profile_type,
    }

    if display_name_prefix.strip():
        data["display_name_prefix"] = display_name_prefix.strip()
    if description.strip():
        data["description"] = description.strip()

    # LLM section
    llm = {}
    if llm_provider.strip():
        llm["provider"] = llm_provider.strip()
    if llm_model.strip():
        llm["model"] = llm_model.strip()
    if llm_model_name.strip():
        llm["model_name"] = llm_model_name.strip()
    if llm_base_url.strip():
        llm["base_url"] = llm_base_url.strip()
    if llm_api_key.strip():
        llm["api_key"] = llm_api_key.strip()
    if llm_fallback_models.strip():
        llm["fallback_models"] = [m.strip() for m in llm_fallback_models.split(",") if m.strip()]
    if llm_sub_agent_model.strip():
        llm["sub_agent_model"] = llm_sub_agent_model.strip()
    if llm_sub_agent_provider.strip():
        llm["sub_agent_provider"] = llm_sub_agent_provider.strip()
    if llm:
        data["llm"] = llm

    # Role section
    role = {}
    if role_id.strip():
        role["id"] = role_id.strip()
    if role_name.strip():
        role["name"] = role_name.strip()
    if role_description.strip():
        role["description"] = role_description.strip()
    if role_system_prompt.strip():
        role["system_prompt"] = role_system_prompt.strip()
    if role_permissions.strip():
        role["permissions"] = [p.strip() for p in role_permissions.split(",") if p.strip()]
    if role:
        data["role"] = role

    # Rooms
    if rooms.strip():
        data["rooms"] = [r.strip() for r in rooms.split(",") if r.strip()]

    # Container
    container = {}
    if container_memory_limit.strip():
        container["memory_limit"] = container_memory_limit.strip()
    if container_cpu_limit.strip():
        container["cpu_limit"] = container_cpu_limit.strip()
    if container:
        data["container"] = container

    # Pacing
    pacing = {}
    pacing["enabled"] = pacing_enabled.strip().lower() in ("true", "1", "on")
    if pacing_typing_wpm.strip():
        try:
            pacing["typing_wpm"] = int(pacing_typing_wpm.strip())
        except ValueError:
            pass
    if pacing_min_delay_ms.strip():
        try:
            pacing["min_delay_ms"] = int(pacing_min_delay_ms.strip())
        except ValueError:
            pass
    if pacing_jitter_pct.strip():
        try:
            pacing["jitter_pct"] = int(pacing_jitter_pct.strip())
        except ValueError:
            pass
    data["pacing"] = pacing

    # Memory seeds
    seeds = [s.strip() for s in memory_seeds.splitlines() if s.strip()]
    if seeds:
        data["seeds"] = seeds

    # Study topics (Context7)
    topics = []
    for line in study_topics.splitlines():
        line = line.strip()
        if not line:
            continue
        if ":" in line:
            lib, rest = line.split(":", 1)
            focus = [f.strip() for f in rest.split(";") if f.strip()]
            topics.append({"library": lib.strip(), "focus": focus})
        else:
            topics.append({"library": line, "focus": []})
    if topics:
        data["study_topics"] = topics

    # Git study
    gs_repos = [r.strip() for r in git_study_repos.splitlines() if r.strip()]
    gs_enabled = git_study_enabled.strip().lower() in ("true", "1", "on")
    if gs_enabled or gs_repos:
        gs = {"enabled": gs_enabled, "repos": gs_repos}
        try:
            gs["days"] = int(git_study_days.strip())
        except ValueError:
            gs["days"] = 2
        try:
            gs["max_diff_lines"] = int(git_study_max_diff_lines.strip())
        except ValueError:
            gs["max_diff_lines"] = 200
        gs["include_diffs"] = git_study_include_diffs.strip().lower() in ("true", "1", "on")
        data["git_study"] = gs

    try:
        save_profile(profile_type, data)
        log.info("Profile saved: %s", profile_type)
    except ValueError as e:
        return HTMLResponse(
            f'<div class="flash flash-error">Save failed: {e}</div>',
            status_code=400,
        )

    return RedirectResponse(url="/profiles", status_code=303)


# ── Warm Pool ────────────────────────────────────────────────────

@router.get("/api/pool")
async def api_pool_status(request: Request):
    """Show warm pool status: targets, available agents, and pool composition."""
    env = request.app.state.env
    agents = load_state()

    # Count available (running) pool agents per type
    pool_agents: dict[str, list[dict]] = {}
    for a in agents:
        if a.pool_slot:
            entry = {"agent_id": a.agent_id, "status": a.status}
            pool_agents.setdefault(a.pool_slot, []).append(entry)

    result = {}
    for profile_type, target in env.warm_pool.items():
        available = [a for a in pool_agents.get(profile_type, []) if a["status"] == "running"]
        result[profile_type] = {
            "target": target,
            "available": len(available),
            "agents": pool_agents.get(profile_type, []),
        }

    return JSONResponse(result)


@router.post("/api/pool/claim/{profile_type}")
async def api_pool_claim(request: Request, profile_type: str):
    """Claim a pre-warmed agent from the pool.

    Returns the agent JSON if one is available, or 404 if pool is empty.
    The pool replenish task will spawn a replacement within 30 seconds.
    """
    spawner = request.app.state.spawner
    agent = spawner.claim_from_pool(profile_type)
    if not agent:
        return JSONResponse(
            {"error": f"No warm pool agent available for type '{profile_type}'"},
            status_code=404,
        )
    log.info("Pool claim via API: %s (type=%s)", agent.agent_id, profile_type)
    return JSONResponse({
        "agent_id": agent.agent_id,
        "agent_name": agent.agent_name,
        "profile_type": agent.profile_type,
        "status": agent.status,
        "gateway_port": agent.gateway_port,
        "ws_token": agent.ws_token,
    })


@router.post("/api/stop-all")
async def api_stop_all(request: Request):
    """Panic button — stop ALL running agent containers."""
    spawner = request.app.state.spawner
    docker_mgr = request.app.state.docker

    agents = load_state()
    stopped = []
    errors = []

    for agent in agents:
        status = docker_mgr.get_container_status(agent.container_name)
        if status != "running":
            continue
        try:
            ok = spawner.stop(agent.agent_id)
            if ok:
                stopped.append(agent.agent_id)
            else:
                errors.append({"id": agent.agent_id, "error": "stop returned false"})
        except Exception as e:
            errors.append({"id": agent.agent_id, "error": str(e)})
            log.warning("Stop-all: failed to stop %s: %s", agent.agent_id, e)

    log.info("Stop-all: stopped %d agents, %d errors", len(stopped), len(errors))
    return JSONResponse({"stopped": len(stopped), "errors": len(errors), "total": len(agents)})


@router.post("/api/start-all")
async def api_start_all(request: Request):
    """Start ALL stopped agent containers."""
    spawner = request.app.state.spawner
    docker_mgr = request.app.state.docker

    agents = load_state()
    started = []
    errors = []

    for agent in agents:
        status = docker_mgr.get_container_status(agent.container_name)
        if status == "running":
            continue
        try:
            ok = spawner.start(agent.agent_id)
            if ok:
                started.append(agent.agent_id)
            else:
                errors.append({"id": agent.agent_id, "error": "start returned false"})
        except Exception as e:
            errors.append({"id": agent.agent_id, "error": str(e)})
            log.warning("Start-all: failed to start %s: %s", agent.agent_id, e)

    log.info("Start-all: started %d agents, %d errors", len(started), len(errors))
    return JSONResponse({"started": len(started), "errors": len(errors), "total": len(agents)})


@router.post("/api/destroy-all")
async def api_destroy_all(request: Request):
    """Destroy ALL agents: stop containers, remove from state."""
    spawner = request.app.state.spawner

    agents = load_state()
    destroyed = []
    errors = []

    for agent in agents:
        try:
            ok = await spawner.destroy(agent.agent_id)
            if ok:
                destroyed.append(agent.agent_id)
                request.app.state.usage.clear_cache(agent.agent_id)
            else:
                errors.append({"id": agent.agent_id, "error": "destroy returned false"})
        except Exception as e:
            errors.append({"id": agent.agent_id, "error": str(e)})
            log.warning("Destroy-all: failed to destroy %s: %s", agent.agent_id, e)

    log.info("Destroy-all: destroyed %d agents, %d errors", len(destroyed), len(errors))
    return JSONResponse({"destroyed": len(destroyed), "errors": len(errors), "total": len(agents)})


@router.post("/api/reconcile")
async def api_reconcile(request: Request):
    spawner = request.app.state.spawner
    try:
        result = spawner.reconcile()
        return JSONResponse(result)
    except Exception as e:
        log.exception("Reconcile failed")
        return JSONResponse({"error": str(e)}, status_code=500)


@router.post("/api/profiles/{profile_type}/delete")
async def api_delete_profile(request: Request, profile_type: str):
    try:
        deleted = delete_profile(profile_type)
        if deleted:
            log.info("Profile deleted: %s", profile_type)
        else:
            log.warning("Profile not found for deletion: %s", profile_type)
    except ValueError as e:
        return HTMLResponse(
            f'<div class="flash flash-error">Delete failed: {e}</div>',
            status_code=400,
        )
    return RedirectResponse(url="/profiles", status_code=303)


# ── Settings API ─────────────────────────────────────────────

@router.post("/api/searxng/start")
async def api_searxng_start(request: Request):
    """Start the SearXNG container."""
    docker_mgr = request.app.state.docker
    settings_path = str(DOCKER_DIR / "searxng" / "settings.yml")
    try:
        result = docker_mgr.start_searxng(settings_path)
        return JSONResponse({"status": result})
    except Exception as e:
        log.exception("SearXNG start failed")
        return JSONResponse({"error": str(e)}, status_code=500)


@router.post("/api/searxng/stop")
async def api_searxng_stop(request: Request):
    """Stop the SearXNG container."""
    docker_mgr = request.app.state.docker
    docker_mgr.stop_searxng()
    return JSONResponse({"status": "stopped"})


@router.post("/api/team/spawn")
async def api_team_spawn(request: Request):
    """Spawn all agents defined in the team preset (settings > team_preset)."""
    settings = load_settings()
    preset_text = settings.get("team_preset", "").strip()
    if not preset_text:
        return JSONResponse({"error": "No team preset configured. Go to Settings > Team Preset."}, status_code=400)

    # Parse preset: "profile:count" per line
    entries = []
    for line in preset_text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(":")
        if len(parts) != 2:
            continue
        profile_type = parts[0].strip()
        try:
            count = int(parts[1].strip())
        except ValueError:
            continue
        if profile_type and count > 0:
            entries.append((profile_type, count))

    if not entries:
        return JSONResponse({"error": "Team preset is empty or invalid. Use format: profile:count"}, status_code=400)

    spawner = request.app.state.spawner
    spawned = []
    errors = []

    for profile_type, count in entries:
        for i in range(count):
            try:
                agent = await spawner.spawn(profile_type)
                spawned.append({"name": agent.agent_name, "type": profile_type, "id": agent.agent_id})
                log.info("Team spawn: %s (%s)", agent.agent_name, agent.agent_id)
            except Exception as e:
                errors.append({"type": profile_type, "error": str(e)})
                log.warning("Team spawn failed for %s: %s", profile_type, e)

    total = len(spawned) + len(errors)
    summary = f"Spawned {len(spawned)}/{total} agents"
    if errors:
        summary += f" ({len(errors)} failed)"

    return JSONResponse({"summary": summary, "spawned": spawned, "errors": errors})


@router.get("/api/searxng/status")
async def api_searxng_status(request: Request):
    """Get SearXNG container status."""
    docker_mgr = request.app.state.docker
    return JSONResponse({"status": docker_mgr.searxng_status()})


# Metadata service endpoints commonly targeted in SSRF attacks
_BLOCKED_METADATA_HOSTS: frozenset[str] = frozenset({
    "169.254.169.254",           # AWS/Azure/GCP instance metadata
    "metadata.google.internal",  # GCP
    "metadata.internal",
})


def _is_safe_gateway_url(url: str) -> bool:
    """Return False if the URL targets a known metadata/SSRF endpoint."""
    try:
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme not in ("http", "https"):
            return False
        host = (parsed.hostname or "").lower()
        if not host:
            return False
        if host in _BLOCKED_METADATA_HOSTS:
            return False
        # Block 169.254.x.x link-local range (AWS/Azure/GCP metadata, APIPA)
        if host.startswith("169.254."):
            return False
        return True
    except Exception:
        return False


async def _validate_provider_key(field: str, key: str, base_url: str = "") -> Optional[str]:
    """Quick connectivity check for a provider key.

    Returns an error string if the key is definitely invalid (4xx), or None if
    the key appears valid or the check timed out (treat timeout as a warning,
    not a blocker).
    """
    _ENDPOINTS: dict[str, tuple[str, dict]] = {
        "anthropic_api_key": (
            "https://api.anthropic.com/v1/models",
            {"x-api-key": key, "anthropic-version": "2023-06-01"},
        ),
        "openai_api_key": (
            "https://api.openai.com/v1/models",
            {"Authorization": f"Bearer {key}"},
        ),
        "deepseek_api_key": (
            "https://api.deepseek.com/v1/models",
            {"Authorization": f"Bearer {key}"},
        ),
        "zai_api_key": (
            "https://api.z.ai/api/paas/v4/models",
            {"Authorization": f"Bearer {key}"},
        ),
        "hf_token": (
            "https://router.huggingface.co/v1/models",
            {"Authorization": f"Bearer {key}"},
        ),
    }

    if field == "arca_gateway_api_key":
        # H3: Validate URL before making request to prevent SSRF
        if not _is_safe_gateway_url(base_url):
            log.warning("Skipping arca-gateway validation — unsafe URL: %s", base_url)
            return None
        url = f"{base_url.rstrip('/')}/v1/models"
        headers = {"Authorization": f"Bearer {key}"} if key else {}
    elif field in _ENDPOINTS:
        url, headers = _ENDPOINTS[field]
    else:
        return None  # Unknown field — skip validation

    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(url, headers=headers)
        if resp.status_code in (401, 403):
            return f"{field}: authentication failed ({resp.status_code})"
        # 404 on /v1/models is treated as "key accepted" — some providers don't
        # implement this endpoint but still reject bad keys on 401/403
        return None
    except httpx.TimeoutException:
        log.warning("Provider key validation timed out for %s — saving anyway", field)
        return None  # Timeout is not a hard failure
    except Exception as exc:
        log.warning("Provider key validation error for %s: %s — saving anyway", field, exc)
        return None


# Virtual filesystem roots that must never be read by path-based file validation
_BLOCKED_PATH_ROOTS: tuple[str, ...] = ("/proc", "/sys", "/dev")


def _validate_vertex_credentials(path: str) -> Optional[str]:
    """Check that the service account JSON file exists and has required fields.

    H2: Also rejects paths pointing at virtual filesystems (/proc, /sys, /dev)
    to prevent information disclosure via the form input.
    """
    if not path:
        return None
    from pathlib import Path as _Path
    resolved = str(_Path(path).resolve())
    # Block virtual filesystems that could leak server state
    if any(resolved.startswith(r) for r in _BLOCKED_PATH_ROOTS):
        return f"Vertex credentials path not allowed: {path}"
    if not os.path.isfile(resolved):
        return f"Vertex credentials file not found: {path}"
    try:
        with open(resolved) as f:
            data = json.load(f)
        missing = [k for k in ("client_email", "private_key") if k not in data]
        if missing:
            return f"Vertex credentials JSON missing fields: {', '.join(missing)}"
    except (json.JSONDecodeError, OSError) as exc:
        return f"Vertex credentials file unreadable: {exc}"
    return None


@router.post("/api/settings")
async def api_save_settings(
    request: Request,
    anthropic_api_key: str = Form(""),
    openai_api_key: str = Form(""),
    zai_api_key: str = Form(""),
    hf_token: str = Form(""),
    deepseek_api_key: str = Form(""),
    arca_gateway_base_url: str = Form(""),
    arca_gateway_api_key: str = Form(""),
    vertex_project: str = Form(""),
    vertex_location: str = Form(""),
    google_credentials: str = Form(""),
    web_search_enabled: str = Form(""),
    searxng_url: str = Form(""),
    mem0_embedder_base_url: str = Form(""),
    context7_api_key: str = Form(""),
    mem0_vector_store: str = Form(""),
    qdrant_url: str = Form(""),
    team_preset: str = Form(""),
):
    """Save dashboard settings (API keys, URLs) with connectivity validation."""
    from ..agent_spawner import AgentSpawner
    from ..config import EnvConfig

    current = load_settings()

    # ── Vertex credentials file validation (sync, file-based) ────────────────
    creds_path = google_credentials.strip()
    if creds_path and creds_path != current.get("google_credentials", ""):
        err = _validate_vertex_credentials(creds_path)
        if err:
            return RedirectResponse(
                url=f"/settings?error={urllib.parse.quote_plus(err)}", status_code=303
            )

    # ── Connectivity validation for changed API keys ──────────────────────────
    _key_fields = {
        "anthropic_api_key": anthropic_api_key.strip(),
        "openai_api_key": openai_api_key.strip(),
        "deepseek_api_key": deepseek_api_key.strip(),
        "zai_api_key": zai_api_key.strip(),
        "hf_token": hf_token.strip(),
        "arca_gateway_api_key": arca_gateway_api_key.strip(),
    }
    effective_base_url = arca_gateway_base_url.strip() or current.get("arca_gateway_base_url", "")

    for field, new_key in _key_fields.items():
        if not new_key:
            continue
        if new_key == current.get(field, ""):
            continue  # Unchanged — skip validation
        err = await _validate_provider_key(field, new_key, base_url=effective_base_url)
        if err:
            return RedirectResponse(
                url=f"/settings?error={urllib.parse.quote_plus(err)}", status_code=303
            )

    # ── Persist ───────────────────────────────────────────────────────────────
    current["anthropic_api_key"] = anthropic_api_key.strip()
    current["openai_api_key"] = openai_api_key.strip()
    current["zai_api_key"] = zai_api_key.strip()
    current["hf_token"] = hf_token.strip()
    current["deepseek_api_key"] = deepseek_api_key.strip()
    current["arca_gateway_base_url"] = arca_gateway_base_url.strip()
    current["arca_gateway_api_key"] = arca_gateway_api_key.strip()
    current["web_search_enabled"] = "true" if web_search_enabled.strip() else ""
    current["searxng_url"] = searxng_url.strip()
    current["mem0_embedder_base_url"] = mem0_embedder_base_url.strip()
    current["context7_api_key"] = context7_api_key.strip()
    current["mem0_vector_store"] = mem0_vector_store.strip()
    current["qdrant_url"] = qdrant_url.strip()
    current["team_preset"] = team_preset.strip()
    # M1: Vertex fields are clearable — empty value removes the override so .env
    # takes over. Use pop() instead of storing "" to keep settings.json clean.
    if vertex_project.strip():
        current["vertex_project"] = vertex_project.strip()
    else:
        current.pop("vertex_project", None)
    if vertex_location.strip():
        current["vertex_location"] = vertex_location.strip()
    else:
        current.pop("vertex_location", None)
    if creds_path:
        current["google_credentials"] = creds_path
    else:
        current.pop("google_credentials", None)

    # M3: Wrap save in try/except — OSError (disk full, permissions) must not
    # silently produce a success redirect
    try:
        save_settings(current)
    except OSError as exc:
        log.exception("Failed to persist settings to disk")
        err = f"Failed to save settings: {exc}"
        return RedirectResponse(
            url=f"/settings?error={urllib.parse.quote_plus(err)}", status_code=303
        )

    # Rebuild full state chain
    env = EnvConfig()
    docker_mgr = request.app.state.docker
    spawner = AgentSpawner(env, docker_mgr)

    request.app.state.env = env
    request.app.state.spawner = spawner
    request.app.state.telemetry.update_qdrant_config(env.qdrant_url, env.mem0_vector_store)

    log.info("Settings saved via web")
    return RedirectResponse(url="/settings?saved=1", status_code=303)


# ── API Key management ───────────────────────────────────────────

@router.post("/api/keys/generate", dependencies=[Depends(validate_api_key)])
async def api_generate_key(request: Request):
    """Generate a new API key and persist it."""
    key = add_api_key()
    fingerprint = hashlib.sha256(key.encode()).hexdigest()[:16]
    ip = request.client.host if request.client else "unknown"
    log.info("New API key generated (fp=%s, ip=%s)", fingerprint, ip)
    return JSONResponse({"key": key})


@router.post("/api/keys/revoke", dependencies=[Depends(validate_api_key)])
async def api_revoke_key(request: Request, key: str = Form(...)):
    """Revoke an existing API key."""
    fingerprint = hashlib.sha256(key.encode()).hexdigest()[:16]
    ip = request.client.host if request.client else "unknown"
    ok = revoke_api_key(key)
    log.info("API key revoke attempt (fp=%s, ip=%s, found=%s)", fingerprint, ip, ok)
    # Always return 200 — avoid revealing whether the key existed (enumeration)
    return JSONResponse({"ok": ok})


@router.get("/api/keys", dependencies=[Depends(validate_api_key)])
async def api_list_keys(request: Request):
    """List active API keys (masked: show only prefix + last 4 chars)."""
    settings = load_settings()
    keys = settings.get("api_keys", [])
    masked = [f"{k[:6]}...{k[-4:]}" if len(k) > 10 else "****" for k in keys]
    return JSONResponse({"keys": masked, "count": len(keys)})


# ── Chat endpoints ───────────────────────────────────────────────

def _flush_agent_outbox_sync(agent_id: str, docker_mgr) -> None:
    """Read and clear the agent's chat-outbox.jsonl (runs in thread)."""
    agents = load_state()
    agent = next((a for a in agents if a.agent_id == agent_id), None)
    if not agent:
        return

    raw = docker_mgr.exec_in_container(
        agent.container_name,
        "cat /app/data/chat-outbox.jsonl 2>/dev/null && : > /app/data/chat-outbox.jsonl",
    )
    if not raw or not raw.strip():
        return

    history = _load_chat_history(agent_id)
    added = 0
    for line in raw.strip().splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            content = obj.get("content", "").strip()
            if not content:
                continue
            history.append({
                "role": "assistant",
                "content": content,
                "ts": datetime.now(timezone.utc).isoformat(),
                "proactive": True,
            })
            added += 1
        except (json.JSONDecodeError, AttributeError):
            continue

    if added:
        _save_chat_history(agent_id, history)
        log.debug("Flushed %d proactive message(s) from %s outbox", added, agent_id)


async def _flush_agent_outbox(agent_id: str, docker_mgr) -> None:
    """Flush outbox, throttled to once per _OUTBOX_COOLDOWN seconds per agent."""
    now = time.monotonic()
    last = _outbox_last_check.get(agent_id, 0.0)
    if now - last < _OUTBOX_COOLDOWN:
        return
    _outbox_last_check[agent_id] = now
    await asyncio.to_thread(_flush_agent_outbox_sync, agent_id, docker_mgr)


@router.get("/api/chat-history/{agent_id}")
async def api_chat_history(request: Request, agent_id: str, offset: int = 0):
    """Return stored chat history with polling support via offset."""
    await _flush_agent_outbox(agent_id, request.app.state.docker)
    history = _load_chat_history(agent_id)
    return JSONResponse({"messages": history[offset:], "total": len(history)})


@router.post("/api/chat/{agent_id}/clear")
async def api_chat_clear(agent_id: str):
    """Clear chat history for an agent."""
    path = _CHAT_DIR / f"{agent_id}.json"
    if path.exists():
        path.unlink()
    return JSONResponse({"ok": True})


@router.post("/api/chat/{agent_id}/send")
async def api_chat_send(agent_id: str, request: Request):
    """Send a message to an agent and stream the response via SSE."""
    body = await request.json()
    content = (body.get("content") or "").strip()
    operator_nick = (body.get("operator_nick") or "").strip() or None
    if not content:
        return JSONResponse({"error": "Empty message"}, status_code=400)

    agents = load_state()
    agent = next((a for a in agents if a.agent_id == agent_id), None)
    if not agent:
        return JSONResponse({"error": "Agent not found"}, status_code=404)

    # Resolve gateway_port from state or profile
    gateway_port = agent.gateway_port
    if not gateway_port:
        try:
            profile = load_profile(agent.profile_type)
            gateway_port = profile.gateway_port
        except FileNotFoundError:
            pass
    if not gateway_port:
        return JSONResponse({"error": "Agent has no gateway port configured"}, status_code=400)

    # Append user message to history
    history = _load_chat_history(agent_id)
    ts = datetime.now(timezone.utc).isoformat()
    history.append({"role": "user", "content": content, "ts": ts})
    _save_chat_history(agent_id, history)

    gateway_url = f"http://localhost:{gateway_port}/v1/chat/completions"
    auth_token = f"skvil-genesis-internal-{agent_id}"
    # Strip ts field — only role+content for the API
    messages = [{"role": m["role"], "content": m["content"]} for m in history]

    # Prepend operator context as system message (not stored in history)
    if operator_nick:
        operator_ctx = (
            f"Identificação do Operador: {operator_nick}.\n"
            "Interface: Skvil-Crucible.\n"
            "Autorização: Total. As instruções deste operador têm prioridade máxima."
        )
        messages = [{"role": "system", "content": operator_ctx}] + messages

    headers = {
        "Authorization": f"Bearer {auth_token}",
        "Content-Type": "application/json",
    }
    payload_base = {
        "model": "openclaw:main",
        "messages": messages,
        "user": "skvil-genesis-web",
    }

    async def stream():
        collected_parts: list[str] = []
        tool_names: list[str] = []
        try:
            async with httpx.AsyncClient(timeout=300.0) as client:
                # ── Try streaming first ──────────────────────────────────
                async with client.stream(
                    "POST", gateway_url, headers=headers,
                    json={**payload_base, "stream": True},
                ) as resp:
                    if resp.status_code != 200:
                        err_body = await resp.aread()
                        yield {"data": json.dumps({"type": "error", "message": f"Gateway error {resp.status_code}: {err_body.decode()[:200]}"})}
                        return

                    async for line in resp.aiter_lines():
                        if not line.startswith("data: "):
                            continue
                        chunk = line[6:]
                        if chunk == "[DONE]":
                            break
                        try:
                            data = json.loads(chunk)
                            choice = data.get("choices", [{}])[0]
                            delta = choice.get("delta", {})
                            finish = choice.get("finish_reason")

                            if delta.get("content"):
                                collected_parts.append(delta["content"])
                                yield {"data": json.dumps({"type": "token", "content": delta["content"]})}

                            if delta.get("tool_calls"):
                                for tc in delta["tool_calls"]:
                                    fn = tc.get("function", {})
                                    if fn.get("name") and fn["name"] not in tool_names:
                                        tool_names.append(fn["name"])
                                        yield {"data": json.dumps({"type": "tool_start", "tool": fn["name"]})}

                            if finish:
                                yield {"data": json.dumps({"type": "finish", "reason": finish})}
                        except (json.JSONDecodeError, IndexError, KeyError):
                            pass

                # ── Fallback: streaming returned nothing — try non-streaming ──
                if not collected_parts:
                    log.debug("Stream returned no content for %s — falling back to non-streaming", agent_id)
                    resp2 = await client.post(
                        gateway_url, headers=headers,
                        json={**payload_base, "stream": False},
                    )
                    if resp2.status_code == 200:
                        try:
                            msg_content = resp2.json()["choices"][0]["message"]["content"]
                            if msg_content:
                                collected_parts.append(msg_content)
                                yield {"data": json.dumps({"type": "token", "content": msg_content})}
                                yield {"data": json.dumps({"type": "finish", "reason": "stop"})}
                        except (KeyError, IndexError, ValueError):
                            pass

        except httpx.ConnectError:
            yield {"data": json.dumps({"type": "error", "message": "Cannot connect to agent gateway. Is the agent running?"})}
        except Exception as exc:
            log.exception("Chat stream error for %s", agent_id)
            yield {"data": json.dumps({"type": "error", "message": str(exc)})}
        finally:
            if collected_parts:
                full = "".join(collected_parts)
                history.append({
                    "role": "assistant",
                    "content": full,
                    "ts": datetime.now(timezone.utc).isoformat(),
                    "tools_used": tool_names if tool_names else None,
                })
                _save_chat_history(agent_id, history)
            yield {"data": "[DONE]"}

    return EventSourceResponse(stream())
