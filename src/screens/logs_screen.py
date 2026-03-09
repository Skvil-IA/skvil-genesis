"""Container logs viewer screen."""

from __future__ import annotations

from textual.app import ComposeResult
from textual.binding import Binding
from textual.screen import Screen
from textual.widgets import Footer, Header, Static, TextArea


class LogsScreen(Screen):
    """Display container logs for an agent."""

    BINDINGS = [
        Binding("escape", "back", "Back"),
        Binding("r", "refresh", "Refresh"),
    ]

    def __init__(self, agent_id: str) -> None:
        super().__init__()
        self.agent_id = agent_id

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static(f"Logs: {self.agent_id}", id="title")
        yield TextArea(read_only=True, id="log-area")
        yield Footer()

    def on_mount(self) -> None:
        self._load_logs()

    def _load_logs(self) -> None:
        area = self.query_one("#log-area", TextArea)
        try:
            from ..config import load_state
            container_name = None
            for a in load_state():
                if a.agent_id == self.agent_id:
                    container_name = a.container_name
                    break
            if container_name:
                logs = self.app._docker.get_logs(container_name, tail=200) or "No logs available"
            else:
                logs = f"Agent {self.agent_id} not found in state"
        except Exception as e:
            logs = f"Error fetching logs: {e}"
        area.load_text(logs)

    def action_refresh(self) -> None:
        self._load_logs()

    def action_back(self) -> None:
        self.app.pop_screen()
