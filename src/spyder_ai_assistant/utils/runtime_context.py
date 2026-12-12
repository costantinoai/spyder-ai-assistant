"""Runtime-context collection and formatting helpers.

This module keeps live kernel context out of the chat send hot path.
It listens to Spyder console lifecycle signals, caches one runtime snapshot
per shellwidget, and exposes a lightweight read API for prompt enrichment.

Runtime snapshots include:
- shell availability and freshness state
- recent console output
- latest extracted traceback/error block
- structured variable summaries built from Spyder kernel state
- explicit code submissions when a caller intentionally writes to a console
"""

from __future__ import annotations

import ast
import copy
from itertools import islice
import logging
import re
import time
from datetime import datetime

from qtpy.QtCore import QObject, Signal

from spyder.config.base import CHECK_ALL, EXCLUDED_NAMES

from spyder_ai_assistant.utils.coerce import bounded_int
from spyder_ai_assistant.utils.tool_protocol import (
    NO_ACTIVE_CONSOLE_MESSAGE,
    TOOL_RUNTIME_EXECUTE_CODE,
    TOOL_RUNTIME_GET_CONSOLE_TAIL,
    TOOL_RUNTIME_GET_LATEST_ERROR,
    TOOL_RUNTIME_INSPECT_VARIABLE,
    TOOL_RUNTIME_INSPECT_VARIABLES,
    TOOL_RUNTIME_LIST_SHELLS,
    TOOL_RUNTIME_LIST_VARIABLES,
    TOOL_RUNTIME_STATUS,
)

logger = logging.getLogger(__name__)


# --- Runtime-context budgets -------------------------------------------------

# Keep runtime context bounded independently from editor/project context so it
# can be inserted safely into the system prompt.
MAX_RUNTIME_CONTEXT_CHARS = 8_000
# Per-section caps: the latest traceback, the console tail (lines, then
# characters), and the variable list (count, then characters).
MAX_RUNTIME_ERROR_CHARS = 2_500
MAX_RUNTIME_CONSOLE_LINES = 60
MAX_RUNTIME_CONSOLE_CHARS = 3_000
MAX_RUNTIME_VARIABLES = 20
MAX_RUNTIME_VARIABLES_CHARS = 3_500
# Longest one-line preview of a single variable value.
MAX_RUNTIME_PREVIEW_CHARS = 160
# Limits on what one model tool request may ask for: the default number of
# listed variables, the number of names inspected at once, and the timeout in
# whole seconds of one blocking kernel call.
MAX_RUNTIME_REQUEST_VARIABLES = 12
MAX_RUNTIME_REQUEST_NAMES = 5
MAX_RUNTIME_REQUEST_TIMEOUT = 2
# Total wall-clock budget for enriching inspected variables with their live
# values. Every fetch is a blocking kernel round trip on the GUI thread, so
# without one shared deadline an inspection of N variables could freeze
# Spyder for N * MAX_RUNTIME_REQUEST_TIMEOUT seconds.
MAX_RUNTIME_LIVE_VALUE_BUDGET = 3.0
# Total bytes of live array data fetched for one inspection.
MAX_RUNTIME_LIVE_VALUE_BYTES = 65_536
# Most consoles listed as targets.
MAX_RUNTIME_SHELLS = 12
# Largest code submission accepted for execution, and the length of its
# one-line preview echoed back in the result.
MAX_RUNTIME_EXECUTE_CODE_CHARS = 12_000
MAX_RUNTIME_EXECUTE_PREVIEW_CHARS = 240


# --- Spyder namespace-view defaults -----------------------------------------

# The settings the kernel uses to build its namespace view when no Variable
# Explorer is available to supply the user's own choices. Private names,
# callables and modules are hidden so the listing shows the user's data.
DEFAULT_NAMESPACE_VIEW_SETTINGS = {
    "check_all": CHECK_ALL,
    "excluded_names": list(EXCLUDED_NAMES),
    "exclude_private": True,
    "exclude_uppercase": False,
    "exclude_capitalized": False,
    "exclude_unsupported": False,
    "exclude_callables_and_modules": True,
    "minmax": False,
    "show_callable_attributes": True,
    "show_special_attributes": False,
    "filter_on": True,
}


# --- Console-text patterns ---------------------------------------------------

# The first line of a standard Python traceback.
TRACEBACK_START_RE = re.compile(r"^\s*Traceback \(most recent call last\):")
# A traceback frame in a file: captures path, line number and function.
TRACEBACK_FILE_FRAME_RE = re.compile(r'^\s*File "(.+)", line (\d+), in (.+)$')
# An IPython frame in an input cell: captures cell number, line and the
# optional function name.
TRACEBACK_CELL_FRAME_RE = re.compile(r"^\s*Cell In\[(\d+)\], line (\d+)(?:, in (.+))?$")
# An IPython or plain Python prompt line; prompts delimit one command's output.
PROMPT_LINE_RE = re.compile(r"^\s*(?:In \[\d+\]:|Out\[\d+\]:|>>>|\.\.\.:)")
# The final "SomeError: message" line of a traceback, or a bare exception name.
ERROR_LINE_RE = re.compile(
    r"^\s*(?:[A-Za-z_][\w.]*(?:Error|Exception)|"
    r"KeyboardInterrupt|SystemExit|GeneratorExit|MemoryError)(?::|\b)"
)
# The dashed rule IPython prints above its verbose tracebacks.
ERROR_DIVIDER_RE = re.compile(r"^\s*-{5,}\s*$")
# IPython's verbose title line, e.g. "ValueError  Traceback (most recent ...)".
TRACEBACK_TITLE_RE = re.compile(
    r"^\s*[A-Za-z_][\w.]*\s+Traceback \(most recent call last\)"
)
# Terminal colour and cursor escape codes, removed before any parsing.
ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")

# Python type names whose namespace preview already is the full value.
SCALAR_PYTHON_TYPES = {
    "int",
    "float",
    "complex",
    "bool",
    "str",
    "bytes",
    "NoneType",
}
# The snapshot keys callers may see. Snapshots also hold private keys (the
# shellwidget object, raw kernel state) that must never leave this module.
PUBLIC_RUNTIME_KEYS = {
    "status",
    "status_detail",
    "shell_id",
    "shell_label",
    "working_directory",
    "last_refreshed_at",
    "console_output",
    "latest_error",
    "variables",
    "active_shell_id",
    "active_shell_label",
    "target_shell_id",
    "target_shell_label",
    "available_shells",
    "stale",
    "collection_error",
}


def build_namespace_view_settings(variable_explorer_plugin=None):
    """Build namespace-view settings with optional Variable Explorer overrides.

    Using the Variable Explorer's own settings keeps the variables the model
    sees consistent with what the user sees in Spyder.

    Parameters
    ----------
    variable_explorer_plugin : object or None
        Spyder's Variable Explorer plugin; ``None`` uses the defaults.

    Returns
    -------
    dict
        A fresh settings mapping with the keys of
        ``DEFAULT_NAMESPACE_VIEW_SETTINGS``.
    """
    # Start from a deep copy so callers can never change the defaults.
    settings = copy.deepcopy(DEFAULT_NAMESPACE_VIEW_SETTINGS)
    if variable_explorer_plugin is None:
        return settings

    # Override each option with the Variable Explorer's value when it can be
    # read; an unreadable option keeps its default.
    for option in DEFAULT_NAMESPACE_VIEW_SETTINGS:
        try:
            value = variable_explorer_plugin.get_conf(option)
        except Exception as error:
            logger.debug(
                "Failed to read Variable Explorer setting %s: %s",
                option,
                error,
            )
            continue

        # A missing value keeps the default; the excluded-name list is copied
        # so the plugin's own list is never shared.
        if value is None:
            continue
        if option == "excluded_names":
            settings[option] = list(value)
        else:
            settings[option] = value

    return settings


def make_empty_runtime_context(status="unavailable", detail=""):
    """Create a new runtime-context dictionary with predictable keys.

    Parameters
    ----------
    status : str
        The shell status to record (``unavailable``, ``starting``, ...).
    detail : str
        A human-readable explanation of the status.

    Returns
    -------
    dict
        A context with every public key set to an empty value, so readers
        never need to check whether a key exists.
    """
    return {
        "status": status,
        "status_detail": detail,
        "shell_id": "",
        "shell_label": "",
        "working_directory": "",
        "last_refreshed_at": "",
        "console_output": "",
        "latest_error": "",
        "variables": [],
        "active_shell_id": "",
        "active_shell_label": "",
        "target_shell_id": "",
        "target_shell_label": "",
        "available_shells": [],
        "stale": False,
        "collection_error": "",
    }


def clone_runtime_context(runtime_context):
    """Return a deep copy of a cached runtime context snapshot.

    Parameters
    ----------
    runtime_context : dict or None
        A cached snapshot, which may hold private keys.

    Returns
    -------
    dict
        Only the public keys, deep-copied so the caller cannot change the
        cache; an empty context when there is no snapshot.
    """
    if not runtime_context:
        return make_empty_runtime_context()

    # Keep only the public keys: the private ones hold live Qt objects.
    public_snapshot = {key: runtime_context.get(key) for key in PUBLIC_RUNTIME_KEYS}
    return copy.deepcopy(public_snapshot)


def build_runtime_context_blocks(runtime_context):
    """Build bounded prompt sections for cached runtime context.

    The sections are added in order of importance (status, latest error,
    variables, console output) until the shared character budget runs out.

    Parameters
    ----------
    runtime_context : dict or None
        A public runtime context.

    Returns
    -------
    list of str
        The prompt sections whose total length stays within
        ``MAX_RUNTIME_CONTEXT_CHARS``.
    """
    if not runtime_context:
        return []

    sections = []
    remaining = MAX_RUNTIME_CONTEXT_CHARS

    # Build every candidate section, most important first.
    for section in (
        _build_runtime_status_block(runtime_context),
        _build_runtime_error_block(runtime_context),
        _build_runtime_variables_block(runtime_context),
        _build_runtime_console_block(runtime_context),
    ):
        # Empty sections (nothing to report) are skipped.
        if not section:
            continue

        # A section that fits is added whole; the 2 extra characters are the
        # blank line that separates sections in the prompt.
        if len(section) <= remaining:
            sections.append(section)
            remaining -= len(section) + 2
            continue

        # Too little room left to show anything useful: say that the rest
        # was omitted and stop.
        if remaining <= 80:
            sections.append(
                "[Runtime Context]\n... (additional runtime context omitted)"
            )
            break

        # Otherwise clip this section to the remaining room and stop.
        clipped = _clip_runtime_section(section, remaining)
        sections.append(clipped)
        break

    return sections


