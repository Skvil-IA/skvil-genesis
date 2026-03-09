"""Main dashboard screen — shows running agents in a table."""

from __future__ import annotations

from textual.app import ComposeResult
from textual.binding import Binding
from textual.screen import Screen
from textual.widgets import DataTable, Footer, Header, Static

from ..config import load_state


class MainScreen(Screen):
    """Dashboard showing all spawned agents."""

    BINDINGS = [
        Binding("s", "spawn", "Spawn Agent"),
        Binding("d", "destroy", "Destroy"),
        Binding("l", "logs", "Logs"),
        Binding("enter", "detail", "Details"),
        Binding("r", "refresh", "Refresh"),
        Binding("b", "build", "Build Image"),
        Binding("q", "quit", "Quit"),
    ]

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static("skvil-genesis — OpenClaw Agent Manager", id="title")
        yield DataTable(id="agents-table")
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one("#agents-table", DataTable)
        table.add_columns(
            "Agent ID", "Name", "Type", "Role", "LLM", "Rooms", "Status"
        )
        table.cursor_type = "row"
        self._refresh_table()

    def _refresh_table(self) -> None:
        table = self.query_one("#agents-table", DataTable)
        table.clear()
        agents = load_state()
        if not agents:
            return
        for a in agents:
            # Check actual container status
            docker_status = self._get_docker_status(a.container_name)
            display_status = docker_status or a.status
            table.add_row(
                a.agent_id,
                a.agent_name,
                a.profile_type,
                a.role_id,
                f"{a.llm_provider}/{a.llm_model}",
                ", ".join(a.rooms),
                display_status,
                key=a.agent_id,
            )

    def _get_docker_status(self, container_name: str) -> str | None:
        """Try to get live Docker container status."""
        try:
            return self.app._docker.get_container_status(container_name)
        except Exception:
            return None

    def _get_selected_agent_id(self) -> str | None:
        table = self.query_one("#agents-table", DataTable)
        if table.row_count == 0:
            return None
        row_key = table.coordinate_to_cell_key(table.cursor_coordinate).row_key
        return str(row_key.value) if row_key else None

    def action_spawn(self) -> None:
        from .spawn_screen import SpawnScreen
        self.app.push_screen(SpawnScreen())

    def action_destroy(self) -> None:
        agent_id = self._get_selected_agent_id()
        if agent_id:
            self.app.run_destroy(agent_id)
            self._refresh_table()

    def action_logs(self) -> None:
        agent_id = self._get_selected_agent_id()
        if agent_id:
            from .logs_screen import LogsScreen
            self.app.push_screen(LogsScreen(agent_id))

    def action_detail(self) -> None:
        agent_id = self._get_selected_agent_id()
        if agent_id:
            from .detail_screen import DetailScreen
            self.app.push_screen(DetailScreen(agent_id))

    def action_refresh(self) -> None:
        self._refresh_table()

    def action_build(self) -> None:
        self.app.run_build()

    def action_quit(self) -> None:
        self.app.exit()
