"""Docker lifecycle management for OpenClaw agent containers."""

from __future__ import annotations

import logging
import subprocess
from collections.abc import Generator
from typing import Optional

import docker
from docker.errors import ImageNotFound, NotFound
from docker.models.containers import Container

from .config import DOCKER_DIR, ROOT_DIR

log = logging.getLogger(__name__)


SEARXNG_CONTAINER = "arca-searxng"
SEARXNG_IMAGE = "searxng/searxng:latest"


class DockerManager:
    """Manages Docker image builds and container lifecycle."""

    def __init__(self, image_name: str = "openclaw-agent:latest") -> None:
        self.image_name = image_name
        self.client = docker.from_env(timeout=180)

    def close(self) -> None:
        """Close the underlying Docker client connection."""
        try:
            self.client.close()
        except Exception:
            pass

    # ── Build ────────────────────────────────────────────────────

    def build_image(self, nocache: bool = False) -> tuple[str, list[str]]:
        """Build the openclaw-agent Docker image via docker CLI.

        Uses subprocess to avoid logging driver issues with the Python SDK.
        Returns (image_tag, build_log_lines).
        """
        log.info("Building Docker image: %s", self.image_name)

        cmd = [
            "docker", "build",
            "-t", self.image_name,
            "-f", str(DOCKER_DIR / "Dockerfile"),
            "--rm",
        ]
        if nocache:
            cmd.append("--no-cache")
        cmd.append(str(ROOT_DIR))

        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
        )

        build_logs = [
            line for line in result.stdout.splitlines() if line.strip()
        ]

        if result.returncode != 0:
            error_lines = result.stderr.splitlines()
            build_logs.extend(error_lines)
            raise RuntimeError(
                f"Docker build failed (exit {result.returncode}):\n"
                + "\n".join(error_lines[-20:])
            )

        log.info("Image built: %s", self.image_name)
        return self.image_name, build_logs

    def build_image_streaming(self, nocache: bool = False) -> Generator[str, None, None]:
        """Build the Docker image, yielding output lines as they arrive.

        Used by the web dashboard for SSE streaming.
        """
        log.info("Streaming build of Docker image: %s", self.image_name)

        proc = self.build_image_streaming_proc(nocache=nocache)

        for line in proc.stdout:
            stripped = line.rstrip()
            if stripped:
                yield stripped

        proc.wait()
        if proc.returncode != 0:
            raise RuntimeError(f"Docker build failed (exit {proc.returncode})")

        log.info("Streaming build completed: %s", self.image_name)

    def build_image_streaming_proc(self, nocache: bool = False) -> subprocess.Popen:
        """Start the Docker build subprocess and return the Popen handle.

        Callers can read from proc.stdout and terminate the process if needed.
        """
        cmd = [
            "docker", "build",
            "-t", self.image_name,
            "-f", str(DOCKER_DIR / "Dockerfile"),
            "--rm",
        ]
        if nocache:
            cmd.append("--no-cache")
        cmd.append(str(ROOT_DIR))

        return subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )

    def smoke_test_proc(self) -> subprocess.Popen:
        """Run the post-build smoke test in a temporary container.

        Mounts docker/smoke-test.sh and runs it inside the image.
        Returns a Popen handle for streaming stdout.
        """
        smoke_script = str(DOCKER_DIR / "smoke-test.sh")
        cmd = [
            "docker", "run", "--rm",
            "--entrypoint", "bash",
            "-v", f"{smoke_script}:/tmp/smoke-test.sh:ro",
            self.image_name,
            "-c", "tr -d '\\r' < /tmp/smoke-test.sh | bash",
        ]
        return subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )

    def image_exists(self) -> bool:
        try:
            self.client.images.get(self.image_name)
            return True
        except ImageNotFound:
            return False

    # ── Spawn ────────────────────────────────────────────────────

    def spawn_container(
        self,
        container_name: str,
        env_vars: dict[str, str],
        memory_limit: str = "2g",
        cpu_limit: str = "1.0",
        volumes: Optional[dict] = None,
        ports: Optional[dict] = None,
    ) -> Container:
        """Create and start an agent container.

        Args:
            container_name: Unique container name (e.g. arca-dev-a1b2c3)
            env_vars: Environment variables for the container
            memory_limit: Docker memory limit (e.g. "2g", "512m")
            cpu_limit: CPU limit as float string (e.g. "1.0", "0.5")
            volumes: Optional Docker volume mounts (host_path -> {bind, mode})
            ports: Optional port mappings (e.g. {"18789/tcp": 18789})
        """
        log.info("Spawning container: %s", container_name)

        # Convert cpu_limit to nano_cpus (1 CPU = 1e9 nano CPUs)
        nano_cpus = int(float(cpu_limit) * 1e9)

        container = self.client.containers.run(
            image=self.image_name,
            name=container_name,
            environment=env_vars,
            detach=True,
            restart_policy={"Name": "unless-stopped"},
            mem_limit=memory_limit,
            nano_cpus=nano_cpus,
            extra_hosts={"host.docker.internal": "host-gateway"},
            volumes=volumes or {},
            ports=ports or {},
        )

        log.info(
            "Container started: %s (%s)", container_name, container.short_id
        )
        return container

    # ── Lifecycle ────────────────────────────────────────────────

    def get_container(self, container_name: str) -> Optional[Container]:
        try:
            return self.client.containers.get(container_name)
        except NotFound:
            return None

    def start_container(self, container_name: str) -> bool:
        container = self.get_container(container_name)
        if not container:
            return False
        log.info("Starting container: %s", container_name)
        container.start()
        return True

    def stop_container(self, container_name: str, timeout: int = 10) -> bool:
        container = self.get_container(container_name)
        if not container:
            return False
        log.info("Stopping container: %s", container_name)
        container.stop(timeout=timeout)
        return True

    def remove_container(self, container_name: str, force: bool = True) -> bool:
        container = self.get_container(container_name)
        if not container:
            return False
        log.info("Removing container: %s", container_name)
        container.remove(force=force)
        return True

    def get_logs(
        self,
        container_name: str,
        tail: int = 100,
        follow: bool = False,
    ) -> str | None:
        """Get container logs. Returns None if container not found."""
        container = self.get_container(container_name)
        if not container:
            return None
        logs = container.logs(tail=tail, follow=follow)
        if isinstance(logs, bytes):
            return logs.decode("utf-8", errors="replace")
        return logs

    def get_container_status(self, container_name: str) -> Optional[str]:
        """Get container status string (running, exited, etc)."""
        container = self.get_container(container_name)
        if not container:
            return None
        container.reload()
        return container.status

    def get_container_health(self, container_name: str) -> Optional[str]:
        """Get container health status (starting, healthy, unhealthy, or None if no healthcheck)."""
        container = self.get_container(container_name)
        if not container:
            return None
        container.reload()
        health = container.attrs.get("State", {}).get("Health", {})
        return health.get("Status") if health else None

    # ── SearXNG management ────────────────────────────────────────

    def start_searxng(self, settings_path: str | None = None) -> str:
        """Start the SearXNG container. Returns container status."""
        existing = self.get_container(SEARXNG_CONTAINER)
        if existing:
            existing.reload()
            if existing.status == "running":
                return "running"
            existing.start()
            return "started"

        volumes = {}
        if settings_path:
            volumes[settings_path] = {"bind": "/etc/searxng/settings.yml", "mode": "ro"}

        self.client.containers.run(
            image=SEARXNG_IMAGE,
            name=SEARXNG_CONTAINER,
            detach=True,
            restart_policy={"Name": "unless-stopped"},
            ports={"8080/tcp": 8888},
            mem_limit="512m",
            nano_cpus=int(0.5 * 1e9),
            volumes=volumes,
        )
        return "started"

    def stop_searxng(self) -> bool:
        """Stop the SearXNG container."""
        return self.stop_container(SEARXNG_CONTAINER)

    def searxng_status(self) -> str:
        """Return SearXNG status: running, stopped, not_found."""
        c = self.get_container(SEARXNG_CONTAINER)
        if not c:
            return "not_found"
        c.reload()
        return c.status

    def get_container_stats(self, container_name: str) -> Optional[dict]:
        """Get real-time stats (CPU, RAM, network) from Docker.

        Returns a parsed dict or None if the container is not found/running.
        """
        container = self.get_container(container_name)
        if not container:
            return None
        container.reload()
        if container.status != "running":
            return None

        try:
            raw = container.stats(stream=False)
        except Exception:
            return None

        # ── CPU % ──
        cpu_delta = (
            raw.get("cpu_stats", {}).get("cpu_usage", {}).get("total_usage", 0)
            - raw.get("precpu_stats", {}).get("cpu_usage", {}).get("total_usage", 0)
        )
        sys_delta = (
            raw.get("cpu_stats", {}).get("system_cpu_usage", 0)
            - raw.get("precpu_stats", {}).get("system_cpu_usage", 0)
        )
        online_cpus = raw.get("cpu_stats", {}).get("online_cpus") or 1
        cpu_pct = (cpu_delta / sys_delta * online_cpus * 100.0) if sys_delta > 0 else 0.0

        # ── RAM ──
        mem = raw.get("memory_stats", {})
        ram_bytes = mem.get("usage", 0)
        ram_limit = mem.get("limit", 0)

        # ── Network I/O ──
        networks = raw.get("networks", {})
        rx = sum(n.get("rx_bytes", 0) for n in networks.values())
        tx = sum(n.get("tx_bytes", 0) for n in networks.values())

        # ── Uptime ──
        import re
        from datetime import datetime, timezone
        started_at = container.attrs.get("State", {}).get("StartedAt", "")
        uptime_s = 0
        if started_at:
            try:
                # Docker returns ISO format, strip nanoseconds beyond 6 digits
                started_at = re.sub(r"(\.\d{6})\d*", r"\1", started_at)
                dt = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
                uptime_s = int((datetime.now(timezone.utc) - dt).total_seconds())
            except Exception:
                pass

        return {
            "cpu_pct": round(cpu_pct, 1),
            "ram_mb": round(ram_bytes / 1048576, 1),
            "ram_limit_mb": round(ram_limit / 1048576, 1),
            "net_rx_bytes": rx,
            "net_tx_bytes": tx,
            "uptime_s": max(uptime_s, 0),
        }

    def get_recent_log_lines(self, container_name: str, tail: int = 15) -> list[str]:
        """Get the last N log lines from a container."""
        container = self.get_container(container_name)
        if not container:
            return []
        try:
            raw = container.logs(tail=tail, timestamps=False)
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8", errors="replace")
            return [line for line in raw.splitlines() if line.strip()]
        except Exception:
            return []

    def exec_in_container(self, container_name: str, command: str) -> str | None:
        """Execute a command inside a running container. Returns stdout or None on failure."""
        container = self.get_container(container_name)
        if not container:
            return None
        container.reload()
        if container.status != "running":
            return None
        try:
            exit_code, output = container.exec_run(
                ["sh", "-c", command],
                demux=True,
            )
            if exit_code == 0 and output[0]:
                return output[0].decode("utf-8", errors="replace")
            return None
        except Exception:
            return None

    def list_arca_containers(self) -> list[dict]:
        """List all containers with the arca- prefix."""
        containers = self.client.containers.list(all=True, filters={"name": "arca-"})
        result = []
        for c in containers:
            c.reload()
            result.append({
                "name": c.name,
                "id": c.short_id,
                "status": c.status,
                "image": c.image.tags[0] if c.image.tags else "unknown",
            })
        return result