class RuntimeContextService(QObject):
    """Cache live runtime snapshots for Spyder shellwidgets.

    The service listens to the IPython Console plugin, keeps one snapshot
    per console (shellwidget), and answers the model's runtime tool requests
    from those snapshots or from short, bounded live kernel queries.
    """

    # Emitted when the current shell's public runtime snapshot changes.
    # Carries a copy of the public runtime context so UI layers can update
    # status indicators without reaching into internal snapshot storage.
    sig_current_context_changed = Signal(dict)
    # Emitted when the available shell targets or the selected target change.
    sig_shell_targets_changed = Signal(list, str)

    def __init__(self, parent=None):
        """Create an unbound service with no tracked consoles.

        Parameters
        ----------
        parent : QObject or None
            The Qt parent that owns this service.
        """
        super().__init__(parent)
        # The Spyder plugins this service reads from; bound later.
        self._ipython_console_plugin = None
        self._variable_explorer_plugin = None
        # The console Spyder shows as current, and the one the user pinned
        # in the chat toolbar ("" means follow the current console).
        self._current_shell_id = None
        self._selected_shell_id = ""
        # Consoles whose signals are connected, and one snapshot per console
        # keyed by shell id.
        self._tracked_shell_ids = set()
        self._snapshots = {}

    # --- Public API ---------------------------------------------------------

    def bind_ipython_console(self, ipython_console_plugin):
        """Bind to the IPython Console plugin and begin tracking shells.

        Parameters
        ----------
        ipython_console_plugin : object or None
            Spyder's IPython Console plugin; ``None`` unbinds.
        """
        # Binding to nothing is the same as unbinding.
        if ipython_console_plugin is None:
            self.unbind_ipython_console()
            return

        # Re-binding the same plugin only re-syncs the current console;
        # connecting its signals twice would double every update.
        if self._ipython_console_plugin is ipython_console_plugin:
            current_shell = self._safe_get_current_shellwidget()
            self._switch_current_shellwidget(current_shell)
            return

        # Drop any earlier plugin, then follow console creation, deletion,
        # switching and startup failure on the new one.
        self.unbind_ipython_console()
        self._ipython_console_plugin = ipython_console_plugin

        ipython_console_plugin.sig_shellwidget_created.connect(
            self._on_shellwidget_created
        )
        ipython_console_plugin.sig_shellwidget_deleted.connect(
            self._on_shellwidget_deleted
        )
        ipython_console_plugin.sig_shellwidget_changed.connect(
            self._on_shellwidget_changed
        )
        ipython_console_plugin.sig_shellwidget_errored.connect(
            self._on_shellwidget_errored
        )

        logger.info("Runtime context service bound to IPython Console plugin")

        # Consoles that already exist sent no "created" signal, so start
        # tracking the current one now.
        current_shell = self._safe_get_current_shellwidget()
        if current_shell is not None:
            self._track_shellwidget(current_shell)
        self._switch_current_shellwidget(current_shell)

    def unbind_ipython_console(self):
        """Disconnect from the IPython Console plugin and tracked shells.

        All snapshots are dropped and listeners are told that no console is
        available.
        """
        # Disconnect the plugin signals; a failure means they were never
        # connected, which leaves nothing to undo.
        plugin = self._ipython_console_plugin
        if plugin is not None:
            try:
                plugin.sig_shellwidget_created.disconnect(self._on_shellwidget_created)
                plugin.sig_shellwidget_deleted.disconnect(self._on_shellwidget_deleted)
                plugin.sig_shellwidget_changed.disconnect(self._on_shellwidget_changed)
                plugin.sig_shellwidget_errored.disconnect(self._on_shellwidget_errored)
            except Exception:
                pass

        # Disconnect every tracked console's own signals.
        for shell_id in list(self._tracked_shell_ids):
            snapshot = self._snapshots.get(shell_id)
            shellwidget = snapshot.get("_shellwidget") if snapshot else None
            if shellwidget is not None:
                self._disconnect_shellwidget(shellwidget)

        # Forget all state and tell the UI there is nothing to target.
        self._ipython_console_plugin = None
        self._current_shell_id = None
        self._selected_shell_id = ""
        self._tracked_shell_ids.clear()
        self._snapshots.clear()
        self.sig_shell_targets_changed.emit([], "")
        self.sig_current_context_changed.emit(
            make_empty_runtime_context(
                status="unavailable",
                detail="No active IPython console is available.",
            )
        )

    def cleanup(self):
        """Release all signal connections owned by this service."""
        self.unbind_ipython_console()
        self._variable_explorer_plugin = None

    def set_variable_explorer_plugin(self, variable_explorer_plugin):
        """Store the Variable Explorer plugin for settings reuse.

        Parameters
        ----------
        variable_explorer_plugin : object or None
            Spyder's Variable Explorer plugin; ``None`` uses the defaults.
        """
        self._variable_explorer_plugin = variable_explorer_plugin
        # Log which settings source is now in effect.
        if variable_explorer_plugin is None:
            logger.info("Runtime context service using default namespace view settings")
        else:
            logger.info(
                "Runtime context service using Variable Explorer namespace settings"
            )
        # Consoles already tracked were seeded with the old settings, so push
        # the new ones to each of them.
        if self._tracked_shell_ids:
            logger.info(
                "Runtime context service updating namespace settings for tracked shells"
            )
            for shell_id in list(self._tracked_shell_ids):
                snapshot = self._snapshots.get(shell_id, {})
                shellwidget = snapshot.get("_shellwidget")
                if shellwidget is not None:
                    self._ensure_namespace_settings(shellwidget, force=True)

    def get_current_context(self):
        """Return a copy of the current shell's runtime snapshot.

        Returns
        -------
        dict
            The public runtime context of the target console, refreshed from
            its visible console text; an ``unavailable`` context when there
            is no console.
        """
        shellwidget = self._resolve_effective_shellwidget()
        if shellwidget is None:
            return make_empty_runtime_context(
                status="unavailable",
                detail="No runtime target is available.",
            )

        # Make sure the console is tracked and its console text is current
        # before copying the snapshot.
        self._track_shellwidget(shellwidget)
        self._refresh_console_snapshot(shellwidget, reason="context-request")
        return self._build_public_context(shellwidget)

    def set_target_shell_id(self, shell_id):
        """Select one explicit runtime target shell or follow the active shell.

        Parameters
        ----------
        shell_id : str or None
            The shell id to pin; empty follows the active console.
        """
        # An unknown id falls back to following the active console rather
        # than pinning a console that does not exist.
        normalized = str(shell_id or "").strip()
        if normalized and normalized not in self._snapshots:
            logger.warning(
                "Ignoring unknown runtime target shell id: %s",
                normalized,
            )
            normalized = ""

        # Nothing changes: skip the notifications.
        if normalized == self._selected_shell_id:
            return

        # Store the choice and tell the UI about the new target.
        self._selected_shell_id = normalized
        logger.info(
            "Runtime context target shell set to %s",
            normalized or "<follow-active>",
        )
        self._emit_shell_targets_changed()
        self._emit_current_context_changed()

    def get_shell_targets(self):
        """Return the serialized runtime shell-target choices.

        Returns
        -------
        tuple of (list of dict, str)
            One record per console, and the pinned shell id ("" when
            following the active console).
        """
        return self._build_shell_records(), self._selected_shell_id

    def execute_request(self, request):
        """Execute one runtime inspection or explicit console-action request.

        Parameters
        ----------
        request : dict or None
            The parsed model request with ``tool`` and ``args``; an optional
            ``args["shell_id"]`` targets one console explicitly.

        Returns
        -------
        dict
            The tool result: ``ok``, ``source``, shell metadata, ``payload``,
            ``query_note`` and ``error``.
        """
        # Read the tool name and its arguments; a missing request is empty.
        tool = (request or {}).get("tool", "")
        args = (request or {}).get("args") or {}
        logger.info(
            "Executing runtime request: tool=%s requested_shell=%s selected_shell=%s active_shell=%s",
            tool,
            str(args.get("shell_id", "")).strip() or "<default>",
            self._selected_shell_id or "<follow-active>",
            self._current_shell_id or "<none>",
        )

        # Choose the console that answers: the one the request names, else
        # the pinned one, else the active one.
        shellwidget, runtime_context, shell_note, shell_error = (
            self._resolve_request_shellwidget(args)
        )
        # No console can answer: return the same result envelope, marked
        # unavailable.
        if shellwidget is None:
            result = self._build_no_console_result(tool, args, shell_note, shell_error)
            self._log_request_result(result)
            return result

        # Answer the request with the tool's own builder, then log it.
        result = self._dispatch_runtime_tool(
            tool, shellwidget, runtime_context, args, shell_note
        )
        self._log_request_result(result)
        return result

    def _build_no_console_result(self, tool, args, shell_note, shell_error):
        """Return the failed result for a request no console can answer.

        Parameters
        ----------
        tool : str
            The requested tool name.
        args : dict
            The request arguments (used for the requested shell id).
        shell_note : str
            The note from shell resolution.
        shell_error : str
            Why no console was found; empty uses the generic message.

        Returns
        -------
        dict
            A result with ``ok`` false and source ``unavailable``.
        """
        # Same envelope as every served request, built from the one
        # builder; only the shell metadata differs when nothing can
        # answer. The shell id/label and timestamps stay empty.
        detail = shell_error or NO_ACTIVE_CONSOLE_MESSAGE
        target_shell_id = self._effective_target_shell_id(args)
        unavailable_context = {
            "status": "unavailable",
            "status_detail": detail,
            "active_shell_id": self._current_shell_id or "",
            "active_shell_label": self._label_for_shell_id(self._current_shell_id),
            "target_shell_id": target_shell_id,
            "target_shell_label": self._label_for_shell_id(target_shell_id),
        }
        return {
            "ok": False,
            **self._build_result_base(
                tool,
                unavailable_context,
                "unavailable",
                query_note=shell_note,
                error=detail,
            ),
        }

    def _dispatch_runtime_tool(
        self, tool, shellwidget, runtime_context, args, shell_note
    ):
        """Build the result of one runtime tool against a resolved console.

        Parameters
        ----------
        tool : str
            The requested tool name.
        shellwidget : object
            The console that answers the request.
        runtime_context : dict
            That console's public runtime context.
        args : dict
            The request arguments.
        shell_note : str
            The note from shell resolution, passed into the result.

        Returns
        -------
        dict
            The tool result; an ``ok`` false result for an unknown tool.
        """
        # Snapshot-only tools answer from the cached console state.
        if tool == TOOL_RUNTIME_LIST_SHELLS:
            result = self._build_list_shells_result(tool, runtime_context, shell_note)
        elif tool == TOOL_RUNTIME_STATUS:
            result = self._build_status_result(tool, runtime_context, shell_note)
        elif tool == TOOL_RUNTIME_GET_LATEST_ERROR:
            result = self._build_latest_error_result(tool, runtime_context, shell_note)
        elif tool == TOOL_RUNTIME_GET_CONSOLE_TAIL:
            result = self._build_console_result(tool, runtime_context, args, shell_note)
        # Variable tools may query the kernel for fresh namespace state.
        elif tool == TOOL_RUNTIME_LIST_VARIABLES:
            result = self._build_list_variables_result(
                tool, shellwidget, runtime_context, args, shell_note
            )
        # One name becomes a one-item list, so both inspect tools share one
        # builder.
        elif tool == TOOL_RUNTIME_INSPECT_VARIABLE:
            name = str(args.get("name", "")).strip()
            names = [name] if name else []
            result = self._build_inspect_variables_result(
                tool, shellwidget, runtime_context, names, shell_note
            )
        # Several names: accept a single string too, keep at most
        # MAX_RUNTIME_REQUEST_NAMES, and drop blank names.
        elif tool == TOOL_RUNTIME_INSPECT_VARIABLES:
            raw_names = args.get("names", [])
            if isinstance(raw_names, str):
                raw_names = [raw_names]
            names = [
                str(name).strip()
                for name in raw_names[:MAX_RUNTIME_REQUEST_NAMES]
                if str(name).strip()
            ]
            result = self._build_inspect_variables_result(
                tool, shellwidget, runtime_context, names, shell_note
            )
        # The one tool that writes to the console.
        elif tool == TOOL_RUNTIME_EXECUTE_CODE:
            result = self._build_execute_code_result(
                tool, shellwidget, runtime_context, args, shell_note
            )
        # Any other name is reported back as unsupported.
        else:
            result = self._build_result_base(
                tool,
                runtime_context,
                source="unavailable",
                query_note=shell_note,
                error=f"Unsupported runtime tool: {tool}",
            )
            result["ok"] = False
        return result

    # --- Qt signal handlers -------------------------------------------------

    def _on_shellwidget_created(self, shellwidget):
        """Track a new console and make it the current one.

        Parameters
        ----------
        shellwidget : object
            The console Spyder just created.
        """
        self._track_shellwidget(shellwidget)
        self._switch_current_shellwidget(shellwidget)

    def _on_shellwidget_deleted(self, shellwidget):
        """Forget a closed console and clear any reference to it.

        Parameters
        ----------
        shellwidget : object
            The console Spyder is closing.
        """
        shell_id = self._shell_id(shellwidget)
        logger.info("Runtime context shell deleted: %s", shell_id)
        # Stop listening and drop its snapshot.
        self._disconnect_shellwidget(shellwidget)
        self._tracked_shell_ids.discard(shell_id)
        self._snapshots.pop(shell_id, None)
        # A pinned or current console that is gone falls back to "none".
        if self._selected_shell_id == shell_id:
            self._selected_shell_id = ""
        if self._current_shell_id == shell_id:
            self._current_shell_id = None
        # Tell the UI that the target list and the context changed.
        self._emit_shell_targets_changed()
        self._emit_current_context_changed()

    def _on_shellwidget_changed(self, shellwidget):
        """Follow the user switching to another console tab.

        Parameters
        ----------
        shellwidget : object
            The console that became current.
        """
        self._track_shellwidget(shellwidget)
        self._switch_current_shellwidget(shellwidget)

    def _on_shellwidget_errored(self, shellwidget):
        """Mark a console whose kernel failed to start as errored.

        Parameters
        ----------
        shellwidget : object
            The console whose startup failed.
        """
        # Record the failure on the snapshot; the "errored" status is kept
        # by later refreshes so it is not overwritten with "ready".
        snapshot = self._get_or_create_snapshot(shellwidget)
        snapshot["status"] = "errored"
        snapshot["status_detail"] = "The current shellwidget failed to start."
        snapshot["collection_error"] = "Shellwidget startup failed."
        snapshot["stale"] = True
        logger.warning("Runtime context shell errored: %s", snapshot["shell_id"])
        self._emit_current_context_changed(shellwidget)

    def _on_prompt_ready(self):
        """Refresh a console's snapshot when its prompt returns.

        A returning prompt means a command finished, so the console text and
        the latest error may have changed.
        """
        # The console is the signal's sender; without one there is nothing
        # to refresh.
        shellwidget = self.sender()
        if shellwidget is None:
            return
        self._ensure_namespace_settings(shellwidget)
        self._refresh_console_snapshot(shellwidget, reason="prompt-ready")

    def _on_kernel_state_arrived(self, state):
        """Store the namespace state the kernel pushes after each command.

        Parameters
        ----------
        state : dict
            The kernel state; ``namespace_view`` and ``var_properties`` are
            used.
        """
        # The console is the signal's sender.
        shellwidget = self.sender()
        if shellwidget is None:
            return

        # Keep the raw namespace state (used for later inspections) and the
        # variable summaries built from it.
        snapshot = self._get_or_create_snapshot(shellwidget)
        self._ensure_namespace_settings(shellwidget)
        snapshot["_namespace_view"] = state.get("namespace_view", {}) or {}
        snapshot["_var_properties"] = state.get("var_properties", {}) or {}
        snapshot["variables"] = build_runtime_variable_summaries(
            snapshot["_namespace_view"],
            snapshot["_var_properties"],
        )
        # Fresh state clears any earlier collection error; an errored
        # console keeps its status.
        snapshot["last_refreshed_at"] = _timestamp_now()
        snapshot["collection_error"] = ""
        if snapshot["status"] != "errored":
            snapshot["status"] = "ready"
        snapshot["stale"] = self._is_shell_busy(shellwidget)
        logger.info(
            "Runtime context kernel state updated for %s with %d variables",
            snapshot["shell_id"],
            len(snapshot["variables"]),
        )
        self._emit_current_context_changed(shellwidget)

    # --- Shell tracking -----------------------------------------------------

    def _track_shellwidget(self, shellwidget):
        """Start following one console's signals, once per console.

        Parameters
        ----------
        shellwidget : object or None
            The console to track; ``None`` is ignored.
        """
        if shellwidget is None:
            return

        shell_id = self._shell_id(shellwidget)
        # Ensure a snapshot slot exists before any signal can fire for it.
        self._get_or_create_snapshot(shellwidget)
        # Already tracked: only refresh its console text.
        if shell_id in self._tracked_shell_ids:
            self._refresh_console_snapshot(shellwidget, reason="track-existing")
            return

        # New console: listen for finished commands and namespace updates.
        self._tracked_shell_ids.add(shell_id)
        shellwidget.sig_prompt_ready.connect(self._on_prompt_ready)
        shellwidget.sig_kernel_state_arrived.connect(self._on_kernel_state_arrived)

        logger.info("Runtime context tracking shell %s", shell_id)
        # Seed its namespace settings, read its console text, and add it to
        # the target list.
        self._ensure_namespace_settings(shellwidget)
        self._refresh_console_snapshot(shellwidget, reason="track-new")
        self._emit_shell_targets_changed()

    def _disconnect_shellwidget(self, shellwidget):
        """Stop listening to one console's signals.

        Parameters
        ----------
        shellwidget : object
            The console to disconnect. A signal that was never connected
            raises, which is ignored because there is nothing to undo.
        """
        try:
            shellwidget.sig_prompt_ready.disconnect(self._on_prompt_ready)
        except Exception:
            pass
        try:
            shellwidget.sig_kernel_state_arrived.disconnect(
                self._on_kernel_state_arrived
            )
        except Exception:
            pass

    def _switch_current_shellwidget(self, shellwidget):
        """Make one console the current one and refresh its snapshot.

        Parameters
        ----------
        shellwidget : object or None
            The new current console; ``None`` means there is none.
        """
        # No console: clear the current id and tell the UI.
        if shellwidget is None:
            self._current_shell_id = None
            self._emit_current_context_changed()
            return

        # Remember whether this is a real change before storing the new id.
        shell_id = self._shell_id(shellwidget)
        shell_changed = shell_id != self._current_shell_id
        self._current_shell_id = shell_id
        snapshot = self._get_or_create_snapshot(shellwidget)
        snapshot["stale"] = self._is_shell_busy(shellwidget)
        self._refresh_console_snapshot(shellwidget, reason="shell-change")
        # The target list marks the active console, so it changes too.
        if shell_changed:
            logger.info("Runtime context current shell set to %s", shell_id)
            self._emit_shell_targets_changed()

    # --- Snapshot updates ---------------------------------------------------

    def _ensure_namespace_settings(self, shellwidget, force=False):
        """Send the namespace-view settings to a console's kernel if needed.

        The kernel builds its namespace view with these settings, so they
        decide which variables the model can see.

        Parameters
        ----------
        shellwidget : object or None
            The console whose kernel to configure.
        force : bool
            Send the settings even when they did not change.
        """
        # Only a ready kernel can receive configuration.
        if shellwidget is None or not getattr(
            shellwidget, "spyder_kernel_ready", False
        ):
            return

        # Skip the kernel call when this console already has these settings.
        settings = build_namespace_view_settings(self._variable_explorer_plugin)
        snapshot = self._get_or_create_snapshot(shellwidget)
        previous = snapshot.get("_namespace_view_settings")
        if not force and previous == settings:
            return

        # Remember what was sent, then send it; a failure is recorded on the
        # snapshot so it shows up as a collection issue.
        snapshot["_namespace_view_settings"] = copy.deepcopy(settings)
        try:
            shellwidget.set_kernel_configuration("namespace_view_settings", settings)
            logger.info(
                "Runtime context seeded namespace view settings for %s",
                snapshot["shell_id"],
            )
        except Exception as error:
            snapshot["collection_error"] = f"Failed to seed namespace settings: {error}"
            logger.warning(
                "Failed to seed namespace view settings for %s: %s",
                snapshot["shell_id"],
                error,
            )

    def _refresh_console_snapshot(self, shellwidget, reason):
        """Re-read a console's visible text and update its snapshot.

        Parameters
        ----------
        shellwidget : object
            The console to read.
        reason : str
            Why the refresh happens, for the log only.
        """
        # Read the plain text shown in the console widget; on failure keep
        # the old snapshot and record the error.
        snapshot = self._get_or_create_snapshot(shellwidget)
        console_text = ""
        try:
            control = getattr(shellwidget, "_control", None)
            if control is not None:
                console_text = control.toPlainText() or ""
        except Exception as error:
            snapshot["collection_error"] = f"Failed to read console output: {error}"
            logger.warning(
                "Failed to read console output for %s during %s: %s",
                snapshot["shell_id"],
                reason,
                error,
            )
            return

        # Split the text into recent output and the latest error, and record
        # the working directory and freshness.
        console_summary = summarize_console_text(console_text)
        snapshot["console_output"] = console_summary["console_output"]
        snapshot["latest_error"] = console_summary["latest_error"]
        snapshot["working_directory"] = _safe_get_cwd(shellwidget)
        snapshot["last_refreshed_at"] = _timestamp_now()
        snapshot["stale"] = self._is_shell_busy(shellwidget)

        # Derive the status from the kernel state, unless startup failed
        # (that status is kept).
        if snapshot["status"] != "errored":
            if not getattr(shellwidget, "spyder_kernel_ready", False):
                snapshot["status"] = "starting"
                snapshot["status_detail"] = "The current kernel is not ready yet."
            elif snapshot["stale"]:
                snapshot["status"] = "busy"
                snapshot["status_detail"] = (
                    "Using the last cached runtime snapshot while the kernel is busy."
                )
            else:
                snapshot["status"] = "ready"
                snapshot["status_detail"] = ""

        logger.debug(
            "Runtime context refreshed console snapshot for %s (%s)",
            snapshot["shell_id"],
            reason,
        )
        self._emit_current_context_changed(shellwidget)

    # --- Internal helpers ---------------------------------------------------

    def _get_or_create_snapshot(self, shellwidget):
        """Return a console's snapshot, creating an empty one if needed.

        Parameters
        ----------
        shellwidget : object
            The console.

        Returns
        -------
        dict
            The cached snapshot, holding the public keys plus private ones
            (prefixed with ``_``) for the shellwidget and raw kernel state.
        """
        shell_id = self._shell_id(shellwidget)
        snapshot = self._snapshots.get(shell_id)
        # First sight of this console: create the snapshot with its private
        # slots empty.
        if snapshot is None:
            snapshot = make_empty_runtime_context(
                status=(
                    "ready"
                    if getattr(shellwidget, "spyder_kernel_ready", False)
                    else "starting"
                ),
                detail="",
            )
            snapshot["shell_id"] = shell_id
            snapshot["shell_label"] = ""
            snapshot["working_directory"] = _safe_get_cwd(shellwidget)
            snapshot["_shellwidget"] = shellwidget
            snapshot["_namespace_view"] = {}
            snapshot["_var_properties"] = {}
            snapshot["_namespace_view_settings"] = None
            self._snapshots[shell_id] = snapshot
        # Known console: keep the stored widget reference current.
        else:
            snapshot["_shellwidget"] = shellwidget
        return snapshot

    def _build_public_context(self, shellwidget):
        """Return the normalized public runtime context for a shellwidget.

        Parameters
        ----------
        shellwidget : object or None
            The console to describe.

        Returns
        -------
        dict
            A public copy of its snapshot with the active and target shell
            fields, the shell list and an up-to-date status.
        """
        if shellwidget is None:
            return make_empty_runtime_context(
                status="unavailable",
                detail="No active IPython console is available.",
            )

        # Copy the public part of the snapshot, then add the fields that
        # depend on the service state rather than on this console.
        snapshot = self._snapshots.get(self._shell_id(shellwidget))
        runtime_context = clone_runtime_context(snapshot)
        effective_target_id = self._effective_target_shell_id()
        runtime_context["active_shell_id"] = self._current_shell_id or ""
        runtime_context["active_shell_label"] = self._label_for_shell_id(
            self._current_shell_id
        )
        runtime_context["target_shell_id"] = effective_target_id
        runtime_context["target_shell_label"] = self._label_for_shell_id(
            effective_target_id
        )
        runtime_context["available_shells"] = self._build_shell_records()
        runtime_context["shell_label"] = self._label_for_shell_id(
            runtime_context.get("shell_id")
        )

        # The status is re-derived now, because the kernel may have become
        # busy or ready since the snapshot was taken.
        if self._is_shell_busy(shellwidget):
            runtime_context["status"] = "busy"
            runtime_context["stale"] = True
            runtime_context["status_detail"] = (
                "Using the last cached runtime snapshot while the kernel is busy."
            )
        elif not getattr(shellwidget, "spyder_kernel_ready", False):
            runtime_context["status"] = "starting"
            runtime_context["status_detail"] = "The current kernel is not ready yet."
        elif runtime_context["status"] != "errored":
            runtime_context["status"] = "ready"

        return runtime_context

    def _emit_current_context_changed(self, shellwidget=None):
        """Emit the current shell's public runtime context for UI consumers.

        Parameters
        ----------
        shellwidget : object or None
            The console to describe; ``None`` uses the effective target.
        """
        current_shell = shellwidget or self._resolve_effective_shellwidget()

        self.sig_current_context_changed.emit(self._build_public_context(current_shell))

    def _emit_shell_targets_changed(self):
        """Emit the current shell-target options for UI consumers."""
        self.sig_shell_targets_changed.emit(
            self._build_shell_records(),
            self._selected_shell_id,
        )

    def _safe_get_current_shellwidget(self):
        """Return Spyder's current console, or ``None`` if there is none.

        Returns
        -------
        object or None
            The current shellwidget; ``None`` when unbound or when the
            plugin cannot answer (for example while it shuts down).
        """
        if self._ipython_console_plugin is None:
            return None
        try:
            return self._ipython_console_plugin.get_current_shellwidget()
        except Exception:
            return None

    def _resolve_effective_shellwidget(self):
        """Return the shellwidget the chat runtime should currently target.

        Returns
        -------
        object or None
            The pinned console when it still exists, else the current one.
        """
        # A pinned console wins while its widget is still known.
        if self._selected_shell_id:
            snapshot = self._snapshots.get(self._selected_shell_id)
            shellwidget = snapshot.get("_shellwidget") if snapshot else None
            if shellwidget is not None:
                return shellwidget
        return self._safe_get_current_shellwidget()

    def _resolve_request_shellwidget(self, args):
        """Resolve the shellwidget for one runtime request plus context.

        Parameters
        ----------
        args : dict or None
            The request arguments; ``shell_id`` names a console explicitly.

        Returns
        -------
        tuple
            ``(shellwidget, runtime_context, query_note, error)``; the
            shellwidget is ``None`` and ``error`` says why when no console
            can answer.
        """
        # A console named in the request must exist; it is refreshed before
        # use so the answer reflects its current text.
        requested_shell_id = str((args or {}).get("shell_id", "")).strip()
        if requested_shell_id:
            snapshot = self._snapshots.get(requested_shell_id)
            shellwidget = snapshot.get("_shellwidget") if snapshot else None
            if shellwidget is None:
                return (
                    None,
                    make_empty_runtime_context(),
                    "",
                    (f"Requested shell id is not available: {requested_shell_id}"),
                )
            self._track_shellwidget(shellwidget)
            self._refresh_console_snapshot(shellwidget, reason="request-target")
            return (
                shellwidget,
                self._build_public_context(shellwidget),
                "Using the explicitly requested console target.",
                "",
            )

        # Otherwise use the pinned or current console.
        shellwidget = self._resolve_effective_shellwidget()
        if shellwidget is None:
            return (
                None,
                make_empty_runtime_context(),
                "",
                ("No active IPython console is available."),
            )

        self._track_shellwidget(shellwidget)
        self._refresh_console_snapshot(shellwidget, reason="request-default")
        # Tell the model which rule chose the console.
        if self._selected_shell_id:
            query_note = "Using the pinned console target from the chat toolbar."
        else:
            query_note = "Using the current active Spyder IPython console."
        return shellwidget, self._build_public_context(shellwidget), query_note, ""

    def _effective_target_shell_id(self, args=None):
        """Return the effective shell id for runtime work.

        Parameters
        ----------
        args : dict or None
            Request arguments that may name a ``shell_id``.

        Returns
        -------
        str
            The requested id, else the pinned id, else the current id, else
            "" (in that order of priority).
        """
        requested_shell_id = str(((args or {}).get("shell_id", ""))).strip()
        if requested_shell_id:
            return requested_shell_id
        if self._selected_shell_id:
            return self._selected_shell_id
        return self._current_shell_id or ""

    @staticmethod
    def _shell_id(shellwidget):
        """Return a stable id for a console: its object address in hex.

        Parameters
        ----------
        shellwidget : object
            The console.

        Returns
        -------
        str
            The id, unique while the widget is alive.
        """
        return hex(id(shellwidget))

    @staticmethod
    def _is_shell_busy(shellwidget):
        """Return whether a console is running code or waiting in the debugger.

        Parameters
        ----------
        shellwidget : object or None
            The console.

        Returns
        -------
        bool
            True while the kernel cannot answer queries.
        """
        if shellwidget is None:
            return False
        # Executing code or waiting at a debugger prompt both block the
        # kernel; if the debugger check itself fails, rely on the executing
        # flag alone.
        try:
            return bool(
                getattr(shellwidget, "_executing", False)
                or shellwidget.is_waiting_pdb_input()
            )
        except Exception:
            return bool(getattr(shellwidget, "_executing", False))

    def _build_result_base(
        self, tool, runtime_context, source, query_note="", error=""
    ):
        """Return common result metadata for one runtime tool.

        Parameters
        ----------
        tool : str
            The tool name.
        runtime_context : dict
            The public context of the answering console.
        source : str
            Where the data came from: ``snapshot``, ``cached``, ``live``,
            ``submitted`` or ``unavailable``.
        query_note : str
            A note for the model about how the console was chosen or how
            the data was obtained.
        error : str
            The error message, empty on success.

        Returns
        -------
        dict
            The result envelope with an empty ``payload``; the caller sets
            ``ok`` and the payload.
        """
        return {
            "tool": tool,
            "source": source,
            "shell_status": runtime_context.get("status", "unavailable"),
            "shell_detail": runtime_context.get("status_detail", ""),
            "shell_id": runtime_context.get("shell_id", ""),
            "shell_label": runtime_context.get("shell_label", ""),
            "active_shell_id": runtime_context.get("active_shell_id", ""),
            "active_shell_label": runtime_context.get("active_shell_label", ""),
            "target_shell_id": runtime_context.get("target_shell_id", ""),
            "target_shell_label": runtime_context.get("target_shell_label", ""),
            "working_directory": runtime_context.get("working_directory", ""),
            "last_refreshed_at": runtime_context.get("last_refreshed_at", ""),
            "payload": {},
            "query_note": query_note,
            "error": error,
        }

    def _build_list_shells_result(self, tool, runtime_context, query_note):
        """Return the available shell targets for multi-console workflows.

        Parameters
        ----------
        tool : str
            The tool name.
        runtime_context : dict
            The public context of the answering console.
        query_note : str
            The note from shell resolution.

        Returns
        -------
        dict
            A result whose payload lists every console; not ok when there
            are none.
        """
        shells = self._build_shell_records()
        result = self._build_result_base(
            tool,
            runtime_context,
            source="snapshot",
            query_note=query_note,
        )
        result["ok"] = bool(shells)
        result["payload"] = {
            "count": len(shells),
            "shells": shells,
        }
        # An empty list is a failure the model should hear about.
        if not shells:
            result["error"] = "No tracked Spyder IPython consoles are available."
        return result

    def _build_status_result(self, tool, runtime_context, query_note):
        """Return the console status and whether its snapshot is stale.

        Parameters
        ----------
        tool : str
            The tool name.
        runtime_context : dict
            The public context of the answering console.
        query_note : str
            The note from shell resolution.

        Returns
        -------
        dict
            An ok result; the status fields are in the envelope and the
            payload holds ``stale``.
        """
        result = self._build_result_base(
            tool,
            runtime_context,
            source="snapshot",
            query_note=query_note,
        )
        result["ok"] = True
        result["payload"] = {
            "stale": runtime_context.get("stale", False),
        }
        return result

    def _build_latest_error_result(self, tool, runtime_context, query_note):
        """Return the latest traceback seen in the console, with a summary.

        Parameters
        ----------
        tool : str
            The tool name.
        runtime_context : dict
            The public context of the answering console.
        query_note : str
            The note from shell resolution.

        Returns
        -------
        dict
            A result with the traceback text and its parsed summary; not ok
            when the console shows no error.
        """
        latest_error = runtime_context.get("latest_error", "")
        result = self._build_result_base(
            tool,
            runtime_context,
            source="snapshot",
            query_note=query_note,
            error="" if latest_error else "No latest error is available.",
        )
        result["ok"] = bool(latest_error)
        result["payload"] = {
            "latest_error": latest_error,
            "summary": summarize_traceback_text(latest_error),
        }
        return result

    def _build_console_result(self, tool, runtime_context, args, query_note):
        """Return the tail of the console output, clipped to a size.

        Parameters
        ----------
        tool : str
            The tool name.
        runtime_context : dict
            The public context of the answering console.
        args : dict
            Request arguments; ``max_chars`` sets the size.
        query_note : str
            The note from shell resolution.

        Returns
        -------
        dict
            A result with the clipped output; not ok when there is none.
        """
        # The requested size is clamped between 200 characters and the
        # console budget, so the model can shrink but never grow it.
        max_chars = bounded_int(
            args.get("max_chars"),
            default=MAX_RUNTIME_CONSOLE_CHARS,
            minimum=200,
            maximum=MAX_RUNTIME_CONSOLE_CHARS,
        )
        console_output = _clip_tail_text(
            runtime_context.get("console_output", ""),
            max_chars,
        )
        result = self._build_result_base(
            tool,
            runtime_context,
            source="snapshot",
            query_note=query_note,
            error="" if console_output else "No recent console output is available.",
        )
        result["ok"] = bool(console_output)
        result["payload"] = {"console_output": console_output}
        return result

    def _build_list_variables_result(
        self, tool, shellwidget, runtime_context, args, query_note
    ):
        """Return summaries of the variables in the console's namespace.

        Parameters
        ----------
        tool : str
            The tool name.
        shellwidget : object
            The answering console.
        runtime_context : dict
            Its public context.
        args : dict
            Request arguments; ``limit`` caps the number of variables.
        query_note : str
            The note from shell resolution.

        Returns
        -------
        dict
            A result with ``count`` and ``variables``; not ok when empty.
        """
        # Clamp the requested count between 1 and the variable budget.
        limit = bounded_int(
            args.get("limit"),
            default=MAX_RUNTIME_REQUEST_VARIABLES,
            minimum=1,
            maximum=MAX_RUNTIME_VARIABLES,
        )
        # Get the namespace live when possible, else from the cache, and
        # summarize the first ``limit`` variables.
        namespace_view, var_properties, source, namespace_note, query_error = (
            self._query_namespace_state(shellwidget, tool)
        )
        variables = build_runtime_variable_summaries(
            namespace_view,
            var_properties,
        )[:limit]
        # A query error matters only when it left nothing to show; the
        # namespace note (cache use) takes precedence over the shell note.
        result = self._build_result_base(
            tool,
            runtime_context,
            source=source,
            query_note=namespace_note or query_note,
            error=query_error if not variables else "",
        )
        result["ok"] = bool(variables)
        result["payload"] = {
            "count": len(variables),
            "variables": variables,
        }
        return result

    def _build_inspect_variables_result(
        self, tool, shellwidget, runtime_context, names, query_note
    ):
        """Return detailed summaries of the named variables.

        Parameters
        ----------
        tool : str
            The tool name.
        shellwidget : object
            The answering console.
        runtime_context : dict
            Its public context.
        names : list of str
            The variable names to inspect.
        query_note : str
            The note from shell resolution.

        Returns
        -------
        dict
            A result whose payload holds the ``variables`` found and the
            names ``missing``; not ok when none were found.
        """
        # Nothing to inspect: fail without querying the kernel.
        if not names:
            result = self._build_result_base(
                tool,
                runtime_context,
                source="unavailable",
                query_note=query_note,
                error="No variable name was provided.",
            )
            result["ok"] = False
            return result

        namespace_view, var_properties, source, namespace_note, query_error = (
            self._query_namespace_state(shellwidget, tool)
        )

        # Look each name up in the namespace view, splitting the names into
        # found (summarized) and missing.
        found, missing = _lookup_variables(names, namespace_view, var_properties)

        # Enriching with live values is one batch under one budget, not one
        # blocking kernel round trip per variable.
        budget_note = ""
        if source == "live" and found and not namespace_note:
            found, budget_note = self._attach_live_values(shellwidget, found)

        # Explain an empty result: missing names first, then a query
        # failure, then a generic message.
        error = ""
        if not found:
            error = _inspect_failure_message(missing, query_error)

        # Join the cache note (or shell note) and the budget note.
        result = self._build_result_base(
            tool,
            runtime_context,
            source=source,
            query_note=" | ".join(
                part for part in (namespace_note or query_note, budget_note) if part
            ),
            error=error,
        )
        result["ok"] = bool(found)
        result["payload"] = {
            "variables": found,
            "missing": missing,
        }
        return result

    def _build_execute_code_result(
        self,
        tool,
        shellwidget,
        runtime_context,
        args,
        query_note,
    ):
        """Submit explicit code to one Spyder IPython console.

        Parameters
        ----------
        tool : str
            The tool name.
        shellwidget : object
            The console that runs the code.
        runtime_context : dict
            Its public context.
        args : dict or None
            Request arguments: ``code`` and the optional ``hidden`` flag.
        query_note : str
            The note from shell resolution.

        Returns
        -------
        dict
            A result whose payload says whether the code was queued; the
            code runs asynchronously, so its output is not included.
        """
        # Read the code and build the result envelope with a short preview
        # of what was submitted.
        code = str((args or {}).get("code", "") or "")
        hidden = bool((args or {}).get("hidden", False))
        result = self._build_result_base(
            tool,
            runtime_context,
            source="submitted",
            query_note=query_note,
        )
        result["payload"] = {
            "hidden": hidden,
            "queued": False,
            "submitted_chars": len(code),
            "submitted_code_preview": _preview_runtime_code(code),
        }

        # Refuse code that is empty or too large, or a console that cannot
        # take it now.
        refusal_source, refusal_error = self._execute_code_refusal(shellwidget, code)
        if refusal_error:
            result["ok"] = False
            result["source"] = refusal_source
            result["error"] = refusal_error
            return result

        # Submit the code; Spyder queues it in the console.
        try:
            shellwidget.execute(code, hidden=hidden, interactive=False)
        except Exception as error:
            result["ok"] = False
            result["source"] = "unavailable"
            result["error"] = f"Spyder failed to submit the code for execution: {error}"
            return result

        # Refresh the snapshot so the submission shows in the console text.
        self._refresh_console_snapshot(shellwidget, reason="execute-code")
        result["ok"] = True
        result["payload"]["queued"] = True
        return result

    def _execute_code_refusal(self, shellwidget, code):
        """Return why code cannot be submitted to a console, if it cannot.

        Parameters
        ----------
        shellwidget : object
            The target console.
        code : str
            The code to submit.

        Returns
        -------
        tuple of (str, str)
            ``(source, error)`` for the first failed check, or ``("", "")``
            when the code may be submitted.
        """
        # Nothing to run.
        if not code.strip():
            return "unavailable", "No code was provided to execute."

        # Larger than one request may carry.
        if len(code) > MAX_RUNTIME_EXECUTE_CODE_CHARS:
            return "unavailable", (
                "The submitted code is too large for one MCP execution request."
            )

        # A busy or debugging console would interleave the new code with
        # the running command.
        if self._is_shell_busy(shellwidget):
            return "snapshot", (
                "The target Spyder IPython console is busy or waiting for "
                "debugger input. Wait for the prompt to return before "
                "executing more code."
            )

        # A kernel that is still starting cannot run code yet.
        if not getattr(shellwidget, "spyder_kernel_ready", False):
            return "snapshot", (
                "The target Spyder IPython console is not ready to execute " "code yet."
            )

        return "", ""

    def _query_namespace_state(self, shellwidget, tool):
        """Return the console's namespace state, live when the kernel allows.

        The namespace view and the variable properties are two blocking
        kernel calls that share one ``MAX_RUNTIME_REQUEST_TIMEOUT`` deadline.
        A busy or starting kernel, or a failed query, falls back to the
        state cached from the kernel's last push.

        Parameters
        ----------
        shellwidget : object
            The console to query.
        tool : str
            The requesting tool, for the log only.

        Returns
        -------
        tuple
            ``(namespace_view, var_properties, source, note, error)`` where
            ``source`` is ``live`` or ``cached`` and ``note`` explains any
            fallback.
        """
        snapshot = self._get_or_create_snapshot(shellwidget)
        cached_namespace = snapshot.get("_namespace_view", {}) or {}
        cached_properties = snapshot.get("_var_properties", {}) or {}

        # A kernel that cannot answer now is not queried: use the cache.
        cache_note = self._namespace_cache_reason(shellwidget, tool)
        if cache_note:
            return (
                cached_namespace,
                cached_properties,
                "cached",
                cache_note,
                "",
            )

        # Query the namespace view live; on failure use the cache if there
        # is one, else return nothing with the error.
        self._ensure_namespace_settings(shellwidget)
        deadline = time.monotonic() + MAX_RUNTIME_REQUEST_TIMEOUT
        try:
            kernel_client = shellwidget.call_kernel(
                blocking=True,
                timeout=MAX_RUNTIME_REQUEST_TIMEOUT,
            )
            namespace_view = kernel_client.get_namespace_view() or {}
        except Exception as error:
            logger.warning(
                "Runtime request %s failed to refresh namespace state: %s",
                tool,
                error,
            )
            if cached_namespace:
                return (
                    cached_namespace,
                    cached_properties,
                    "cached",
                    "Using the last cached namespace snapshot because the live query failed.",
                    str(error),
                )
            return {}, {}, "cached", "", str(error)

        # Query the variable properties within what is left of the deadline.
        var_properties, properties_note = self._query_var_properties(
            shellwidget, deadline, cached_properties
        )

        # Store the fresh state in the snapshot so later requests and the
        # prompt context see it too.
        _store_live_namespace(snapshot, namespace_view, var_properties)
        logger.info(
            "Runtime request %s refreshed live namespace state for %s",
            tool,
            snapshot["shell_id"],
        )
        return namespace_view, var_properties, "live", properties_note, ""

    def _namespace_cache_reason(self, shellwidget, tool):
        """Return why the namespace must come from the cache, if it must.

        Parameters
        ----------
        shellwidget : object
            The console to query.
        tool : str
            The requesting tool, for the log only.

        Returns
        -------
        str
            A note for the model when the kernel is busy or still starting;
            "" when a live query may be made.
        """
        # A busy kernel would block the GUI thread until the timeout.
        if self._is_shell_busy(shellwidget):
            logger.info(
                "Runtime request %s using cached namespace because the kernel is busy",
                tool,
            )
            return (
                "Using the last cached namespace snapshot because the kernel is busy."
            )

        # A kernel that is still starting cannot answer at all.
        if not getattr(shellwidget, "spyder_kernel_ready", False):
            logger.info(
                "Runtime request %s using cached namespace because the kernel is not ready",
                tool,
            )
            return "Using the last cached namespace snapshot because the kernel is still starting."

        return ""

    @staticmethod
    def _query_var_properties(shellwidget, deadline, cached_properties):
        """Fetch the kernel's variable properties before a shared deadline.

        Parameters
        ----------
        shellwidget : object
            The console to query.
        deadline : float
            ``time.monotonic()`` value by which the query must finish.
        cached_properties : dict
            The properties from the last kernel push, used on failure.

        Returns
        -------
        tuple of (dict, str)
            The properties and a note; the note is non-empty only when the
            cached properties were used.
        """
        properties_note = ""
        try:
            # Spyder 6's Qt comm timer accepts whole seconds only. Floor
            # the remaining budget so no call can exceed the deadline.
            remaining = int(deadline - time.monotonic())
            if remaining < 1:
                raise TimeoutError("Namespace query exhausted its time budget.")
            kernel_client = shellwidget.call_kernel(blocking=True, timeout=remaining)
            var_properties = kernel_client.get_var_properties() or {}
        # A timeout or kernel failure keeps the fresh namespace view but
        # pairs it with the cached properties, and says so.
        except Exception as error:
            logger.debug("Runtime properties query failed: %s", error)
            var_properties = cached_properties
            properties_note = (
                "Fresh namespace previews with cached variable properties."
            )
        return var_properties, properties_note

    def _attach_live_values(self, shellwidget, variables):
        """Fetch small numeric arrays under shared byte and time budgets.

        Namespace previews already cover scalar values. Containers, frames,
        images and object arrays can contain arbitrarily large objects, so
        inspecting those keeps the kernel's namespace summary.

        Parameters
        ----------
        shellwidget : object
            The console whose kernel holds the values.
        variables : list of dict
            Variable summaries built from the namespace view.

        Returns
        -------
        tuple of (list of dict, str)
            The summaries, with eligible ones re-summarized from their live
            values, and a note naming how many were skipped for time or for
            the byte budget.
        """
        # Work on a copy, with one time deadline and one byte budget shared
        # by every variable.
        enriched = list(variables)
        deadline = time.monotonic() + MAX_RUNTIME_LIVE_VALUE_BUDGET
        remaining_bytes = MAX_RUNTIME_LIVE_VALUE_BYTES
        skipped = 0
        over_bytes = 0
        for index, variable in enumerate(variables):
            # Only small numeric arrays are fetched; the rest keep their
            # namespace summary.
            size = self._live_value_bytes(variable)
            if size is None:
                continue
            # An eligible array that no longer fits the shared byte budget
            # is skipped and counted for the note.
            if size > remaining_bytes:
                over_bytes += 1
                continue
            # Less than one whole second left: skip (the kernel timer takes
            # whole seconds) and count it for the note.
            remaining_time = int(deadline - time.monotonic())
            if remaining_time < 1:
                skipped += 1
                continue
            # Each fetch gets the shorter of the per-call timeout and the
            # time left.
            try:
                kernel_client = shellwidget.call_kernel(
                    blocking=True,
                    timeout=min(MAX_RUNTIME_REQUEST_TIMEOUT, remaining_time),
                )
            except Exception as error:
                logger.debug(
                    "Runtime inspect could not open a kernel client: %s", error
                )
                skipped += 1
                continue
            remaining_bytes -= size
            enriched[index] = self._with_live_value(kernel_client, variable)
        # Tell the model when some values were left out, and why.
        reasons = []
        if skipped:
            reasons.append(
                f"live values omitted for {skipped} variable(s) to stay within "
                f"the {MAX_RUNTIME_LIVE_VALUE_BUDGET:g}s inspection budget"
            )
        if over_bytes:
            reasons.append(
                f"live values omitted for {over_bytes} variable(s) to stay "
                f"within the {MAX_RUNTIME_LIVE_VALUE_BYTES}-byte transfer budget"
            )
        return enriched, "; ".join(reasons)

    @staticmethod
    def _live_value_bytes(variable):
        """Prove a numeric ndarray's transfer size from namespace metadata.

        The size is computed from the shape and dtype the namespace view
        reports, before anything is fetched, so a large array is never
        transferred by mistake.

        Parameters
        ----------
        variable : dict
            One variable summary.

        Returns
        -------
        int or None
            The array size in bytes when it is a numeric ndarray of at most
            ``MAX_RUNTIME_LIVE_VALUE_BYTES``; ``None`` otherwise.
        """
        # Only plain numpy arrays qualify.
        if variable.get("kind") != "array" or variable.get("type") != "ndarray":
            return None
        # The shape must be a short string, so parsing it stays cheap.
        shape = variable.get("shape", "")
        if not isinstance(shape, str) or len(shape) > 100:
            return None
        try:
            import numpy as np

            # Parse the shape as a Python literal (never evaluated as code)
            # and require a tuple of at most 8 dimensions and a numeric
            # dtype (bool, signed, unsigned, float or complex).
            dimensions = ast.literal_eval(shape)
            dtype = np.dtype(variable.get("dtype") or "object")
            if (
                not isinstance(dimensions, tuple)
                or len(dimensions) > 8
                or dtype.kind not in "biufc"
            ):
                return None
            # Multiply the dimensions, stopping early once the element count
            # alone exceeds the budget.
            count = 1
            for dimension in dimensions:
                if type(dimension) is not int or dimension < 0:
                    return None
                count *= dimension
                if count > MAX_RUNTIME_LIVE_VALUE_BYTES:
                    return None
            size = count * dtype.itemsize
            return size if size <= MAX_RUNTIME_LIVE_VALUE_BYTES else None
        # An unparsable shape or unknown dtype cannot be proved small.
        except (TypeError, ValueError, SyntaxError, OverflowError):
            return None

    @staticmethod
    def _with_live_value(kernel_client, variable):
        """Return ``variable`` re-summarized from its live value in the kernel.

        Parameters
        ----------
        kernel_client : object
            An open blocking kernel client.
        variable : dict
            The namespace summary of the variable.

        Returns
        -------
        dict
            A new summary updated from the live value, or ``variable``
            unchanged when the fetch or the summary fails.
        """
        # Fetch the value itself; on failure keep the namespace summary.
        try:
            value = kernel_client.get_value(variable["name"], encoded=False)
        except Exception as error:
            logger.debug(
                "Runtime inspect failed to fetch live value for %s: %s",
                variable.get("name"),
                error,
            )
            return variable

        # Summarize the live value and lay it over the namespace summary.
        live_summary = summarize_runtime_value(
            value,
            kind=variable.get("kind"),
            fallback_type=variable.get("type", ""),
        )
        if live_summary:
            updated = dict(variable)
            updated.update(live_summary)
            # The comm serializer can convert ndarrays to plain lists;
            # inferring their dtype would discard precision (e.g. float32).
            if variable.get("dtype"):
                updated["dtype"] = variable["dtype"]
            return updated
        return variable

    def _build_shell_records(self):
        """Return normalized records for tracked Spyder IPython consoles.

        Returns
        -------
        list of dict
            One record per console: first the consoles Spyder lists, in its
            tab order, then tracked consoles it no longer lists.
        """
        records = []
        seen = set()
        clients = self._safe_get_clients()

        # Consoles Spyder lists, labelled with their tab names (numbered
        # when a name is missing).
        for index, client in enumerate(clients[:MAX_RUNTIME_SHELLS], start=1):
            shellwidget = self._client_shellwidget(client)
            if shellwidget is None:
                continue
            shell_id = self._shell_id(shellwidget)
            snapshot = self._get_or_create_snapshot(shellwidget)
            label = self._label_for_client(client, fallback_index=index)
            snapshot["shell_label"] = label
            records.append(self._build_shell_record(snapshot, label))
            seen.add(shell_id)

        # Tracked consoles Spyder did not list keep their last label, or get
        # the next number.
        for shell_id in list(self._tracked_shell_ids):
            if shell_id in seen:
                continue
            snapshot = self._snapshots.get(shell_id)
            if not snapshot:
                continue
            label = snapshot.get("shell_label") or f"Console {len(records) + 1}"
            snapshot["shell_label"] = label
            records.append(self._build_shell_record(snapshot, label))

        return records

    def _build_shell_record(self, snapshot, label):
        """Return one serialized shell-target record.

        Parameters
        ----------
        snapshot : dict
            The console's snapshot.
        label : str
            The label to show for it.

        Returns
        -------
        dict
            Plain data only (no widget), with ``is_active`` and
            ``is_target`` flags.
        """
        shell_id = snapshot.get("shell_id", "")
        return {
            "shell_id": shell_id,
            "label": label,
            "status": snapshot.get("status", "unavailable"),
            "status_detail": snapshot.get("status_detail", ""),
            "working_directory": snapshot.get("working_directory", ""),
            "last_refreshed_at": snapshot.get("last_refreshed_at", ""),
            "has_error": bool(snapshot.get("latest_error")),
            "is_active": shell_id == (self._current_shell_id or ""),
            "is_target": shell_id == self._effective_target_shell_id(),
        }

    def _safe_get_clients(self):
        """Return IPython console clients when the plugin is available.

        Returns
        -------
        list
            The console clients; empty when unbound or when the plugin
            cannot answer.
        """
        if self._ipython_console_plugin is None:
            return []
        try:
            return list(self._ipython_console_plugin.get_clients() or [])
        except Exception:
            return []

    @staticmethod
    def _client_shellwidget(client):
        """Return the shellwidget for one IPython console client.

        Parameters
        ----------
        client : object
            A console client.

        Returns
        -------
        object or None
            Its shellwidget; the attribute name differs between Spyder
            versions, so both names are tried.
        """
        for attribute in ("shellwidget", "_shellwidget"):
            try:
                shellwidget = getattr(client, attribute, None)
            except Exception:
                shellwidget = None
            if shellwidget is not None:
                return shellwidget
        return None

    @staticmethod
    def _label_for_client(client, fallback_index=1):
        """Return a user-facing label for one IPython console client.

        Parameters
        ----------
        client : object
            A console client.
        fallback_index : int
            The number used in ``Console N`` when the client has no name.

        Returns
        -------
        str
            The client's tab name, or ``Console N``.
        """
        try:
            label = client.get_name()
        except Exception:
            label = ""
        label = str(label or "").strip()
        return label or f"Console {fallback_index}"

    def _label_for_shell_id(self, shell_id):
        """Return the best known label for one shell id.

        Parameters
        ----------
        shell_id : str or None
            The shell id.

        Returns
        -------
        str
            The label from the current shell list, else the label stored in
            the snapshot, else "".
        """
        if not shell_id:
            return ""
        # The current shell list has the freshest tab names.
        for record in self._build_shell_records():
            if record.get("shell_id") == shell_id:
                return record.get("label", "")
        # A console no longer listed keeps its last known label.
        snapshot = self._snapshots.get(shell_id, {})
        return snapshot.get("shell_label", "")

    def _log_request_result(self, result):
        """Log one runtime request result with shell-target metadata.

        Parameters
        ----------
        result : dict
            The tool result to log.
        """
        logger.info(
            "Runtime request completed: tool=%s ok=%s source=%s shell=%s active=%s target=%s error=%s",
            result.get("tool", ""),
            result.get("ok", False),
            result.get("source", ""),
            result.get("shell_label", "") or result.get("shell_id", "<none>"),
            result.get("active_shell_label", "")
            or result.get("active_shell_id", "<none>"),
            result.get("target_shell_label", "")
            or result.get("target_shell_id", "<none>"),
            result.get("error", ""),
        )


