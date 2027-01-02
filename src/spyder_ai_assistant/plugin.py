"""Spyder AI Chat plugin — main plugin registration.

Registers the AI Chat dockable pane with Spyder's plugin system.
This is the entry point discovered by Spyder via the pyproject.toml
entry point: [spyder.plugins] ai_chat = "spyder_ai_assistant.plugin:AIChatPlugin"

Features:
- Dockable chat panel with streaming Ollama responses
- Right-click context menu actions (Ask AI, Explain, Fix, Add Docstring)
- Editor context (file content, selection, cursor) in the system prompt
- Code apply support from chat code blocks
- Ghost text inline completions (Cursor/VS Code Copilot style)
"""

import logging
import os
import time
from functools import partial
from uuid import uuid4

from qtpy.QtCore import QObject, Qt, QEvent, QTimer
from qtpy.QtGui import QTextCursor
from qtpy.QtWidgets import QApplication

from spyder.api.config.decorators import on_conf_change
from spyder.api.plugins import Plugins, SpyderDockablePlugin
from spyder.api.plugin_registration.decorators import (
    on_plugin_available,
    on_plugin_teardown,
)
from spyder.plugins.completion.api import CompletionRequestTypes

from spyder_ai_assistant.backend.chat_providers import probe_compatible_profile
from spyder_ai_assistant.mcp import (
    SpyderMCPBridge,
    SpyderMCPServer,
    build_mcp_endpoint_url,
    get_mcp_client_label,
    launch_mcp_client_in_terminal,
)
from spyder_ai_assistant.utils.context import (
    get_editor_context,
    get_toolbar_context,
    build_action_prompt,
)
from spyder_ai_assistant.utils.background_tools import BackgroundToolExecutor
from spyder_ai_assistant.utils.bounded_process import run_bounded_command
from spyder_ai_assistant.utils.tool_protocol import (
    TOOL_PROJECT_PROPOSE_EDIT,
    TOOL_SKILL_RUN_SCRIPT,
    is_project_edit_tool,
)
from spyder_ai_assistant.utils.skill_scripts import (
    SkillScriptError,
    bounded_script_limits,
    load_trust_state,
    record_script_trust,
    resolve_skill_script,
    save_trust_state,
    script_approval_needed,
    script_environment,
)
from spyder_ai_assistant.utils.skill_tools import SkillToolsService
from spyder_ai_assistant.widgets.skill_script_dialog import (
    SkillScriptDialog,
    build_script_refusal,
)
from spyder_ai_assistant.utils.context_service import EditorContextService
from spyder_ai_assistant.utils.project_files import (
    WalkBudget,
    enclosing_git_repo,
    walk_project_files,
)
from spyder_ai_assistant.utils.mentions import build_mention_entries
from spyder_ai_assistant.utils.spyder_plugins import (
    find_open_editor,
    resolve_editor_target,
    safe_get_plugin,
)
from spyder_ai_assistant.utils.project_edits import (
    ProjectEditError,
    build_edit_result,
    locate_edit_target,
    resolve_project_edit,
)
from spyder_ai_assistant.utils.project_tools import (
    ProjectToolsService,
    dispatch_chat_tool_request,
)
from spyder_ai_assistant.utils.chat_persistence import (
    get_chat_session_storage_path,
    load_chat_session_state,
    save_chat_session_state,
)
from spyder_ai_assistant.utils.assistant_settings import (
    ASSISTANT_APPEARANCE_KEYS,
    ASSISTANT_CONF_DEFAULTS,
    CHAT_BACKEND_OPTION_KEYS,
    COMPLETION_PROVIDER_OPTION_KEYS,
    GHOST_TEXT_OPTION_KEYS,
    AssistantSettings,
)
from spyder_ai_assistant.utils.code_apply import (
    APPLY_MODE_REPLACE,
    apply_hunks_to_editor,
    apply_reviewed_change,
)
from spyder_ai_assistant.utils.logging import configure_package_logging
from spyder_ai_assistant.utils.ui_tokens import ghost_palette
from spyder_ai_assistant.utils.runtime_context import RuntimeContextService
from spyder_ai_assistant.widgets.chat_widget import ChatWidget
from spyder_ai_assistant.widgets.config_page import AIChatConfigPage
from spyder_ai_assistant.widgets.code_apply_dialog import CodeApplyDialog
from spyder_ai_assistant.widgets.project_edit_dialog import ProjectEditDialog
from spyder_ai_assistant.widgets.inline_prompt_controller import InlinePromptController
from spyder_ai_assistant.widgets.ghost_text import (
    GhostTextManager,
    is_manual_completion_shortcut,
)

logger = logging.getLogger(__name__)

# Settings that hold API keys (the profiles also hold custom headers, which
# may carry one). Their values never go to the log.
_SECRET_SETTINGS = frozenset({"provider_profiles", "openai_compatible_api_key"})


def _loggable_setting(key, value):
    """Return a setting's value as it may appear in the log.

    Parameters
    ----------
    key : str
        Option name.
    value : object
        Its value.

    Returns
    -------
    str
        The value's ``repr``, or ``<hidden>`` for a setting that can hold
        an API key.
    """
    return "<hidden>" if key in _SECRET_SETTINGS else repr(value)


def _resolve_codeeditor_context_menu(codeeditor, editor_plugin, menu_id):
    """Return the context menu and the widget that should own its actions.

    Spyder <= 6.1.3 keeps one menu on each CodeEditor.  Spyder >= 6.1.4
    instead owns one shared editor menu on the Editor main widget.
    """
    legacy_menu = getattr(codeeditor, "menu", None)
    if legacy_menu is not None:
        return legacy_menu, codeeditor

    editor_widget = editor_plugin.get_widget()
    return editor_widget.get_menu(menu_id), editor_widget


class _ManualCompletionShortcutFilter(QObject):
    """Application-level fallback for the manual AI completion shortcut."""

    def __init__(self, plugin):
        """Attach the filter to the plugin.

        Parameters
        ----------
        plugin : AIChatPlugin
            The plugin that runs the manual completion.
        """
        super().__init__(plugin)
        self._plugin = plugin
        # Set when a ShortcutOverride was handled, so the KeyPress that Qt
        # sends next for the same key press is swallowed rather than run.
        self._shortcut_override_active = False

    def eventFilter(self, obj, event):
        """Forward Ctrl+Shift+Space when the active editor has focus.

        Parameters
        ----------
        obj : QObject
            The object the event is for; unused.
        event : QEvent
            The event.

        Returns
        -------
        bool
            True when the event was consumed.
        """
        del obj
        # Only key events, only the manual completion shortcut, and only
        # while an editor has focus are handled; everything else passes.
        if event.type() not in (QEvent.ShortcutOverride, QEvent.KeyPress):
            return False

        if not is_manual_completion_shortcut(event):
            return False

        if not self._plugin._editor_has_manual_completion_focus():
            return False

        # Claim the shortcut at the override stage, before Spyder's own
        # shortcut for the same keys can fire.
        if event.type() == QEvent.ShortcutOverride:
            self._shortcut_override_active = True
            logger.info(
                "Application-level manual AI completion shortcut override intercepted"
            )
            self._plugin._schedule_global_manual_completion_shortcut(
                source="app_shortcut_override"
            )
            return True

        # The KeyPress that follows a handled override is the same press.
        if self._shortcut_override_active:
            self._shortcut_override_active = False
            return True

        logger.info("Application-level manual AI completion keypress intercepted")
        self._plugin._schedule_global_manual_completion_shortcut(source="app_keypress")
        return True


def _lower_first(text):
    """Return ``text`` with its first letter in lower case, to go mid-sentence.

    Parameters
    ----------
    text : str
        The sentence.

    Returns
    -------
    str
        The same text with its first character lower-cased.
    """
    return text[:1].lower() + text[1:]


# The "@" list walks the project while the person types: a small budget,
# so a large tree is cut short instead of making the list wait.
MENTION_WALK_ENTRIES = 2_000
MENTION_WALK_SECONDS = 0.3


