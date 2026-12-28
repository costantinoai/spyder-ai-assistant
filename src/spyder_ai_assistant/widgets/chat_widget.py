"""Main chat widget for the AI Chat plugin.

This is the PluginMainWidget that provides the dockable chat pane in
Spyder. Supports multiple chat sessions as tabs, each with its own
conversation history and display. All sessions share the same background
worker, model selector, and input area.

Architecture:
    UI (main thread) ──signals──> ChatWorker (background QThread)
    ChatWorker ──signals──> UI (main thread)

Multi-tab design:
    - ChatSession: holds a transcript (MessageList) + messages list for one conversation
    - QTabWidget: manages multiple ChatSessions with closable tabs
    - The input, buttons, worker, and toolbar are shared across all tabs
    - Streaming always targets the tab that initiated the request
"""

import logging
import os
from functools import partial
from uuid import uuid4
from datetime import datetime

from qtpy.QtCore import QEvent, Qt, Signal, QThread
from qtpy.QtGui import QColor
from spyder.utils.icon_manager import ima
from qtpy.QtWidgets import (
    QVBoxLayout,
    QHBoxLayout,
    QSplitter,
    QPushButton,
    QComboBox,
    QLabel,
    QDialog,
    QFileDialog,
    QMenu,
    QSizePolicy,
    QTabWidget,
    QToolButton,
    QWidget,
)

from spyder.api.widgets.main_widget import PluginMainWidget
from spyder.config.gui import is_dark_interface

from spyder_ai_assistant.backend.worker import ChatWorker
from spyder_ai_assistant.utils.assistant_settings import (
    ASSISTANT_APPEARANCE_KEYS,
    DEFAULT_SKILL_MAX_BODY_CHARS,
    AssistantSettings,
    parse_skill_extra_dirs,
)
from spyder_ai_assistant.utils.chat_inference import (
    describe_chat_inference_source,
    format_chat_temperature,
    make_chat_inference_record,
    resolve_chat_inference_options,
)
from spyder_ai_assistant.utils.chat_themes import (
    get_theme_colors,
    parse_color_overrides,
)
from spyder_ai_assistant.utils.context import build_system_context_block
from spyder_ai_assistant.utils.error_messages import format_provider_problem
from spyder_ai_assistant.utils.provider_profiles import (
    PROVIDER_KIND_OPENAI_COMPATIBLE,
    resolve_preferred_profile,
    serialize_provider_profiles,
)
from spyder_ai_assistant.widgets.model_selection import (
    format_model_tooltip,
    populate_model_combo,
    select_model,
)
from spyder_ai_assistant.utils.prompt_library import (
    build_chat_prompt_preset_block,
    get_chat_prompt_preset,
    normalize_chat_prompt_preset,
)
from spyder_ai_assistant.utils.runtime_bridge import (
    build_runtime_bridge_instructions,
)
from spyder_ai_assistant.utils.skill_library import normalize_skill_name
from spyder_ai_assistant.utils.skill_scripts import (
    build_skill_script_instructions,
)
from spyder_ai_assistant.utils.skill_tools import build_skill_tools_instructions
from spyder_ai_assistant.utils.slash_commands import (
    COMMAND_CLEAR_SKILL,
    COMMAND_EXPORT,
    COMMAND_MANAGE_SKILLS,
    COMMAND_MODE,
    COMMAND_NEW_TAB,
    COMMAND_REGENERATE,
    COMMAND_SESSIONS,
    COMMAND_TAB_SETTINGS,
    RESOLUTION_COMMAND,
    RESOLUTION_SKILL,
    RESOLUTION_UNKNOWN,
    resolve_slash_input,
)
from spyder_ai_assistant.utils.skill_enrolment import describe_collection
from spyder_ai_assistant.widgets.skill_controller import SkillController
from spyder_ai_assistant.widgets.skill_manager_dialog import SkillManagerDialog
from spyder_ai_assistant.widgets.slash_popup import SlashPopupController
from spyder_ai_assistant.utils.transcript import resolve_appearance
from spyder_ai_assistant.utils.ui_stylesheet import (
    apply_dialog_theme,
    pane_stylesheet,
)
from spyder_ai_assistant.utils.ui_tokens import build_tokens
from spyder_ai_assistant.widgets.message_bubble import MessageList
from spyder_ai_assistant.utils.mentions import (
    describe_attachments,
    find_mentions,
    read_mentions,
)
from spyder_ai_assistant.utils.chat_workflows import (
    DEBUG_ACTION_LABELS,
    build_debug_prompt,
    build_export_markdown,
)
from spyder_ai_assistant.widgets.assistant_settings_dialog import (
    AssistantSettingsDialog,
)
from spyder_ai_assistant.widgets.chat_input import ChatInput
from spyder_ai_assistant.widgets.chat_settings_dialog import ChatSettingsDialog
from spyder_ai_assistant.widgets.provider_profiles_dialog import (
    ProviderProfilesDialog,
)
from spyder_ai_assistant.widgets.session_controller import (
    ChatSession,
    SessionController,
)
from spyder_ai_assistant.widgets.turn_controller import TurnController

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# ChatWidget — the main dockable pane
# ---------------------------------------------------------------------------

# Panel width (px) below which the action row shows icons only. Above it the
# labels fit next to the icons; below it they would force a minimum dock
# width wider than Spyder's own side panes.
COMPACT_ACTION_ROW_WIDTH = 520


def action_row_button_style(panel_width):
    """Return the tool-button style for the action row at ``panel_width``."""
    if int(panel_width) < COMPACT_ACTION_ROW_WIDTH:
        return Qt.ToolButtonIconOnly
    return Qt.ToolButtonTextBesideIcon