def summarize_console_text(console_text):
    """Split visible console text into recent output and latest error.

    Parameters
    ----------
    console_text : str or None
        The plain text shown in the console widget.

    Returns
    -------
    dict
        ``console_output`` (the recent lines without the error block) and
        ``latest_error`` (the last traceback), each clipped to its budget.
    """
    # Remove colour codes and unify line endings before parsing.
    normalized = _normalize_console_text(console_text)
    if not normalized:
        return {"console_output": "", "latest_error": ""}

    # Find the last error block and keep its tail within the error budget.
    lines = normalized.split("\n")
    error_lines = _extract_latest_error_lines(lines)
    latest_error = _clip_tail_text("\n".join(error_lines), MAX_RUNTIME_ERROR_CHARS)

    # The recent output is the last lines minus the error block, so the
    # traceback is not sent twice.
    recent_lines = lines[-MAX_RUNTIME_CONSOLE_LINES:]
    if error_lines:
        recent_lines = _remove_contiguous_subsequence(recent_lines, error_lines)
    recent_text = _clip_tail_text(
        _strip_surrounding_blank_lines(recent_lines),
        MAX_RUNTIME_CONSOLE_CHARS,
    )

    return {
        "console_output": recent_text,
        "latest_error": latest_error,
    }


def _preview_runtime_code(code):
    """Return one bounded preview of submitted runtime code.

    Parameters
    ----------
    code : str or None
        The submitted code.

    Returns
    -------
    str
        The code on one line (whitespace collapsed), cut to
        ``MAX_RUNTIME_EXECUTE_PREVIEW_CHARS`` with an ellipsis.
    """
    normalized = " ".join(str(code or "").split())
    if len(normalized) <= MAX_RUNTIME_EXECUTE_PREVIEW_CHARS:
        return normalized
    return normalized[:MAX_RUNTIME_EXECUTE_PREVIEW_CHARS].rstrip() + "..."