class AIChatPlugin(SpyderDockablePlugin):
    """SpyderDockablePlugin that provides the AI Chat pane.

    Creates a dockable chat panel that communicates with local Ollama
    models for AI-powered code assistance. The panel is tabified with
    the Help pane by default (right dock area).

    It integrates with the Editor plugin to:
    - Add right-click context menu actions on code editors
    - Include current file context in chat system prompts
    - Support inserting code blocks from chat responses into the editor
    """

    # --- Plugin identity ---
    NAME = "ai_chat"
    WIDGET_CLASS = ChatWidget
    CONF_WIDGET_CLASS = AIChatConfigPage

    # --- Plugin dependencies ---
    # Preferences is required for the configuration system.
    # Completions is optional — used to wire ghost text to the AI provider.
    REQUIRES = [Plugins.Preferences]
    # Editor and MainMenu are optional — used for context menu actions,
    # editor context awareness, and menu integration.
    # Projects is optional — used for project file tree context.
    # IPythonConsole is optional — used for live runtime context.
    # VariableExplorer is optional — used to mirror namespace filter settings.
    OPTIONAL = [
        Plugins.Editor,
        Plugins.MainMenu,
        Plugins.Completions,
        Plugins.Projects,
        Plugins.IPythonConsole,
        Plugins.VariableExplorer,
    ]

    # --- Pane positioning ---
    # Tabify with Help pane (typically in the right dock area)
    TABIFY = [Plugins.Help]

    # --- Configuration ---
    CONF_SECTION = "ai_chat"
    # CONF_DEFAULTS must be a list of (section_name, options_dict) tuples.
    # Spyder's PluginConfig._check_defaults validates this format.
    CONF_DEFAULTS = [
        ("ai_chat", dict(ASSISTANT_CONF_DEFAULTS)),
    ]
    CONF_VERSION = "0.1.0"

    # --- Plugin metadata ---

    @staticmethod
    def get_name():
        """Human-readable plugin name for menus and dialogs."""
        return "AI Chat"

    @staticmethod
    def get_description():
        """Plugin description shown in the plugin manager."""
        return (
            "AI chat and code completion using local Ollama models. "
            "Provides a chat panel for asking questions about code "
            "and getting AI-powered suggestions."
        )

    @classmethod
    def get_icon(cls):
        """Plugin icon for the View > Panes menu and dock title.

        Uses a Material Design chat icon from qtawesome (which Spyder
        depends on). Falls back to the built-in help icon if qtawesome
        doesn't have the requested icon.
        """
        try:
            import qtawesome as qta

            return qta.icon("mdi.chat-outline")
        except Exception:
            return cls.create_icon("help")

    # --- Plugin lifecycle ---

    def on_initialize(self):
        """Called after the plugin and widget are created.

        Connects the widget's code-apply preview signal to our handler,
        sets up the context provider, and initializes ghost text tracking.
        Also creates the tool services and the MCP bridge, hands the pane the
        callables it needs, and defers the slow steps (the MCP server start
        and restoring the chat session) to the first idle turn of the event
        loop so Spyder's startup is not held up.
        """
        # Configuration changes are applied in one debounced batch; a dict
        # (keys only) keeps each reaction once, in the order it was queued.
        self._closing = False
        self._conf_reactions = {}
        self._pending_appearance = {}
        self._conf_reaction_timer = QTimer(self)
        self._conf_reaction_timer.setSingleShot(True)
        self._conf_reaction_timer.timeout.connect(self._flush_conf_reactions)
        # Spyder redirects stdout to its internal console after startup, so
        # the rotating log file is the only durable evidence of plugin
        # behaviour in real sessions (validation harnesses rely on it too).
        configure_package_logging()

        widget = self.get_widget()

        # Connect code-apply preview signals from chat code blocks
        widget.sig_apply_code.connect(self._preview_apply_code_into_editor)
        # The inline prompt and the shared editor context service.
        self._init_editor_assistance(widget)
        # Ghost text, runtime context and manual completion state.
        self._init_completion_state()
        # Project, skill and background tool services for chat and MCP.
        self._init_tool_services(widget)
        # The MCP bridge now; the server itself on the first idle turn.
        self._init_mcp_bridge()

        # Give the pane its tool executor, runtime, MCP and provider hooks,
        # and keep its runtime display in step with the consoles.
        self._connect_pane_services(widget)
        self._runtime_context.sig_current_context_changed.connect(
            widget.update_runtime_context
        )
        self._runtime_context.sig_shell_targets_changed.connect(
            widget.update_runtime_shell_targets
        )
        widget.update_runtime_context(self._runtime_context.get_current_context())
        widget.update_runtime_shell_targets([], "")
        # The pane reports session changes; saving them is debounced.
        widget.set_session_state_changed_callback(self._schedule_chat_session_save)
        widget.set_session_scope_provider(self._get_chat_session_scope_info)

        # Chat session persistence: which project the open tabs belong to,
        # where they are stored, and a timer that batches saves.
        self._chat_session_project_path = None
        self._chat_session_storage_path = None
        self._chat_session_state_restored = False
        self._chat_session_save_timer = QTimer(self)
        self._chat_session_save_timer.setSingleShot(True)
        self._chat_session_save_timer.timeout.connect(self._flush_chat_session_state)
        self._install_manual_completion_shortcut_filter()
        QTimer.singleShot(0, self._restore_initial_chat_session_state)
        # Ordering marker: everything after this line in the log happened on
        # the event loop, not on Spyder's startup path. The embedded MCP
        # server's start is one of those deferred steps.
        logger.info("AI Chat plugin initialization finished; MCP server start deferred")

    def _init_editor_assistance(self, widget):
        """Create the inline prompt and the shared editor context service.

        Parameters
        ----------
        widget : ChatWidget
            The chat pane.
        """
        # The inline prompt in the editor: its requests go through this
        # pane's worker as detached requests, never as chat turns.
        self._inline_prompt = InlinePromptController(
            pane=widget,
            review=self._review_inline_answer,
            pause_ghost=self._pause_ghost_for_inline_prompt,
            resume_ghost=self._resume_ghost_for_inline_prompt,
            editor_context=self._inline_prompt_editor_context,
            tokens_provider=lambda: getattr(widget, "_ui_tokens", None),
            parent=widget,
        )

        # Shared cached context service — single access point for
        # editor/project context used by both chat and MCP.
        self._context_service = EditorContextService(
            editor_resolver=self._safe_get_editor_plugin,
            projects_resolver=self._safe_get_projects_plugin,
        )

        # Provide the widget with a callable that returns the current
        # editor context (file, selection, cursor). The widget calls
        # this on each message send to enrich the system prompt.
        widget.set_context_provider(self._context_service.get_full_context)

    def _init_completion_state(self):
        """Create the ghost text, runtime context and manual completion state."""
        # Ghost text managers: one per editor, keyed by the token stored on
        # the editor itself (see _ghost_token).
        self._ghost_managers = {}
        # Reverse map: filename → editor widget, for routing ghost text
        # from the completion provider to the correct editor.
        self._filename_to_editor = {}
        # Cached runtime context service keyed by active shellwidget.
        self._runtime_context = RuntimeContextService(self)
        # The live completion provider and the state of a manual request
        # (its id, the shortcut filter, and when and where it was last made).
        self._completion_provider_instance = None
        self._ghost_text_signal_provider = None
        self._manual_completion_req_id = -1
        self._manual_completion_filter = None
        self._manual_completion_dispatch_pending = False
        self._last_manual_completion_at = 0.0
        self._last_manual_completion_target = None

    def _init_tool_services(self, widget):
        """Create the project and skill tools and the background worker pool.

        Parameters
        ----------
        widget : ChatWidget
            The chat pane, which receives the skill and mention sources.
        """
        # Read-only project file/git tools, scoped to the project root and
        # shared by the chat request protocol and the MCP server.
        self._project_tools = ProjectToolsService(
            root_resolver=self._resolve_project_tools_root,
            enabled_resolver=lambda: bool(self.get_conf("project_tools_enabled", True)),
        )
        # Reads the files bundled with whichever skill the active chat tab
        # has attached, scoped to that skill's own directory.
        self._skill_tools = SkillToolsService(
            active_skill_resolver=self._resolve_active_skill_record,
            enabled_resolver=lambda: bool(self.get_conf("skills_enabled", True)),
        )
        # True while a script confirmation is on screen; a second request
        # is refused rather than stacking a dialog on the first.
        self._skill_script_dialog_open = False
        # One proposed file edit under review at a time, like scripts.
        self._project_edit_dialog_open = False
        # Worker pool for tool calls that are pure I/O, so project searches
        # and git commands never run inside the chat turn's Qt slot and
        # freeze the IDE for as long as they take.
        self._background_tools = BackgroundToolExecutor(self)
        # Skills: the widget owns the controller, but only the plugin can
        # reach Spyder's project plugin and the worker pool, so both are
        # injected the way the context provider above is. The scan itself
        # goes to that pool rather than running here: it reads other tools'
        # skill directories and possibly a project on a synced path, and
        # neither belongs on Spyder's startup path.
        widget.set_skill_services(
            project_path_resolver=self._get_active_project_path,
            executor=self._background_tools,
        )
        # @ mentions read files with the read tools' root and reader.
        widget.set_mention_sources(
            root_provider=self._resolve_project_tools_root,
            entries_provider=self._mention_entries,
        )

    def _init_mcp_bridge(self):
        """Create the MCP bridge and schedule the server's first start."""
        # No server yet; the bridge marshals MCP requests to the main thread.
        self._mcp_server = None
        self._mcp_bridge = SpyderMCPBridge(
            self,
            runtime_context=self._runtime_context,
            context_service=self._context_service,
            project_tools=self._project_tools,
        )
        # Starting the embedded server waits for uvicorn's startup handshake
        # (up to SERVER_START_TIMEOUT_SECS). Inside on_initialize that wait
        # lands on Spyder's startup path, so it runs on the first idle turn
        # of the event loop instead.
        QTimer.singleShot(0, self._reconfigure_mcp_server)

    def _connect_pane_services(self, widget):
        """Hand the chat pane the plugin's tool, runtime, MCP and provider hooks.

        Parameters
        ----------
        widget : ChatWidget
            The chat pane.
        """
        # Tool requests from chat turns, and the console the runtime tools
        # target.
        widget.set_runtime_request_executor(self._execute_chat_tool_request)
        widget.set_runtime_target_handler(self._runtime_context.set_target_shell_id)
        # MCP status and client launch for the pane's MCP controls.
        widget.set_mcp_server_status_provider(self._get_mcp_server_status)
        widget.set_mcp_client_launcher(self._launch_mcp_client)
        # Connection test for provider profiles in the settings dialog.
        widget.set_provider_connection_tester(self._test_provider_profile)

    def _build_chat_provider_settings(self):
        """Return the current chat-provider settings snapshot."""
        return AssistantSettings.from_conf(self.get_conf).chat_provider_settings()

    def _build_completion_provider_settings(self):
        """Return the plugin-backed completion settings for the provider."""
        return AssistantSettings.from_conf(self.get_conf).completion_provider_settings()

    def _sync_completion_provider_settings(self, provider=None):
        """Push pane settings into the live completion provider config."""
        # Without a live provider there is nothing to push to yet.
        if provider is None:
            provider = self._get_completion_provider_instance()
        if provider is None:
            logger.debug(
                "Skipping completion-provider settings sync because the provider is not ready yet"
            )
            return False

        settings = self._build_completion_provider_settings()
        synced = False
        changed = []
        # Write only the options whose value differs, and log each change;
        # one option that cannot be written does not stop the others.
        for key, value in settings.items():
            try:
                current = provider.get_conf(key)
            except Exception:
                current = None
            if current == value:
                continue
            try:
                provider.set_conf(key, value)
            except Exception as error:
                logger.warning(
                    "Could not push completion setting %s=%s to the provider: %s",
                    key,
                    _loggable_setting(key, value),
                    # The error may quote the value it was given.
                    type(error).__name__ if key in _SECRET_SETTINGS else error,
                )
                continue
            changed.append(
                f"{key}: {_loggable_setting(key, current)} -> "
                f"{_loggable_setting(key, value)}"
            )
            synced = True
        logger.info(
            "Completion provider settings sync: %s",
            "; ".join(changed) if changed else "already up to date",
        )

        if synced:
            logger.info(
                "Synced live completion provider settings: provider=%s profile=%s model=%s",
                settings.get("chat_provider", ""),
                settings.get("chat_provider_profile_id", "") or "<none>",
                settings.get("completion_model", ""),
            )
        return synced

    def _refresh_chat_provider_settings(self):
        """Push provider settings to the widget and refresh model listing."""
        try:
            widget = self.get_widget()
        except Exception:
            logger.debug(
                "Skipping provider refresh because the chat widget is not ready yet"
            )
            return
        widget.update_chat_provider_settings(self._build_chat_provider_settings())
        self._sync_completion_provider_settings()

    def _sync_chat_model_selection_from_conf(self):
        """Apply configured provider/model preferences when the widget exists."""
        try:
            widget = self.get_widget()
        except Exception:
            logger.debug(
                "Skipping model-selection sync because the chat widget is not ready yet"
            )
            return
        widget.sync_model_selection_from_conf()

    def _mcp_server_config(self):
        """Return the current embedded MCP server settings."""
        return AssistantSettings.from_conf(self.get_conf).mcp_server_config()

    def _reconfigure_mcp_server(self):
        """Restart the embedded MCP server from the current config."""
        if getattr(self, "_closing", False):
            return False
        config = self._mcp_server_config()

        if (
            self._mcp_server is not None
            and config["enabled"]
            and self._mcp_server.host == config["host"]
            and self._mcp_server.port == config["port"]
            and self._mcp_server.is_running()
        ):
            logger.debug(
                "Embedded Spyder MCP server already matches %s:%s",
                config["host"],
                config["port"],
            )
            return True

        # Logged after the no-op guard: every conf change reaches this
        # method, and logging first made an idle session repeat the line.
        logger.info("Reconfiguring the embedded MCP server")

        if self._mcp_server is not None:
            self._mcp_server.stop(block=False)
            if self._mcp_server.is_stopping():
                logger.warning("MCP reconfiguration deferred until shutdown finishes")
                QTimer.singleShot(250, self._reconfigure_mcp_server)
                return False
            self._mcp_server = None

        if not config["enabled"]:
            logger.info("Embedded Spyder MCP server is disabled in settings")
            return False

        self._mcp_server = SpyderMCPServer(
            self._mcp_bridge,
            host=config["host"],
            port=config["port"],
        )
        return self._mcp_server.start(block=False)

    def _open_project_and_file(self):
        """Return ``(project_root, current_filename)``, each "" when absent.

        What Spyder has open, read once for the two roots below: the read
        tools' and the edits', which differ only in their fallback.
        """
        project = self._context_service.get_project_tree() or {}
        current = self._context_service.get_current_file() or {}
        return (
            str(project.get("project_path", "") or ""),
            str(current.get("filename", "") or current.get("file", "") or ""),
        )

    def _resolve_project_tools_root(self):
        """Project root for file/git tools: active project, else file folder."""
        root, filename = self._open_project_and_file()
        if root:
            return root
        return os.path.dirname(filename) if filename else ""

    def _execute_chat_tool_request(self, request, on_result):
        """Route one model tool request and deliver its result to ``on_result``.

        The two families run on different threads, so the turn controller is
        given a callback contract instead of a return value: it cannot know
        which of the two it is about to get.
        """
        return dispatch_chat_tool_request(
            request,
            runtime_executor=partial(
                self._run_runtime_tool_request, on_result=on_result
            ),
            project_executor=partial(
                self._submit_project_tool_request, on_result=on_result
            ),
            skill_executor=partial(
                self._submit_skill_tool_request, on_result=on_result
            ),
        )

    def _run_runtime_tool_request(self, request, on_result):
        """Run one runtime inspection request on the GUI thread.

        Runtime tools talk to the IPython console's kernel client, which
        belongs to the shell widget and is not safe to call from a worker
        thread, so this one stays inline. Its cost is bounded inside
        RuntimeContextService instead (see the live-value budget there).
        """
        on_result(self._runtime_context.execute_request(request))

    def _submit_project_tool_request(self, request, on_result):
        """Run one project or git tool on a worker thread.

        Only resolving the project root reads Spyder state, so that happens
        here on the GUI thread; the file walking, searching and git calls
        are handed to a worker and the observation is delivered back on the
        GUI thread once it finishes.

        A proposed edit is the exception: it needs the person's review, so
        it is routed to the confirmation path instead.
        """
        if is_project_edit_tool((request or {}).get("tool", "")):
            # A proposed edit is not run: it is shown to the person, who
            # decides. It takes the confirmation path, never the worker.
            return self._request_project_edit(request, on_result)

        prepared = self._project_tools.prepare_request(request)
        if prepared.result is not None:
            # Disabled, no project root, or an unknown tool: there is
            # nothing to run, so answer without touching a thread.
            on_result(prepared.result)
            return
        logger.info("Running project tool %s on a worker thread", prepared.tool)
        self._background_tools.submit(
            partial(self._project_tools.run_prepared, prepared),
            partial(
                self._deliver_tool_result,
                "Project tool",
                prepared.tool,
                partial(
                    self._project_tools.error_result, prepared.tool, root=prepared.root
                ),
                on_result,
            ),
        )

    def _request_project_edit(self, request, on_result):
        """Show one edit the model proposes, if it can be shown at all.

        Same shape as ``_request_skill_script_run``, for the same reasons:
        the review opens from a zero-delay timer because this call arrives
        mid-turn, one review is open at a time, and the only code that
        changes a file or a buffer (``_write_project_edit``) is reached from
        inside the accepted branch of ``_confirm_project_edit``.

        A proposal that cannot be shown (switched off, malformed, a path
        outside the project) is answered at once with an error the model
        can act on, and nothing is opened.
        """
        # Edits are a step beyond reading: with project access switched off
        # there is no access at all, whatever the edit setting says.
        if not (
            bool(self.get_conf("project_tools_enabled", True))
            and bool(self.get_conf("project_edits_enabled", True))
        ):
            on_result(
                self._project_tools.error_result(
                    TOOL_PROJECT_PROPOSE_EDIT,
                    "Proposing file edits is switched off in Assistant "
                    "Settings (Advanced tab).",
                )
            )
            return False

        if self._project_edit_dialog_open:
            # A second review stacked on the first would leave the person
            # guessing which proposal they are answering.
            on_result(
                self._project_tools.error_result(
                    TOOL_PROJECT_PROPOSE_EDIT,
                    "Another proposed edit is already waiting for the user.",
                )
            )
            return False

        root = self._resolve_project_edit_root()
        try:
            proposal = resolve_project_edit(
                root, (request or {}).get("args") or {}, self._read_project_edit_text
            )
        except ProjectEditError as error:
            logger.info("Proposed edit refused before review: %s", error)
            on_result(
                self._project_tools.error_result(
                    TOOL_PROJECT_PROPOSE_EDIT, str(error), root=root
                )
            )
            return False

        logger.info(
            "Showing a proposed edit to %s (new file: %s)",
            proposal["relative"],
            proposal["is_new_file"],
        )
        self._project_edit_dialog_open = True
        QTimer.singleShot(
            0, partial(self._confirm_project_edit, proposal, root, on_result)
        )
        return True

    def _resolve_project_edit_root(self):
        """The folder edits may reach: the open project, else the file's repo.

        Narrower than the read tools' root on purpose. Reading falls back to the current file's folder, which
        can be the home folder; edits fall back only to the git repository
        that holds the current file, and to nothing when there is none or
        when it is the home folder or above it (``enclosing_git_repo``).
        """
        root, filename = self._open_project_and_file()
        if root:
            return root
        return enclosing_git_repo(os.path.dirname(filename)) if filename else ""

    def _read_project_edit_text(self, absolute):
        """Return the text a proposed edit is made against.

        The editor buffer when the file is open, because that is what the
        person sees and it may hold unsaved work; otherwise the file on
        disk, read in text mode so its line endings come out as ``\\n``,
        as they do from an editor buffer.
        """
        editor = find_open_editor(self.get_plugin(Plugins.Editor), absolute)
        if editor is not None:
            return editor.toPlainText()
        with open(absolute, encoding="utf-8", errors="replace") as handle:
            return handle.read()

    def _confirm_project_edit(self, proposal, root, on_result):
        """Open the review and hand the person's answer to the model."""
        try:
            dialog = self._create_project_edit_dialog(proposal)
            confirmed = bool(dialog.exec_())
            hunks = dialog.hunks()
            accepted = dialog.accepted_hunk_indexes() if confirmed else set()
        finally:
            self._project_edit_dialog_open = False

        if not accepted:
            # Closed, rejected, or every change turned down: nothing is
            # written, and the model is told not to send the same edit again.
            logger.info("Proposed edit to %s rejected", proposal["relative"])
            on_result(build_edit_result(proposal, root, 0, len(hunks)))
            return

        try:
            self._write_project_edit(proposal, root, hunks, accepted)
        except (ValueError, OSError) as error:
            logger.warning(
                "Accepted edit to %s not applied: %s", proposal["relative"], error
            )
            on_result(
                self._project_tools.error_result(
                    TOOL_PROJECT_PROPOSE_EDIT,
                    # Read after "not applied:" in the transcript notice,
                    # so it continues that sentence instead of repeating it.
                    f"it was accepted, but {_lower_first(str(error))} Read "
                    "the file again before proposing another edit.",
                    root=root,
                )
            )
            return
        logger.info(
            "Applied %d of %d changes to %s",
            len(accepted),
            len(hunks),
            proposal["relative"],
        )
        on_result(build_edit_result(proposal, root, len(accepted), len(hunks)))

    def _create_project_edit_dialog(self, proposal):
        """Build the review dialog. Separated so a harness can drive it."""
        widget = self.get_widget()
        return ProjectEditDialog(
            proposal, tokens=getattr(widget, "_ui_tokens", None), parent=widget
        )

    def _write_project_edit(self, proposal, root, hunks, accepted):
        """Apply the accepted part of a proposal. Raises if it cannot.

        Reached only from the accepted branch of ``_confirm_project_edit``.
        The path is checked again first: the review can stay open for a
        long time, and a folder swapped for a link meanwhile must not lead
        the write out of the project. An existing file is changed in its
        editor buffer, as one undo step, and left unsaved. A new file is
        written to disk, then opened; it is refused if a file of that name
        appeared while the review was open.
        """
        target = locate_edit_target(root, proposal["relative"])
        if target["absolute"] != proposal["absolute"]:
            raise ValueError("The path now leads somewhere else than it did.")

        editor_plugin = self.get_plugin(Plugins.Editor)
        if proposal["is_new_file"]:
            absolute = proposal["absolute"]
            os.makedirs(os.path.dirname(absolute), exist_ok=True)
            # "x" creates or fails: a file made meanwhile is never overwritten.
            with open(absolute, "x", encoding="utf-8") as handle:
                handle.write(proposal["after_text"])
            resolve_editor_target(editor_plugin, filename=absolute)
            return

        target = resolve_editor_target(editor_plugin, filename=proposal["absolute"])
        if target["editor"] is None:
            raise ValueError(target["error"])
        # Refuses a buffer that is no longer the text the review showed.
        apply_hunks_to_editor(
            target["editor"], proposal["before_text"], hunks, accepted
        )

    def _submit_skill_tool_request(self, request, on_result):
        """Run one read of the attached skill's files on a worker thread.

        Same shape as the project path above and for the same reason: only
        resolving *which* skill is attached reads GUI state, and the file
        access that follows is plain I/O that must not block the IDE.

        Running a script is the exception: it needs the user's consent first,
        so it is routed to the confirmation path instead.
        """
        if str((request or {}).get("tool", "")) == TOOL_SKILL_RUN_SCRIPT:
            return self._request_skill_script_run(request, on_result)

        prepared = self._skill_tools.prepare_request(request)
        if prepared.result is not None:
            # No skill attached, skills switched off, or an unknown tool.
            on_result(prepared.result)
            return
        logger.info(
            "Running skill tool %s for skill '%s' on a worker thread",
            prepared.tool,
            prepared.skill_name,
        )
        self._background_tools.submit(
            partial(self._skill_tools.run_prepared, prepared),
            partial(
                self._deliver_tool_result,
                "Skill tool",
                prepared.tool,
                partial(
                    self._skill_tools.error_result, prepared.tool, root=prepared.root
                ),
                on_result,
            ),
        )

    def _request_skill_script_run(self, request, on_result):
        """Ask the user about one script, then run it if they agree.

        Two invariants live here, and both are the reason this method exists
        rather than the runner being called from the tool service:

        1. ``run_bounded_command`` is only ever reached from inside the
           accepted branch below. Nothing else in the plugin runs a skill
           script, so consent cannot be bypassed by a future refactor that
           forgets about it.
        2. The dialog opens from a zero-delay timer rather than inline. This
           call arrives while a chat turn is mid-flight -- possibly with a
           response still draining -- and a modal on that path blocks the
           event loop and can hang the turn.
        """
        if not bool(self.get_conf("skill_scripts_enabled", True)):
            on_result(
                self._skill_tools.error_result(
                    TOOL_SKILL_RUN_SCRIPT,
                    "Running skill scripts is switched off in Assistant "
                    "Settings (Advanced tab).",
                )
            )
            return False

        if self._skill_script_dialog_open:
            # One at a time: a second dialog stacked on the first would leave
            # the user guessing which request they are answering.
            on_result(
                self._skill_tools.error_result(
                    TOOL_SKILL_RUN_SCRIPT,
                    "Another skill script is already awaiting confirmation.",
                )
            )
            return False

        args = (request or {}).get("args") or {}
        try:
            resolved = resolve_skill_script(
                self._resolve_active_skill_record(),
                args.get("path"),
                args.get("arguments"),
            )
        except SkillScriptError as error:
            on_result(self._skill_tools.error_result(TOOL_SKILL_RUN_SCRIPT, str(error)))
            return False

        # A remembered approval counts only for a request the model sent on
        # its own. One found inside other text may be a quote from a file or
        # page somebody else wrote, so the person is asked about it.
        trust = load_trust_state()
        if request.get("alone") and not script_approval_needed(trust, resolved):
            # Approved earlier, and the script has not changed since.
            logger.info(
                "Skill script %s already approved; running it",
                resolved["relative"],
            )
            self._run_skill_script(resolved, on_result)
            return True

        self._skill_script_dialog_open = True
        QTimer.singleShot(
            0, partial(self._confirm_skill_script, resolved, trust, on_result)
        )
        return True

    def _confirm_skill_script(self, resolved, trust, on_result):
        """Open the confirmation dialog and act on the answer."""
        try:
            dialog = self._create_skill_script_dialog(resolved)
            dialog.exec_()
            if not dialog.approved():
                logger.info("Skill script %s declined", resolved["relative"])
                on_result(
                    {
                        "ok": True,
                        "tool": TOOL_SKILL_RUN_SCRIPT,
                        "source": "skill",
                        "root": resolved["root"],
                        # The refusal travels in the payload, which the
                        # observation formatter prints for the model.
                        "payload": {
                            "declined": True,
                            "outcome": build_script_refusal(resolved),
                        },
                        "query_note": "declined by the user",
                        "error": "",
                    }
                )
                return

            if dialog.should_remember():
                save_trust_state(
                    record_script_trust(
                        trust,
                        resolved["absolute"],
                        resolved["digest"],
                        resolved["skill"],
                    )
                )
        finally:
            self._skill_script_dialog_open = False

        self._run_skill_script(resolved, on_result)

    def _create_skill_script_dialog(self, resolved):
        """Build the confirmation dialog. Separated so a harness can drive it."""
        widget = self.get_widget()
        return SkillScriptDialog(
            resolved,
            limits=bounded_script_limits(self._skill_script_settings()),
            tokens=getattr(widget, "_ui_tokens", None),
            parent=widget,
        )

    def _skill_script_settings(self):
        """Return the limits a script run is held to."""
        return {
            "skill_script_timeout_s": self.get_conf("skill_script_timeout_s", 30),
            "skill_script_max_bytes": self.get_conf("skill_script_max_bytes", 65_536),
        }

    def _run_skill_script(self, resolved, on_result):
        """Run one approved script on the worker pool, under its limits."""
        timeout, max_bytes = bounded_script_limits(self._skill_script_settings())
        env = script_environment(resolved)
        logger.info(
            "Running skill script %s (%ss, %s bytes)",
            resolved["relative"],
            timeout,
            max_bytes,
        )

        def run_skill_script():
            """Run the script and return its tool result (worker thread).

            Returns
            -------
            dict
                The tool result envelope with exit code and output.
            """
            # Bounded in output, wall clock and process group by the same
            # helper the git calls use; never shell=True.
            code, output, truncated = run_bounded_command(
                resolved["argv"],
                max_bytes=max_bytes,
                timeout=timeout,
                env=env,
                cwd=resolved["root"],
            )
            return {
                "ok": code == 0,
                "tool": TOOL_SKILL_RUN_SCRIPT,
                "source": "skill",
                "root": resolved["root"],
                "payload": {
                    "path": resolved["relative"],
                    "exit_code": code,
                    "output": output.decode("utf-8", errors="replace"),
                    "truncated": truncated,
                },
                "query_note": "output truncated" if truncated else "",
                "error": "" if code == 0 else f"the script exited with code {code}",
            }

        self._background_tools.submit(
            run_skill_script,
            partial(
                self._deliver_tool_result,
                "Skill script",
                resolved["relative"],
                partial(
                    self._skill_tools.error_result,
                    TOOL_SKILL_RUN_SCRIPT,
                    root=resolved["root"],
                ),
                on_result,
            ),
        )

    def _resolve_active_skill_record(self):
        """Return the skill attached to the active chat tab, or None.

        Asked per request rather than cached: the user can detach a skill or
        switch tabs between one turn and the next.
        """
        widget = self.get_widget()
        if widget is None:
            return None
        return widget.active_skill_record()

    def _deliver_tool_result(
        self, label, subject, make_error, on_result, output, error
    ):
        """Hand one worker's tool outcome back to the chat turn.

        Shared by project tools, skill tools and skill scripts: a worker that
        raised becomes a tool error result, anything else is passed on as is.

        Parameters
        ----------
        label : str
            What ran, for the log (``"Project tool"``, ``"Skill script"``).
        subject : str
            The tool name or script path, for the log and the error text.
        make_error : callable
            ``make_error(message)`` builds the error result of that tool.
        on_result : callable
            Receives the result.
        output : dict or None
            The worker's result when it finished.
        error : Exception or None
            The worker's exception when it raised.
        """
        if error is not None:
            logger.error("%s %s failed on its worker thread: %s", label, subject, error)
            on_result(make_error(f"{subject} failed: {error}"))
            return
        on_result(output)

    def _test_provider_profile(self, profile, on_result):
        """Probe one provider profile's endpoint on a worker thread.

        The profile dialog is modal, so probing inline would freeze it --
        and the rest of Spyder with it -- for the whole HTTP request.
        """
        logger.info(
            "Testing provider profile %s",
            profile.get("label", "<unnamed>"),
        )
        self._background_tools.submit(
            partial(probe_compatible_profile, profile),
            partial(self._deliver_provider_probe_result, profile, on_result),
        )

    @staticmethod
    def _deliver_provider_probe_result(profile, on_result, output, error):
        """Hand one probe outcome back to the dialog that asked for it."""
        if error is not None:
            logger.error(
                "Provider profile probe failed on its worker thread: %s",
                error,
            )
            on_result(
                {
                    "ok": False,
                    "profile_id": profile.get("profile_id", ""),
                    "endpoint": "",
                    "model_count": 0,
                    "models": [],
                    "error": f"{type(error).__name__}: {error}",
                }
            )
            return
        logger.info(
            "Provider profile probe finished: ok=%s models=%s",
            output.get("ok"),
            output.get("model_count"),
        )
        on_result(output)

    def _get_mcp_server_status(self):
        """Return the current embedded MCP server status snapshot."""
        # Report the configured address, and the live URL when a server
        # object exists.
        config = self._mcp_server_config()
        server = self._mcp_server
        status = {
            "enabled": config["enabled"],
            "running": bool(server is not None and server.is_running()),
            "host": config["host"],
            "port": config["port"],
            "endpoint_url": (
                server.endpoint_url
                if server is not None
                else build_mcp_endpoint_url(
                    host=config["host"],
                    port=config["port"],
                )
            ),
            "error": "",
        }
        # The server's own error wins; otherwise say when it is switched off.
        if server is not None and server.last_error:
            status["error"] = server.last_error
        elif not config["enabled"]:
            status["error"] = "The embedded Spyder MCP server is disabled."
        return status

    def _resolve_mcp_client_working_directory(self):
        """Return the best working directory for launched external clients."""
        project_path = self._get_active_project_path()
        if project_path and os.path.isdir(project_path):
            return project_path

        editor_plugin = safe_get_plugin(self, Plugins.Editor)
        if editor_plugin is not None:
            editor = editor_plugin.get_current_editor()
            filename = str(getattr(editor, "filename", "") or "").strip()
            if filename:
                editor_dir = os.path.dirname(os.path.abspath(filename))
                if os.path.isdir(editor_dir):
                    return editor_dir

        return os.getcwd()

    def _launch_mcp_client(self, client_id, endpoint_url):
        """Open one external MCP-aware CLI in a system terminal."""
        spec = launch_mcp_client_in_terminal(
            client_id,
            endpoint_url,
            working_dir=self._resolve_mcp_client_working_directory(),
        )
        logger.info(
            "Launching %s with Spyder MCP endpoint %s in %s",
            spec.display_name,
            spec.endpoint_url,
            spec.working_dir,
        )
        return f"Launching {get_mcp_client_label(client_id)} in {spec.working_dir}"

    def on_close(self, cancellable=True):
        """Called during Spyder shutdown.

        Stops the background worker thread and cleans up ghost text
        managers. Returns True to allow Spyder to proceed with shutdown.
        """
        self._closing = True
        self._conf_reaction_timer.stop()
        self._conf_reactions.clear()
        self._pending_appearance.clear()
        self._flush_chat_session_state()
        if self._mcp_server is not None:
            self._mcp_server.stop(block=False)
        self.get_widget().cleanup_worker()
        # Any project tool still running would deliver its result into
        # widgets that are being torn down.
        self._background_tools.shutdown()

        # Clean up all ghost text managers
        for manager in self._ghost_managers.values():
            manager.cleanup()
        self._ghost_managers.clear()
        self._filename_to_editor.clear()
        self._remove_manual_completion_shortcut_filter()
        self._runtime_context.cleanup()

        return True

    # --- Editor plugin wiring ---

    @on_plugin_available(plugin=Plugins.Editor)
    def on_editor_available(self):
        """Wire up editor integration when the Editor plugin loads.

        Connects to editor signals for:
        - Adding context menu actions to each new code editor
        - Updating the toolbar context label on editor tab switches
        """
        editor_plugin = self.get_plugin(Plugins.Editor)
        logger.info("Editor plugin became available for AI Chat wiring")

        # Register context menu actions on each new editor that opens
        editor_plugin.sig_codeeditor_created.connect(self._on_codeeditor_created)
        # Update toolbar context label when the user switches tabs
        editor_plugin.sig_codeeditor_changed.connect(self._on_codeeditor_changed)
        # Tear down ghost text wiring when an editor closes. Guarded because
        # the signal is only present in recent Spyder 6 releases.
        try:
            editor_plugin.sig_codeeditor_deleted.connect(self._on_codeeditor_deleted)
        except AttributeError:
            logger.warning(
                "This Spyder build has no sig_codeeditor_deleted; ghost text "
                "managers will only be released at shutdown"
            )

        # Register actions on any editors that were already open
        # before our plugin loaded (e.g., files restored from session)
        self._register_existing_editors(editor_plugin)

        current_editor = editor_plugin.get_current_editor()
        if current_editor is not None:
            logger.info(
                "Applying AI Chat wiring to current editor on startup: %s",
                getattr(current_editor, "filename", "") or "<untitled>",
            )
            self._on_codeeditor_created(current_editor)
            self._on_codeeditor_changed(current_editor)
        else:
            logger.info("No current editor was available during AI Chat startup")

    @on_plugin_teardown(plugin=Plugins.Editor)
    def on_editor_teardown(self):
        """Disconnect editor signals during teardown."""
        editor_plugin = self.get_plugin(Plugins.Editor)
        editor_plugin.sig_codeeditor_created.disconnect(self._on_codeeditor_created)
        editor_plugin.sig_codeeditor_changed.disconnect(self._on_codeeditor_changed)
        try:
            editor_plugin.sig_codeeditor_deleted.disconnect(self._on_codeeditor_deleted)
        except (AttributeError, TypeError):
            pass  # Never connected on this Spyder build

    @on_plugin_available(plugin=Plugins.Projects)
    def on_projects_available(self):
        """Bind project-aware chat session persistence when Projects loads."""
        projects_plugin = self.get_plugin(Plugins.Projects)
        projects_plugin.sig_project_loaded.connect(self._on_project_loaded)
        projects_plugin.sig_project_closed.connect(self._on_project_closed)

        active_project_path = projects_plugin.get_active_project_path()
        if active_project_path:
            self._switch_chat_session_scope(
                active_project_path,
                restore=True,
                save_current=False,
            )
            self._chat_session_state_restored = True

    @on_plugin_teardown(plugin=Plugins.Projects)
    def on_projects_teardown(self):
        """Disconnect project-aware chat persistence hooks on teardown."""
        projects_plugin = self.get_plugin(Plugins.Projects)
        projects_plugin.sig_project_loaded.disconnect(self._on_project_loaded)
        projects_plugin.sig_project_closed.disconnect(self._on_project_closed)

    # --- Editor event handlers ---

    # Ghost text managers are keyed by a token stored on the editor itself.
    # id(codeeditor) is not a safe key: CPython reuses the number once an
    # editor is freed, so a later editor could inherit a stale manager and
    # display another file's ghost text.
    _GHOST_TOKEN_ATTR = "_ai_chat_ghost_token"

    # Completion shortcuts installed on every editor, as
    # (config key, manager method, attribute that keeps the shortcut alive).
    # The attribute names are part of the live validation contract
    # (tools/spyder_validation/run_completion_validation.py).
    _COMPLETION_SHORTCUTS = (
        (
            "completion_shortcut",
            "request_completion",
            "_ai_chat_completion_shortcut",
        ),
        (
            "completion_accept_word_shortcut",
            "accept_next_word",
            "_ai_chat_completion_accept_word_shortcut",
        ),
        (
            "completion_accept_line_shortcut",
            "accept_next_line",
            "_ai_chat_completion_accept_line_shortcut",
        ),
    )

    def _ghost_token(self, codeeditor, create=False):
        """Return the ghost registry token carried by one editor.

        Args:
            codeeditor: The CodeEditor widget instance.
            create: Assign a fresh token when the editor has none yet.

        Returns:
            The token string, or "" when the editor carries none and
            ``create`` is False.
        """
        token = getattr(codeeditor, self._GHOST_TOKEN_ATTR, "")
        if not token and create:
            token = uuid4().hex
            setattr(codeeditor, self._GHOST_TOKEN_ATTR, token)
        return token

    def _ghost_manager_for(self, codeeditor):
        """Return the ghost text manager installed on one editor, if any."""
        token = self._ghost_token(codeeditor)
        if not token:
            return None
        return self._ghost_managers.get(token)

    def _on_codeeditor_created(self, codeeditor):
        """Add AI context menu actions and ghost text to a new code editor.

        Args:
            codeeditor: The CodeEditor widget instance.
        """
        # A new tab means the set of open files changed.
        self._context_service.invalidate_open_files()
        self._install_ghost_manager(codeeditor)
        self._install_context_menu_actions(codeeditor)
        self._install_inline_prompt_shortcut(codeeditor)
        self._install_send_selection_shortcut(codeeditor)

    def _on_codeeditor_deleted(self, codeeditor):
        """Drop the AI wiring for an editor Spyder is closing.

        Spyder emits ``sig_codeeditor_deleted`` while the editor is still
        alive, so the manager can disconnect its signals and remove its event
        filters normally. Without this teardown every closed file left a
        manager, its timers, shortcuts and event filters running for the rest
        of the session.

        Args:
            codeeditor: The CodeEditor widget being closed.
        """
        # An inline prompt open on it goes first: its box is a child of the
        # editor, and an answer arriving later must not reach a deleted box.
        self._inline_prompt.close(codeeditor)
        token = self._ghost_token(codeeditor)
        manager = self._ghost_managers.pop(token, None) if token else None
        if manager is not None:
            try:
                manager.cleanup()
            except Exception:
                logger.exception("Ghost text cleanup failed for a closing editor")

        # Drop the filename → editor entries pointing at this editor so a late
        # completion is not routed to a widget that is going away.
        stale_documents = [
            document_id
            for document_id, editor in self._filename_to_editor.items()
            if editor is codeeditor
        ]
        for document_id in stale_documents:
            del self._filename_to_editor[document_id]

        # The set of open files changed.
        self._context_service.invalidate_open_files()
        logger.info(
            "Removed AI wiring for closed editor %s (manager=%s, mappings=%d)",
            getattr(codeeditor, "filename", "") or "<untitled>",
            manager is not None,
            len(stale_documents),
        )

    def _ghost_palette_for_theme(self):
        """Ghost colours from the chat pane's tokens, or None to keep the default.

        Resolved on each use rather than captured when the editor is created,
        because the theme can change while that editor is still open.
        """
        widget = self.get_widget()
        tokens = getattr(widget, "_ui_tokens", None)
        if tokens is None:
            return None
        return ghost_palette(tokens)

    def _install_ghost_manager(self, codeeditor):
        """Install one ghost text manager and its shortcuts on an editor.

        Does nothing when the editor already carries a manager, so the method
        is safe to call again from the manual completion fallback path.

        Args:
            codeeditor: The CodeEditor widget instance.
        """
        if self._ghost_manager_for(codeeditor) is not None:
            return

        # Create the manager with the current timing, mode and popup policy.
        document_id = self._get_editor_completion_document_id(codeeditor)
        manager = GhostTextManager(
            codeeditor,
            lifecycle_callback=self._on_ghost_lifecycle_event,
            manual_completion_requester=partial(
                self._request_manual_ai_completion,
                codeeditor,
            ),
            idle_completion_delay_ms=self.get_conf(
                "idle_completion_delay_ms",
                default=ASSISTANT_CONF_DEFAULTS["idle_completion_delay_ms"],
            ),
            post_accept_completion_delay_ms=self.get_conf(
                "post_accept_completion_delay_ms",
                default=ASSISTANT_CONF_DEFAULTS["post_accept_completion_delay_ms"],
            ),
            manual_only=self.get_conf(
                "completion_manual_only",
                default=ASSISTANT_CONF_DEFAULTS["completion_manual_only"],
            ),
            native_popup_policy=self.get_conf(
                "native_popup_policy",
                default=ASSISTANT_CONF_DEFAULTS["native_popup_policy"],
            ),
            ai_available=self._inline_ai_available,
            ghost_palette=self._ghost_palette_for_theme,
        )
        # Key the manager by a token stored on the editor itself.
        token = self._ghost_token(codeeditor, create=True)
        self._ghost_managers[token] = manager
        logger.info(
            "Installed ghost text manager on editor %s for %s (document_id=%s)",
            token,
            getattr(codeeditor, "filename", "") or "<untitled>",
            document_id,
        )

        # Bind the trigger and accept shortcuts on this editor.
        combos = self._install_completion_shortcuts(codeeditor, manager)
        logger.info(
            "Registered AI completion shortcuts for %s: document_id=%s trigger=%s accept_word=%s accept_line=%s",
            getattr(codeeditor, "filename", "") or "<untitled>",
            document_id,
            combos["completion_shortcut"],
            combos["completion_accept_word_shortcut"],
            combos["completion_accept_line_shortcut"],
        )

        # Route ghost text for this document back to this editor.
        self._filename_to_editor[document_id] = codeeditor
        logger.info(
            "Registered editor mapping for %s during editor creation",
            document_id,
        )

    def _install_completion_shortcuts(self, codeeditor, manager):
        """Bind the completion shortcuts of one editor to its manager.

        Each shortcut is stored on the editor twice: as a single attribute and
        as a one-item list, because both spellings are read elsewhere. Qt owns
        the shortcut through the editor parent; the attributes keep the Python
        wrapper referenced.

        Args:
            codeeditor: The CodeEditor widget instance.
            manager: The GhostTextManager bound to that editor.

        Returns:
            Mapping of config key to the key sequence that was bound.
        """
        from qtpy.QtWidgets import QShortcut
        from qtpy.QtGui import QKeySequence

        combos = {}
        for conf_key, method_name, attribute in self._COMPLETION_SHORTCUTS:
            key_combo = self.get_conf(conf_key)
            shortcut = QShortcut(QKeySequence(key_combo), codeeditor)
            shortcut.activated.connect(getattr(manager, method_name))
            setattr(codeeditor, attribute, shortcut)
            setattr(codeeditor, f"{attribute}s", [shortcut])
            combos[conf_key] = key_combo
        return combos

    def _install_context_menu_actions(self, codeeditor):
        """Add the four AI actions to one editor's context menu.

        Args:
            codeeditor: The CodeEditor widget instance.
        """
        # Import here to avoid import errors if editor plugin is not available
        from spyder.plugins.editor.widgets.codeeditor.codeeditor import (
            CodeEditorContextMenuSections,
            CodeEditorMenus,
        )

        editor_plugin = self.get_plugin(Plugins.Editor)
        try:
            context_menu, action_owner = _resolve_codeeditor_context_menu(
                codeeditor,
                editor_plugin,
                CodeEditorMenus.ContextMenu,
            )
        except Exception as error:
            logger.warning("Could not resolve the editor context menu: %s", error)
            return

        # A shared menu already holding the actions is not filled twice.
        if getattr(context_menu, "_ai_chat_actions_installed", False):
            codeeditor._ai_chat_actions_installed = True
            return

        # Add the actions to the InspectSection of the editor's context
        # menu, which groups inspection-related actions (go to definition,
        # find references, etc.), and mark menu and editor as done.
        self._add_ai_menu_actions(
            context_menu,
            action_owner,
            CodeEditorContextMenuSections.InspectSection,
        )

        context_menu._ai_chat_actions_installed = True
        codeeditor._ai_chat_actions_installed = True

    def _add_ai_menu_actions(self, context_menu, action_owner, section):
        """Create the AI actions and add them to one menu section.

        Parameters
        ----------
        context_menu : QMenu
            The editor context menu.
        action_owner : object
            The widget that creates and owns the actions (the editor in
            older Spyder, the Editor main widget in newer Spyder).
        section : str
            The menu section the actions go into.
        """
        # Define the context menu actions: (id_suffix, display_text, action_key)
        actions = [
            ("ask_ai", "Ask AI", "ask"),
            ("explain_ai", "AI: Explain", "explain"),
            ("fix_ai", "AI: Fix", "fix"),
            ("docstring_ai", "AI: Add Docstring", "docstring"),
        ]

        for action_id, text, action_key in actions:
            # Legacy Spyder has one context menu per editor; newer Spyder has
            # one shared menu. Its identity is unique in either layout.
            unique_id = f"ai_chat_{action_id}_{id(context_menu)}"

            # Keep the actions alive for the lifetime of their menu owner.
            # They are integration actions rather than globally registered
            # plugin actions.
            action = action_owner.create_action(
                unique_id,
                text=text,
                register_action=False,
                triggered=partial(self._handle_context_action, action_key),
            )

            # Add to the InspectSection of the editor's context menu,
            # which groups inspection-related actions (go to definition,
            # find references, etc.)
            action_owner.add_item_to_menu(
                action,
                menu=context_menu,
                section=section,
            )

        # The inline prompt acts on the editor the menu was opened from,
        # which is the current one in either menu layout.
        inline_action = action_owner.create_action(
            f"ai_chat_inline_prompt_{id(context_menu)}",
            text="AI: Edit with Prompt...",
            register_action=False,
            triggered=lambda: self._open_inline_prompt(),
        )
        action_owner.add_item_to_menu(
            inline_action,
            menu=context_menu,
            section=section,
        )

    def _on_codeeditor_changed(self, codeeditor):
        """Update the toolbar context label and filename tracking.

        Called on tab switches and editor focus changes. Updates the
        "filename:line" label in the chat widget's toolbar and tracks
        which editor corresponds to which filename (for ghost text routing).

        Args:
            codeeditor: The now-active CodeEditor widget instance.
        """
        editor_plugin = self.get_plugin(Plugins.Editor)
        context_str = get_toolbar_context(codeeditor, editor_plugin)
        logger.debug(
            "Editor changed — context_str=%r, editor=%r", context_str, codeeditor
        )
        self.get_widget().update_toolbar_context(context_str)

        # Invalidate the cached open-files context — the set of "other"
        # files changes when the active file changes.
        self._context_service.invalidate_open_files()

        # Track filename → editor mapping for ghost text routing.
        # When the completion provider emits a ghost text for a filename,
        # we need to find the right editor widget to display it on.
        try:
            document_id = self._get_editor_completion_document_id(codeeditor)
            if document_id:
                self._filename_to_editor[document_id] = codeeditor
                logger.info(
                    "Registered editor mapping for %s during editor change",
                    document_id,
                )
        except Exception:
            pass

    @staticmethod
    def _get_editor_completion_document_id(codeeditor):
        """Return one stable completion document identifier for an editor."""
        filename = getattr(codeeditor, "filename", "") or ""
        if filename:
            return filename

        language = getattr(codeeditor, "language", "python") or "python"
        extension = {
            "python": ".py",
            "c": ".c",
            "cpp": ".cpp",
            "javascript": ".js",
            "typescript": ".ts",
            "json": ".json",
            "markdown": ".md",
        }.get(str(language).lower(), ".txt")
        return f"untitled-editor-{id(codeeditor)}{extension}"

    # --- Context menu action handler ---

    def _handle_context_action(self, action):
        """Handle a context menu AI action (Explain, Fix, Docstring, Ask).

        Gets the current selection and filename, builds an appropriate
        prompt, sends it to the chat, and switches focus to the AI Chat
        pane so the user can see the response.

        Args:
            action: One of "explain", "fix", "docstring", "ask".
        """
        editor_plugin = self.get_plugin(Plugins.Editor)
        if editor_plugin is None:
            return

        editor = editor_plugin.get_current_editor()
        if editor is None:
            return

        # Get the selected text — if nothing is selected, warn the user
        selection = editor.get_selected_text() or ""
        if not selection:
            self.get_widget().chat_display.append_error(
                "No code selected. Select some code first, then "
                "use the AI action from the right-click menu."
            )
            return

        # Build the prompt from the action type, selection, and filename.
        # Read the user's custom prompt template from config if available.
        import os

        filename = editor_plugin.get_current_filename() or ""
        basename = os.path.basename(filename) if filename else "untitled"
        prompt_template = self.get_conf(f"prompt_{action}", default=None)
        prompt = build_action_prompt(
            action, selection, basename, prompt_template=prompt_template
        )

        # Send the prompt to the chat and bring the AI Chat pane to focus
        self.get_widget().send_with_prompt(prompt)
        self.switch_to_plugin()

    # --- Plugin resolvers for the shared context service ---

    def _safe_get_editor_plugin(self):
        """Return the Spyder Editor plugin without raising."""
        return safe_get_plugin(self, Plugins.Editor)

    def _safe_get_projects_plugin(self):
        """Return the Spyder Projects plugin without raising."""
        return safe_get_plugin(self, Plugins.Projects)

    # --- Chat session persistence ---

    def _restore_initial_chat_session_state(self):
        """Restore chat sessions for the active project or global scope."""
        if self._chat_session_state_restored:
            return

        self._switch_chat_session_scope(
            self._get_active_project_path(),
            restore=True,
            save_current=False,
        )
        self._chat_session_state_restored = True

    def _get_active_project_path(self):
        """Return the active Spyder project path, if any."""
        projects_plugin = safe_get_plugin(self, Plugins.Projects)
        if projects_plugin is None:
            return None

        try:
            return projects_plugin.get_active_project_path()
        except Exception:
            return None

    def _on_project_loaded(self, project_path):
        """Switch persisted chat state when a project is opened."""
        self._context_service.invalidate_project()
        self._switch_chat_session_scope(project_path, restore=True)
        # A project can carry its own skills in .claude/skills (or Codex's or
        # OpenCode's equivalent), so opening one changes what is available.
        self._refresh_widget_skills("project-opened")

    def _on_project_closed(self, _project_path):
        """Return persisted chat state to the global scope when closing."""
        self._context_service.invalidate_project()
        self._switch_chat_session_scope(None, restore=True)
        # The project's own skills go away with it; a tab still holding one
        # is told on its next turn rather than silently losing it.
        self._refresh_widget_skills("project-closed")

    def _refresh_widget_skills(self, reason):
        """Ask the chat pane to re-scan the skill directories."""
        widget = self.get_widget()
        if widget is not None:
            widget.refresh_skills(reason)

    def _resolve_chat_session_storage_path(self, project_path=None):
        """Resolve the persistence file for the given project scope."""
        return get_chat_session_storage_path(project_path)

    def _get_chat_session_scope_info(self):
        """Return the current persistence-scope metadata for the widget."""
        storage_path = self._chat_session_storage_path
        if storage_path is None:
            storage_path = self._resolve_chat_session_storage_path(
                self._get_active_project_path()
            )

        if self._chat_session_project_path:
            scope_label = "Project"
        else:
            scope_label = "Global"

        return {
            "scope_label": scope_label,
            "project_path": self._chat_session_project_path or "",
            "storage_path": str(storage_path),
        }

    def _switch_chat_session_scope(self, project_path, restore=True, save_current=True):
        """Save the current scope and load sessions for the new scope."""
        # Same storage file: at most reload it; no scope change is needed.
        new_storage_path = self._resolve_chat_session_storage_path(project_path)
        current_storage_path = self._chat_session_storage_path

        if current_storage_path is not None and str(new_storage_path) == str(
            current_storage_path
        ):
            if restore:
                self._restore_chat_session_state(new_storage_path)
            return

        # Save the tabs of the old scope, then switch to the new file.
        if save_current:
            self._flush_chat_session_state()

        self._chat_session_project_path = project_path or None
        self._chat_session_storage_path = new_storage_path
        logger.info(
            "Chat session scope set to %s (%s)",
            project_path or "<global>",
            new_storage_path,
        )

        if restore:
            self._restore_chat_session_state(new_storage_path)

    def _restore_chat_session_state(self, storage_path):
        """Load persisted chat sessions and restore them into the widget."""
        state = load_chat_session_state(storage_path)
        session_count = len(state.get("sessions", [])) if isinstance(state, dict) else 0
        self.get_widget().restore_session_state(state)
        logger.info(
            "Restored %d chat session(s) from %s",
            session_count,
            storage_path,
        )

    def _schedule_chat_session_save(self):
        """Debounce chat-session persistence after UI state changes."""
        if self._chat_session_storage_path is None:
            self._chat_session_storage_path = self._resolve_chat_session_storage_path(
                self._get_active_project_path()
            )

        self._chat_session_save_timer.start(250)

    def _flush_chat_session_state(self):
        """Write the current chat sessions to the active persistence file."""
        # A pending debounced save is replaced by this one.
        timer = getattr(self, "_chat_session_save_timer", None)
        if timer is not None and timer.isActive():
            timer.stop()

        # Resolve the storage file of the current project the first time.
        if self._chat_session_storage_path is None:
            self._chat_session_storage_path = self._resolve_chat_session_storage_path(
                self._get_active_project_path()
            )

        widget = self.get_widget()
        if widget is None:
            return

        # Serialize every tab and write the file.
        state = widget.serialize_session_state()
        if save_chat_session_state(self._chat_session_storage_path, state):
            logger.debug(
                "Saved %d chat session(s) to %s",
                len(state.get("sessions", [])),
                self._chat_session_storage_path,
            )

    # --- IPython Console wiring ---

    @on_plugin_available(plugin=Plugins.IPythonConsole)
    def on_ipython_console_available(self):
        """Bind runtime-context collection to the IPython Console plugin."""
        ipython_plugin = self.get_plugin(Plugins.IPythonConsole)
        self._runtime_context.bind_ipython_console(ipython_plugin)

        variable_explorer = safe_get_plugin(self, Plugins.VariableExplorer)
        self._runtime_context.set_variable_explorer_plugin(variable_explorer)
        shell_targets, selected_shell_id = self._runtime_context.get_shell_targets()
        self.get_widget().update_runtime_shell_targets(
            shell_targets,
            selected_shell_id,
        )

    @on_plugin_teardown(plugin=Plugins.IPythonConsole)
    def on_ipython_console_teardown(self):
        """Release runtime-context signal wiring on console teardown."""
        self._runtime_context.unbind_ipython_console()

    @on_plugin_available(plugin=Plugins.VariableExplorer)
    def on_variable_explorer_available(self):
        """Reuse Variable Explorer settings for runtime namespace filters."""
        variable_explorer = self.get_plugin(Plugins.VariableExplorer)
        self._runtime_context.set_variable_explorer_plugin(variable_explorer)

    @on_plugin_teardown(plugin=Plugins.VariableExplorer)
    def on_variable_explorer_teardown(self):
        """Fall back to default namespace filters when Variable Explorer closes."""
        self._runtime_context.set_variable_explorer_plugin(None)

    # --- Insert code into editor ---

    def _preview_apply_code_into_editor(self, code):
        """Open a preview dialog before applying chat-generated code."""
        editor_plugin = self.get_plugin(Plugins.Editor)
        if editor_plugin is None:
            logger.warning(
                "Cannot preview chat code apply: Editor plugin not available",
            )
            return

        editor = editor_plugin.get_current_editor()
        if editor is None:
            logger.warning("Cannot preview chat code apply: No active editor")
            return

        # The dialog reads the opening mode from the selection and the
        # document itself.
        cursor = editor.textCursor()
        self._review_code_for_editor(
            editor,
            code,
            cursor_position=cursor.position(),
            selection_start=cursor.selectionStart(),
            selection_end=cursor.selectionEnd(),
        )

    def _review_code_for_editor(
        self,
        editor,
        code,
        *,
        cursor_position,
        selection_start,
        selection_end,
        default_mode=None,
    ):
        """Show the apply review for ``code`` in ``editor``; apply what is accepted.

        The one review path for code from the chat's Apply... and from the
        inline prompt: nothing reaches the editor before the person confirms,
        and accepted hunks are one undo step.
        """
        editor_plugin = self.get_plugin(Plugins.Editor)
        filename = (
            (editor_plugin.get_current_filename() if editor_plugin else "")
            or getattr(editor, "filename", "")
            or "Untitled"
        )
        widget = self.get_widget()
        dialog = CodeApplyDialog(
            filename=filename,
            document_text=editor.toPlainText(),
            code=code,
            cursor_position=cursor_position,
            selection_start=selection_start,
            selection_end=selection_end,
            default_mode=default_mode,
            # The review is opened from here rather than from the pane, so the
            # tokens come from the widget instead of being rebuilt.
            tokens=getattr(widget, "_ui_tokens", None),
            parent=widget,
        )
        logger.info(
            "Opened code apply review for %s (selection=%s, cursor=%d)",
            filename,
            selection_end > selection_start,
            cursor_position,
        )
        if dialog.exec_() != dialog.Accepted:
            logger.info("Cancelled code apply review")
            return

        plan = dialog.selected_plan()
        hunks = dialog.hunks()
        accepted = dialog.accepted_hunk_indexes()
        logger.info(
            "Accepted code apply review in %s mode (%d of %d changes)",
            plan["effective_mode"],
            len(accepted),
            len(hunks),
        )
        self._apply_code_into_editor(editor, code, plan, hunks, accepted)

    # --- Inline prompt ---

    def _open_inline_prompt(self, codeeditor=None):
        """Open the inline prompt on ``codeeditor``, else on the current editor."""
        editor = codeeditor
        if editor is None:
            editor_plugin = self.get_plugin(Plugins.Editor)
            editor = editor_plugin.get_current_editor() if editor_plugin else None
        if editor is None:
            logger.warning("Cannot open the inline prompt: no active editor")
            return
        self._inline_prompt.open(editor)

    def _install_inline_prompt_shortcut(self, codeeditor):
        """Bind the inline prompt's key on one editor.

        Like the completion shortcuts: bound when the editor is created, so
        a changed key applies to editors opened after a restart (the
        settings dialog says so). The attribute keeps the wrapper alive.
        """
        from qtpy.QtWidgets import QShortcut
        from qtpy.QtGui import QKeySequence

        key_combo = self.get_conf(
            "inline_prompt_shortcut",
            default=ASSISTANT_CONF_DEFAULTS["inline_prompt_shortcut"],
        )
        shortcut = QShortcut(QKeySequence(key_combo), codeeditor)
        shortcut.setContext(Qt.WidgetWithChildrenShortcut)
        shortcut.activated.connect(partial(self._open_inline_prompt, codeeditor))
        codeeditor._ai_chat_inline_prompt_shortcut = shortcut

    # --- @ mentions and sending the selection ---

    def _mention_entries(self):
        """The "@" list: open files first, then the project's, relative to the root.

        The project walk is the read tools' own, with a small budget because
        it runs while the person types: a large tree is cut short rather than
        making the list wait.
        """
        root = self._resolve_project_tools_root()
        if not root:
            return []
        current = (self._context_service.get_current_file() or {}).get("filename", "")
        open_paths = [current] + [
            item.get("filename", "")
            for item in self._context_service.get_open_files() or []
        ]
        open_files = [
            relative
            for relative in (self._relative_to_root(path, root) for path in open_paths)
            if relative
        ]
        budget = WalkBudget(
            max_entries=MENTION_WALK_ENTRIES, timeout_s=MENTION_WALK_SECONDS
        )
        project_files = sorted(
            relative for relative, _absolute in walk_project_files(root, root, budget)
        )
        return build_mention_entries(open_files, project_files)

    @staticmethod
    def _relative_to_root(path, root):
        """``path`` relative to ``root``, or "" when it is outside or empty."""
        if not path:
            return ""
        relative = os.path.relpath(os.path.realpath(path), os.path.realpath(root))
        return "" if relative.startswith("..") else relative

    def _install_send_selection_shortcut(self, codeeditor):
        """Bind the key that sends the editor selection to the chat, on one editor."""
        from qtpy.QtWidgets import QShortcut
        from qtpy.QtGui import QKeySequence

        key_combo = self.get_conf(
            "send_selection_shortcut",
            default=ASSISTANT_CONF_DEFAULTS["send_selection_shortcut"],
        )
        shortcut = QShortcut(QKeySequence(key_combo), codeeditor)
        shortcut.setContext(Qt.WidgetWithChildrenShortcut)
        shortcut.activated.connect(partial(self._send_selection_to_chat, codeeditor))
        codeeditor._ai_chat_send_selection_shortcut = shortcut

    def _send_selection_to_chat(self, codeeditor):
        """Mention the selected lines (or the current line) in the chat input.

        The mention is ``@path:start-end``; the lines are read when the
        message is sent, like any other mention. A file outside the project
        cannot be mentioned, and the pane says so.
        """
        widget = self.get_widget()
        root = self._resolve_project_tools_root()
        relative = self._relative_to_root(getattr(codeeditor, "filename", ""), root)
        if not relative:
            widget._active_session.display.append_info(
                "The current file is outside the project, so its lines cannot "
                "be mentioned in the chat."
            )
            return
        cursor = codeeditor.textCursor()
        document = codeeditor.document()
        first = document.findBlock(cursor.selectionStart()).blockNumber() + 1
        last = document.findBlock(cursor.selectionEnd()).blockNumber() + 1
        # A selection that ends at the start of a line does not include it.
        if (
            cursor.hasSelection()
            and last > first
            and document.findBlock(cursor.selectionEnd()).position()
            == cursor.selectionEnd()
        ):
            last -= 1
        logger.info("Sending %s lines %d-%d to the chat", relative, first, last)
        self.switch_to_plugin()
        widget.insert_mention(f"@{relative}:{first}-{last}")

    def _pause_ghost_for_inline_prompt(self, editor):
        """Clear and pause ghost text while the inline prompt is open."""
        manager = self._ghost_manager_for(editor)
        if manager is not None:
            manager.pause_suggestions("inline_prompt")

    def _resume_ghost_for_inline_prompt(self, editor):
        """Let ghost text come back once the inline prompt has closed."""
        manager = self._ghost_manager_for(editor)
        if manager is not None:
            manager.resume_suggestions("inline prompt closed")

    def _inline_prompt_editor_context(self, editor):
        """File name, language and text of the editor the prompt is open on."""
        return get_editor_context(editor, self.get_plugin(Plugins.Editor))

    def _review_inline_answer(self, editor, code, target):
        """Show the inline prompt's answer as a replacement of its target."""
        self._review_code_for_editor(
            editor,
            code,
            cursor_position=target["start"],
            selection_start=target["start"],
            selection_end=target["end"],
            default_mode=APPLY_MODE_REPLACE,
        )

    def _apply_code_into_editor(self, editor, code, plan, hunks=(), accepted=()):
        """Apply what the review accepted into the current editor.

        A document that changed since the review showed it is not touched:
        the line positions would point at other code. The pane says so
        instead, in the transcript, because a message box on this path
        would stop a person in the middle of their edit.
        """
        try:
            mode = apply_reviewed_change(editor, code, plan, list(hunks), accepted)
        except ValueError as error:
            logger.warning("Chat code apply refused: %s", error)
            self.get_widget().show_apply_refused(str(error))
            return
        logger.info("Applied chat code after preview in %s mode", mode)

    # --- Ghost text routing ---

    def _on_ghost_text_ready(self, filename, text, target):
        """Route ghost text from the completion provider to the right editor.

        Called when the AI completion provider has a suggestion ready.
        Finds the editor for the given filename and displays the ghost
        text on it via the GhostTextManager.

        Args:
            filename: The file the completion is for.
            text: The completion text to show as ghost text.
            target: Cursor target metadata for stale-display checks.
        """
        editor = self._filename_to_editor.get(filename)
        if editor is None:
            try:
                editor_plugin = self.get_plugin(Plugins.Editor)
                current_editor = editor_plugin.get_current_editor()
            except Exception:
                current_editor = None
            current_filename = getattr(current_editor, "filename", "") or ""
            if current_editor is not None and current_filename == filename:
                editor = current_editor
                self._filename_to_editor[filename] = current_editor
                logger.info(
                    "Recovered editor mapping for %s from the current editor",
                    filename,
                )
        if editor is None:
            logger.info("No editor found for %s, skipping ghost text", filename)
            return

        manager = self._ghost_manager_for(editor)
        if manager is None:
            logger.info("No ghost manager for editor of %s", filename)
            return

        logger.info(
            "Routing ghost text to editor for %s: chars=%d target=%s",
            filename,
            len(text or ""),
            target,
        )
        shown = manager.show_suggestion(text, target=target)
        if not shown:
            # The manager already logged the concrete reason (popup visible,
            # paused, target moved); this line only ties it to the file.
            logger.info("Ghost text not shown for %s", filename)

    def _on_ghost_lifecycle_event(self, event_name, payload):
        """Forward one editor-side ghost lifecycle event to the provider."""
        provider = self._get_completion_provider_instance()
        if provider is None or not hasattr(provider, "record_ghost_event"):
            return

        try:
            provider.record_ghost_event(event_name, payload)
        except Exception as error:
            logger.debug("Failed to record ghost lifecycle event: %s", error)

    def _inline_ai_available(self):
        """True when the completion provider can currently deliver ghost text."""
        provider = self._get_completion_provider_instance()
        return provider is not None and provider.inline_suggestions_active()

    def _get_completion_provider_instance(self):
        """Return the AI completion provider instance if it is available."""
        provider = self._completion_provider_instance
        if provider is not None:
            self._ensure_ghost_text_signal_connected(provider)
            return provider

        try:
            completions_plugin = self.get_plugin(Plugins.Completions)
            provider = completions_plugin.get_provider("ai_chat")
        except Exception:
            provider = None

        if provider is not None:
            self._ensure_ghost_text_signal_connected(provider)
        return provider

    def _ensure_ghost_text_signal_connected(self, provider=None):
        """Connect the completion provider ghost-text signal exactly once.

        The provider can become available before the plugin finishes its
        normal retry-based wiring. Manual and idle completions must not race
        ahead of that connection, otherwise the worker can return a valid
        completion that nobody routes to the editor.
        """
        # Look the provider up in the Completions plugin when not given.
        if provider is None:
            try:
                completions_plugin = self.get_plugin(Plugins.Completions)
                provider = completions_plugin.get_provider("ai_chat")
            except Exception:
                provider = None

        if provider is None:
            return None

        # Already connected to this provider: nothing to do.
        if self._ghost_text_signal_provider is provider:
            self._completion_provider_instance = provider
            return provider

        # A new provider instance: disconnect the old one so ghost text is
        # never delivered twice, then connect the new one.
        previous_provider = self._ghost_text_signal_provider
        if previous_provider is not None:
            try:
                previous_provider.sig_ghost_text_ready.disconnect(
                    self._on_ghost_text_ready
                )
            except Exception:
                pass

        provider.sig_ghost_text_ready.connect(self._on_ghost_text_ready)
        self._ghost_text_signal_provider = provider
        self._completion_provider_instance = provider
        logger.info("Ghost text signal connected to AI completion provider lazily")
        return provider

    def _request_manual_ai_completion(self, codeeditor):
        """Trigger one AI-only completion request for the given editor.

        The native Spyder completion path shows the popup menu immediately,
        which fights with inline ghost text. Manual AI completion should
        go straight to our provider so the result can appear as ghost text
        without the popup taking over.

        Parameters
        ----------
        codeeditor : CodeEditor
            The editor the shortcut was pressed in.

        Returns
        -------
        bool
            Always True: the key press was handled.
        """
        # Without our provider, fall back to Spyder's own completion.
        provider = self._get_completion_provider_instance()
        if provider is None:
            logger.info(
                "Manual AI completion fell back to Spyder completion because "
                "the provider is not ready"
            )
            codeeditor.do_completion()
            return True

        # Route answers for this document back to this editor.
        cursor = codeeditor.textCursor()
        filename = self._get_editor_completion_document_id(codeeditor)
        self._filename_to_editor[filename] = codeeditor
        logger.info(
            "Manual AI completion refreshed editor mapping for %s",
            filename,
        )
        # Read the document and the cursor as the person sees them.
        manager, editor_text, cursor = self._manual_completion_document_state(
            codeeditor, cursor
        )

        # One key press may arrive twice; the second one is dropped.
        if self._is_duplicate_manual_completion(filename, cursor):
            return True

        # Bring the provider's copy of the document up to date.
        language = getattr(codeeditor, "language", "python") or "python"
        self._sync_manual_completion_document(provider, language, filename, editor_text)

        # Build the completion request at the cursor and send it.
        req, current_word = self._build_manual_completion_request(
            codeeditor, filename, manager, cursor
        )
        req_id = self._manual_completion_req_id
        self._manual_completion_req_id -= 1
        self._send_manual_completion_request(
            provider, language, req, req_id, current_word
        )
        return True

    def _manual_completion_document_state(self, codeeditor, cursor):
        """Return the ghost manager, the document text and a cursor at the caret.

        Parameters
        ----------
        codeeditor : CodeEditor
            The editor.
        cursor : QTextCursor
            The editor's text cursor.

        Returns
        -------
        tuple of (GhostTextManager or None, str, QTextCursor)
            The editor's ghost manager, its text without any ghost, and a
            cursor placed where the person's caret is.
        """
        # A visible ghost is temporary document text: the provider must see
        # the document as the user sees it (without the ghost) and the cursor
        # where the user is, not after the inserted suggestion.
        manager = self._ghost_manager_for(codeeditor)
        if manager is not None:
            editor_text, cursor_position = manager.document_state_without_ghost()
        else:
            editor_text, cursor_position = codeeditor.toPlainText(), cursor.position()
        cursor = QTextCursor(codeeditor.document())
        cursor.setPosition(
            min(cursor_position, codeeditor.document().characterCount() - 1)
        )
        return manager, editor_text, cursor

    def _is_duplicate_manual_completion(self, filename, cursor):
        """Return whether this request repeats one just made, and remember it.

        Parameters
        ----------
        filename : str
            The document id.
        cursor : QTextCursor
            The cursor at the caret.

        Returns
        -------
        bool
            True when the request is a duplicate and must be dropped.
        """
        manual_target = (
            filename,
            int(cursor.position()),
            int(cursor.selectionStart()),
            int(cursor.selectionEnd()),
        )
        now = time.monotonic()
        # One key press can reach this method through both the editor-level
        # and the application-level shortcut filters; a real second press
        # never lands within this window, so treat it as the same press
        # even when a ghost shown in between moved the cursor.
        if (
            self._last_manual_completion_target == manual_target
            and (now - self._last_manual_completion_at) < 0.2
        ) or (now - self._last_manual_completion_at) < 0.15:
            logger.info(
                "Ignored duplicate manual AI completion dispatch for %s at offset=%d",
                filename,
                cursor.position(),
            )
            return True
        self._last_manual_completion_target = manual_target
        self._last_manual_completion_at = now
        return False

    def _sync_manual_completion_document(
        self, provider, language, filename, editor_text
    ):
        """Send the editor text to the provider when its copy differs.

        Parameters
        ----------
        provider : object
            The AI completion provider.
        language : str
            The editor's language.
        filename : str
            The document id.
        editor_text : str
            The document text without any ghost.
        """
        tracked_state = getattr(provider, "_document_states", {}).get(filename)
        # Open the document on first sight, else report a change, and only
        # when the provider's text differs from the editor's.
        if editor_text:
            sync_type = (
                CompletionRequestTypes.DOCUMENT_DID_OPEN
                if tracked_state is None
                else CompletionRequestTypes.DOCUMENT_DID_CHANGE
            )
            if tracked_state is None or tracked_state.text != editor_text:
                provider.send_request(
                    language,
                    sync_type,
                    {"file": filename, "text": editor_text},
                    self._manual_completion_req_id,
                )
                logger.debug(
                    "Manual AI completion synced editor text for %s via %s (%d chars)",
                    filename,
                    (
                        "DID_OPEN"
                        if sync_type == CompletionRequestTypes.DOCUMENT_DID_OPEN
                        else "DID_CHANGE"
                    ),
                    len(editor_text),
                )
            else:
                logger.info(
                    "Manual AI completion found tracked editor text already up to date for %s (%d chars)",
                    filename,
                    len(editor_text),
                )
        else:
            logger.info(
                "Manual AI completion could not read editor text for %s; dispatching with current tracked content",
                filename,
            )

    def _build_manual_completion_request(self, codeeditor, filename, manager, cursor):
        """Return the completion request at the cursor, and the current word.

        Parameters
        ----------
        codeeditor : CodeEditor
            The editor.
        filename : str
            The document id.
        manager : GhostTextManager or None
            The editor's ghost manager.
        cursor : QTextCursor
            The cursor at the caret.

        Returns
        -------
        tuple of (dict, str)
            The request and the word being typed ("" when unknown).
        """
        # The partial word at the cursor helps the provider complete it.
        try:
            current_word = codeeditor.get_current_word(
                completion=True,
                valid_python_variable=False,
            )
        except Exception:
            current_word = ""

        req = {
            "file": filename,
            "_ai_request_origin": (
                "manual"
                if manager is None or manager._request_is_manual
                else "automatic"
            ),
            "line": cursor.blockNumber(),
            "column": cursor.columnNumber(),
            "offset": cursor.position(),
            "selection_start": cursor.selectionStart(),
            "selection_end": cursor.selectionEnd(),
            "current_word": current_word,
        }
        return req, current_word

    def _send_manual_completion_request(
        self, provider, language, req, req_id, current_word
    ):
        """Send one manual completion request to the provider and log it.

        Parameters
        ----------
        provider : object
            The AI completion provider.
        language : str
            The editor's language.
        req : dict
            The completion request.
        req_id : int
            The request id; negative ids mark manual requests.
        current_word : str
            The word being typed, for the log.
        """
        filename = req["file"]
        # Use the provider's manual entry point when it has one.
        if hasattr(provider, "request_manual_completion"):
            provider.request_manual_completion(req, req_id)
        else:
            provider.send_request(
                language,
                CompletionRequestTypes.DOCUMENT_COMPLETION,
                req,
                req_id,
            )
        logger.debug(
            "Manual AI completion dispatched directly for %s at line=%d column=%d req_id=%d",
            filename,
            req["line"],
            req["column"],
            req_id,
        )
        logger.info(
            "Manual AI completion dispatched directly for %s at line=%d column=%d req_id=%d current_word=%r",
            filename,
            req["line"],
            req["column"],
            req_id,
            current_word,
        )

    def _schedule_global_manual_completion_shortcut(self, source="shortcut"):
        """Queue one manual completion dispatch after the current event."""
        if self._manual_completion_dispatch_pending:
            logger.info(
                "Manual AI completion shortcut scheduling skipped because one dispatch is already pending"
            )
            return False

        self._manual_completion_dispatch_pending = True

        def _dispatch():
            """Run the queued shortcut handling once the event is done."""
            self._manual_completion_dispatch_pending = False
            self._handle_global_manual_completion_shortcut(source=source)

        QTimer.singleShot(0, _dispatch)
        return True

    def _install_manual_completion_shortcut_filter(self):
        """Install the app-wide fallback filter for Ctrl+Shift+Space."""
        app = QApplication.instance()
        if app is None or self._manual_completion_filter is not None:
            return

        self._manual_completion_filter = _ManualCompletionShortcutFilter(self)
        app.installEventFilter(self._manual_completion_filter)
        logger.info("Installed application-level manual AI completion shortcut filter")

    def _remove_manual_completion_shortcut_filter(self):
        """Remove the app-wide fallback filter during shutdown."""
        app = QApplication.instance()
        if app is None or self._manual_completion_filter is None:
            return

        try:
            app.removeEventFilter(self._manual_completion_filter)
        except Exception:
            pass
        self._manual_completion_filter = None
        logger.info("Removed application-level manual AI completion shortcut filter")

    def _editor_has_manual_completion_focus(self):
        """Return True when the current focus belongs to the active editor."""
        return self._get_focused_codeeditor_for_manual_completion() is not None

    def _get_focused_codeeditor_for_manual_completion(self):
        """Return the active code editor when it currently owns focus."""
        try:
            editor_plugin = self.get_plugin(Plugins.Editor)
        except Exception:
            return None

        if editor_plugin is None:
            return None

        # The current editor, and the widget that has keyboard focus.
        codeeditor = editor_plugin.get_current_editor()
        if codeeditor is None:
            return None

        app = QApplication.instance()
        focus_widget = app.focusWidget() if app is not None else None
        if focus_widget is None:
            return None

        # Focus may sit on the editor or on its viewport (or inside them).
        targets = [codeeditor]
        viewport = getattr(codeeditor, "viewport", None)
        if callable(viewport):
            viewport = viewport()
        if viewport is not None and viewport is not codeeditor:
            targets.append(viewport)

        for target in targets:
            try:
                if focus_widget is target or target.isAncestorOf(focus_widget):
                    return codeeditor
            except Exception:
                continue

        return None

    def _handle_global_manual_completion_shortcut(self, source="shortcut"):
        """Dispatch the fallback manual completion shortcut to the editor."""
        # Act only when a code editor has focus.
        codeeditor = self._get_focused_codeeditor_for_manual_completion()
        if codeeditor is None:
            logger.info(
                "Manual AI completion shortcut from %s ignored because no code editor has focus",
                source,
            )
            return False

        # An editor missed at creation gets its ghost manager now.
        manager = self._ghost_manager_for(codeeditor)
        if manager is None:
            self._on_codeeditor_created(codeeditor)
            manager = self._ghost_manager_for(codeeditor)
        if manager is None:
            logger.info(
                "Manual AI completion shortcut from %s ignored because the ghost manager is unavailable",
                source,
            )
            return False

        logger.info(
            "Manual AI completion shortcut from %s dispatched for %s",
            source,
            getattr(codeeditor, "filename", "") or "<untitled>",
        )
        manager.request_completion()
        return True

    # --- Completions plugin wiring ---

    @on_plugin_available(plugin=Plugins.Completions)
    def on_completions_available(self):
        """Wire ghost text signal from the AI completion provider.

        The completion provider may not be fully registered yet when
        this fires, so we retry with a short delay if needed.
        """
        self._connect_ghost_text_retries = 0
        self._try_connect_ghost_text()

    def _try_connect_ghost_text(self):
        """Attempt to connect to the AI completion provider's ghost text signal.

        The Completions plugin loads providers asynchronously, so our
        ai_chat provider may not be in the providers dict yet when the
        Completions plugin first becomes available. We retry up to 10
        times with a 500ms delay.
        """
        try:
            completions_plugin = self.get_plugin(Plugins.Completions)
            # Spyder stores providers as: providers[name] = {"instance": ..., ...}
            provider_info = completions_plugin.providers.get("ai_chat")
            if provider_info and isinstance(provider_info, dict):
                provider_instance = provider_info.get("instance")
                if provider_instance is not None:
                    logger.info(
                        "AI completion provider instance became available for ghost-text wiring"
                    )
                    self._sync_completion_provider_settings(provider_instance)
                    self._ensure_ghost_text_signal_connected(provider_instance)
                    return

            # Provider not ready yet — retry with a short delay
            self._connect_ghost_text_retries += 1
            if self._connect_ghost_text_retries <= 10:
                logger.debug(
                    "AI completion provider not ready yet, retry %d/10",
                    self._connect_ghost_text_retries,
                )
                QTimer.singleShot(500, self._try_connect_ghost_text)
            else:
                logger.warning(
                    "AI completion provider not found after 10 retries. "
                    "Ghost text completions will not be available."
                )
        except Exception as e:
            logger.warning("Failed to wire ghost text signal: %s", e)

    @on_plugin_teardown(plugin=Plugins.Completions)
    def on_completions_teardown(self):
        """Disconnect ghost text signal on teardown."""
        try:
            provider_instance = self._ghost_text_signal_provider
            if provider_instance is not None:
                provider_instance.sig_ghost_text_ready.disconnect(
                    self._on_ghost_text_ready
                )
        except Exception:
            pass  # Provider may already be destroyed
        finally:
            self._ghost_text_signal_provider = None
            self._completion_provider_instance = None

    # --- Optional plugin wiring ---

    @on_plugin_available(plugin=Plugins.Preferences)
    def on_preferences_available(self):
        """Register our config page with Spyder's Preferences dialog.

        This makes the "AI Chat" section appear in Preferences where
        users can configure the Ollama connection, prompts, etc.
        """
        preferences = self.get_plugin(Plugins.Preferences)
        preferences.register_plugin_preferences(self)

    # --- Config change handlers -------------------------------------------
    # Grouped by the reaction they trigger; Spyder passes (option, value)
    # when a handler observes several options.

    @on_conf_change(option=list(CHAT_BACKEND_OPTION_KEYS))
    def on_chat_backend_option_changed(self, option, value):
        """Any provider/endpoint change rebuilds the chat provider settings."""
        del option, value
        self._defer_conf_reaction(self._refresh_chat_provider_settings)

    @on_conf_change(option=["mcp_enabled", "mcp_host", "mcp_port"])
    def on_mcp_option_changed(self, option, value):
        """Any MCP option change restarts the embedded server."""
        del option, value
        self._defer_conf_reaction(self._reconfigure_mcp_server)

    @on_conf_change(option=["chat_provider", "chat_model"])
    def on_chat_model_option_changed(self, option, value):
        """Selected provider/model drive both the chat toolbar and completions."""
        del option, value
        self._defer_conf_reaction(self._sync_chat_model_selection_from_conf)

    @on_conf_change(option=list(COMPLETION_PROVIDER_OPTION_KEYS))
    def on_completion_option_changed(self, option, value):
        """Completion-related options are pushed to the completion provider."""
        del option, value
        self._defer_conf_reaction(self._sync_completion_provider_settings)

    @on_conf_change(option=list(ASSISTANT_APPEARANCE_KEYS))
    def on_appearance_option_changed(self, option, value):
        """Appearance options are applied live to every chat display."""
        if not hasattr(self, "_pending_appearance"):
            return
        self._pending_appearance[option] = value
        self._defer_conf_reaction(self._flush_appearance_settings)

    def _defer_conf_reaction(self, callback):
        """Apply a settings burst once, using its final configuration."""
        if getattr(self, "_closing", False) or not hasattr(
            self, "_conf_reaction_timer"
        ):
            return
        self._conf_reactions[callback] = None
        self._conf_reaction_timer.start(0)

    def _flush_conf_reactions(self):
        """Run each queued configuration reaction once, in queue order.

        Called by the debounce timer after a burst of option changes, so a
        dialog that saves many options triggers each reaction a single time.
        """
        # Take the queue first, so a reaction that changes options queues
        # into a fresh one rather than this one.
        callbacks = self._conf_reactions
        self._conf_reactions = {}
        # Refreshing the chat provider settings already syncs the completion
        # provider, so that reaction would only repeat the same work.
        if self._refresh_chat_provider_settings in callbacks:
            callbacks.pop(self._sync_completion_provider_settings, None)
        for callback in callbacks:
            callback()

    def _flush_appearance_settings(self):
        """Apply the collected appearance changes to every chat display."""
        # Take and clear the pending changes, then apply them in one call.
        settings = self._pending_appearance
        self._pending_appearance = {}
        self.get_widget().update_all_display_appearance(**settings)

    # --- Behavior config change handlers ---
    # These propagate ghost text options to all editor ghost text managers.

    @on_conf_change(option="completion_manual_only")
    def on_completion_manual_only_changed(self, value):
        """Apply the manual-only suggestion mode to every editor at once.

        Kept separate from on_ghost_option_changed: that handler treats any
        key it does not recognise as a timing value in milliseconds.
        """
        for manager in self._ghost_managers.values():
            manager.set_manual_only(value)
        self._sync_completion_provider_settings()

    @on_conf_change(option=list(GHOST_TEXT_OPTION_KEYS))
    def on_ghost_option_changed(self, option, value):
        """Ghost text timing and popup policy apply to every editor's manager."""
        for manager in self._ghost_managers.values():
            if option == "native_popup_policy":
                manager.set_native_popup_policy(value)
            elif option == "idle_completion_delay_ms":
                manager.update_timing(idle_ms=value)
            else:
                manager.update_timing(post_accept_ms=value)

    @on_plugin_teardown(plugin=Plugins.Preferences)
    def on_preferences_teardown(self):
        """Remove our config page from Preferences on teardown."""
        preferences = self.get_plugin(Plugins.Preferences)
        preferences.deregister_plugin_preferences(self)

    def _register_existing_editors(self, editor_plugin):
        """Install AI wiring on editors restored before plugin startup."""
        try:
            filenames = editor_plugin.get_filenames() or []
        except Exception:
            filenames = []

        seen_editors = set()
        installed_count = 0
        for filename in filenames:
            try:
                codeeditor = editor_plugin.get_codeeditor_for_filename(filename)
            except Exception:
                codeeditor = None

            if codeeditor is None:
                continue

            editor_id = id(codeeditor)
            if editor_id in seen_editors:
                continue

            seen_editors.add(editor_id)
            self._on_codeeditor_created(codeeditor)
            document_id = self._get_editor_completion_document_id(codeeditor)
            self._filename_to_editor[document_id] = codeeditor
            installed_count += 1
        logger.info(
            "Registered AI Chat wiring on %d pre-existing editor(s)",
            installed_count,
        )
