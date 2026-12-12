"""Read-only preferences page that points users to the chat-pane settings."""

from qtpy.QtWidgets import QLabel, QVBoxLayout

from spyder.api.preferences import PluginConfigPage


class AIChatConfigPage(PluginConfigPage):
    """Keep Spyder Preferences aligned with the in-pane settings flow."""

    def setup_page(self):
        """Build the page: a bold title and a note on where settings live.

        Spyder calls this once when the Preferences dialog shows the page.
        All settings are edited in the chat pane, so the page has no
        options of its own.
        """
        layout = QVBoxLayout()

        # The title says where the settings are; the body names the menus.

        title = QLabel(
            "<b>AI Chat settings now live in the AI Chat pane.</b>"
        )
        title.setWordWrap(True)

        body = QLabel(
            "Use the AI Chat pane and open <b>Settings</b>. "
            "<b>Assistant Settings...</b> now holds chat/completion models, "
            "generation defaults, prompts, shortcuts, and the embedded MCP "
            "server settings. "
            "Use <b>Settings → Provider Profiles...</b> there to manage "
            "recognized OpenAI-compatible endpoints. "
            "The MCP tab includes copy-ready setup snippets and one-click "
            "launch buttons for Claude Code, Codex, and OpenCode."
        )
        body.setWordWrap(True)

        # Title above the body, pushed to the top of the page.
        layout.addWidget(title)
        layout.addWidget(body)
        layout.addStretch(1)
        self.setLayout(layout)