def build_runtime_variable_summaries(namespace_view, var_properties):
    """Build structured summaries from Spyder namespace-view state.

    Parameters
    ----------
    namespace_view : dict or None
        The kernel's namespace view: variable name to display info.
    var_properties : dict or None
        The kernel's variable properties: variable name to type flags and
        shapes.

    Returns
    -------
    list of dict
        One summary for each of the first ``MAX_RUNTIME_VARIABLES``
        variables, in namespace order.
    """
    if not namespace_view:
        return []

    # Pair each variable's display info with its properties (empty when
    # the kernel sent none).
    summaries = []
    for name, info in islice(namespace_view.items(), MAX_RUNTIME_VARIABLES):
        properties = var_properties.get(name, {}) if var_properties else {}
        summaries.append(_build_variable_summary(name, info, properties))
    return summaries


def format_runtime_variable(variable):
    """Render one structured variable summary into a compact prompt line.

    Parameters
    ----------
    variable : dict
        One variable summary.

    Returns
    -------
    str
        ``name [kind]; type=...; ...`` with only the fields that have values.
    """
    # Read every field once; missing fields are empty.
    name = variable.get("name", "?")
    kind = variable.get("kind", "object")
    type_name = variable.get("type", "")
    shape = variable.get("shape", "")
    dtype = variable.get("dtype", "")
    length = variable.get("length", "")
    size = variable.get("size", "")
    columns = variable.get("columns", "")
    dtypes = variable.get("dtypes", "")
    value_range = variable.get("range", "")
    channels = variable.get("channels", "")
    preview = variable.get("preview", "")

    parts = [f"{name} [{kind}]"]
    if type_name:
        parts.append(f"type={type_name}")
    # One size field only: the shape when known, else the length, else the
    # size.
    if shape:
        parts.append(f"shape={shape}")
    elif length not in ("", None):
        parts.append(f"len={length}")
    elif size not in ("", None):
        parts.append(f"size={size}")
    # Then the type details and statistics that are present.
    if dtype:
        parts.append(f"dtype={dtype}")
    if columns:
        parts.append(f"columns={columns}")
    if dtypes:
        parts.append(f"dtypes={dtypes}")
    if channels:
        parts.append(f"channels={channels}")
    if value_range:
        parts.append(f"range={value_range}")
    # A scalar's preview is its whole value; anything else is a preview.
    if preview:
        label = "value" if kind == "scalar" else "preview"
        parts.append(f"{label}={preview}")
    return "; ".join(parts)


