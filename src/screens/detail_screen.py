"""Agent detail screen — shows full agent info."""

from __future__ import annotations

from textual.app import ComposeResult
from textual.binding import Binding
from textual.screen import Screen
from textual.widgets import Footer, Header, Static

from ..config import load_state


class DetailScreen(Screen):
    """Show detailed information about a spawned agent."""

    BINDINGS = [
        Binding("escape", "back", "Back"),
        Binding("l", "logs", "Logs"),
        Binding("d", "destroy", "Destroy"),
    ]

    def __init__(self, agent_id: str) -> None:
        super().__init__()
        self.agent_id = agent_id

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static(f"Agent Details: {self.agent_id}", id="title")
        yield Static("", id="details")
        yield Footer()

    def on_mount(self) -> None:
        self._render_details()

    def _render_details(self) -> None:
        detail_widget = self.query_one("#details", Static)
        agent = None
        for a in load_state():
            if a.agent_id == self.agent_id:
                agent = a
                break

        if not agent:
            detail_widget.update(f"Agent {self.agent_id} not found in state.")
            return

        # Try to get live Docker status
        docker_status = self.app._docker.get_container_status(agent.container_name) or "not found"

        text = (
            f"  Agent ID:       {agent.agent_id}\n"
            f"  Name:           {agent.agent_name}\n"
            f"  Profile Type:   {agent.profile_type}\n"
            f"  Role:           {agent.role_id}\n"
            f"  WS Token:       {agent.ws_token[:12]}...\n"
            f"  Container:      {agent.container_name} ({agent.container_id})\n"
            f"  Docker Status:  {docker_status}\n"
            f"  State Status:   {agent.status}\n"
            f"  LLM:            {agent.llm_provider}/{agent.llm_model}\n"
            f"  Rooms:          {', '.join(agent.rooms)}\n"
        )
        detail_widget.update(text)

    def action_logs(self) -> None:
        from .logs_screen import LogsScreen
        self.app.push_screen(LogsScreen(self.agent_id))

    def action_destroy(self) -> None:
        self.app.run_destroy(self.agent_id)
        self.app.pop_screen()

    def action_back(self) -> None:
        self.app.pop_screen()
