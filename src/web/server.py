"""FastAPI application for skvil-genesis web dashboard."""

from __future__ import annotations

import asyncio
import logging
import time
import urllib.parse
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request as StarletteRequest

from ..agent_spawner import AgentSpawner
from ..config import EnvConfig, load_state
from ..docker_manager import DockerManager
from ..telemetry_cache import TelemetryCache
from ..usage_tracker import UsageTracker

log = logging.getLogger(__name__)

TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"
STATIC_DIR = Path(__file__).resolve().parent.parent / "static"

# Paths that bypass session auth (login page itself, static assets, v1 API has its own Bearer auth)
_AUTH_EXEMPT_EXACT = frozenset({"/login", "/logout"})
_AUTH_EXEMPT_PREFIXES = ("/static/", "/api/v1/")


class SessionAuthMiddleware(BaseHTTPMiddleware):
    """Redirect unauthenticated requests to /login when DASHBOARD_PASSWORD is set."""

    async def dispatch(self, request: StarletteRequest, call_next):
        password: str = getattr(request.app.state, "dashboard_password", "")
        if not password:
            return await call_next(request)

        path = request.url.path
        if path in _AUTH_EXEMPT_EXACT or any(path.startswith(p) for p in _AUTH_EXEMPT_PREFIXES):
            return await call_next(request)

        from .auth import SESSION_COOKIE, verify_session_token
        token = request.cookies.get(SESSION_COOKIE, "")
        if token and verify_session_token(token, password):
            return await call_next(request)

        if request.method == "GET":
            next_url = urllib.parse.quote(request.url.path, safe="")
            return RedirectResponse(f"/login?next={next_url}", status_code=302)
        return JSONResponse({"detail": "Authentication required"}, status_code=401)


async def _ttl_cleanup(app: FastAPI, interval: int = 60):
    """Destroy agents whose TTL has expired."""
    _ttl_failures: dict[str, int] = {}
    while True:
        await asyncio.sleep(interval)
        try:
            from ..config import load_state

            now = time.time()
            agents = load_state()
            expired = [
                a for a in agents
                if a.ttl_minutes
                and a.spawned_at
                and (now - a.spawned_at) >= a.ttl_minutes * 60
            ]
            if expired:
                spawner = app.state.spawner
                for agent in expired:
                    agent_id = agent.agent_id
                    failures = _ttl_failures.get(agent_id, 0)
                    if failures >= 5:
                        log.critical(
                            "TTL cleanup: skipping %s — %d consecutive failures, manual intervention required",
                            agent_id, failures,
                        )
                        continue
                    try:
                        await spawner.destroy(agent_id)
                        app.state.usage.clear_cache(agent_id)
                        _ttl_failures.pop(agent_id, None)
                        log.info(
                            "TTL expired: destroyed %s (ttl=%dm, age=%.1fm)",
                            agent_id,
                            agent.ttl_minutes,
                            (now - agent.spawned_at) / 60,
                        )
                    except Exception:
                        _ttl_failures[agent_id] = failures + 1
                        log.exception("TTL cleanup: failed to destroy %s", agent_id)
        except Exception:
            log.exception("TTL cleanup task failed")


async def _warm_pool_replenish(app: FastAPI, interval: int = 30):
    """Maintain pre-warmed agent pool at target levels defined in WARM_POOL env var."""
    while True:
        await asyncio.sleep(interval)
        try:
            env: EnvConfig = app.state.env
            warm_pool_cfg = env.warm_pool
            if not warm_pool_cfg:
                continue

            spawner = app.state.spawner
            for profile_type, target in warm_pool_cfg.items():
                while True:
                    # Reload state before each spawn to prevent over-provisioning
                    # when concurrent requests or previous spawns have already filled the pool.
                    agents = load_state()
                    current_count = sum(
                        1 for a in agents
                        if a.pool_slot == profile_type and a.status == "running"
                    )
                    if current_count >= target:
                        break
                    try:
                        agent = await spawner.spawn(
                            profile_type,
                            name=f"[pool] {profile_type}",
                            pool_slot=profile_type,
                        )
                        log.info(
                            "Warm pool: spawned %s for pool slot=%s",
                            agent.agent_id,
                            profile_type,
                        )
                    except Exception:
                        log.exception("Warm pool: failed to spawn for type=%s", profile_type)
                        break  # don't hammer on repeated failures
        except Exception:
            log.exception("Warm pool replenish task failed")