def format_runtime_shell(shell_record):
    """Render one console-target record into a compact prompt line.

    Parameters
    ----------
    shell_record : dict
        One record from the shell list.

    Returns
    -------
    str
        ``label; id=...; status=...; cwd=...; flags=...`` with only the
        fields that have values.
    """
    label = shell_record.get("label", "Console")
    shell_id = shell_record.get("shell_id", "")
    status = shell_record.get("status", "unavailable")
    cwd = shell_record.get("working_directory", "")

    # Collect the yes/no markers into one comma-separated field.
    flags = []
    if shell_record.get("is_active"):
        flags.append("active")
    if shell_record.get("is_target"):
        flags.append("target")
    if shell_record.get("has_error"):
        flags.append("error")

    # The status is always shown; the other fields only when present.
    parts = [label]
    if shell_id:
        parts.append(f"id={shell_id}")
    parts.append(f"status={status}")
    if cwd:
        parts.append(f"cwd={cwd}")
    if flags:
        parts.append(f"flags={','.join(flags)}")
    return "; ".join(parts)


def summarize_traceback_text(latest_error):
    """Return a compact structured summary of one traceback block.

    Parameters
    ----------
    latest_error : str or None
        The traceback text.

    Returns
    -------
    dict
        ``exception_type``, ``exception_message``, ``frame_count`` and the
        last three ``frames`` (file, line, function, code); empty when there
        is no text.
    """
    text = (latest_error or "").strip()
    if not text:
        return {}

    # Collect every frame, then find the exception at the bottom.
    lines = text.splitlines()
    frames = _extract_traceback_frames(lines)
    exception_type, exception_message = _extract_traceback_exception(lines)

    # Only the last three frames are kept: they are nearest the error.
    return {
        "exception_type": exception_type,
        "exception_message": exception_message,
        "frame_count": len(frames),
        "frames": frames[-3:],
    }


