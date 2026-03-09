"""Spawn wizard screen — select type, name, LLM, confirm."""

from __future__ import annotations

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.screen import Screen
from textual.widgets import Button, Footer, Header, Input, Label, Select, Static

from ..config import list_profiles, load_profile


class SpawnScreen(Screen):
    """Wizard to spawn a new agent."""

    BINDINGS = [
        Binding("escape", "cancel", "Cancel"),
    ]

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static("Spawn New Agent", id="title")
        with Vertical(id="form"):
            yield Label("Agent Type:")
            profiles = list_profiles()
            options = [(p, p) for p in profiles]
            yield Select(options, id="type-select", prompt="Select type...")

            yield Label("Agent Name (optional):")
            yield Input(placeholder="Auto-generated if empty", id="name-input")

            yield Label("LLM Provider:")
            yield Select(
                [("arca-gateway", "arca-gateway"), ("vertex", "vertex"), ("deepseek", "deepseek"), ("openai", "openai"), ("anthropic", "anthropic")],
                id="llm-provider",
                prompt="Use profile default",
                allow_blank=True,
            )

            yield Label("LLM Model (optional override):")
            yield Input(placeholder="Use profile default", id="llm-model-input")

            yield Static("", id="preview")
            yield Button("Spawn", variant="primary", id="spawn-btn")
            yield Button("Cancel", variant="default", id="cancel-btn")
        yield Footer()

    def on_select_changed(self, event: Select.Changed) -> None:
        if event.select.id == "type-select" and event.value != Select.BLANK:
            try:
                profile = load_profile(str(event.value))
                preview = self.query_one("#preview", Static)
                preview.update(
                    f"  Profile: {profile.type}\n"
                    f"  Role: {profile.role.name}\n"
                    f"  LLM: {profile.llm.provider}/{profile.llm.model}\n"
                    f"  Rooms: {', '.join(profile.rooms)}\n"
                    f"  Memory: {profile.container.memory_limit} | CPU: {profile.container.cpu_limit}"
                )
            except Exception:
                pass

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "cancel-btn":
            self.app.pop_screen()
            return

        if event.button.id == "spawn-btn":
            type_select = self.query_one("#type-select", Select)
            if type_select.value == Select.BLANK:
                self.notify("Please select an agent type", severity="error")
                return

            profile_type = str(type_select.value)
            name_input = self.query_one("#name-input", Input)
            name = name_input.value.strip() or None

            llm_override = {}
            provider_select = self.query_one("#llm-provider", Select)
            if provider_select.value != Select.BLANK:
                llm_override["provider"] = str(provider_select.value)
            model_input = self.query_one("#llm-model-input", Input)
            if model_input.value.strip():
                llm_override["model"] = model_input.value.strip()

            self.app.pop_screen()
            self.app.run_spawn(profile_type, name, llm_override or None)

    def action_cancel(self) -> None:
        self.app.pop_screen()