async def _auto_reconcile(app: FastAPI, interval: int = 60):
    """Periodic reconcile: detect and restart exited containers automatically."""
    restart_history: dict[str, list[float]] = {}

    while True:
        await asyncio.sleep(interval)
        try:
            spawner = app.state.spawner
            docker_mgr = app.state.docker
            result = await asyncio.to_thread(spawner.reconcile)

            now = time.time()
            restarted = []

            for change in result.get("updated", []):
                agent_id = change["agent_id"]
                new_status = change["new_status"]

                if new_status == "exited":
                    # Skip agents that were intentionally stopped by the user
                    if change["old_status"] == "stopped":
                        continue

                    # Cooldown: max 3 restarts in 5 min window
                    history = restart_history.get(agent_id, [])
                    history = [t for t in history if now - t < 300]

                    if len(history) >= 3:
                        log.warning(
                            "Auto-recovery: skipping %s (restart loop, %d restarts in 5min)",
                            agent_id, len(history),
                        )
                        continue

                    # Restart the container
                    from ..config import load_state, update_agent_status

                    agents = load_state()
                    agent = next((a for a in agents if a.agent_id == agent_id), None)
                    if agent:
                        try:
                            started = docker_mgr.start_container(agent.container_name)
                            if started:
                                update_agent_status(agent_id, "running")
                                history.append(now)
                                restart_history[agent_id] = history
                                restarted.append(agent_id)
                                log.info("Auto-recovery: restarted %s", agent_id)
                        except Exception as e:
                            log.warning(
                                "Auto-recovery: failed to restart %s: %s",
                                agent_id, e,
                            )

                elif new_status == "lost":
                    log.warning(
                        "Auto-recovery: agent %s is lost (container removed), needs manual re-spawn",
                        agent_id,
                    )

            app.state.last_reconcile = {
                "timestamp": now,
                "result": result,
                "restarted": restarted,
            }

        except Exception:
            log.exception("Auto-reconcile failed")


async def _telemetry_refresh_loop(app: FastAPI, interval: int = 3):
    """Periodically refresh telemetry from Docker containers.

    Agents are checked sequentially inside a single thread to avoid saturating
    the thread pool when many containers are running (container.stats() blocks
    ~1-2s per container waiting for the kernel stats cycle).
    """
    while True:
        await asyncio.sleep(interval)
        try:
            docker_mgr = app.state.docker
            agents = load_state()

            def _build_running_map():
                running = {}
                for a in agents:
                    # Sequential calls — avoids N parallel blocking Docker stats
                    if docker_mgr.get_container_status(a.container_name) == "running":
                        running[a.agent_id] = a.container_name
                return running

            running_map = await asyncio.to_thread(_build_running_map)
            if running_map:
                # Sync Qdrant config from env (picks up settings changes without restart)
                env = app.state.env
                tc = app.state.telemetry
                if tc.update_qdrant_config(env.qdrant_url, env.mem0_vector_store):
                    log.info("Telemetry Qdrant config synced: %s (%s)", env.qdrant_url, env.mem0_vector_store)

                await app.state.telemetry.refresh(running_map)
        except Exception:
            log.exception("Telemetry refresh failed")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Create shared components on startup, clean up on shutdown."""
    env = EnvConfig()
    docker_mgr = DockerManager(env.docker_image)
    spawner = AgentSpawner(env, docker_mgr)

    usage_tracker = UsageTracker(docker_mgr)
    telemetry = TelemetryCache(
        docker_mgr,
        mem0_poll_interval=env.mem0_poll_interval,
        qdrant_url=env.qdrant_url,
        mem0_vector_store=env.mem0_vector_store,
    )

    app.state.env = env
    app.state.docker = docker_mgr
    app.state.spawner = spawner
    app.state.usage = usage_tracker
    app.state.telemetry = telemetry
    app.state.templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
    app.state.last_reconcile = None
    app.state.dashboard_password = env.dashboard_password
    if env.dashboard_password:
        log.info("Dashboard password auth enabled")

    reconcile_task = asyncio.create_task(_auto_reconcile(app))
    telemetry_task = asyncio.create_task(_telemetry_refresh_loop(app, interval=env.telemetry_interval))
    ttl_task = asyncio.create_task(_ttl_cleanup(app))
    pool_task = asyncio.create_task(_warm_pool_replenish(app))
    if env.warm_pool:
        log.info("Warm pool enabled: %s", env.warm_pool)
    log.info("Web dashboard started — http://0.0.0.0:8180")
    yield

    pool_task.cancel()
    ttl_task.cancel()
    telemetry_task.cancel()
    reconcile_task.cancel()
    for task in (pool_task, ttl_task, telemetry_task, reconcile_task):
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass
    docker_mgr.close()
    log.info("Web dashboard stopped")


app = FastAPI(title="skvil-genesis", lifespan=lifespan)

app.add_middleware(SessionAuthMiddleware)

# Serve vendored static assets (CSS, JS)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

# Import and include routers
from .routes import router as pages_router  # noqa: E402
from .api import router as api_router  # noqa: E402
from .v1 import router as v1_router  # noqa: E402

app.include_router(pages_router)
app.include_router(api_router)
app.include_router(v1_router)