def _extract_traceback_frames(lines):
    """Return every frame of a traceback, with the code line under it.

    Parameters
    ----------
    lines : list of str
        The traceback lines.

    Returns
    -------
    list of dict
        One ``file``/``line``/``function``/``code`` record per frame, from
        files and from IPython input cells, top to bottom.
    """
    frames = []
    for index, line in enumerate(lines):
        stripped = line.strip()
        file_match = TRACEBACK_FILE_FRAME_RE.match(stripped)
        if file_match:
            frames.append(
                {
                    "file": file_match.group(1),
                    "line": int(file_match.group(2)),
                    "function": file_match.group(3),
                    "code": _extract_traceback_code_line(lines, index),
                }
            )
            continue

        # An input cell has no file path, so it is named after the cell.
        cell_match = TRACEBACK_CELL_FRAME_RE.match(stripped)
        if cell_match:
            cell_number = cell_match.group(1)
            function = cell_match.group(3) or f"In[{cell_number}]"
            frames.append(
                {
                    "file": f"Cell In[{cell_number}]",
                    "line": int(cell_match.group(2)),
                    "function": function,
                    "code": _extract_traceback_code_line(lines, index),
                }
            )
    return frames


def _extract_traceback_exception(lines):
    """Return the exception type and message at the end of a traceback.

    Parameters
    ----------
    lines : list of str
        The traceback lines.

    Returns
    -------
    tuple of (str, str)
        The type and message; both "" when no line looks like an error.
    """
    # The exception is the last non-frame line that looks like an error,
    # searched from the bottom up.
    exception_type = ""
    exception_message = ""
    for line in reversed(lines):
        stripped = line.strip()
        if (
            not stripped
            or TRACEBACK_FILE_FRAME_RE.match(stripped)
            or TRACEBACK_CELL_FRAME_RE.match(stripped)
        ):
            continue
        # "SomeError: message" gives both type and message.
        if ":" in stripped:
            maybe_type, maybe_message = stripped.split(":", 1)
            maybe_type = maybe_type.strip()
            if ERROR_LINE_RE.match(maybe_type):
                exception_type = maybe_type
                exception_message = maybe_message.strip()
                break
        # A bare exception name has no message.
        if ERROR_LINE_RE.match(stripped):
            exception_type = stripped
            break
    return exception_type, exception_message


def summarize_runtime_value(value, kind="", fallback_type=""):
    """Return richer runtime-variable details from one live kernel value.

    Parameters
    ----------
    value : object
        The live value fetched from the kernel.
    kind : str
        The kind from the namespace summary (``array``, ``image``, ...).
    fallback_type : str
        The type name from the namespace summary, preferred over the live
        value's own type name.

    Returns
    -------
    dict
        Summary fields to lay over the namespace summary (kind, type,
        shape, length, dtype, preview, range, channels, as they apply).
    """
    # pandas objects first, recognised by name so pandas is not imported.
    if _is_pandas_dataframe(value):
        return _summarize_dataframe_value(value, fallback_type)

    if _is_pandas_series(value):
        return _summarize_series_value(value, fallback_type)

    # Anything with shape, dtype and size (numpy arrays and look-alikes).
    if _is_array_like(value):
        return _summarize_array_value(value, kind, fallback_type)

    # An array that the kernel sent back as nested lists.
    if kind in {"array", "image"}:
        sequence_summary = _summarize_sequence_array(
            value,
            kind=kind,
            fallback_type=fallback_type,
        )
        if sequence_summary:
            return sequence_summary

    # Plain containers: their length and the first few items.
    if isinstance(value, dict):
        return {
            "kind": "dict",
            "type": fallback_type or type(value).__name__,
            "length": len(value),
            "preview": _clip_preview(repr(dict(islice(value.items(), 5)))),
        }

    if isinstance(value, (list, tuple, set)):
        return {
            "kind": kind or type(value).__name__,
            "type": fallback_type or type(value).__name__,
            "length": len(value),
            "preview": _summarize_live_value(value),
        }

    # Anything else: its type and a clipped repr.
    return {
        "type": fallback_type or type(value).__name__,
        "preview": _summarize_live_value(value),
    }


def _summarize_dataframe_value(value, fallback_type):
    """Summarize a live pandas DataFrame.

    Parameters
    ----------
    value : pandas.DataFrame
        The live frame.
    fallback_type : str
        The namespace type name, preferred over the class name.

    Returns
    -------
    dict
        Shape, row count, the first 6 column names, the first 4 column
        dtypes and the first 3 rows as records.
    """
    # Size: the shape and the row count.
    shape = getattr(value, "shape", ())
    # Only a few columns and dtypes, so a wide frame stays short.
    columns = list(getattr(value, "columns", [])[:6])
    dtypes_items = list(islice(getattr(value, "dtypes", []).items(), 4))
    return {
        "kind": "dataframe",
        "type": fallback_type or type(value).__name__,
        "shape": str(tuple(shape)) if shape else "",
        "length": getattr(value, "shape", [None])[0] if shape else "",
        "columns": _clip_preview(", ".join(str(column) for column in columns)),
        "dtypes": _clip_preview(
            ", ".join(f"{name}:{dtype}" for name, dtype in dtypes_items)
        ),
        "preview": _clip_preview(repr(value.head(3).to_dict(orient="records"))),
    }


def _summarize_series_value(value, fallback_type):
    """Summarize a live pandas Series.

    Parameters
    ----------
    value : pandas.Series
        The live series.
    fallback_type : str
        The namespace type name, preferred over the class name.

    Returns
    -------
    dict
        Shape, length, dtype and the first 5 values.
    """
    shape = getattr(value, "shape", ())
    dtype = getattr(value, "dtype", "")
    return {
        "kind": "series",
        "type": fallback_type or type(value).__name__,
        "shape": str(tuple(shape)) if shape else "",
        "length": len(value),
        "dtype": str(dtype) if dtype else "",
        "preview": _clip_preview(repr(value.head(5).tolist())),
    }


def _summarize_array_value(value, kind, fallback_type):
    """Summarize a live array (anything with shape, dtype and size).

    Parameters
    ----------
    value : object
        The live array.
    kind : str
        ``image`` keeps the image kind; anything else is ``array``.
    fallback_type : str
        The namespace type name, preferred over the class name.

    Returns
    -------
    dict
        Shape, dtype, the first values, the min..max range and, for a
        3-D array that looks like an image, its channel count.
    """
    array_kind = "image" if kind == "image" else "array"
    shape = getattr(value, "shape", ())
    dtype = getattr(value, "dtype", "")
    summary = {
        "kind": array_kind,
        "type": fallback_type or type(value).__name__,
        "shape": str(tuple(shape)) if shape else "",
        "dtype": str(dtype) if dtype else "",
        "preview": _clip_preview(repr(_array_preview(value))),
        "range": _array_range(value),
    }
    # The channel count is added only when the shape suggests one.
    channels = _array_channels(shape)
    if channels:
        summary["channels"] = channels
    return summary


