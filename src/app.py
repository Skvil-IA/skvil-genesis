"""skvil-genesis — OpenClaw Agent Manager (TUI + CLI)."""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys

from textual.app import App

from .agent_spawner import AgentSpawner
from .config import EnvConfig, load_state
from .docker_manager import DockerManager

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
log = logging.getLogger("skvil-genesis")


# -- Shared setup -------------------------------------------------------------

def _make_components() -> tuple[EnvConfig, DockerManager, AgentSpawner]:
    env = EnvConfig()
    docker_mgr = DockerManager(env.docker_image)
    spawner = AgentSpawner(env, docker_mgr)
    return env, docker_mgr, spawner


# -- TUI App ------------------------------------------------------------------

class ArcaApp(App):
    """Textual TUI for skvil-genesis."""

    TITLE = "skvil-genesis"
    CSS = """
    #title {
        dock: top;
        text-align: center;
        padding: 1;
        background: $primary;
        color: $text;
    }
    #agents-table {
        height: 1fr;
    }
    #form {
        padding: 1 2;
    }
    #preview {
        margin: 1 0;
        padding: 1;
        background: $surface;
    }
    #details {
        padding: 1 2;
    }
    #log-area {
        height: 1fr;
    }
    """

    def __init__(self) -> None:
        super().__init__()
        self._env, self._docker, self._spawner = _make_components()

    def on_mount(self) -> None:
        from .screens.main_screen import MainScreen
        self.push_screen(MainScreen())

    def run_spawn(self, profile_type: str, name: str | None, llm_override: dict | None) -> None:
        """Trigger spawn from any screen (called by SpawnScreen)."""
        async def _do_spawn():
            try:
                self.notify(f"Spawning {profile_type} agent...")
                agent = await self._spawner.spawn(profile_type, name, llm_override)
                self.notify(f"Agent spawned: {agent.agent_name} ({agent.agent_id})")
            except Exception as e:
                self.notify(f"Spawn failed: {e}", severity="error")
                log.exception("Spawn failed")
            # Refresh main screen
            screen = self.screen
            if hasattr(screen, "_refresh_table"):
                screen._refresh_table()

        asyncio.ensure_future(_do_spawn())

    def run_destroy(self, agent_id: str) -> None:
        """Trigger destroy from any screen."""
        async def _do_destroy():
            try:
                self.notify(f"Destroying {agent_id}...")
                ok = await self._spawner.destroy(agent_id)
                if ok:
                    self.notify(f"Agent destroyed: {agent_id}")
                else:
                    self.notify(f"Agent not found: {agent_id}", severity="warning")
            except Exception as e:
                self.notify(f"Destroy failed: {e}", severity="error")
                log.exception("Destroy failed")
            screen = self.screen
            if hasattr(screen, "_refresh_table"):
                screen._refresh_table()

        asyncio.ensure_future(_do_destroy())

    def run_build(self) -> None:
        """Build Docker image."""
        try:
            self.notify("Building Docker image...")
            image_id, logs = self._docker.build_image()
            self.notify(f"Image built: {image_id}")
        except Exception as e:
            self.notify(f"Build failed: {e}", severity="error")
            log.exception("Build failed")


# -- CLI Mode -----------------------------------------------------------------

async def cli_spawn(args: argparse.Namespace) -> None:
    env, docker_mgr, spawner = _make_components()

    llm_override = {}
    if args.llm_provider:
        llm_override["provider"] = args.llm_provider
    if args.llm_model:
        llm_override["model"] = args.llm_model

    try:
        agent = await spawner.spawn(args.type, args.name, llm_override or None)
        print(f"Agent spawned: {agent.agent_name} ({agent.agent_id})")
        print(f"  Container: {agent.container_name}")
        print(f"  Rooms: {', '.join(agent.rooms)}")
    except Exception as e:
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(1)