class ChatWidget(PluginMainWidget):
    """Main widget for the AI Chat dockable pane.

    Provides a tabbed chat interface with:
    - Multiple chat sessions (tabs) with independent conversation histories
    - Model selection dropdown in the toolbar
    - Shared text input with Enter-to-send behavior
    - Compact runtime/session controls plus Stop/Send
    - Status indicator showing generation state and speed

    All chat-provider communication happens on a background QThread to keep
    the UI responsive during LLM inference.
    """

    # Signal to dispatch a chat request to the background worker.
    # Args: provider id (str), model name (str), messages list, options dict
    sig_send_chat = Signal(str, str, list, dict)

    # Signal to request model listing from the background worker
    sig_list_models = Signal()
    # Signal to update chat-provider settings on the worker thread
    sig_update_provider_settings = Signal(dict)

    # Emitted when the user clicks "Apply..." on a code block.
    # Bubbles up from the transcript so the plugin can open the apply preview.
    sig_apply_code = Signal(str)

    # The answer or the error of a detached request (one that is not a chat
    # turn, such as the inline prompt in the editor): request id, then text.
    sig_detached_response = Signal(str, str)
    sig_detached_error = Signal(str, str)

    # Enable the built-in loading spinner in the corner toolbar
    ENABLE_SPINNER = True

    def __init__(self, name, plugin, parent=None):
        """Set the pane's initial state; the widgets are built in ``setup``.

        Parameters
        ----------
        name : str
            Spyder's name for this main widget.
        plugin : SpyderDockablePlugin
            The plugin that owns the pane.
        parent : QWidget, optional
            The Qt parent.
        """
        super().__init__(name, plugin, parent)

        # Currently selected provider-aware model entry from the combo box.
        self._current_provider = self.get_conf("chat_provider", default="ollama")
        self._current_provider_label = ""
        self._current_provider_kind = self._current_provider
        self._current_provider_profile_id = self.get_conf(
            "chat_provider_profile_id", default=""
        )
        self._current_model = ""
        self._worker_request_id = None
        # Requests sent for someone else through this pane's worker; their
        # results are handed on by id and never reach the transcript.
        self._detached_request_ids = set()
        # Where @ mentions are read from and what the "@" list offers; the
        # plugin sets both (set_mention_sources). Until then: nothing.
        self._mention_root_provider = lambda: ""
        self._mention_entries_provider = lambda: []

        # Callable that returns editor context dict (set by plugin).
        # When set, _send_message() enriches the system prompt with
        # the current file content and cursor position.
        self._context_provider = None
        # Callable that changes the explicit runtime target shell.
        self._runtime_target_handler = None
        # Extracted controllers for session/history and turn lifecycle.
        self._session_ctrl = None
        self._turn_ctrl = None
        # Cached public runtime snapshot for toolbar status and exports.
        self._runtime_context_snapshot = {}
        # Cached runtime shell-target records used by the toolbar selector.
        self._runtime_shells = []
        # Latest provider diagnostics emitted by the worker after model refresh.
        self._provider_diagnostics = []
        # Set by the plugin: probes one profile endpoint on a worker thread.
        self._provider_connection_tester = None
        # Latest provider-aware model payloads emitted by the worker.
        self._available_model_payloads = []
        # Currently open global assistant settings dialog, if any.
        self._assistant_settings_dialog = None
        # Callable returning the embedded MCP server status snapshot.
        self._mcp_server_status_provider = None
        # Callable launching one external MCP-aware client terminal.
        self._mcp_client_launcher = None

    # --- PluginMainWidget interface ---

    def get_title(self):
        """Widget title shown in the pane header and View > Panes menu."""
        return "AI Chat"

    def setup(self):
        """Build the UI and start the background worker thread.

        Called once during widget initialization by Spyder's plugin
        infrastructure. Creates all child widgets, sets up the toolbar,
        connects signals between the UI and the background worker, and
        starts the worker thread.
        """
        # Top of the pane: the model selector, the status and context
        # labels and the console selector, then their places in the
        # toolbar and in the context row below it.
        self._build_toolbar_widgets()
        context_row = self._build_context_row()

        # The hamburger menu: create every action first, because the
        # settings and session buttons below reuse several of them.
        refresh_action = self._create_menu_actions()
        self._fill_options_menu(refresh_action)

        # The chat sessions as tabs, the input below them, and the action
        # row with the debug, regenerate, session, settings, Stop and
        # Send buttons.
        self._build_session_tabs()
        splitter = self._build_input_splitter()
        controls_layout = self._build_action_row(refresh_action)

        # Stack all rows into the pane, theme it and fix the keyboard order.
        self._assemble_content_layout(context_row, splitter, controls_layout)
        self._set_keyboard_tab_order()

        # The worker and the controllers that drive turns and skills,
        # then every signal between them and the widgets.
        self._create_worker_and_turn_controller()
        self._create_skill_services()
        self._connect_worker_signals()
        self._connect_ui_signals()

        # Start the worker thread and fetch available models
        self._thread.start()
        self.sig_list_models.emit()

    def _build_toolbar_widgets(self):
        """Create the model selector, the status labels and the console selector.

        These widgets sit in the toolbar and in the context row; only their
        creation and styling happen here, their placement in
        ``_build_context_row``.
        """
        # --- Model selector in the main toolbar ---
        self.model_combo = QComboBox(self)
        self.model_combo.setMinimumWidth(140)
        self.model_combo.setSizeAdjustPolicy(
            QComboBox.AdjustToMinimumContentsLengthWithIcon
        )
        # Long enough for a typical "name (size)" label without truncation
        # while still fitting a narrow dock next to the mode selector.
        self.model_combo.setMinimumContentsLength(24)
        self.model_combo.setAccessibleName("Chat model")
        self.model_combo.addItem("Loading models…", None)
        self.model_combo.setEnabled(False)
        self.model_combo.setToolTip("Select the AI model for chat")
        self.model_combo.ID = "ai_chat_model_selector"

        # Status label: generation state and speed, shown in the footer.
        self.status_label = QLabel("Connecting...")
        self.status_label.ID = "ai_chat_status_label"
        # Spyder's ``ID`` is for its own action routing; the style engine can
        # only select on an object name, so both are set deliberately.
        self.status_label.setObjectName("aiChatStatus")

        # The first provider problem, shown in the pane rather than only in
        # the status label's tooltip: a tooltip is invisible until hovered,
        # so a misconfigured endpoint just looked like silence.
        self.provider_issue_label = QLabel("")
        self.provider_issue_label.ID = "ai_chat_provider_issue_label"
        self.provider_issue_label.setObjectName("aiChatProviderIssue")
        self.provider_issue_label.setWordWrap(True)
        self.provider_issue_label.setVisible(False)

        # Context label: shows current file and cursor line (e.g. "main.py:42")
        self.context_label = QLabel("")
        self.context_label.ID = "ai_chat_context_label"
        self.context_label.setObjectName("aiChatContext")
        self.context_label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.context_label.setToolTip("Current editor file and cursor position")

        # Runtime label: shows the active kernel state without dumping
        # console or variable content into the normal chat prompt path.
        self.runtime_label = QLabel("Kernel: unavailable")
        self.runtime_label.ID = "ai_chat_runtime_label"
        self.runtime_label.setObjectName("aiChatRuntime")
        self.runtime_label.setToolTip("Active IPython console runtime status")

        # Console selector: hidden until there is more than one console to
        # choose from; the first entry follows the active console.
        self.runtime_target_combo = QComboBox(self)
        self.runtime_target_combo.setMinimumWidth(120)
        self.runtime_target_combo.setSizeAdjustPolicy(
            QComboBox.AdjustToMinimumContentsLengthWithIcon
        )
        self.runtime_target_combo.setMinimumContentsLength(12)
        self.runtime_target_combo.hide()
        self.runtime_target_combo.setToolTip(
            "Choose which Spyder IPython console the runtime bridge should inspect"
        )
        self.runtime_target_combo.ID = "ai_chat_runtime_target_selector"
        self.runtime_target_combo.addItem("Follow Active Console", "")

    def _build_context_row(self):
        """Put the model selector in the toolbar and build the context row.

        Returns
        -------
        QHBoxLayout
            The row with the editor context, the kernel status and the
            console selector, placed below the toolbar.
        """
        # The model selector is the only control in the main toolbar.
        toolbar = self.get_main_toolbar()
        self.add_item_to_toolbar(
            self.model_combo,
            toolbar=toolbar,
            section="main",
        )
        # Secondary context belongs below the model selector so a narrow dock
        # does not hide all controls in the toolbar overflow menu.
        context_row = QHBoxLayout()
        context_row.addWidget(self.context_label, 1)
        context_row.addWidget(self.runtime_label)
        context_row.addWidget(self.runtime_target_combo)
        return context_row

    def _create_menu_actions(self):
        """Create the actions of the options menu.

        Returns
        -------
        QAction
            The "Refresh Models" action; the settings button's menu reuses it,
            while the other actions are kept as attributes.
        """
        # --- Options menu actions (hamburger menu in corner toolbar) ---
        refresh_action = self.create_action(
            "ai_chat_refresh_models",
            text="Refresh Models",
            triggered=self._refresh_models,
        )
        self._new_tab_action = self.create_action(
            "ai_chat_new_tab",
            text="New Chat Tab",
            triggered=self._add_new_tab,
        )
        self._export_action = self.create_action(
            "ai_chat_export",
            text="Export Chat...",
            triggered=self._export_chat,
        )
        # Copy and Apply otherwise exist only as links in the transcript.
        # A link can be activated by putting the cursor on it and pressing
        # Return, but Qt does not let Tab walk between them inside a
        # read-only text edit, so the menu is what actually makes them
        # reachable without a mouse.
        self._copy_code_action = self.create_action(
            "ai_chat_copy_last_code",
            text="Copy last code block",
            triggered=self._copy_last_code_block,
        )
        self._apply_code_action = self.create_action(
            "ai_chat_apply_last_code",
            text="Apply last code block...",
            triggered=self._apply_last_code_block,
        )
        self._delete_exchange_action = self.create_action(
            "ai_chat_delete_exchange",
            text="Delete Exchange...",
            triggered=self._open_exchange_delete_dialog,
        )
        self._chat_settings_action = self.create_action(
            "ai_chat_tab_settings",
            text="Tab settings...",
            triggered=self._open_chat_settings_dialog,
        )
        self._assistant_settings_action = self.create_action(
            "ai_chat_assistant_settings",
            text="Assistant Settings...",
            triggered=self._open_assistant_settings_dialog,
        )
        self._history_action = self.create_action(
            "ai_chat_history",
            text="Chat History...",
            triggered=self._open_history_browser,
        )
        self._provider_profiles_action = self.create_action(
            "ai_chat_provider_profiles",
            text="Provider Profiles...",
            triggered=self._open_provider_profiles_dialog,
        )
        return refresh_action

    def _fill_options_menu(self, refresh_action):
        """Add the actions to the options (hamburger) menu, in menu order.

        Parameters
        ----------
        refresh_action : QAction
            The "Refresh Models" action, listed first.
        """
        # The menu order is the order a user scans: models, tabs, settings,
        # code actions, then the session history and export.
        options_menu = self.get_options_menu()
        self.add_item_to_menu(refresh_action, menu=options_menu)
        self.add_item_to_menu(self._new_tab_action, menu=options_menu)
        self.add_item_to_menu(self._assistant_settings_action, menu=options_menu)
        self.add_item_to_menu(self._provider_profiles_action, menu=options_menu)
        self.add_item_to_menu(self._chat_settings_action, menu=options_menu)
        self.add_item_to_menu(self._copy_code_action, menu=options_menu)
        self.add_item_to_menu(self._apply_code_action, menu=options_menu)
        self.add_item_to_menu(self._delete_exchange_action, menu=options_menu)
        self.add_item_to_menu(self._history_action, menu=options_menu)
        self.add_item_to_menu(self._export_action, menu=options_menu)

    def _build_session_tabs(self):
        """Create the tab widget, its "+" button, the session controller and the first tab."""
        # --- Tab widget for multiple chat sessions ---
        self._tab_widget = QTabWidget(self)
        self._tab_widget.setTabsClosable(True)
        self._tab_widget.setMovable(True)
        self._tab_widget.tabCloseRequested.connect(self._close_tab)
        self._tab_widget.tabBar().tabMoved.connect(
            lambda _from, _to: self._notify_session_state_changed("tab-move")
        )

        # "+" button in the tab bar corner to create new tabs
        add_tab_btn = QToolButton(self)
        add_tab_btn.setText("+")
        add_tab_btn.setToolTip("New chat session")
        add_tab_btn.clicked.connect(self._add_new_tab)
        self._tab_widget.setCornerWidget(add_tab_btn, Qt.TopRightCorner)

        # The session controller owns the tabs' sessions and their history.
        self._session_ctrl = SessionController(
            self._tab_widget,
            appearance_applier=self._apply_current_appearance,
            generating_session_getter=lambda: self._generating_session,
            session_initializer=self._initialize_session,
            # Injected once here so every construction path inside the
            # controller builds the same kind of transcript, rather than each
            # call site having to remember the factory.
            session_factory=partial(ChatSession, display_factory=self._make_transcript),
            # Resolved when a dialog opens, not now: the tokens are built at
            # the end of setup, well after this controller exists.
            dialog_theme=lambda dialog: apply_dialog_theme(
                dialog, getattr(self, "_ui_tokens", None)
            ),
        )

        # Create the first tab
        self._add_new_tab()

    def _build_input_splitter(self):
        """Create the chat input and the splitter that holds it below the tabs.

        Returns
        -------
        QSplitter
            The vertical splitter with the tabs on top and the input below.
        """
        # Chat input: text field with Enter-to-send, Shift+Enter for newline
        self.chat_input = ChatInput(self)

        # Vertical splitter between tabs and input so the user can
        # resize the input area by dragging the divider
        splitter = QSplitter(Qt.Vertical)
        splitter.addWidget(self._tab_widget)
        splitter.addWidget(self.chat_input)
        splitter.setStretchFactor(0, 4)  # Tabs get ~80% of space
        splitter.setStretchFactor(1, 1)  # Input gets ~20% of space
        return splitter

    def _build_action_row(self, refresh_action):
        """Create the action row below the input.

        Parameters
        ----------
        refresh_action : QAction
            The "Refresh Models" action, also listed in the settings menu.

        Returns
        -------
        QHBoxLayout
            The row: debug, regenerate, sessions and settings on the left,
            Stop and Send on the right.
        """
        # Compact action row: keep the common actions visible while moving
        # the lower-frequency debug variants behind a small menu button.
        controls_layout = QHBoxLayout()
        self._build_debug_menu_button()
        # The buttons that open menus: regenerate, settings and sessions.
        self._build_menu_buttons(refresh_action)
        # Stop and Send, then the width rule shared by the labelled buttons.
        self._build_send_buttons()
        # Left group, a stretch, then the two send controls on the right.
        controls_layout.addWidget(self.debug_menu_btn)
        controls_layout.addWidget(self.regenerate_btn)
        controls_layout.addWidget(self.session_btn)
        controls_layout.addWidget(self.chat_settings_btn)
        controls_layout.addStretch()
        controls_layout.addWidget(self.stop_btn)
        controls_layout.addWidget(self.send_btn)
        return controls_layout

    def _build_debug_menu_button(self):
        """Create one action per debug variant and the Debug menu button."""
        # One registered action per debug variant, keyed by its name.
        self._debug_actions = {
            action: self.create_action(
                f"ai_chat_debug_{action}",
                text=DEBUG_ACTION_LABELS.get(action, action),
                triggered=lambda checked=False, action=action: self._send_debug_prompt(
                    action
                ),
            )
            for action in DEBUG_ACTION_LABELS
        }
        # One menu button holds all debug variants, so the row stays short.
        self.debug_menu_btn = QToolButton(self)
        self.debug_menu_btn.setText("Debug")
        self.debug_menu_btn.setIcon(ima.icon("bug"))
        self.debug_menu_btn.setPopupMode(QToolButton.InstantPopup)
        self.debug_menu_btn.setToolTip(
            "Runtime-aware debugging actions for the active chat tab"
        )
        # The menu lists the variants in the order the labels define.
        debug_menu = QMenu(self.debug_menu_btn)
        for action in DEBUG_ACTION_LABELS:
            debug_menu.addAction(self._debug_actions[action])
        self.debug_menu_btn.setMenu(debug_menu)

    def _build_menu_buttons(self, refresh_action):
        """Create the Regenerate, Settings and Sessions tool buttons with their menus.

        Parameters
        ----------
        refresh_action : QAction
            The "Refresh Models" action, listed at the end of the settings menu.
        """
        # Regenerate: a plain button, connected in _connect_ui_signals.
        self.regenerate_btn = QToolButton(self)
        self.regenerate_btn.setText("Regenerate")
        self.regenerate_btn.setIcon(ima.icon("restart"))
        self.regenerate_btn.setToolTip(
            "Remove the last assistant answer on this tab and ask again"
        )
        # Settings: the assistant, tab and provider dialogs in one menu.
        self.chat_settings_btn = QToolButton(self)
        self.chat_settings_btn.setText("Settings")
        self.chat_settings_btn.setIcon(ima.icon("configure"))
        self.chat_settings_btn.setToolTip(
            "Settings for the assistant and this chat tab"
        )
        # The whole button opens the menu. A split button that opened a
        # different dialog on click than its arrow did hid the per-tab
        # settings behind the arrow (GitHub issue #4).
        self.chat_settings_btn.setPopupMode(QToolButton.InstantPopup)
        settings_menu = QMenu(self.chat_settings_btn)
        settings_menu.addAction(self._assistant_settings_action)
        settings_menu.addAction(self._chat_settings_action)
        settings_menu.addAction(self._provider_profiles_action)
        settings_menu.addSeparator()
        settings_menu.addAction(refresh_action)
        self.chat_settings_btn.setMenu(settings_menu)
        # Sessions: a click opens the history browser, the arrow opens the
        # other session actions.
        self.session_btn = QToolButton(self)
        self.session_btn.setText("Sessions")
        self.session_btn.setIcon(ima.icon("history"))
        self.session_btn.setPopupMode(QToolButton.MenuButtonPopup)
        self.session_btn.setToolTip("Browse saved chats and open other session actions")
        session_menu = QMenu(self.session_btn)
        session_menu.addAction(self._history_action)
        session_menu.addAction(self._new_tab_action)
        session_menu.addAction(self._delete_exchange_action)
        session_menu.addAction(self._export_action)
        self.session_btn.setMenu(session_menu)
        # Backward-compatible alias used by older harnesses.
        self.history_btn = self.session_btn

    def _build_send_buttons(self):
        """Create the Stop and Send buttons and size the labelled action buttons."""
        # Stop is hidden until a response streams; Send is enabled only once
        # there is text to send.
        self.stop_btn = QPushButton("Stop")
        self.send_btn = QPushButton("Send")
        self.stop_btn.setObjectName("aiChatStop")
        self.send_btn.setObjectName("aiChatSend")
        self.stop_btn.setEnabled(False)
        self.stop_btn.hide()
        self.stop_btn.setToolTip("Stop the current response")
        self.send_btn.setToolTip("Send message (Enter)")
        for button in (self.send_btn, self.stop_btn):
            button.setMinimumHeight(30)
        self.send_btn.setEnabled(False)
        # The four labelled buttons that lose their labels in a narrow dock.
        self._action_row_buttons = (
            self.debug_menu_btn,
            self.regenerate_btn,
            self.session_btn,
            self.chat_settings_btn,
        )
        for button in self._action_row_buttons:
            # An explicit minimum (icon-only size) replaces the label-based
            # minimum size hint, so the dock can shrink below the labelled
            # width; resizeEvent then drops the labels before anything clips.
            button.setMinimumWidth(28)
        self._apply_action_row_style(self.width())

    def _assemble_content_layout(self, context_row, splitter, controls_layout):
        """Stack the pane's rows into its layout and apply the theme.

        Parameters
        ----------
        context_row : QHBoxLayout
            The editor context and kernel row.
        splitter : QSplitter
            The tabs above the input.
        controls_layout : QHBoxLayout
            The action row.
        """
        # Assemble the content layout (splitter + compact controls)
        content_layout = QVBoxLayout()
        content_layout.setContentsMargins(6, 4, 6, 4)
        content_layout.setSpacing(6)
        content_layout.addLayout(context_row)
        content_layout.addWidget(splitter)
        content_layout.addLayout(controls_layout)
        content_layout.addWidget(self.provider_issue_label)
        content_layout.addWidget(self._build_skill_notice())
        # Footer: the input hint on the left, the status on the right.
        footer = QHBoxLayout()
        # Kept as an attribute: it is the one place the active skill and the
        # "/" affordance are shown. The pane deliberately does not grow a
        # chip row or another button for either.
        self.input_hint = QLabel(self._input_hint_text())
        self.input_hint.setObjectName("aiChatHint")
        hint_font = self.input_hint.font()
        hint_font.setPointSizeF(max(8, hint_font.pointSizeF() - 1))
        self.input_hint.setFont(hint_font)
        footer.addWidget(self.input_hint)
        footer.addStretch()
        footer.addWidget(self.status_label)
        content_layout.addLayout(footer)

        # Install the layout, then style the pane from the current theme.
        self.setLayout(content_layout)
        self._apply_ui_theme()

    def _set_keyboard_tab_order(self):
        """Set the order in which Tab walks through the pane's controls."""
        # Explicit tab order. Qt's default follows construction order, which
        # here put the toolbar combos and the action buttons in an order
        # that did not match the pane's reading order, and nothing in this
        # plugin set one at all. This is the order a keyboard user expects:
        # choose a model, choose a console, read the transcript, type, then
        # reach the actions.
        for earlier, later in (
            (self.model_combo, self.runtime_target_combo),
            (self.runtime_target_combo, self._tab_widget),
            (self._tab_widget, self.chat_input),
            (self.chat_input, self.debug_menu_btn),
            (self.debug_menu_btn, self.regenerate_btn),
            (self.regenerate_btn, self.session_btn),
            (self.session_btn, self.chat_settings_btn),
            (self.chat_settings_btn, self.stop_btn),
            (self.stop_btn, self.send_btn),
        ):
            self.setTabOrder(earlier, later)

    def _create_worker_and_turn_controller(self):
        """Create the background worker, its thread and the turn controller.

        The worker is moved to its thread here; the thread starts at the
        end of ``setup``, once every signal is connected.
        """
        # --- Background worker thread ---
        self._thread = QThread(None)
        self._worker = ChatWorker(settings=self._chat_provider_settings())
        self._worker.moveToThread(self._thread)
        # The turn controller sends through the pane's signal and aborts
        # through the pane, so it never touches the worker directly.
        self._turn_ctrl = TurnController(
            send_chat_emitter=self.sig_send_chat.emit,
            worker_abort=self._abort_worker_request,
        )
        self._turn_ctrl.context_provider = self._context_provider
        self._turn_ctrl.runtime_status_notifier = self.status_label.setText
        # A tool call can finish on a worker thread, so the turn resumes
        # through this callback rather than from the response handler.
        self._turn_ctrl.runtime_continuation = self._continue_turn_after_tool

    def _create_skill_services(self):
        """Create the skill controller and the "/" popup on the chat input."""
        # Skills: discovery, the enrolment collection and the active skill.
        # Created here so the "/" popup works even if the plugin never gets
        # around to injecting a project resolver or a worker executor; those
        # arrive through set_skill_services().
        self._skill_ctrl = SkillController(
            settings_resolver=self._skill_settings,
            parent=self,
        )
        self._skill_ctrl.sig_skills_changed.connect(self._on_skills_changed)
        self._skill_ctrl.sig_new_skills_found.connect(self._on_new_skills_found)

        # The "/" popup. Given a callable rather than a list of skills: the
        # invocable set changes as scans finish and as the user enrols
        # things, and the popup must never show a stale list.
        self._slash_popup = SlashPopupController(
            self.chat_input,
            self,
            skills_provider=lambda: self.available_skills,
            mention_provider=lambda: self._mention_entries_provider(),
            parent=self,
        )

    def _connect_worker_signals(self):
        """Connect the pane's request signals to the worker and its results back."""
        # Main thread → worker: dispatch work requests via signals
        self.sig_send_chat.connect(self._worker.send_chat)
        self.sig_list_models.connect(self._worker.list_models)
        self.sig_update_provider_settings.connect(self._worker.update_settings)

        # Worker → main thread: receive results via signals
        self._worker.request_chunk_received.connect(self._on_request_chunk)
        self._worker.request_response_ready.connect(self._on_request_response)
        self._worker.request_error_occurred.connect(self._on_request_error)
        self._worker.models_listed.connect(self._on_models_listed)
        self._worker.provider_diagnostics_ready.connect(self._on_provider_diagnostics)
        self._worker.error_occurred.connect(self._on_discovery_error)
        self._worker.status_changed.connect(self._on_status_changed)

    def _connect_ui_signals(self):
        """Connect the input, buttons, selectors and tabs to their handlers."""
        # UI signal connections
        self.chat_input.textChanged.connect(self._sync_send_controls)
        self.chat_input.submit_requested.connect(self._send_message)
        self.send_btn.clicked.connect(self._send_message)
        self.stop_btn.clicked.connect(self._stop_generation)
        self.session_btn.clicked.connect(self._open_history_browser)
        self.regenerate_btn.clicked.connect(self._regenerate_last_turn)
        self.model_combo.currentIndexChanged.connect(self._on_model_changed)
        self.runtime_target_combo.currentIndexChanged.connect(
            self._on_runtime_target_changed
        )
        self._tab_widget.currentChanged.connect(self._on_current_tab_changed)
        self._sync_session_controls()

    def resizeEvent(self, event):
        """Switch the action row between labelled and icon-only buttons."""
        super().resizeEvent(event)
        self._apply_action_row_style(event.size().width())
        # The context label's width changes with the dock, so its elision
        # has to be recomputed from the stored full text.
        self._apply_context_elision()
        # The popup is placed against the input's geometry, which just moved.
        if getattr(self, "_slash_popup", None) is not None:
            self._slash_popup.reposition_or_hide()

    def _apply_action_row_style(self, panel_width):
        """Apply the responsive tool-button style to the action row."""
        style = action_row_button_style(panel_width)
        for button in getattr(self, "_action_row_buttons", ()):
            if button.toolButtonStyle() != style:
                button.setToolButtonStyle(style)

    def update_actions(self):
        """Called by Spyder when the widget gains/loses focus.

        Required by the PluginMainWidget interface. No focus-dependent
        actions to update.
        """
        pass

    def _sync_chat_settings_button(self, session=None):
        """Reflect assistant settings entrypoint and active tab overrides."""
        if session is None:
            session = self._active_session

        if session is None:
            self.chat_settings_btn.setText("Settings")
            self.chat_settings_btn.setToolTip(
                "Settings for the assistant and this chat tab"
            )
            return

        metadata = self._chat_option_metadata(session)
        mode = get_chat_prompt_preset(getattr(session, "prompt_preset_id", None))
        skill_name = self.active_skill_name(session)
        has_override = (
            metadata["temperature_source"] == "override"
            or metadata["num_predict_source"] == "override"
            or mode["id"] != normalize_chat_prompt_preset(None)
            # An attached skill changes what the model is told, so it belongs
            # in the same marker as the other per-tab deviations rather than
            # earning a control of its own.
            or bool(skill_name)
        )
        self.chat_settings_btn.setText("Settings*" if has_override else "Settings")
        tooltip_lines = [
            "Settings for the assistant and this chat tab.",
            "A * marks a tab whose settings differ from the defaults.",
            self._build_chat_settings_tooltip(metadata),
        ]
        if skill_name:
            tooltip_lines.append(f"Active skill: {skill_name}")
        self.chat_settings_btn.setToolTip("\n".join(tooltip_lines))

    def _sync_session_menu_button(self, session=None):
        """Refresh the session-menu tooltip from the active session/scope."""
        if session is None:
            session = self._active_session

        scope = self._session_scope_info()
        scope_label = scope.get("scope_label", "Global")
        active_title = session.title if session else "No active session"
        self.session_btn.setToolTip(
            "Open chat history and session actions.\n"
            f"Scope: {scope_label}\n"
            f"Active tab: {active_title}\n"
            f"Saved sessions: {len(self._session_ctrl.history_sessions)}"
        )

    def _sync_session_controls(self, session=None):
        """Refresh the shared per-tab controls from the active session."""
        self._sync_chat_settings_button(session=session)
        self._sync_session_menu_button(session=session)
        # The footer hint names the active skill, and the skill is per tab, so
        # it has to follow a tab switch like the other shared controls.
        self._sync_input_hint(session)
        if hasattr(self, "send_btn"):
            self._sync_send_controls()

    def _on_current_tab_changed(self, index):
        """Update shared tab-scoped controls when the active tab changes."""
        del index
        self._sync_session_controls()

    def _current_model_payload(self):
        """Return the current provider-aware model selection."""
        payload = self.model_combo.currentData()
        if isinstance(payload, dict):
            return dict(payload)
        return {}

    def _current_model_export_name(self):
        """Return the provider-aware model label used in exports/logging."""
        payload = self._current_model_payload()
        if not payload:
            return self._current_model
        provider_label = payload.get("provider_label", "").strip()
        if provider_label:
            return f"{provider_label}: {payload.get('name', '')}"
        return payload.get("name", self._current_model)

    def trigger_debug_action(self, action):
        """Trigger one runtime-aware debug action programmatically."""
        debug_action = self._debug_actions.get(action)
        if debug_action is None:
            raise KeyError(f"Unknown debug action: {action}")
        debug_action.trigger()

    def _provider_profiles(self):
        """Return normalized provider profiles from config."""
        return self._assistant_settings().provider_profiles_list()

    def _build_provider_diagnostics_tooltip(self):
        """Render the latest provider diagnostics as a tooltip block."""
        if not self._provider_diagnostics:
            return "No provider diagnostics collected yet."

        lines = []
        for record in self._provider_diagnostics:
            label = record.get("provider_label", record.get("provider_id", "Provider"))
            status = record.get("status", "unknown")
            message = record.get("message", "")
            endpoint = record.get("endpoint", "")
            segment = f"{label} [{status}]"
            if endpoint:
                segment += f" {endpoint}"
            if message:
                segment += f" — {message}"
            lines.append(segment)
        return "\n".join(lines)

    def _sync_provider_status_label(self, models_available=None):
        """Refresh the status-label summary from provider diagnostics."""
        if models_available is None:
            # The combo always holds one row (a placeholder while loading or
            # when discovery found nothing), so count() is not a signal of
            # availability. Use the discovered payloads instead.
            models_available = bool(self._available_model_payloads)
        diagnostics = list(self._provider_diagnostics)
        error_count = sum(
            1 for record in diagnostics if record.get("status") == "error"
        )
        if models_available:
            if error_count:
                issues = "issue" if error_count == 1 else "issues"
                self.status_label.setText(f"Ready ({error_count} provider {issues})")
            else:
                self.status_label.setText("Ready")
        elif error_count:
            self.status_label.setText("Provider issue")
        else:
            self.status_label.setText("No models available")
        self.status_label.setToolTip(self._build_provider_diagnostics_tooltip())
        self._refresh_provider_issue_label(diagnostics)

    def _refresh_provider_issue_label(self, diagnostics):
        """Show the first provider problem inline; hide it when healthy."""
        problem = next(
            (record for record in diagnostics if record.get("status") == "error"),
            None,
        )
        if problem is None:
            self.provider_issue_label.clear()
            self.provider_issue_label.setVisible(False)
            return
        self.provider_issue_label.setText(
            format_provider_problem(
                problem.get("provider_label") or problem.get("provider_id"),
                problem.get("message", ""),
            )
        )
        self.provider_issue_label.setVisible(True)

    # --- Tab management ---

    @property
    def _active_session(self):
        """The ChatSession for the currently visible tab."""
        if self._session_ctrl is None:
            return None
        return self._session_ctrl.active_session

    @property
    def _generating(self):
        """Return whether one assistant response is in flight."""
        if self._turn_ctrl is None:
            return False
        return self._turn_ctrl.generating

    @property
    def _generating_session(self):
        """Return the session receiving streamed assistant output."""
        if self._turn_ctrl is None:
            return None
        return self._turn_ctrl.generating_session

    @property
    def _pending_turn(self):
        """Return the current hidden runtime-loop state."""
        if self._turn_ctrl is None:
            return None
        return self._turn_ctrl.pending_turn

    @property
    def chat_display(self):
        """The transcript (MessageList) of the active tab.

        Convenience property for backward compatibility with code that
        accesses self.chat_display directly (e.g., plugin error messages).
        """
        session = self._active_session
        return session.display if session else None

    def _add_new_tab(self, notify=True):
        """Create a new chat session tab and switch to it."""
        session = ChatSession(
            parent=self._tab_widget,
            display_factory=self._make_transcript,
        )
        return self._add_session(session, notify=notify)

    def _close_tab(self, index):
        """Close a chat tab. Prevents closing the last tab.

        Args:
            index: Tab index to close.
        """
        self._session_ctrl.close_tab(index)

    # --- Worker signal handlers (called on main thread) ---

    def _abort_worker_request(self):
        """Abort the chat request the worker is running for this pane."""
        self._worker.abort(self._worker_request_id or "")
        self._worker_request_id = None

    def send_detached_request(self, messages):
        """Send messages that are not a chat turn; return the request id.

        Uses the active tab's model and generation options, through the same
        worker as the chat, so a request started while a chat answer streams
        waits behind it. The answer comes back on ``sig_detached_response``
        (or ``sig_detached_error``) with this id; the transcript, the session
        and the generating state are untouched. Raises ``RuntimeError`` when
        no chat model is selected.
        """
        if not self._current_model:
            raise RuntimeError(
                "No chat model selected. Choose one in the chat pane first."
            )
        request_id = uuid4().hex
        options = self._chat_options(self._active_session)
        options["_spyder_request_id"] = request_id
        self._detached_request_ids.add(request_id)
        logger.info(
            "Dispatching detached request %s via %s/%s",
            request_id,
            self._current_provider or "<provider>",
            self._current_model,
        )
        self.sig_send_chat.emit(
            self._current_provider, self._current_model, list(messages), options
        )
        return request_id

    def current_model_label(self):
        """The chat model a detached request would use, for status lines."""
        return self._current_model

    def cancel_detached_request(self, request_id):
        """Cancel one detached request; a chat answer streaming meanwhile goes on."""
        self._detached_request_ids.discard(request_id)
        self._worker.cancel_request(request_id)

    def _on_request_chunk(self, request_id, text):
        """Pass a streamed chunk on when it belongs to the current chat turn.

        Parameters
        ----------
        request_id : str
            The request the chunk belongs to.
        text : str
            The streamed text.
        """
        # Chunks of detached or abandoned requests never reach the transcript.
        if request_id == self._worker_request_id:
            self._on_chunk(text)

    def _on_request_response(self, request_id, text, metrics):
        """Route a finished answer to its detached caller or to the chat turn.

        Parameters
        ----------
        request_id : str
            The request that finished.
        text : str
            The whole answer.
        metrics : dict
            Provider metrics for the generation speed.
        """
        # A detached request's answer goes back to whoever sent it.
        if request_id in self._detached_request_ids:
            self._detached_request_ids.discard(request_id)
            self.sig_detached_response.emit(request_id, text)
            return
        # The current chat turn's answer: forget the id, then finish the turn.
        if request_id == self._worker_request_id:
            self._worker_request_id = None
            self._on_response(text, metrics)

    def _on_request_error(self, request_id, message):
        """Route a request error to its detached caller or to the chat turn.

        Parameters
        ----------
        request_id : str
            The request that failed.
        message : str
            The error text.
        """
        # A detached request's error goes back to whoever sent it.
        if request_id in self._detached_request_ids:
            self._detached_request_ids.discard(request_id)
            self.sig_detached_error.emit(request_id, message)
            return
        # The current chat turn's error ends that turn.
        if request_id == self._worker_request_id:
            self._worker_request_id = None
            self._on_error(message)

    def _on_discovery_error(self, message):
        """Show a model discovery failure without interrupting a running answer.

        Parameters
        ----------
        message : str
            The error, kept in the status tooltip.
        """
        # The full error stays in the tooltip; the label changes only when
        # it does not show a generation in progress.
        self.status_label.setToolTip(message)
        if not self._generating:
            self.status_label.setText("Model discovery failed")

    def _on_chunk(self, text):
        """Append a streaming token to the generating session's display.

        Routes the token to the session that started the request,
        not necessarily the currently visible tab. This allows the user
        to switch tabs while a response is streaming.
        """
        session = self._generating_session
        if session:
            session.display.append_chunk(text)

    def _on_response(self, full_text, metrics):
        """Handle a completed LLM response.

        Finalizes the streaming display, saves the response to the
        generating session's history, and updates status with speed.
        Strips <think>...</think> blocks from the saved history.

        Parameters
        ----------
        full_text : str
            The whole answer the model streamed.
        metrics : dict
            Provider metrics; ``eval_count`` and ``eval_duration`` (in
            nanoseconds) give the generation speed when present.
        """
        # The turn controller decides what the answer means: a final
        # reply, a tool call to run, an error, a limit or nothing at all.
        session = self._generating_session
        action, payload = self._turn_ctrl.process_response(full_text, session)

        # A provider or parsing problem ends the turn with an error.
        if action == "error":
            self._on_error(payload)
            return

        # Too many tool calls in one turn: close it with the error.
        if action == "limit":
            self._finish_turn_at_limit(session, payload)
            return

        # A tool call answered at once: send its result back to the model.
        if action == "runtime_continue":
            self._dispatch_messages(
                session,
                payload,
                tool_calls=self._turn_ctrl.pending_tool_calls,
            )
            return

        if action == "runtime_pending":
            # The tool call is running off the GUI thread. Leave the turn
            # open: the spinner keeps turning and Send stays disabled until
            # _continue_turn_after_tool resumes it.
            return

        # The model said nothing: tell the user instead of saving a blank.
        if session and action == "empty":
            self._finish_empty_response(session)
            return

        # A final reply: save it to the session, end the turn and show
        # the generation speed.
        if session:
            self._save_assistant_reply(session, payload)

        self._turn_ctrl.finish_turn()
        self._set_generating(False)
        self._show_generation_speed(metrics)

    def _finish_turn_at_limit(self, session, message):
        """End a turn that stopped at the tool-call limit.

        Parameters
        ----------
        session : ChatSession
            The session that generated the turn.
        message : str
            The limit error shown in the transcript and saved with it.
        """
        # Stopped at the tool-call limit: the exchange is closed with
        # the error, so the prompt does not dangle in the history.
        self._turn_ctrl.close_turn_at_limit(session, message)
        self._notify_session_state_changed("turn-limit")
        self._turn_ctrl.finish_turn()
        self._set_generating(False)
        self.status_label.setText("Error")

    def _finish_empty_response(self, session):
        """End a turn whose answer was empty, with an error in the transcript.

        Parameters
        ----------
        session : ChatSession
            The session that generated the turn.
        """
        # Logged with the model, since an empty answer usually means the
        # model or its endpoint is misconfigured.
        logger.warning(
            "Chat model %s/%s returned an empty response",
            self._current_provider or "<provider>",
            self._current_model or "<model>",
        )
        session.display.finish_assistant_message()
        session.display.append_error(
            "The selected chat model returned an empty response. "
            "Try another chat model."
        )
        self._turn_ctrl.finish_turn()
        self._set_generating(False)
        self.status_label.setText("Empty response")

    def _save_assistant_reply(self, session, content):
        """Close the streamed message and save the reply to the session.

        Parameters
        ----------
        session : ChatSession
            The session that generated the turn.
        content : str
            The reply text to save, without the model's thinking.
        """
        session.display.finish_assistant_message()
        reply = {"role": "assistant", "content": content}
        # What the turn showed about proposed edits is saved with the
        # reply, so a restored session shows it again.
        notices = self._turn_ctrl.turn_notices()
        if notices:
            reply["notices"] = notices
        # Record the reply, refresh the tab title and persist the session.
        session.messages.append(reply)
        session.touch()
        self._refresh_session_title(session)
        self._notify_session_state_changed("assistant-response")

    def _show_generation_speed(self, metrics):
        """Show "Ready", with the tokens per second when the metrics have them.

        Parameters
        ----------
        metrics : dict
            Provider metrics with ``eval_count`` and ``eval_duration``
            (nanoseconds), either of which may be missing or zero.
        """
        # Display generation speed if metrics are available
        eval_count = metrics.get("eval_count", 0)
        eval_duration = metrics.get("eval_duration", 0)
        if eval_count and eval_duration:
            tokens_per_sec = eval_count / (eval_duration / 1e9)
            self.status_label.setText(f"Ready ({tokens_per_sec:.1f} tok/s)")
        else:
            self.status_label.setText("Ready")

    def _on_models_listed(self, models):
        """Populate the model dropdown with available models."""
        self._available_model_payloads = [
            dict(model) for model in (models or []) if isinstance(model, dict)
        ]
        previous = self.model_combo.currentData()

        populate_model_combo(
            self.model_combo,
            self._available_model_payloads,
            placeholder="No models — open Settings",
        )
        self.model_combo.setEnabled(bool(self._available_model_payloads))
        self.model_combo.blockSignals(True)
        try:
            self._select_default_model(previous)
        finally:
            self.model_combo.blockSignals(False)

        self._on_model_changed(self.model_combo.currentIndex())
        self._sync_send_controls()
        self._sync_provider_status_label(models_available=bool(models))
        if self._assistant_settings_dialog is not None:
            self._assistant_settings_dialog.replace_models(
                self._discovered_models_snapshot()
            )

    def _on_provider_diagnostics(self, diagnostics):
        """Store provider diagnostics emitted after a model refresh."""
        self._provider_diagnostics = list(diagnostics or [])
        self.status_label.setToolTip(self._build_provider_diagnostics_tooltip())
        # Refreshed here as well as from _sync_provider_status_label: in the
        # normal flow diagnostics arrive just before the model list, but
        # diagnostics that arrive alone would otherwise leave a stale
        # problem line on screen.
        self._refresh_provider_issue_label(self._provider_diagnostics)

    def _on_error(self, message):
        """Handle an error from the worker.

        Routes the error to the generating session's display.
        """
        session = self._generating_session
        if session:
            session.display.finish_assistant_message()
            session.display.append_error(message)
        self._turn_ctrl.finish_turn()
        self._set_generating(False)
        self.status_label.setText("Error")
        self.status_label.setToolTip(self._build_provider_diagnostics_tooltip())

    def _on_status_changed(self, status):
        """Update the status label for active worker states."""
        labels = {
            "generating": "Generating...",
            "loading_models": "Loading models...",
        }
        label = labels.get(status)
        if label:
            self.status_label.setText(label)

    # --- UI action handlers ---

    def _send_message(self):
        """Send the current input text to the LLM.

        Dispatches the message on the active tab's conversation.
        The response will be routed back to this tab's display
        even if the user switches tabs mid-generation.
        """
        self._send_prompt_text(self.chat_input.peek_text())

    def _send_debug_prompt(self, action):
        """Send a predefined runtime-aware debug prompt."""
        user_text = self.chat_input.peek_text()
        prompt = build_debug_prompt(
            action,
            user_text=user_text,
            context_label=self.context_label.text(),
        )
        logger.info("Dispatching debug quick action: %s", action)
        self._send_prompt_text(prompt)

    def _stop_generation(self):
        """Abort the current LLM generation."""
        session = self._generating_session
        self._turn_ctrl.abort_generation()
        if session:
            session.display.finish_assistant_message()
        self._set_generating(False)
        self.status_label.setText("Stopped")

    def _refresh_models(self):
        """Re-fetch the model list from every configured chat provider."""
        self.sig_list_models.emit()

    def _export_chat(self):
        """Export the active tab's conversation to a Markdown file."""
        session = self._active_session
        if session is None or not session.messages:
            if session:
                session.display.append_info("No messages to export.")
            return

        model_short = self._current_model.split("/")[-1].split(":")[0]
        if self._current_provider:
            model_short = f"{self._current_provider}-{model_short}"
        default_name = (
            f"ai-chat-{model_short}-" f"{datetime.now().strftime('%Y%m%d-%H%M%S')}.md"
        )

        filepath, _ = QFileDialog.getSaveFileName(
            self,
            "Export Chat",
            default_name,
            "Markdown (*.md);;Text (*.txt);;All Files (*)",
        )
        if not filepath:
            return

        try:
            with open(filepath, "w", encoding="utf-8") as f:
                f.write(
                    build_export_markdown(
                        session.messages,
                        model_name=self._current_model_export_name(),
                        context_label=self.context_label.text(),
                        runtime_context=self._runtime_context_snapshot,
                        prompt_preset_label=get_chat_prompt_preset(
                            session.prompt_preset_id
                        )["label"],
                        inference_metadata=self._chat_option_metadata(session),
                        skill_name=self.active_skill_name(session),
                    )
                )
            self.status_label.setText(f"Exported to {os.path.basename(filepath)}")
            logger.info("Exported chat session to %s", filepath)
        except OSError as e:
            session.display.append_error(f"Export failed: {e}")

    def _on_model_changed(self, index):
        """Update the current model when the combo selection changes."""
        del index
        payload = self._current_model_payload()
        self._current_provider = payload.get(
            "provider_id",
            self.get_conf("chat_provider", default="ollama"),
        )
        self._current_provider_label = payload.get("provider_label", "")
        self._current_provider_kind = payload.get(
            "provider_kind",
            self.get_conf("chat_provider", default="ollama"),
        )
        self._current_provider_profile_id = payload.get("profile_id", "")
        self._current_model = payload.get("name", "")
        if payload:
            self.model_combo.setToolTip(format_model_tooltip(payload))
            preferred_kind = payload.get(
                "provider_kind",
                self.get_conf("chat_provider", default="ollama"),
            )
            if (
                self.get_conf("chat_provider_profile_id", default="")
                != self._current_provider_profile_id
            ):
                self.set_conf(
                    "chat_provider_profile_id",
                    self._current_provider_profile_id,
                )
            if preferred_kind != self.get_conf("chat_provider", default="ollama"):
                self.set_conf("chat_provider", preferred_kind)
            if self.get_conf("chat_model", default="") != self._current_model:
                self.set_conf("chat_model", self._current_model)
        # Send/Regenerate depend on a real model being selected, so every
        # selection change (manual or programmatic) re-evaluates them.
        self._sync_send_controls()

    # --- Appearance config keys that map to MessageList.update_appearance ---
    _APPEARANCE_KEYS = ASSISTANT_APPEARANCE_KEYS

    def _initialize_session(self, session):
        """Attach widget-owned signal wiring to one chat session."""
        session.display.sig_apply_code_requested.connect(self.sig_apply_code)
        session.display.sig_starter_action.connect(self._on_starter_action)

    def _copy_last_code_block(self):
        """Copy the active tab's most recent code block to the clipboard."""
        session = self._active_session
        if session is None:
            return
        if session.display.copy_last_code_block():
            self.status_label.setText("Code copied")
        else:
            session.display.append_info("There is no code block to copy yet.")

    def _apply_last_code_block(self):
        """Open the apply preview for the most recent code block."""
        session = self._active_session
        if session is None:
            return
        code = session.display.last_code_block()
        if not code:
            session.display.append_info("There is no code block to apply yet.")
            return
        self.sig_apply_code.emit(code)

    def show_apply_refused(self, reason):
        """Say in the transcript that a reviewed change was not applied.

        Used when the document changed between the review and the apply.
        A notice, not a message box: the person is in the middle of an
        edit, and the fix (open the review again) needs no decision here.
        """
        session = self._active_session
        if session is not None:
            session.display.append_warning(
                f"The change was not applied. {reason} "
                "Use Apply again to review it against the current text."
            )

    def _on_starter_action(self, prompt):
        """Prefill the input from a starter link, leaving the send to the user."""
        logger.info("Starter action selected from the empty transcript")
        self.chat_input.setPlainText(prompt)
        self.chat_input.setFocus()
        self._sync_send_controls()

    def _apply_current_appearance(self, display):
        """Apply all current appearance config values to one transcript."""
        display.update_appearance(**self._current_appearance())

    def _current_appearance(self):
        """Read configuration once through the shared appearance schema."""
        values = {"is_dark": is_dark_interface()}
        for key in self._APPEARANCE_KEYS:
            try:
                values[key] = self.get_conf(key)
            except Exception:
                pass  # Older configuration uses the schema's defaults.
        return resolve_appearance(values)

    def _make_transcript(self, parent=None):
        """Every tab owns a renderer, including the first tab during setup."""
        return MessageList(
            parent=parent,
            appearance=self._current_appearance(),
            tokens=getattr(self, "_ui_tokens", None),
        )

    def _apply_ui_theme(self, **kwargs):
        """Rebuild the pane stylesheet from the active theme.

        The transcript themes itself from the same colours, so both surfaces
        move together; this only covers the chrome Qt draws as widgets.

        Guarded against re-entry: ``setStyleSheet`` re-polishes the widget and
        Qt answers with another palette change, which arrives back here. Qt
        swallows exceptions raised in an event handler, so without the guard
        each theme change recursed until the stack ran out and every rebuild
        was abandoned half-applied, leaving the pane partly unstyled.
        """
        if getattr(self, "_applying_ui_theme", False):
            return
        self._applying_ui_theme = True
        try:
            self._rebuild_ui_theme(**kwargs)
        finally:
            self._applying_ui_theme = False

    def _rebuild_ui_theme(self, **kwargs):
        """Resolve the theme and push it to the chrome and every transcript."""
        appearance = resolve_appearance({**self._current_appearance(), **kwargs})
        is_dark = appearance["is_dark"]
        colors = get_theme_colors(
            appearance["theme_preset"],
            is_dark,
            parse_color_overrides(appearance["theme_color_overrides"]),
        )
        self._ui_tokens = build_tokens(colors, is_dark, appearance=appearance)
        stylesheet = pane_stylesheet(self._ui_tokens)
        if stylesheet != self.styleSheet():
            self.setStyleSheet(stylesheet)
        # The popup's secondary text is painted by a delegate, which cannot
        # read it from the stylesheet, so it is handed over explicitly.
        if getattr(self, "_slash_popup", None) is not None:
            # The accent itself, not accent_soft: that token is a CSS
            # rgba() string, which QColor cannot parse. The delegate applies
            # its own alpha to make the wash.
            self._slash_popup.set_theme_colors(
                QColor(self._ui_tokens.dim),
                QColor(self._ui_tokens.accent),
            )
        # The display owns restyling, source text and code-action registration.
        # Avoid reaching into its renderer from the pane.
        for session in self._session_ctrl.ordered_sessions():
            session.display.update_appearance(tokens=self._ui_tokens, **appearance)

    def changeEvent(self, event):
        """Follow Spyder's own light/dark swap, which arrives as a palette change."""
        super().changeEvent(event)
        if event.type() == QEvent.PaletteChange and hasattr(self, "_ui_tokens"):
            self._apply_ui_theme()

    def update_all_display_appearance(self, **kwargs):
        """Push appearance settings to every open tab's transcript.

        Called by the plugin's @on_conf_change handlers when the user
        changes appearance settings (font, code font, bubble geometry, etc.).
        Iterates all chat sessions and calls update_appearance on each display.
        """
        self._apply_ui_theme(**kwargs)

    def sync_model_selection_from_conf(self):
        """Apply the configured provider/model preference without relisting."""
        if not self._available_model_payloads:
            # Only the placeholder row exists: nothing to select yet, so
            # push the new settings to the worker and let discovery relist.
            self.update_chat_provider_settings()
            return False

        self.model_combo.blockSignals(True)
        try:
            self._select_default_model("")
        finally:
            self.model_combo.blockSignals(False)
        self._on_model_changed(self.model_combo.currentIndex())
        return True

    def _chat_default_options(self):
        """Return the normalized global chat defaults from preferences."""
        return self._assistant_settings().chat_default_options()

    def _discovered_models_snapshot(self):
        """Return the latest provider-aware model payloads for settings UI."""
        if self._available_model_payloads:
            return [dict(model) for model in self._available_model_payloads]

        models = []
        for index in range(self.model_combo.count()):
            payload = self.model_combo.itemData(index)
            if isinstance(payload, dict):
                models.append(dict(payload))
        return models

    def _assistant_settings_snapshot(self):
        """Return the global assistant settings exposed from the pane."""
        return self._assistant_settings().to_conf_dict()

    def _assistant_settings(self):
        """Return the current assistant settings as one normalized snapshot."""
        return AssistantSettings.from_conf(self.get_conf)

    def _create_assistant_settings_dialog(self):
        """Build the global assistant settings dialog from current state."""
        dialog = AssistantSettingsDialog(
            models=self._discovered_models_snapshot(),
            settings=self._assistant_settings_snapshot(),
            mcp_status=self._mcp_server_status_snapshot(),
            mcp_client_launcher=self._mcp_client_launcher,
            parent=self,
        )
        apply_dialog_theme(dialog, getattr(self, "_ui_tokens", None))
        dialog.manage_profiles_requested.connect(self._open_provider_profiles_dialog)
        dialog.manage_profiles_requested.connect(
            lambda: dialog.replace_models(self._discovered_models_snapshot())
        )
        dialog.refresh_models_requested.connect(self._refresh_models)
        dialog.refresh_models_requested.connect(
            lambda: dialog.replace_models(self._discovered_models_snapshot())
        )
        return dialog

    def _apply_assistant_settings(self, settings):
        """Persist the global assistant settings exposed from the pane."""
        current = self._assistant_settings()
        updated = AssistantSettings.from_mapping(settings)
        current_dict = current.to_conf_dict()
        updated_dict = updated.to_conf_dict()
        # Provider profiles are edited and persisted by their own nested
        # dialog.  Preserve its latest values if that dialog was used while
        # this assistant-settings snapshot was already open.
        for key in (
            "provider_profiles",
            "openai_compatible_base_url",
            "openai_compatible_api_key",
        ):
            updated_dict[key] = current_dict[key]
        updated = AssistantSettings.from_mapping(updated_dict)
        changed_provider = False
        changed_model = False
        changed_any = False

        for key, value in updated_dict.items():
            if current_dict.get(key) == value:
                continue
            self.set_conf(key, value)
            changed_any = True
            if key in {"ollama_host", "chat_provider", "chat_provider_profile_id"}:
                changed_provider = True
            if key in {"chat_model", "completion_model"}:
                changed_model = True

        if not changed_any:
            return False

        logger.info(
            "Saved assistant settings: provider=%s profile=%s chat_model=%s completion_model=%s",
            updated.chat_provider,
            updated.chat_provider_profile_id or "<none>",
            updated.chat_model,
            updated.completion_model,
        )

        if changed_provider:
            self.update_chat_provider_settings()
        elif changed_model:
            self.sync_model_selection_from_conf()

        return True

    def _open_assistant_settings_dialog(self):
        """Open the global assistant settings dialog from the pane."""
        dialog = self._create_assistant_settings_dialog()
        self._assistant_settings_dialog = dialog
        try:
            if dialog.exec_() != dialog.Accepted:
                self._sync_chat_settings_button(self._active_session)
                return False
            return self._apply_assistant_settings(dialog.selected_settings())
        finally:
            if self._assistant_settings_dialog is dialog:
                self._assistant_settings_dialog = None
            dialog.deleteLater()

    def _chat_option_metadata(self, session=None):
        """Return resolved request options plus source metadata for one tab."""
        session = session or self._active_session
        defaults = self._chat_default_options()
        return resolve_chat_inference_options(
            default_temperature=defaults["temperature"],
            default_max_tokens=defaults["num_predict"],
            temperature_override=getattr(session, "temperature_override", None),
            max_tokens_override=getattr(session, "max_tokens_override", None),
        )

    def _build_chat_settings_tooltip(self, metadata):
        """Return the active tab settings summary shown in the UI."""
        return "\n".join(
            [
                "Tab overrides:",
                (
                    "Temperature: "
                    f"{format_chat_temperature(metadata['temperature'])} "
                    f"({describe_chat_inference_source(metadata['temperature_source'])})"
                ),
                (
                    "Max tokens: "
                    f"{int(metadata['num_predict'])} "
                    f"({describe_chat_inference_source(metadata['num_predict_source'])})"
                ),
            ]
        )

    def _create_chat_settings_dialog(self, session=None):
        """Build the per-tab chat settings dialog for one session."""
        session = session or self._active_session
        overrides = make_chat_inference_record(
            temperature_override=getattr(session, "temperature_override", None),
            max_tokens_override=getattr(session, "max_tokens_override", None),
        )
        dialog = ChatSettingsDialog(
            session_title=getattr(session, "title", ""),
            defaults=self._chat_default_options(),
            overrides=overrides,
            prompt_preset_id=getattr(session, "prompt_preset_id", None),
            parent=self,
        )
        apply_dialog_theme(dialog, getattr(self, "_ui_tokens", None))
        return dialog

    def set_prompt_preset(self, preset_id, session=None):
        """Set the chat mode (prompt preset) of one tab; returns True on change."""
        session = session or self._active_session
        if session is None:
            return False
        normalized = normalize_chat_prompt_preset(preset_id)
        if session.prompt_preset_id == normalized:
            return False
        session.prompt_preset_id = normalized
        session.touch()
        logger.info(
            "Chat prompt preset set to %s for session %s",
            get_chat_prompt_preset(normalized)["label"],
            session.session_id,
        )
        self._sync_chat_settings_button(session)
        self._notify_session_state_changed("prompt-preset")
        return True

    # --- Skills -------------------------------------------------------

    def _build_skill_notice(self):
        """Return the hidden notice row that offers newly found skills.

        A row rather than a permanent control: it exists only while there is
        something to review, so the pane keeps its working space. It follows
        the provider-issue label's precedent of reporting in the pane itself,
        which is where the user is looking.
        """
        self.skill_notice = QWidget(self)
        self.skill_notice.setVisible(False)
        notice_layout = QHBoxLayout(self.skill_notice)
        notice_layout.setContentsMargins(0, 0, 0, 0)

        self.skill_notice_label = QLabel("", self.skill_notice)
        self.skill_notice_label.setObjectName("aiChatProviderIssue")
        self.skill_notice_label.setWordWrap(True)
        notice_layout.addWidget(self.skill_notice_label, stretch=1)

        review_button = QPushButton("Review", self.skill_notice)
        review_button.clicked.connect(self._open_manage_skills)
        notice_layout.addWidget(review_button)

        dismiss_button = QPushButton("Not now", self.skill_notice)
        dismiss_button.clicked.connect(self._dismiss_skill_notice)
        notice_layout.addWidget(dismiss_button)

        # Which skills the row is currently offering, and which set the user
        # has already waved away. Compared as sets so installing a *different*
        # skill later still gets announced.
        self._pending_skill_keys = frozenset()
        self._dismissed_skill_keys = frozenset()
        return self.skill_notice

    def set_skill_roots_provider(self, provider):
        """Scan the skill roots this callable returns instead of the usual set.

        Used by the live validation harness so it reads a fixture tree only.
        """
        self._skill_ctrl.set_roots_provider(provider)
        self.refresh_skills("roots-provider-set")

    def set_skill_services(self, project_path_resolver=None, executor=None):
        """Give the skill controller its project and threading dependencies.

        Injected by the plugin the way ``set_context_provider`` is: the widget
        cannot reach Spyder's project plugin or own the background executor,
        and skills must still work (minus project scope) if this is never
        called.
        """
        if project_path_resolver is not None:
            self._skill_ctrl._project_path_resolver = project_path_resolver
        if executor is not None:
            self._skill_ctrl._executor = executor
        self.refresh_skills("services-attached")

    def refresh_skills(self, reason="manual"):
        """Re-scan the skill directories. Returns True when a scan started."""
        return self._skill_ctrl.refresh(reason)

    @property
    def skill_controller(self):
        """Return the skill controller, for the plugin and the harnesses."""
        return self._skill_ctrl

    @property
    def available_skills(self):
        """Return the skills the ``/`` popup may offer (enrolled only)."""
        return self._skill_ctrl.skills

    def _skill_settings(self):
        """Return the skill-related settings the controller asks for.

        Read through ``get_conf`` on demand rather than cached, so switching
        skills off or adding a directory takes effect on the next scan without
        a restart.
        """
        return {
            "skills_enabled": bool(self.get_conf("skills_enabled", default=True)),
            "skill_extra_dirs": parse_skill_extra_dirs(
                self.get_conf("skill_extra_dirs", default="")
            ),
            "skill_max_body_chars": self.get_conf(
                "skill_max_body_chars",
                default=DEFAULT_SKILL_MAX_BODY_CHARS,
            ),
        }

    def _on_skills_changed(self):
        """React to a finished skill scan or a changed collection."""
        self._sync_input_hint()
        self._retire_stale_skill_notice()

    def _retire_stale_skill_notice(self):
        """Take the notice down once the skills it offered are no longer new.

        The notice goes up when a scan finds new skills, and nothing took it
        down when a later scan found none: removing a skill folder, or
        switching skills off, left a row offering skills that were no longer
        there. This is not a dismissal. Nothing is remembered, so the same
        skills are offered again if they come back.
        """
        if not self._skill_ctrl.grouped.get("new"):
            self._pending_skill_keys = frozenset()
            self.skill_notice.setVisible(False)

    def active_skill_name(self, session=None):
        """Return the name of the skill attached to one tab, or ""."""
        session = session or self._active_session
        return str(getattr(session, "active_skill_name", "") or "")

    def active_skill_record(self, session=None):
        """Return the record of the skill attached to one tab, or None.

        The plugin asks for this when the model requests one of the skill's
        own files: the tool is scoped to that skill's directory, so the
        answer to "which skill" is what bounds the read.
        """
        name = self.active_skill_name(session)
        return self._skill_ctrl.find(name) if name else None

    def set_active_skill(self, name, arguments="", session=None):
        """Attach one skill to a tab; returns True when something changed.

        Mirrors ``set_prompt_preset``: normalize, skip a no-op, touch the
        session, log it, and refresh the two places a tab's deviations from
        the defaults are shown.

        The skill stays attached for the rest of the tab's conversation rather
        than for one turn. A per-turn skill would vanish in the middle of a
        tool round-trip and would be missing from a regenerated answer, which
        is exactly when the user expects the instructions to still apply. It
        is held in memory only: a new tab, and a session restored from disk,
        deliberately start with no skill.
        """
        session = session or self._active_session
        if session is None:
            return False

        normalized = normalize_skill_name(name)
        argument_text = str(arguments or "").strip()
        unchanged = (
            getattr(session, "active_skill_name", "") == normalized
            and getattr(session, "active_skill_arguments", "") == argument_text
        )
        if unchanged:
            return False

        session.active_skill_name = normalized
        session.active_skill_arguments = argument_text
        session.touch()
        logger.info(
            "Active skill set to '%s' for session %s",
            normalized or "<none>",
            session.session_id,
        )
        self._sync_chat_settings_button(session)
        self._sync_input_hint(session)
        return True

    def clear_active_skill(self, session=None):
        """Detach the skill from one tab; returns True when one was attached."""
        session = session or self._active_session
        if session is None or not getattr(session, "active_skill_name", ""):
            return False
        return self.set_active_skill("", "", session)

    def _input_hint_text(self, session=None):
        """Return the footer hint, naming the active skill when there is one.

        The hint carries the ``/`` affordance -- it is how the popup is
        discovered at all -- and doubles as the only always-visible sign that
        a skill is attached, which is why no chip row or extra button exists.
        """
        hint = "Enter to send · Shift+Enter for a new line · / for commands"
        name = self.active_skill_name(session)
        if name:
            hint = f"{hint} · Skill: {name}"
        return hint

    def _sync_input_hint(self, session=None):
        """Refresh the footer hint from the active session."""
        if getattr(self, "input_hint", None) is None:
            return
        self.input_hint.setText(self._input_hint_text(session))

    def _apply_chat_settings(self, session, overrides):
        """Persist one set of per-tab inference overrides."""
        normalized = make_chat_inference_record(
            temperature_override=(overrides or {}).get("temperature_override"),
            max_tokens_override=(overrides or {}).get("max_tokens_override"),
        )
        current = make_chat_inference_record(
            temperature_override=getattr(session, "temperature_override", None),
            max_tokens_override=getattr(session, "max_tokens_override", None),
        )
        if current == normalized:
            self._sync_chat_settings_button(session)
            return False

        session.temperature_override = normalized["temperature_override"]
        session.max_tokens_override = normalized["max_tokens_override"]
        session.touch()
        metadata = self._chat_option_metadata(session)
        logger.info(
            "Updated chat settings for session %s: temperature=%s (%s), "
            "max_tokens=%d (%s)",
            session.session_id,
            format_chat_temperature(metadata["temperature"]),
            describe_chat_inference_source(metadata["temperature_source"]),
            int(metadata["num_predict"]),
            describe_chat_inference_source(metadata["num_predict_source"]),
        )
        self._sync_chat_settings_button(session)
        self._notify_session_state_changed("chat-settings")
        return True

    def _open_chat_settings_dialog(self):
        """Open the per-tab chat settings dialog and save any accepted changes."""
        session = self._active_session
        if session is None:
            return False

        dialog = self._create_chat_settings_dialog(session)
        try:
            if dialog.exec_() != dialog.Accepted:
                self._sync_chat_settings_button(session)
                return False

            changed = self.set_prompt_preset(
                dialog.selected_prompt_preset_id(), session
            )
            return (
                self._apply_chat_settings(session, dialog.selected_overrides())
                or changed
            )
        finally:
            dialog.deleteLater()

    # --- Public API (called by plugin) ---

    def set_context_provider(self, provider):
        """Set the callable that provides editor context.

        Args:
            provider: Callable returning a dict with editor context, or
                empty dict if no editor is active.
        """
        self._context_provider = provider
        if self._turn_ctrl is not None:
            self._turn_ctrl.context_provider = provider

    def set_runtime_request_executor(self, executor):
        """Set the callable that executes one runtime inspection request."""
        self._turn_ctrl.runtime_request_executor = executor

    def set_runtime_target_handler(self, handler):
        """Set the callable that changes the explicit runtime target shell."""
        self._runtime_target_handler = handler

    def set_session_state_changed_callback(self, callback):
        """Set the callback invoked when chat session state changes."""
        self._session_ctrl.session_state_changed_callback = callback

    def set_session_scope_provider(self, provider):
        """Set the callable that returns the current history-browser scope."""
        self._session_ctrl.session_scope_provider = provider

    def set_mcp_server_status_provider(self, provider):
        """Set the callable that returns the embedded MCP server status."""
        self._mcp_server_status_provider = provider

    def set_provider_connection_tester(self, tester):
        """Set the callable that probes one provider profile's endpoint.

        Called as ``tester(profile, on_result)``. The profile dialog is
        modal, so the probe has to run off the GUI thread or the whole
        dialog freezes for the length of the HTTP request.
        """
        self._provider_connection_tester = tester

    def set_mcp_client_launcher(self, launcher):
        """Set the callable that launches one external MCP-aware client."""
        self._mcp_client_launcher = launcher

    def update_toolbar_context(self, context_str):
        """Update the toolbar context label with the current file info.

        Args:
            context_str: String like "main.py:42", or "" to clear.
        """
        # Kept in full so a later resize can re-elide from the original: the
        # label has an Ignored size policy, so in a narrow dock Qt simply
        # cut the text off with no ellipsis and no way to see the rest.
        self._context_text = context_str or ""
        self._apply_context_elision()

    def _apply_context_elision(self):
        """Fit the context text to the label, with an ellipsis and a tooltip."""
        # Qt can deliver a resize while the layout is still being built, so
        # this has to tolerate the label not existing yet, exactly as
        # _apply_action_row_style does for the action buttons.
        label = getattr(self, "context_label", None)
        if label is None:
            return
        text = getattr(self, "_context_text", "")
        available = max(0, label.width())
        if not text or not available:
            label.setText(text)
            label.setToolTip(text)
            return
        elided = label.fontMetrics().elidedText(text, Qt.ElideMiddle, available)
        label.setText(elided)
        # The full path is worth keeping reachable once it no longer fits.
        label.setToolTip(text if elided != text else "")

    def update_runtime_context(self, runtime_context):
        """Update the runtime toolbar label from a public runtime snapshot."""
        self._runtime_context_snapshot = dict(runtime_context or {})
        status = (
            self._runtime_context_snapshot.get("status", "unavailable") or "unavailable"
        )
        detail = self._runtime_context_snapshot.get("status_detail", "")
        label = f"Kernel: {status}"
        if status == "errored":
            label = "Kernel: error"
        elif status == "unavailable" and not self._runtime_context_snapshot.get(
            "active_shell_label"
        ):
            # No console has been opened at all, which is a different
            # situation from one that exists but cannot be reached, and
            # "unavailable" read like a fault before anything had started.
            label = "Kernel: none"
        self.runtime_label.setText(label)
        self.runtime_label.setToolTip(self._build_runtime_tooltip(detail=detail))
        logger.debug("Updated runtime toolbar status: %s", label)

    def _mcp_server_status_snapshot(self):
        """Return the latest available MCP server status from the plugin."""
        provider = self._mcp_server_status_provider
        if not callable(provider):
            return {}
        try:
            return dict(provider() or {})
        except Exception:
            logger.exception("Failed to fetch embedded MCP server status")
            return {}

    def update_runtime_shell_targets(self, shell_records, selected_shell_id=""):
        """Refresh the runtime-target combo from the runtime service."""
        self._runtime_shells = list(shell_records or [])
        selected_shell_id = str(selected_shell_id or "").strip()

        self.runtime_target_combo.blockSignals(True)
        self.runtime_target_combo.clear()
        self.runtime_target_combo.addItem("Follow Active Console", "")
        for record in self._runtime_shells:
            label = record.get("label", "Console")
            suffix = []
            if record.get("is_active"):
                suffix.append("active")
            if record.get("has_error"):
                suffix.append("error")
            if suffix:
                label = f"{label} ({', '.join(suffix)})"
            self.runtime_target_combo.addItem(label, record.get("shell_id", ""))
        target_index = 0
        for index in range(self.runtime_target_combo.count()):
            if self.runtime_target_combo.itemData(index) == selected_shell_id:
                target_index = index
                break
        self.runtime_target_combo.setCurrentIndex(target_index)
        self.runtime_target_combo.blockSignals(False)
        self.runtime_target_combo.setVisible(len(self._runtime_shells) > 1)
        logger.debug(
            "Updated runtime shell targets with %d option(s); selected=%s",
            len(self._runtime_shells),
            selected_shell_id or "<follow-active>",
        )

    def _chat_provider_settings(self):
        """Return one snapshot of provider settings for the worker."""
        return self._assistant_settings().chat_provider_settings()

    def update_ollama_host(self, host):
        """Backward-compatible wrapper for chat-provider refreshes."""
        del host
        self.update_chat_provider_settings()

    def update_chat_provider_settings(self, settings=None):
        """Refresh the worker's provider settings and reload chat models."""
        self.status_label.setText("Connecting...")
        self.status_label.setToolTip(self._build_provider_diagnostics_tooltip())
        self.sig_update_provider_settings.emit(
            dict(settings or self._chat_provider_settings())
        )
        self.sig_list_models.emit()

    def _open_provider_profiles_dialog(self):
        """Open the provider-profile manager and save any accepted changes."""
        dialog = ProviderProfilesDialog(
            profiles=self._provider_profiles(),
            diagnostics=self._provider_diagnostics,
            parent=self,
            connection_tester=self._provider_connection_tester,
        )
        apply_dialog_theme(dialog, getattr(self, "_ui_tokens", None))
        try:
            if dialog.exec_() != dialog.Accepted:
                return False

            profiles = dialog.selected_profiles()
            previous_profile_id = self.get_conf(
                "chat_provider_profile_id",
                default="",
            )
            self.set_conf("provider_profiles", serialize_provider_profiles(profiles))
            # Once the profile manager is used, migrate away from the legacy
            # single-endpoint settings so deleted profiles do not reappear.
            self.set_conf("openai_compatible_base_url", "")
            self.set_conf("openai_compatible_api_key", "")
            if (
                self.get_conf("chat_provider", default="ollama")
                == PROVIDER_KIND_OPENAI_COMPATIBLE
            ):
                preferred = resolve_preferred_profile(
                    profiles,
                    previous_profile_id,
                )
                self.set_conf(
                    "chat_provider_profile_id", preferred.get("profile_id", "")
                )
                if (
                    previous_profile_id
                    and preferred.get("profile_id", "") != previous_profile_id
                ):
                    logger.info(
                        "Provider profile selection fell back from %s to %s",
                        previous_profile_id,
                        preferred.get("profile_id", "<none>"),
                    )
            logger.info("Saved %d provider profile(s)", len(profiles))
            self.update_chat_provider_settings()
            return True
        finally:
            dialog.deleteLater()

    def send_with_prompt(self, prompt):
        """Inject a prompt into the input and send it immediately.

        Used by context menu actions (Explain, Fix, Add Docstring) to
        populate the chat input with a pre-built prompt containing
        the selected code and then trigger generation.

        Args:
            prompt: The full prompt text to send.
        """
        self._send_prompt_text(prompt)

    def serialize_session_state(self):
        """Return the current chat sessions as a persisted payload."""
        return self._session_ctrl.serialize_session_state()

    def clear_all_tabs(self):
        """Close every chat tab and forget its session (used before a restore)."""
        self._session_ctrl.clear_all_tabs()

    def restore_session_state(self, state):
        """Restore tabs and messages from persisted state."""
        return self._session_ctrl.restore_session_state(state)

    # --- Internal helpers ---

    def _notify_session_state_changed(self, reason):
        """Notify the plugin layer that persisted session state changed."""
        self._session_ctrl.notify_session_state_changed(reason)

    def _add_session(self, session, notify=True):
        """Insert one chat session into the tab widget."""
        return self._session_ctrl.add_session(session, notify=notify)

    def _refresh_session_title(self, session):
        """Keep the tab title aligned with the first visible user message."""
        self._session_ctrl.refresh_session_title(session)

    def _session_scope_info(self):
        """Return metadata for the current chat history scope."""
        return self._session_ctrl.session_scope_info()

    def _open_history_browser(self):
        """Open the saved-session history browser and apply one chosen action."""
        return self._session_ctrl.open_history_browser()

    def _open_exchange_delete_dialog(self):
        """Open the delete-exchange browser for the active chat tab."""
        return self._session_ctrl.open_exchange_delete_dialog()

    def _resolve_slash_submission(self, prompt_text, session):
        """Turn a submitted ``/`` input into state or an action.

        Returns the prompt text that should still be sent to the model, or
        None when the input was handled here and no turn should start.

        The four outcomes, in the order they matter:

        * ordinary text -- returned unchanged, which is the common case and
          costs one cheap parse;
        * a skill -- attached to the tab, and whatever followed the name
          becomes the message. With nothing after the name, a short stand-in
          is sent, because a turn needs a user message and "apply the skill"
          is what invoking it with no arguments means;
        * a command -- run, and nothing is sent;
        * an unknown name -- reported in the transcript. Sending it to the
          model instead would answer a typo with a plausible-looking reply.
        """
        resolution = resolve_slash_input(prompt_text, self.available_skills)
        kind = resolution["kind"]

        if kind == RESOLUTION_SKILL:
            record = resolution["record"]
            arguments = resolution["arguments"]
            self.set_active_skill(record["name"], arguments, session)
            session.display.append_info(
                f"Skill '{record['name']}' is active for this tab."
            )
            self.chat_input.clear_text()
            return arguments or f"Apply the {record['name']} skill."

        if kind == RESOLUTION_COMMAND:
            message = resolution.get("message")
            if message:
                # A bad argument is a user error, not a reason to run the
                # command with a value it does not understand.
                session.display.append_info(message)
                return None
            self._run_slash_command(resolution, session)
            return None

        if kind == RESOLUTION_UNKNOWN:
            session.display.append_info(resolution["message"])
            return None

        return prompt_text

    def _run_slash_command(self, resolution, session):
        """Run one built-in ``/`` command. Returns True when it was handled.

        The table maps command ids to what the pane already does behind its
        buttons and menus, so ``/`` is a second route to existing behaviour
        rather than a second implementation of it.
        """
        command_id = resolution["command"]["id"]
        arguments = resolution.get("arguments", "")
        self.chat_input.clear_text()

        handlers = {
            COMMAND_NEW_TAB: self._add_new_tab,
            COMMAND_SESSIONS: self._open_history_browser,
            COMMAND_EXPORT: self._export_chat,
            COMMAND_TAB_SETTINGS: self._open_chat_settings_dialog,
            COMMAND_REGENERATE: self._regenerate_last_turn,
            COMMAND_MANAGE_SKILLS: self._open_manage_skills,
            COMMAND_MODE: lambda: self._run_mode_command(arguments, session),
            COMMAND_CLEAR_SKILL: lambda: self._run_clear_skill_command(session),
        }

        handler = handlers.get(command_id)
        if handler is None:
            logger.warning("No handler for slash command '%s'", command_id)
            return False

        logger.info("Running slash command '%s'", command_id)
        handler()
        return True

    def _run_mode_command(self, arguments, session):
        """Apply ``/mode`` -- switch the chat mode, or offer the choice."""
        if not arguments:
            # No value given: the tab settings dialog is where the modes are
            # described, so it answers "which modes are there" better than a
            # list printed into the transcript.
            return self._open_chat_settings_dialog()

        self.set_prompt_preset(arguments, session)
        session.display.append_info(
            f"Chat mode set to {get_chat_prompt_preset(arguments)['label']}."
        )
        return True

    def _run_clear_skill_command(self, session):
        """Apply ``/skill-off`` -- detach the tab's skill, or say there is none."""
        name = self.active_skill_name(session)
        if not self.clear_active_skill(session):
            session.display.append_info("No skill is attached to this tab.")
            return False
        session.display.append_info(f"Skill '{name}' detached from this tab.")
        return True

    def _open_manage_skills(self):
        """Open the Skills dialog and apply whatever the user decided.

        The dialog collects decisions and writes nothing itself, so a
        cancelled review changes nothing and one save covers the whole pass.
        """
        dialog = self._create_skill_manager_dialog()
        if dialog.exec_() != QDialog.Accepted:
            # Dismissing the review is itself an answer for now: the banner
            # stays quiet, and the skills are still listed as new next time.
            self._dismiss_skill_notice()
            return False

        for decision, records in dialog.decisions().items():
            if records:
                self._skill_ctrl.apply_decisions(records, decision)

        self._dismiss_skill_notice()
        if dialog.installed_skills():
            # A freshly installed skill is not in the last scan's results.
            self.refresh_skills("skills-installed")
        return True

    def _create_skill_manager_dialog(self):
        """Build the Skills dialog. Separated so a harness can drive it."""
        return SkillManagerDialog(
            self._skill_ctrl.grouped,
            roots=self._skill_ctrl.roots,
            shadowed=self._skill_ctrl.shadowed_skills,
            install_dir=self._skill_ctrl.install_dir,
            tokens=getattr(self, "_ui_tokens", None),
            parent=self,
        )

    def _on_new_skills_found(self, grouped):
        """Offer newly found skills through the notice row, once.

        A scan that finds skills the user has never been asked about is worth
        surfacing -- otherwise installing a skill in Claude Code and finding
        nothing here is a mystery -- but it is not worth a modal on a
        lifecycle path, which is what interrupts the user and, per
        ``tasks/lessons.md``, hangs live validation runs.
        """
        keys = frozenset(
            record.get("resolved_directory", "") for record in grouped.get("new", ())
        )
        if not keys or keys == self._dismissed_skill_keys:
            # Already dismissed this exact set; re-showing it would be nagging.
            return False

        self._pending_skill_keys = keys
        self.skill_notice_label.setText(
            f"{describe_collection(grouped)}. Review to make them available."
        )
        self.skill_notice.setVisible(True)
        return True

    def _dismiss_skill_notice(self):
        """Hide the notice and remember which skills it was offering."""
        self._dismissed_skill_keys = self._pending_skill_keys
        self.skill_notice.setVisible(False)

    def _send_prompt_text(self, text):
        """Append one user prompt to the active session and dispatch it."""
        if self._generating:
            return False

        session = self._active_session
        if session is None:
            return False

        prompt_text = (text or "").strip()
        if not prompt_text:
            return False

        # Resolved before anything reaches the transcript: a command must not
        # be recorded as a chat message, and a skill invocation becomes tab
        # state rather than a line the model has to interpret. Returns the
        # text still to send, or None when the input was fully handled.
        prompt_text = self._resolve_slash_submission(prompt_text, session)
        if prompt_text is None:
            return False

        if not self._current_model:
            session.display.append_error(
                "No chat model selected. Check the configured providers, then "
                "use 'Refresh Models' from Settings."
            )
            return False

        self.chat_input.clear_text()
        # Focus belongs back in the input: the next thing a user does after
        # sending is almost always type again, and clicking Send moved
        # focus to the button.
        self.chat_input.setFocus()
        message = {"role": "user", "content": prompt_text}
        notice = self._attach_mentions(message)
        session.display.append_user_message(prompt_text)
        if notice:
            session.display.append_info(notice)
        session.messages.append(message)
        session.touch()
        self._refresh_session_title(session)
        self._notify_session_state_changed("user-message")
        return self._dispatch_messages(
            session,
            self._build_request_messages(session),
        )

    def set_mention_sources(self, root_provider, entries_provider):
        """Where @ mentions are read from, and what the "@" list offers.

        ``root_provider`` returns the folder mentioned paths are relative to
        (the read tools' root); ``entries_provider`` returns the popup rows
        (``mentions.build_mention_entries``). Both are called when needed, so
        they follow the project and the open files.
        """
        self._mention_root_provider = root_provider
        self._mention_entries_provider = entries_provider

    def insert_mention(self, token):
        """Put ``token`` (an @ mention) into the chat input and focus it."""
        cursor = self.chat_input.textCursor()
        before = self.chat_input.toPlainText()[: cursor.position()]
        spacer = "" if not before or before.endswith((" ", "\n")) else " "
        cursor.insertText(f"{spacer}{token} ")
        self.chat_input.setTextCursor(cursor)
        self.chat_input.setFocus()

    def _attach_mentions(self, message):
        """Read the files a user message mentions and attach them to it.

        Returns the notice shown under the message, or "" when it mentions
        nothing. The text is read once, now, so the model gets the same text
        in later turns and after a restore.
        """
        mentions = find_mentions(message["content"])
        if not mentions:
            return ""
        message["attachments"] = read_mentions(self._mention_root_provider(), mentions)
        logger.info(
            "Attached %d mentioned file(s) to the message",
            sum(1 for item in message["attachments"] if not item["error"]),
        )
        return describe_attachments(message["attachments"])

    def _dispatch_messages(self, session, request_messages, tool_calls=0):
        """Start one assistant turn for a session using prepared messages."""
        if not self._current_model:
            session.display.append_error(
                "No chat model selected. Check the configured providers, then "
                "use 'Refresh Models' from Settings."
            )
            return False

        session.display.start_assistant_message()
        options = self._chat_options(session)
        self._worker_request_id = uuid4().hex
        options["_spyder_request_id"] = self._worker_request_id
        logger.info(
            "Dispatching chat request for session %s via %s/%s with options %s",
            session.session_id,
            self._current_provider or "<provider>",
            self._current_model or "<model>",
            options,
        )
        dispatched = self._turn_ctrl.dispatch_messages(
            session,
            request_messages,
            self._current_provider,
            self._current_model,
            options,
            tool_calls=tool_calls,
        )
        if dispatched:
            self._set_generating(True)
        else:
            self._worker_request_id = None
        return dispatched

    def _continue_turn_after_tool(self, session, request_messages, tool_calls):
        """Resume one turn after an off-thread tool call reported back."""
        logger.info(
            "Resuming chat turn for session %s after tool call %d",
            getattr(session, "session_id", "<unknown>"),
            tool_calls,
        )
        self._dispatch_messages(session, request_messages, tool_calls=tool_calls)

    def _build_request_messages(self, session):
        """Build the full request payload for the current chat session."""
        return self._turn_ctrl.build_request_messages(
            session,
            self._build_system_prompt(session),
        )

    def _active_skill_block(self, session):
        """Return the active skill's prompt block, or "" when there is none.

        The block ends with a blank line so the caller can concatenate it
        unconditionally, rather than branching on whether a skill is attached.

        A skill that can no longer be resolved -- deleted on disk, or its
        project closed -- is reported once in the transcript and detached, so
        the user is never left running what looks like a skilled turn without
        the instructions.
        """
        resolved = self._skill_ctrl.build_active_skill_block(session)

        if resolved["missing"]:
            session.display.append_info(
                f"The skill '{resolved['name']}' is no longer available, so "
                "it has been detached from this tab."
            )
            self.set_active_skill("", "", session)
            return ""

        block = resolved["block"]
        if not block:
            return ""

        # The tool for reading the skill's own files is advertised only while
        # a skill is attached, and only when that skill actually ships files
        # worth reading. Advertising it in every turn of every session would
        # be instructions about a directory that does not exist.
        record = self.active_skill_record(session)
        extra = [
            build_skill_tools_instructions(record),
            # Only when the skill ships a script *and* the user allows running
            # one. With it switched off the model is not told the tool exists,
            # rather than being invited to ask for a certain refusal.
            build_skill_script_instructions(
                record,
                scripts_enabled=bool(
                    self.get_conf("skill_scripts_enabled", default=True)
                ),
            ),
        ]
        for section in extra:
            if section:
                block = f"{block}\n\n{section}"
        return f"{block}\n\n"

    def _build_system_prompt(self, session):
        """Build the system prompt plus the current editor/project context."""
        system_prompt = self.get_conf(
            "chat_system_prompt",
            default=(
                "You are a helpful AI coding assistant working inside "
                "the Spyder IDE. Be concise and provide code examples "
                "when relevant."
            ),
        )
        preset_id = normalize_chat_prompt_preset(
            getattr(session, "prompt_preset_id", None)
        )
        # Block order is deliberate. The skill comes after the mode preset,
        # because the skill is the more specific instruction and should win,
        # and *before* the runtime bridge block, because that one ends in
        # seven numbered imperative rules -- a small local model meeting the
        # skill after them tends to read it as more tool protocol.
        skill_block = self._active_skill_block(session)
        # The model is told about proposing edits only when it may make
        # them: edits need project access as well as their own switch.
        project_tools = bool(self.get_conf("project_tools_enabled", default=True))
        project_edits = project_tools and bool(
            self.get_conf("project_edits_enabled", default=True)
        )
        bridge_block = build_runtime_bridge_instructions(
            include_project_tools=project_tools,
            include_project_edits=project_edits,
        )
        system_prompt = (
            f"{system_prompt}\n\n"
            f"{build_chat_prompt_preset_block(preset_id)}\n\n"
            f"{skill_block}"
            f"{bridge_block}"
        )
        logger.debug(
            "Building chat system prompt with preset %s and skill %s for session %s",
            preset_id,
            self.active_skill_name(session) or "<none>",
            getattr(session, "session_id", "<unknown>"),
        )

        if self._context_provider:
            full_context = self._context_provider()
            context_block = build_system_context_block(
                context=full_context.get("context", {}),
                open_files=full_context.get("open_files"),
                project=full_context.get("project"),
                console=full_context.get("console"),
            )
            if context_block:
                system_prompt = f"{system_prompt}\n\n{context_block}"

        return system_prompt

    def _chat_options(self, session=None):
        """Return the resolved chat generation options for one chat tab."""
        metadata = self._chat_option_metadata(session)
        return {
            "temperature": metadata["temperature"],
            "num_predict": metadata["num_predict"],
            # One level for all tabs; only the Ollama client uses it.
            "think": self._chat_default_options()["think"],
        }

    def _regenerate_last_turn(self):
        """Re-run the last user turn on the active session."""
        if self._generating:
            return

        session = self._active_session
        request_messages = self._turn_ctrl.regenerate_last_turn(
            session,
            self._build_system_prompt(session) if session is not None else "",
        )
        if request_messages is None:
            return
        logger.info("Regenerating the last assistant answer for the active chat tab")
        self._notify_session_state_changed("regenerate")
        self._dispatch_messages(
            session,
            request_messages,
        )

    def _build_runtime_tooltip(self, detail=""):
        """Build the runtime-status tooltip from the cached snapshot."""
        runtime_context = self._runtime_context_snapshot or {}
        lines = []
        status = runtime_context.get("status", "unavailable")
        lines.append(f"Status: {status}")
        shell_label = runtime_context.get("shell_label", "")
        if shell_label:
            lines.append(f"Inspecting: {shell_label}")
        target_label = runtime_context.get("target_shell_label", "")
        active_label = runtime_context.get("active_shell_label", "")
        if target_label and target_label != active_label:
            lines.append(f"Target: {target_label}")
        if active_label:
            lines.append(f"Active console: {active_label}")
        if detail:
            lines.append(f"Detail: {detail}")
        cwd = runtime_context.get("working_directory", "")
        if cwd:
            lines.append(f"CWD: {cwd}")
        refreshed = runtime_context.get("last_refreshed_at", "")
        if refreshed:
            lines.append(f"Last refreshed: {refreshed}")
        variables = runtime_context.get("variables") or []
        if variables:
            lines.append(f"Tracked variables: {len(variables)}")
        if runtime_context.get("latest_error"):
            lines.append("Latest error: available")
        return "\n".join(lines)

    def _on_runtime_target_changed(self, index):
        """Apply one explicit runtime target selection from the toolbar."""
        del index
        if self._runtime_target_handler is None:
            return
        shell_id = str(self.runtime_target_combo.currentData() or "").strip()
        logger.info(
            "Chat widget runtime target changed to %s",
            shell_id or "<follow-active>",
        )
        self._runtime_target_handler(shell_id)

    def _set_generating(self, generating):
        """Update UI controls for generation-in-progress state."""
        self.send_btn.setVisible(not generating)
        self.stop_btn.setVisible(generating)
        self.stop_btn.setEnabled(generating)
        self.chat_input.setEnabled(not generating)
        self.session_btn.setEnabled(not generating)
        self.chat_settings_btn.setEnabled(not generating)
        self.debug_menu_btn.setEnabled(not generating)
        self._sync_send_controls()
        if generating:
            self.start_spinner()
        else:
            self.stop_spinner()

    def _sync_send_controls(self):
        """Keep action availability aligned with the active session and input."""
        ready = not self._generating and bool(self._current_model)
        self.send_btn.setEnabled(ready and bool(self.chat_input.peek_text()))
        session = self._active_session
        self.regenerate_btn.setEnabled(
            ready
            and bool(session and any(m.get("role") == "user" for m in session.messages))
        )

    def _select_default_model(self, previous=""):
        """Select the best model row: previous selection, then configured
        default (provider/profile aware), then first available."""
        settings = self._assistant_settings()
        select_model(
            self.model_combo,
            name=settings.chat_model,
            provider_kind=settings.chat_provider,
            profile_id=settings.chat_provider_profile_id,
            previous=previous if isinstance(previous, dict) else None,
        )

    # --- Cleanup ---

    def cleanup_worker(self):
        """Stop the worker thread gracefully.

        Called by the plugin during Spyder shutdown.
        """
        if self._thread.isRunning():
            self._worker.abort()
            self._thread.quit()
            if not self._thread.wait(5000):
                logger.warning("Worker thread did not exit cleanly, terminating")
                self._thread.terminate()
                self._thread.wait(1000)