def _build_runtime_status_block(runtime_context):
    """Build the ``[Runtime Context]`` status section of the prompt.

    Parameters
    ----------
    runtime_context : dict
        A public runtime context.

    Returns
    -------
    str
        The section text, or "" when the console is ready and there is no
        runtime content (then the status says nothing new).
    """
    # A ready console with nothing to show needs no status section.
    has_runtime_content = any(
        (
            runtime_context.get("latest_error"),
            runtime_context.get("console_output"),
            runtime_context.get("variables"),
        )
    )
    if not has_runtime_content and runtime_context.get("status") == "ready":
        return ""

    # The status line, then each optional detail that has a value.
    lines = [f"status: {runtime_context.get('status', 'unavailable')}"]
    working_directory = runtime_context.get("working_directory")
    if working_directory:
        lines.append(f"cwd: {working_directory}")
    last_refreshed = runtime_context.get("last_refreshed_at")
    if last_refreshed:
        lines.append(f"last refreshed: {last_refreshed}")
    detail = runtime_context.get("status_detail")
    if detail:
        lines.append(f"note: {detail}")
    collection_error = runtime_context.get("collection_error")
    if collection_error:
        lines.append(f"collection issue: {collection_error}")

    return (
        "[Runtime Context]\n"
        "--- runtime status ---\n" + "\n".join(lines) + "\n--- end runtime status ---"
    )


def _build_runtime_error_block(runtime_context):
    """Build the latest-error section of the prompt.

    Parameters
    ----------
    runtime_context : dict
        A public runtime context.

    Returns
    -------
    str
        The traceback between markers, or "" when there is none.
    """
    latest_error = runtime_context.get("latest_error", "")
    if not latest_error:
        return ""
    return (
        "[IPython Console — latest error]\n"
        "--- latest error ---\n"
        f"{latest_error}\n"
        "--- end latest error ---"
    )


def _build_runtime_variables_block(runtime_context):
    """Build the namespace-variables section of the prompt.

    Parameters
    ----------
    runtime_context : dict
        A public runtime context.

    Returns
    -------
    str
        One line per variable within ``MAX_RUNTIME_VARIABLES_CHARS``, or ""
        when there are no variables.
    """
    variables = runtime_context.get("variables", [])
    if not variables:
        return ""

    # Add variable lines until the next one would pass the character
    # budget, then mark the rest as omitted; the +1 counts the newline.
    rendered = []
    used_chars = 0
    for variable in variables:
        line = format_runtime_variable(variable)
        if used_chars + len(line) > MAX_RUNTIME_VARIABLES_CHARS:
            rendered.append("... (remaining variables omitted)")
            break
        rendered.append(line)
        used_chars += len(line) + 1

    return (
        "[Namespace Variables]\n"
        "--- variables ---\n" + "\n".join(rendered) + "\n--- end variables ---"
    )


def _build_runtime_console_block(runtime_context):
    """Build the recent-console-output section of the prompt.

    Parameters
    ----------
    runtime_context : dict
        A public runtime context.

    Returns
    -------
    str
        The output between markers, or "" when there is none.
    """
    console_output = runtime_context.get("console_output", "")
    if not console_output:
        return ""
    return (
        "[IPython Console — recent output]\n"
        "--- console output ---\n"
        f"{console_output}\n"
        "--- end console output ---"
    )


def _lookup_variables(names, namespace_view, var_properties):
    """Split requested names into found summaries and missing names.

    Parameters
    ----------
    names : list of str
        The requested names; only the first ``MAX_RUNTIME_REQUEST_NAMES``
        are looked up.
    namespace_view : dict
        The kernel's namespace view.
    var_properties : dict
        The kernel's variable properties.

    Returns
    -------
    tuple of (list of dict, list of str)
        The summaries of the names present, and the names absent, each in
        request order.
    """
    found = []
    missing = []
    for name in names[:MAX_RUNTIME_REQUEST_NAMES]:
        # A name absent from the namespace view is reported as missing.
        info = namespace_view.get(name)
        if info is None:
            missing.append(name)
            continue

        found.append(
            _build_variable_summary(
                name,
                info,
                var_properties.get(name, {}),
            )
        )
    return found, missing


def _inspect_failure_message(missing, query_error):
    """Return why an inspection found no variables.

    Parameters
    ----------
    missing : list of str
        The names that were not in the namespace.
    query_error : str
        The kernel query error, if any.

    Returns
    -------
    str
        The missing names first, then the query error, then a generic
        message.
    """
    if missing:
        return f"Variables not found: {', '.join(missing)}"
    if query_error:
        return query_error
    return "No matching variables were found."


def _store_live_namespace(snapshot, namespace_view, var_properties):
    """Write freshly queried namespace state into a console snapshot.

    Parameters
    ----------
    snapshot : dict
        The console's snapshot, updated in place.
    namespace_view : dict
        The live namespace view.
    var_properties : dict
        The variable properties paired with it.
    """
    # Keep the raw state for later inspections and rebuild the summaries.
    snapshot["_namespace_view"] = namespace_view
    snapshot["_var_properties"] = var_properties
    snapshot["variables"] = build_runtime_variable_summaries(
        namespace_view,
        var_properties,
    )
    # Live data is fresh by definition; an errored console keeps its status.
    snapshot["last_refreshed_at"] = _timestamp_now()
    snapshot["stale"] = False
    if snapshot["status"] != "errored":
        snapshot["status"] = "ready"
        snapshot["status_detail"] = ""


def _build_variable_summary(name, info, properties):
    """Build one variable summary from the kernel's namespace data.

    Parameters
    ----------
    name : str
        The variable name.
    info : dict
        Its namespace-view entry (``view``, ``type``, ``python_type``,
        ``numpy_type``, ``size``).
    properties : dict
        Its variable properties (type flags, ``len``, array shape and ndim).

    Returns
    -------
    dict
        The summary with every field present (empty when unknown).
    """
    # The display text, the kind and the type name.
    preview = _clip_preview(info.get("view", ""))
    kind = _infer_variable_kind(info, properties)
    type_name = info.get("type") or info.get("python_type") or "object"
    dtype = _normalize_dtype(info.get("numpy_type"))
    # Spyder reports "Array"/"Scalar" as numpy_type, puts the actual dtype
    # in the human-readable type, and converts tuple shapes to JSON lists.
    if dtype in {"Array", "Scalar"}:
        dtype = (
            type_name.removeprefix("Array of ")
            if type_name.startswith("Array of ")
            else ""
        )
    if info.get("python_type") == "NDArray":
        type_name = "ndarray"
    # The shape comes from the properties; for array-like kinds the
    # namespace size is the shape when it is a sequence.
    shape = properties.get("array_shape")
    if shape is None and kind in {"array", "dataframe", "series"}:
        shape = (
            info.get("size") if isinstance(info.get("size"), (list, tuple)) else None
        )
    if isinstance(shape, list):
        shape = tuple(shape)
    variable = {
        "name": name,
        "kind": kind,
        "type": type_name,
        "size": _stringify_metric(info.get("size")),
        "length": properties.get("len"),
        "shape": _stringify_metric(shape),
        "ndim": properties.get("array_ndim"),
        "dtype": dtype,
        "preview": preview,
        "columns": "",
        "dtypes": "",
        "range": "",
        "channels": "",
    }

    # A frame's view lists its columns: move them to the columns field.
    if variable["kind"] == "dataframe" and preview.startswith("Column names: "):
        variable["columns"] = _clip_preview(preview.split(": ", 1)[1])
        variable["preview"] = ""

    return variable


def _infer_variable_kind(info, properties):
    """Classify a variable as dataframe, series, image, array, ... or object.

    Parameters
    ----------
    info : dict
        Its namespace-view entry.
    properties : dict
        Its variable properties.

    Returns
    -------
    str
        The kind used to choose how the variable is summarized.
    """
    # The kernel's explicit type flags are the most reliable.
    if properties.get("is_data_frame"):
        return "dataframe"
    if properties.get("is_series"):
        return "series"
    if properties.get("is_image"):
        return "image"
    if properties.get("is_array"):
        return "array"
    if properties.get("is_dict"):
        return "dict"
    if properties.get("is_list"):
        return "list"
    if properties.get("is_set"):
        return "set"

    # Without flags, fall back to the Python type name.
    python_type = info.get("python_type", "")
    if python_type in {"NDArray", "MaskedArray", "Matrix", "ndarray"}:
        return "array"
    if python_type == "DataFrame":
        return "dataframe"
    if python_type == "Series":
        return "series"
    if python_type == "tuple":
        return "tuple"
    if python_type in SCALAR_PYTHON_TYPES:
        return "scalar"
    return "object"


def _normalize_console_text(text):
    """Remove terminal escape codes and unify line endings.

    Parameters
    ----------
    text : str or None
        Raw console text.

    Returns
    -------
    str
        The text with ``\\n`` line endings and no trailing whitespace.
    """
    text = ANSI_ESCAPE_RE.sub("", text or "")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return text.rstrip()


def _extract_latest_error_lines(lines):
    """Return the lines of the last error block in the console.

    Parameters
    ----------
    lines : list of str
        Normalized console lines.

    Returns
    -------
    list of str
        The block from its first error line up to the next prompt; empty
        when there is no error.
    """
    if not lines:
        return []

    # Prefer the last full traceback: it runs from its header to the next
    # prompt.
    for index in range(len(lines) - 1, -1, -1):
        if TRACEBACK_START_RE.match(lines[index]):
            end = _find_prompt_after(lines, index)
            candidate = _strip_surrounding_blank_lines(lines[index:end])
            return _trim_leading_error_lines(candidate)

    # Otherwise take the last error line with the output between the
    # prompts around it (IPython's verbose tracebacks have no header line).
    for index in range(len(lines) - 1, -1, -1):
        if ERROR_LINE_RE.match(lines[index].strip()):
            start = _find_prompt_before(lines, index) + 1
            end = _find_prompt_after(lines, index)
            candidate = _strip_surrounding_blank_lines(lines[start:end])
            return _trim_leading_error_lines(candidate)

    return []


def _find_prompt_before(lines, index):
    """Return the index of the nearest prompt line above ``index``.

    Parameters
    ----------
    lines : list of str
        Console lines.
    index : int
        The line to search up from.

    Returns
    -------
    int
        The prompt's index, or -1 when there is none.
    """
    for current in range(index - 1, -1, -1):
        if PROMPT_LINE_RE.match(lines[current]):
            return current
    return -1


def _find_prompt_after(lines, index):
    """Return the index of the nearest prompt line below ``index``.

    Parameters
    ----------
    lines : list of str
        Console lines.
    index : int
        The line to search down from.

    Returns
    -------
    int
        The prompt's index, or ``len(lines)`` when there is none.
    """
    for current in range(index + 1, len(lines)):
        if PROMPT_LINE_RE.match(lines[current]):
            return current
    return len(lines)


def _remove_contiguous_subsequence(lines, subsequence):
    """Remove the last occurrence of a run of lines from a list.

    Parameters
    ----------
    lines : list of str
        The lines to search.
    subsequence : list of str
        The run of lines to remove.

    Returns
    -------
    list of str
        A new list without the run and without blank edges; unchanged when
        the run does not occur.
    """
    if not subsequence or len(subsequence) > len(lines):
        return list(lines)

    # Search from the end, because the latest error is the one removed.
    for start in range(len(lines) - len(subsequence), -1, -1):
        if lines[start : start + len(subsequence)] == subsequence:
            remaining = lines[:start] + lines[start + len(subsequence) :]
            return _strip_surrounding_blank_lines(remaining)
    return list(lines)


def _trim_leading_error_lines(lines):
    """Drop the output lines that come before an error block's first line.

    Parameters
    ----------
    lines : list of str
        A candidate error block.

    Returns
    -------
    list of str
        The block from its first header, divider or error line on, without
        blank edges; the whole block when no such line exists.
    """
    for index, line in enumerate(lines):
        if (
            TRACEBACK_START_RE.match(line)
            or ERROR_DIVIDER_RE.match(line)
            or TRACEBACK_TITLE_RE.match(line)
            or ERROR_LINE_RE.match(line)
        ):
            return _strip_surrounding_blank_lines(lines[index:])
    return _strip_surrounding_blank_lines(lines)


def _strip_surrounding_blank_lines(lines):
    """Remove blank lines from the start and end of a block.

    Parameters
    ----------
    lines : list of str or str
        The block; a string is split into lines first.

    Returns
    -------
    list of str
        The lines between the first and last non-blank line.
    """
    if isinstance(lines, str):
        lines = lines.split("\n")

    # Move the start forward and the end back past blank lines.
    start = 0
    end = len(lines)
    while start < end and not str(lines[start]).strip():
        start += 1
    while end > start and not str(lines[end - 1]).strip():
        end -= 1
    return list(lines[start:end])