async def cli_destroy(args: argparse.Namespace) -> None:
    env, docker_mgr, spawner = _make_components()
    try:
        ok = await spawner.destroy(args.agent_id)
        if ok:
            print(f"Agent destroyed: {args.agent_id}")
        else:
            print(f"Agent not found: {args.agent_id}", file=sys.stderr)
            sys.exit(1)
    except Exception as e:
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(1)


def cli_list(_args: argparse.Namespace) -> None:
    agents = load_state()
    if not agents:
        print("No agents spawned.")
        return
    fmt = "{:<20} {:<18} {:<12} {:<12} {:<10}"
    print(fmt.format("AGENT ID", "NAME", "TYPE", "ROLE", "STATUS"))
    print("-" * 72)
    for a in agents:
        print(fmt.format(a.agent_id, a.agent_name, a.profile_type, a.role_id, a.status))


def cli_logs(args: argparse.Namespace) -> None:
    _, docker_mgr, spawner = _make_components()
    logs = spawner.get_logs(args.agent_id, tail=args.tail)
    if logs is None:
        print(f"Agent not found: {args.agent_id}", file=sys.stderr)
        sys.exit(1)
    print(logs)


def cli_build(_args: argparse.Namespace) -> None:
    _, docker_mgr, _ = _make_components()
    try:
        image_id, logs = docker_mgr.build_image()
        for line in logs:
            print(line)
        print(f"\nImage built: {image_id}")
    except RuntimeError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(1)


def cli_profiles(_args: argparse.Namespace) -> None:
    from .config import list_profiles, load_profile
    profiles = list_profiles()
    if not profiles:
        print("No profiles found.")
        return
    for name in profiles:
        try:
            p = load_profile(name)
            print(f"  {name:<12} {p.description}  (LLM: {p.llm.provider}/{p.llm.model})")
        except Exception as e:
            print(f"  {name:<12} ERROR: {e}")


# -- Entry point --------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(
        prog="skvil-genesis",
        description="OpenClaw Agent Manager — spawn AI agents in Docker",
    )
    sub = parser.add_subparsers(dest="command")

    # spawn
    sp_spawn = sub.add_parser("spawn", help="Spawn a new agent")
    sp_spawn.add_argument("--type", "-t", required=True, help="Profile type (developer, ceo, qa, etc.)")
    sp_spawn.add_argument("--name", "-n", help="Agent display name (auto-generated if omitted)")
    sp_spawn.add_argument("--llm-provider", help="Override LLM provider")
    sp_spawn.add_argument("--llm-model", help="Override LLM model")

    # destroy
    sp_destroy = sub.add_parser("destroy", help="Destroy an agent")
    sp_destroy.add_argument("agent_id", help="Agent ID to destroy")

    # list
    sub.add_parser("list", help="List all spawned agents")

    # logs
    sp_logs = sub.add_parser("logs", help="View agent container logs")
    sp_logs.add_argument("agent_id", help="Agent ID")
    sp_logs.add_argument("--tail", type=int, default=100, help="Number of log lines")

    # build
    sub.add_parser("build", help="Build the Docker image")

    # profiles
    sub.add_parser("profiles", help="List available agent profiles")

    # web
    sp_web = sub.add_parser("web", help="Launch web dashboard")
    sp_web.add_argument("--host", default="0.0.0.0", help="Bind host (default: 0.0.0.0)")
    sp_web.add_argument("--port", "-p", type=int, default=8180, help="Bind port (default: 8180)")

    args = parser.parse_args()

    if args.command is None:
        # No subcommand -> launch TUI
        app = ArcaApp()
        app.run()
    elif args.command == "spawn":
        asyncio.run(cli_spawn(args))
    elif args.command == "destroy":
        asyncio.run(cli_destroy(args))
    elif args.command == "list":
        cli_list(args)
    elif args.command == "logs":
        cli_logs(args)
    elif args.command == "build":
        cli_build(args)
    elif args.command == "profiles":
        cli_profiles(args)
    elif args.command == "web":
        import uvicorn
        uvicorn.run(
            "src.web.server:app",
            host=args.host,
            port=args.port,
            log_level="info",
        )
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