def _clip_tail_text(text_or_lines, max_chars):
    """Keep the end of a text within a character budget.

    The end is kept because the newest console output and the error line
    of a traceback are at the bottom.

    Parameters
    ----------
    text_or_lines : str or list of str or None
        The text, or its lines.
    max_chars : int
        The budget.

    Returns
    -------
    str
        The stripped text, prefixed with a truncation marker when cut.
    """
    if isinstance(text_or_lines, list):
        text = "\n".join(text_or_lines).strip()
    else:
        text = (text_or_lines or "").strip()

    if len(text) <= max_chars:
        return text
    return "... (truncated)\n" + text[-max_chars:]


def _clip_runtime_section(section, max_chars):
    """Cut a prompt section to a character budget, keeping its start.

    Parameters
    ----------
    section : str
        The section text.
    max_chars : int
        The budget.

    Returns
    -------
    str
        The section, ending with a truncation marker when cut.
    """
    if len(section) <= max_chars:
        return section
    clipped = section[:max_chars].rstrip()
    if not clipped.endswith("... (truncated)"):
        clipped += "\n... (truncated)"
    return clipped


def _clip_preview(preview):
    """Collapse a value preview to one line of at most the preview budget.

    Parameters
    ----------
    preview : object
        The preview; converted with ``str``.

    Returns
    -------
    str
        One line, cut to ``MAX_RUNTIME_PREVIEW_CHARS`` with an ellipsis.
    """
    preview = " ".join(str(preview or "").split())
    if len(preview) <= MAX_RUNTIME_PREVIEW_CHARS:
        return preview
    return preview[:MAX_RUNTIME_PREVIEW_CHARS].rstrip() + "..."


def _extract_traceback_code_line(lines, index):
    """Return the best code line associated with one traceback frame.

    Parameters
    ----------
    lines : list of str
        The traceback lines.
    index : int
        The index of the frame line.

    Returns
    -------
    str
        The first code line within the next three lines, cleaned; "" when
        another frame or the error line comes first.
    """
    # Look at most three lines down, skipping blank lines.
    for next_index in range(index + 1, min(index + 4, len(lines))):
        stripped = lines[next_index].strip()
        if not stripped:
            continue
        # Reaching another frame or the error means this frame shows no code.
        if (
            TRACEBACK_FILE_FRAME_RE.match(stripped)
            or TRACEBACK_CELL_FRAME_RE.match(stripped)
            or TRACEBACK_START_RE.match(stripped)
            or ERROR_LINE_RE.match(stripped)
        ):
            break
        return _clean_traceback_code_line(stripped)
    return ""


def _clean_traceback_code_line(line):
    """Normalize one traceback code line for prompt use.

    Parameters
    ----------
    line : str
        A code line from an IPython traceback, which may start with an
        arrow (``---->``) and a line number.

    Returns
    -------
    str
        The code without the arrow and the line number.
    """
    # Remove the arrow; a line number follows the arrow, or is separated
    # from the code by two or more spaces, and is removed too.
    had_arrow = bool(re.match(r"^\s*-+>\s*", line))
    cleaned = re.sub(r"^\s*-+>\s*", "", line.strip())
    if had_arrow or re.match(r"^\d+\s{2,}", cleaned):
        cleaned = re.sub(r"^\d+\s+", "", cleaned)
    return cleaned.strip()


def _summarize_live_value(value):
    """Return a short one-line preview of a live value.

    Parameters
    ----------
    value : object
        The value.

    Returns
    -------
    str
        A clipped repr; containers show their first 5 items and ``...``
        when there are more.
    """
    # Strings and bytes: their repr.
    if isinstance(value, str):
        return _clip_preview(repr(value))
    if isinstance(value, bytes):
        return _clip_preview(repr(value))
    # Dicts: the first 5 key/value pairs.
    if isinstance(value, dict):
        items = list(islice(value.items(), 5))
        preview = "{" + ", ".join(f"{repr(key)}: {repr(item)}" for key, item in items)
        if len(value) > len(items):
            preview += ", ..."
        preview += "}"
        return _clip_preview(preview)
    # Lists and tuples: the first 5 items with matching brackets.
    if isinstance(value, (list, tuple)):
        items = [repr(item) for item in value[:5]]
        preview = ", ".join(items)
        if len(value) > len(items):
            preview += ", ..."
        opening, closing = ("[", "]") if isinstance(value, list) else ("(", ")")
        return _clip_preview(f"{opening}{preview}{closing}")
    # Sets: 5 items in iteration order.
    if isinstance(value, set):
        items = [repr(item) for item in list(value)[:5]]
        preview = ", ".join(items)
        if len(value) > len(items):
            preview += ", ..."
        return _clip_preview("{" + preview + "}")
    return _clip_preview(repr(value))


def _is_pandas_dataframe(value):
    """Return whether a value is a pandas DataFrame, without importing pandas.

    Parameters
    ----------
    value : object
        The value.

    Returns
    -------
    bool
        True when its class is named DataFrame and comes from pandas.
    """
    value_type = type(value)
    return (
        value_type.__name__ == "DataFrame"
        and value_type.__module__.split(".", 1)[0] == "pandas"
    )


def _is_pandas_series(value):
    """Return whether a value is a pandas Series, without importing pandas.

    Parameters
    ----------
    value : object
        The value.

    Returns
    -------
    bool
        True when its class is named Series and comes from pandas.
    """
    value_type = type(value)
    return (
        value_type.__name__ == "Series"
        and value_type.__module__.split(".", 1)[0] == "pandas"
    )


def _is_array_like(value):
    """Return whether a value looks like an array (has shape, dtype, size).

    Parameters
    ----------
    value : object
        The value.

    Returns
    -------
    bool
        True for numpy arrays and objects that behave like them.
    """
    return (
        hasattr(value, "shape") and hasattr(value, "dtype") and hasattr(value, "size")
    )


def _array_preview(value):
    """Return the first 6 elements of an array, flattened.

    Parameters
    ----------
    value : object
        An array-like value.

    Returns
    -------
    list or str
        The elements as a list, or the array's repr when it cannot be
        flattened.
    """
    try:
        flattened = value.ravel()[:6]
        if hasattr(flattened, "tolist"):
            return flattened.tolist()
        return list(flattened)
    except Exception:
        return repr(value)


def _array_range(value):
    """Return an array's ``min..max`` range as text.

    Parameters
    ----------
    value : object
        An array-like value.

    Returns
    -------
    str
        The range, or "" for an empty array or one that cannot be compared.
    """
    try:
        if int(getattr(value, "size", 0) or 0) == 0:
            return ""
        minimum = value.min()
        maximum = value.max()
        return f"{_stringify_scalar(minimum)}..{_stringify_scalar(maximum)}"
    except Exception:
        return ""


def _array_channels(shape):
    """Return the channel count of an image-shaped array.

    Parameters
    ----------
    shape : tuple
        The array shape.

    Returns
    -------
    str
        The last dimension when the shape is 3-D and ends in 1, 3 or 4
        (grey, RGB, RGBA); "" otherwise.
    """
    if not shape or len(shape) != 3:
        return ""
    last_dim = shape[-1]
    if last_dim in {1, 3, 4}:
        return str(last_dim)
    return ""


def _summarize_sequence_array(value, kind, fallback_type):
    """Summarize list-backed array data when Spyder returns decoded containers.

    Parameters
    ----------
    value : object
        The decoded value, usually nested lists.
    kind : str
        ``image`` keeps the image kind; anything else is ``array``.
    fallback_type : str
        The namespace type name.

    Returns
    -------
    dict
        Shape, preview and, when they can be told, dtype, range and
        channels; empty when the value is not a rectangular sequence.
    """
    # Only rectangular nested sequences have a shape.
    shape = _sequence_shape(value)
    if not shape:
        return {}

    # The first 64 values serve for the preview, dtype and range.
    flattened = _flatten_sequence_scalars(value, limit=64)
    if not flattened:
        return {}

    preview = flattened[:6]
    summary = {
        "kind": "image" if kind == "image" else "array",
        "type": fallback_type or type(value).__name__,
        "shape": str(shape),
        "preview": _clip_preview(repr(preview)),
    }

    # Optional fields are added only when they could be determined.
    dtype = _infer_sequence_dtype(flattened, fallback_type)
    if dtype:
        summary["dtype"] = dtype

    value_range = _sequence_range(flattened)
    if value_range:
        summary["range"] = value_range

    channels = _array_channels(shape)
    if channels:
        summary["channels"] = channels

    return summary


def _sequence_shape(value):
    """Return a tuple shape for a rectangular nested sequence.

    Parameters
    ----------
    value : object
        The value to measure.

    Returns
    -------
    tuple
        The shape; ``()`` when the value is not a sequence or is ragged.
    """
    if not isinstance(value, (list, tuple)):
        return ()
    if not value:
        return (0,)

    # Measure each item: nested sequences recursively, scalars as ().
    child_shapes = []
    for item in value:
        if isinstance(item, (list, tuple)):
            child_shape = _sequence_shape(item)
            if not child_shape:
                return ()
            child_shapes.append(child_shape)
        else:
            child_shapes.append(())

    # All items must have the same shape for the whole to be rectangular.
    first_shape = child_shapes[0]
    if any(shape != first_shape for shape in child_shapes[1:]):
        return ()
    return (len(value),) + first_shape


def _flatten_sequence_scalars(value, limit=64):
    """Flatten nested sequences into scalar preview values.

    Parameters
    ----------
    value : object
        A nested sequence.
    limit : int
        The most values to collect.

    Returns
    -------
    list
        Up to ``limit`` scalars in depth-first order.
    """
    flattened = []

    def _visit(item):
        """Append the scalars of ``item`` depth-first until the limit.

        Parameters
        ----------
        item : object
            A sequence (visited item by item) or a scalar (appended).
        """
        # Stop as soon as the limit is reached, at any depth.
        if len(flattened) >= limit:
            return
        if isinstance(item, (list, tuple)):
            for child in item:
                _visit(child)
                if len(flattened) >= limit:
                    return
            return
        flattened.append(item)

    _visit(value)
    return flattened


def _infer_sequence_dtype(values, fallback_type=""):
    """Infer a readable dtype for nested-sequence array summaries.

    Parameters
    ----------
    values : list
        Flattened scalar values.
    fallback_type : str
        The namespace type name, e.g. ``Array of float32``.

    Returns
    -------
    str
        The dtype named in the type name, else one inferred from the
        values, else "".
    """
    # A dtype in the namespace type name is exact, so it wins.
    lowered = str(fallback_type or "").lower()
    if " of " in lowered:
        return fallback_type.split(" of ", 1)[1].strip()
    if "dtype=" in lowered:
        return fallback_type.split("dtype=", 1)[1].strip(" )")

    # Otherwise infer one from the values, most specific type first (bool
    # is checked before int because bool is a subclass of int).
    if not values:
        return ""
    if all(isinstance(item, bool) for item in values):
        return "bool"
    if all(isinstance(item, int) and not isinstance(item, bool) for item in values):
        return "int"
    if all(
        isinstance(item, (int, float)) and not isinstance(item, bool) for item in values
    ):
        return "float"
    if all(isinstance(item, complex) for item in values):
        return "complex"
    if all(isinstance(item, str) for item in values):
        return "str"
    return ""


def _sequence_range(values):
    """Return min/max for numeric flattened sequence values.

    Parameters
    ----------
    values : list
        Flattened scalar values.

    Returns
    -------
    str
        ``min..max`` over the numbers (booleans excluded); "" when there
        are none.
    """
    numeric = [
        item
        for item in values
        if isinstance(item, (int, float)) and not isinstance(item, bool)
    ]
    if not numeric:
        return ""
    return f"{_stringify_scalar(min(numeric))}..{_stringify_scalar(max(numeric))}"


def _stringify_scalar(value):
    """Return a scalar as text, unwrapping numpy scalars first.

    Parameters
    ----------
    value : object
        A Python or numpy scalar.

    Returns
    -------
    str
        The plain Python value as text.
    """
    # numpy scalars print with their type in some versions; ``item()``
    # gives the plain Python value.
    if hasattr(value, "item"):
        try:
            value = value.item()
        except Exception:
            pass
    return str(value)


def _normalize_dtype(dtype):
    """Return a dtype name, or "" for a missing or ``Unknown`` one.

    Parameters
    ----------
    dtype : object
        The dtype reported by the namespace view.

    Returns
    -------
    str
        The dtype name, or "".
    """
    if not dtype or dtype == "Unknown":
        return ""
    return str(dtype)


def _stringify_metric(value):
    """Return a size or shape as text, "" when missing.

    Parameters
    ----------
    value : object
        The size or shape.

    Returns
    -------
    str
        The value as text, or "" for "" and ``None``.
    """
    if value in ("", None):
        return ""
    return str(value)


def _safe_get_cwd(shellwidget):
    """Return a console's working directory, or "" when it cannot be read.

    Parameters
    ----------
    shellwidget : object or None
        The console.

    Returns
    -------
    str
        The kernel's working directory, or "".
    """
    if shellwidget is None or not hasattr(shellwidget, "get_cwd"):
        return ""
    try:
        return shellwidget.get_cwd() or ""
    except Exception:
        return ""


def _timestamp_now():
    """Return the current local time as an ISO string, to the second.

    Returns
    -------
    str
        For example ``2026-01-31T14:05:09``.
    """
    return datetime.now().isoformat(timespec="seconds")
