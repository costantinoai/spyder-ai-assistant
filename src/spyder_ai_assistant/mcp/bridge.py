"""Qt main-thread bridge for Spyder MCP requests.

The embedded MCP server answers requests on its own background thread, but
Spyder's editor, project and console state may only be touched on the Qt main
thread. The bridge queues each such operation to the main thread through a
queued signal, waits for it with a timeout, and hands the result back.
Bounded file and git work runs on the request thread instead, so a slow
search never freezes the IDE.
"""

from __future__ import annotations

import logging
import os
import threading
from dataclasses import dataclass, field
from typing import Any

from qtpy.QtCore import QObject, Qt, QThread, Signal, Slot

from spyder.api.plugins import Plugins

from spyder_ai_assistant.utils.code_apply import (
    apply_code_plan,
    build_code_apply_plan,
    document_sha256,
)
from spyder_ai_assistant.utils.spyder_plugins import (
    resolve_editor_target,
    safe_get_plugin,
)

logger = logging.getLogger(__name__)
# Longest wait, in seconds, for the main thread to finish one request.
BRIDGE_REQUEST_TIMEOUT_SECS = 30.0


@dataclass
class _BridgeRequest:
    """One queued bridge invocation.

    Shared between the waiting request thread and the main thread: the
    result or error is written by the main thread, and ``lock`` guards the
    ``cancelled`` and ``started`` flags so a timed-out request is either
    skipped or reported as already running, never both.
    """

    method_name: str
    kwargs: dict[str, Any] = field(default_factory=dict)
    result: Any = None
    error: Exception | None = None
    completed: threading.Event = field(default_factory=threading.Event)
    lock: Any = field(default_factory=threading.Lock)
    cancelled: bool = False
    started: bool = False


class SpyderMCPBridge(QObject):
    """Marshal Spyder state access back onto the Qt main thread."""

    # Carries one _BridgeRequest to the main thread.
    sig_invoke = Signal(object)

    def __init__(
        self, plugin, runtime_context, context_service, project_tools, parent=None
    ):
        """Store the collaborators and attach the bridge to the main thread.

        Parameters
        ----------
        plugin : SpyderDockablePlugin
            The assistant plugin, used to find other Spyder plugins.
        runtime_context : object
            Executes runtime tool requests.
        context_service : object
            Reads the current file, open files and project tree.
        project_tools : ProjectToolsService
            Prepares and runs project and git tools.
        parent : QObject or None
            Qt parent; the plugin when None.

        Raises
        ------
        ValueError
            When ``context_service`` is None.
        """
        super().__init__(parent or plugin)
        self._plugin = plugin
        self._runtime_context = runtime_context
        self._project_tools = project_tools
        # Read handlers call the context service unconditionally, so it is a
        # required collaborator rather than an optional default.
        if context_service is None:
            raise ValueError("SpyderMCPBridge requires a context service")
        self._context_service = context_service
        # Live on the plugin's (main) thread and receive requests there
        # through a queued connection.
        self.moveToThread(plugin.thread())
        self.sig_invoke.connect(
            self._dispatch_request,
            Qt.QueuedConnection,
        )

    def invoke_main_thread(self, method_name, **kwargs):
        """Run one bridge operation on the Qt main thread.

        Parameters
        ----------
        method_name : str
            Name of the ``_handle_<method_name>`` handler to run.
        **kwargs
            Arguments for the handler.

        Returns
        -------
        object
            The handler's return value.

        Raises
        ------
        TimeoutError
            When the main thread does not finish within the timeout.
        Exception
            Whatever the handler raised, re-raised on the calling thread.
        """
        request = _BridgeRequest(method_name=method_name, kwargs=dict(kwargs))
        # Already on the main thread: run directly, a queued signal would
        # never be delivered while this call blocks.
        if QThread.currentThread() is self.thread():
            self._dispatch_request(request)
        else:
            # From another thread: queue it and wait. On timeout, cancel it
            # if it has not started, and say which of the two happened.
            self.sig_invoke.emit(request)
            if not request.completed.wait(BRIDGE_REQUEST_TIMEOUT_SECS):
                with request.lock:
                    request.cancelled = True
                    started = request.started
                raise TimeoutError(
                    "Spyder did not finish the MCP request in time. "
                    + (
                        "The operation already started; inspect state before retrying."
                        if started
                        else "The queued operation was cancelled."
                    )
                )

        # Hand the handler's error or result back to the caller.
        if request.error is not None:
            raise request.error
        return request.result

    def get_current_file(self):
        """Return the active Spyder editor context.

        Returns
        -------
        dict
            The context service's description of the current file.
        """
        # Editor state is GUI state: read it on the main thread.
        return self.invoke_main_thread("get_current_file")

    def get_open_files(self):
        """Return summaries for other open Spyder editor tabs.

        Returns
        -------
        object
            The context service's summary of the open files.
        """
        return self.invoke_main_thread("get_open_files")

    def get_project_tree(self):
        """Return the active Spyder project tree.

        Returns
        -------
        object
            The context service's project tree.
        """
        return self.invoke_main_thread("get_project_tree")

    def execute_project_request(self, tool_name, **args):
        """Run one read-only project/git tool without blocking Spyder's GUI.

        Resolving the project root is the only part that reads Spyder
        state, so only that step is marshalled to the main thread. The
        bounded file and git work then runs on the calling MCP request
        thread, which is already a background thread: marshalling it too
        would have frozen the IDE for the whole of a project-wide search or
        a slow ``git diff``.

        Parameters
        ----------
        tool_name : str
            The project or git tool.
        **args
            The tool's arguments.

        Returns
        -------
        dict
            The tool result envelope.
        """
        request = {"tool": str(tool_name or "").strip(), "args": dict(args)}
        # Resolve the root on the main thread, then run the work here.
        prepared = self.invoke_main_thread("prepare_project_request", request=request)
        return self._project_tools.run_prepared(prepared)

    def execute_runtime_request(self, tool_name, **args):
        """Execute one runtime-context request on the main thread.

        Parameters
        ----------
        tool_name : str
            The runtime tool.
        **args
            The tool's arguments.

        Returns
        -------
        dict
            The runtime result envelope.
        """
        # Console clients live on the main thread, so the whole request does.
        return self.invoke_main_thread(
            "execute_runtime_request",
            tool_name=tool_name,
            args=args,
        )

    def preview_file_edit(
        self,
        code,
        *,
        filename="",
        requested_mode="insert",
        cursor_position=None,
        selection_start=None,
        selection_end=None,
    ):
        """Preview one editor mutation without changing the document.

        Parameters are those of ``_handle_preview_file_edit``.

        Returns
        -------
        dict
            The serialized preview.
        """
        # Editor widgets may only be read on the main thread.
        return self.invoke_main_thread(
            "preview_file_edit",
            code=code,
            filename=filename,
            requested_mode=requested_mode,
            cursor_position=cursor_position,
            selection_start=selection_start,
            selection_end=selection_end,
        )

    def apply_file_edit(
        self,
        code,
        *,
        filename="",
        requested_mode="insert",
        cursor_position=None,
        selection_start=None,
        selection_end=None,
        expected_document_sha256="",
        confirm=False,
        save=False,
    ):
        """Apply one explicit editor mutation on the main thread.

        Parameters are those of ``_handle_apply_file_edit``.

        Returns
        -------
        dict
            The serialized result.
        """
        # Editor widgets may only be changed on the main thread.
        return self.invoke_main_thread(
            "apply_file_edit",
            code=code,
            filename=filename,
            requested_mode=requested_mode,
            cursor_position=cursor_position,
            selection_start=selection_start,
            selection_end=selection_end,
            expected_document_sha256=expected_document_sha256,
            confirm=confirm,
            save=save,
        )

    @Slot(object)
    def _dispatch_request(self, request):
        """Execute one queued request on the QObject thread.

        Parameters
        ----------
        request : _BridgeRequest
            The queued request; its result or error is filled in.
        """
        # Skip a request the caller already gave up on; otherwise mark it
        # started so a late timeout reports it as running.
        with request.lock:
            if request.cancelled:
                request.completed.set()
                return
            request.started = True
        # Run the handler; store any error for the waiting thread, and always
        # wake that thread.
        try:
            request.result = self._dispatch_to_handler(
                request.method_name, **request.kwargs
            )
        except Exception as error:
            request.error = error
            logger.exception(
                "Spyder MCP bridge request failed: %s",
                request.method_name,
            )
        finally:
            request.completed.set()

    def _dispatch_to_handler(self, method_name, **kwargs):
        """Run the ``_handle_<method_name>`` method on Spyder's GUI thread side.

        The bridge methods are found by name so each MCP tool maps to one
        handler; an unknown name is an error, never a silent no-op.

        Parameters
        ----------
        method_name : str
            The bridge method name.
        **kwargs
            Arguments for the handler.

        Returns
        -------
        object
            The handler's return value.
        """
        # Look the handler up by name and refuse unknown names.
        handler = getattr(self, f"_handle_{method_name}", None)
        if handler is None:
            raise ValueError(f"Unsupported bridge method: {method_name}")
        return handler(**kwargs)

    def _handle_get_current_file(self):
        """Return the current file's context (main thread)."""
        return self._context_service.get_current_file()

    def _handle_get_open_files(self):
        """Return the open files' summaries (main thread)."""
        return self._context_service.get_open_files()

    def _handle_get_project_tree(self):
        """Return the project tree (main thread)."""
        return self._context_service.get_project_tree()

    def _handle_prepare_project_request(self, request):
        """Resolve one project request against Spyder state, without running it.

        Parameters
        ----------
        request : dict
            The tool request.

        Returns
        -------
        PreparedToolRequest
            The request, ready to run on any thread.
        """
        return self._project_tools.prepare_request(request)

    def _handle_execute_runtime_request(self, tool_name, args):
        """Run one runtime tool request (main thread).

        Parameters
        ----------
        tool_name : str
            The runtime tool.
        args : dict or None
            The tool's arguments.

        Returns
        -------
        dict
            The runtime result envelope.
        """
        # Build the runtime request in the shape the chat tools use.
        request = {
            "tool": str(tool_name or "").strip(),
            "args": dict(args or {}),
        }
        return self._runtime_context.execute_request(request)

    def _handle_preview_file_edit(
        self,
        code,
        filename="",
        requested_mode="insert",
        cursor_position=None,
        selection_start=None,
        selection_end=None,
    ):
        """Return the diff an edit would make, without changing anything.

        Parameters
        ----------
        code : str
            The code to insert or put in place of the selection.
        filename : str
            Target file; empty means the current editor.
        requested_mode : str
            The edit mode the client asked for (for example "insert").
        cursor_position, selection_start, selection_end : int or None
            Explicit positions; missing or negative ones use the editor's.

        Returns
        -------
        dict
            The serialized preview, including the document hash the apply
            call must resend.
        """
        # Find the editor, opening the file when it is not open yet.
        editor_plugin = self._get_plugin(Plugins.Editor)
        target = resolve_editor_target(editor_plugin, filename=filename)
        if target["editor"] is None:
            return _unavailable_edit_response(target["filename"], target["error"])

        # Plan the edit on the editor's current text and positions.
        document_text = self._read_editor_text(target["editor"])
        positions = self._resolve_editor_positions(
            target["editor"],
            cursor_position=cursor_position,
            selection_start=selection_start,
            selection_end=selection_end,
        )
        plan = build_code_apply_plan(
            document_text=document_text,
            code=code,
            cursor_position=positions["cursor_position"],
            selection_start=positions["selection_start"],
            selection_end=positions["selection_end"],
            requested_mode=requested_mode,
        )
        return self._serialize_edit_plan(
            target["filename"],
            document_text,
            plan,
            source="preview",
            ok=True,
            applied=False,
            save_requested=False,
            saved=False,
            error="",
        )

    def _handle_apply_file_edit(
        self,
        code,
        filename="",
        requested_mode="insert",
        cursor_position=None,
        selection_start=None,
        selection_end=None,
        expected_document_sha256="",
        confirm=False,
        save=False,
    ):
        """Apply a previewed edit, only if the document is still as previewed.

        A compare-and-apply write: the client must confirm, resend the exact
        positions of the preview and the document hash it returned, so an
        edit never lands on text the client has not seen.

        Parameters
        ----------
        code : str
            The code to insert or put in place of the selection.
        filename : str
            Target file; empty means the current editor.
        requested_mode : str
            The edit mode the client asked for.
        cursor_position, selection_start, selection_end : int or None
            The positions returned by the preview; all three are required.
        expected_document_sha256 : str
            The document hash returned by the preview.
        confirm : bool
            Must be True for anything to be written.
        save : bool
            Whether to save the file after the edit.

        Returns
        -------
        dict
            The serialized result: applied, refused or in conflict.
        """
        # Nothing is written without an explicit confirmation.
        if not bool(confirm):
            return _unavailable_edit_response(
                str(filename or "").strip(),
                (
                    "Explicit confirmation is required. Call preview_file_edit, "
                    "then call apply_file_edit with confirm=true and the "
                    "expected_document_sha256 returned by the preview."
                ),
            )

        # The exact positions of the preview are required, not the editor's
        # current ones, which may have moved since.
        positions, position_error = _required_apply_positions(
            cursor_position=cursor_position,
            selection_start=selection_start,
            selection_end=selection_end,
        )
        if position_error:
            return _unavailable_edit_response(
                str(filename or "").strip(), position_error
            )

        # Find the editor, opening the file when it is not open yet.
        editor_plugin = self._get_plugin(Plugins.Editor)
        target = resolve_editor_target(editor_plugin, filename=filename)
        if target["editor"] is None:
            return _unavailable_edit_response(target["filename"], target["error"])

        # Rebuild the plan on the current text and hash that text.
        document_text = self._read_editor_text(target["editor"])
        current_sha = self._hash_text(document_text)
        expected_sha = str(expected_document_sha256 or "").strip()
        plan = build_code_apply_plan(
            document_text=document_text,
            code=code,
            cursor_position=positions["cursor_position"],
            selection_start=positions["selection_start"],
            selection_end=positions["selection_end"],
            requested_mode=requested_mode,
        )

        # Refuse when the hash is missing or the document changed since the
        # preview; the response still carries the fresh plan to review.
        conflict_error = _preview_conflict_error(expected_sha, current_sha)
        if conflict_error:
            return self._serialize_edit_plan(
                target["filename"],
                document_text,
                plan,
                source="conflict",
                ok=False,
                applied=False,
                save_requested=bool(save),
                saved=False,
                error=conflict_error,
            )

        # Apply the edit, save when asked, and report the outcome.
        return self._apply_edit_and_report(editor_plugin, target, code, plan, save)

    def _apply_edit_and_report(self, editor_plugin, target, code, plan, save):
        """Write a confirmed edit into the editor and serialize the outcome.

        Parameters
        ----------
        editor_plugin : object
            Spyder's Editor plugin.
        target : dict
            The resolved ``editor`` and ``filename``.
        code : str
            The code to write.
        plan : dict
            The apply plan built on the current text.
        save : bool
            Whether to save the file afterwards.

        Returns
        -------
        dict
            The serialized result; ``ok`` is False only when a requested save
            failed, and the edit then stays applied but unsaved.
        """
        # Change the document, then read it back for the response.
        self._apply_code_into_editor(target["editor"], code, plan)
        updated_text = self._read_editor_text(target["editor"])
        saved = False
        save_error = ""
        if save:
            saved, save_error = self._save_editor_document(
                editor_plugin,
                target["filename"],
            )

        # Success means applied and, when asked, saved.
        ok = not save or saved
        error = save_error if save and not saved else ""
        return self._serialize_edit_plan(
            target["filename"],
            updated_text,
            plan,
            source="applied",
            ok=ok,
            applied=True,
            save_requested=bool(save),
            saved=bool(saved),
            error=error,
            save_error=save_error,
        )

    def _get_plugin(self, plugin_name):
        """Return one optional Spyder plugin without raising.

        Parameters
        ----------
        plugin_name : str
            The ``Plugins`` constant.

        Returns
        -------
        object or None
            The plugin, or None when unavailable.
        """
        return safe_get_plugin(self._plugin, plugin_name)

    @staticmethod
    def _read_editor_text(editor):
        """Return the current text content from one editor widget.

        Parameters
        ----------
        editor : CodeEditor
            The editor widget.

        Returns
        -------
        str
            Its text, or "" when it cannot be read.
        """
        # A widget being destroyed can raise; treat it as empty.
        try:
            return editor.toPlainText() or ""
        except Exception:
            return ""

    @staticmethod
    def _resolve_editor_positions(
        editor,
        *,
        cursor_position=None,
        selection_start=None,
        selection_end=None,
    ):
        """Resolve explicit or current editor cursor/selection positions.

        Parameters
        ----------
        editor : CodeEditor
            The editor widget.
        cursor_position, selection_start, selection_end : int or None
            Explicit positions; missing or negative ones use the editor's.

        Returns
        -------
        dict
            ``cursor_position``, ``selection_start`` and ``selection_end``.
        """
        # The editor's current cursor supplies every missing position.
        cursor = editor.textCursor()
        current_cursor = int(cursor.position())
        current_start = int(cursor.selectionStart())
        current_end = int(cursor.selectionEnd())
        return {
            "cursor_position": _optional_position(cursor_position, current_cursor),
            "selection_start": _optional_position(selection_start, current_start),
            "selection_end": _optional_position(selection_end, current_end),
        }

    def _serialize_edit_plan(
        self,
        filename,
        document_text,
        plan,
        *,
        source,
        ok,
        applied,
        save_requested,
        saved,
        error,
        save_error="",
    ):
        """Return one serialized MCP response for an editor preview/apply.

        Parameters
        ----------
        filename : str
            The target file.
        document_text : str
            The document text the response describes.
        plan : dict
            The apply plan.
        source : str
            "preview", "conflict" or "applied".
        ok : bool
            Whether the operation succeeded.
        applied : bool
            Whether the document was changed.
        save_requested : bool
            Whether a save was asked for.
        saved : bool
            Whether the file was saved.
        error : str
            The failure message, or "".
        save_error : str
            The save failure message, or "".

        Returns
        -------
        dict
            The flat response mapping returned to the MCP client.
        """
        # Hash the text before and after the plan so the client can check
        # what it previewed against what it applies.
        document_sha = self._hash_text(document_text)
        # A plan without updated text leaves the document unchanged.
        updated_text = plan.get("updated_text", document_text)
        updated_sha = self._hash_text(updated_text)
        return {
            "ok": bool(ok),
            "source": str(source or ""),
            "filename": str(filename or ""),
            "document_sha256": document_sha,
            "updated_document_sha256": updated_sha,
            "document_length": len(document_text or ""),
            "updated_document_length": len(updated_text or ""),
            "requested_mode": plan.get("requested_mode", ""),
            "effective_mode": plan.get("effective_mode", ""),
            "mode_label": plan.get("mode_label", ""),
            "has_selection": bool(plan.get("has_selection", False)),
            "cursor_position": int(plan.get("cursor_position", 0) or 0),
            "selection_start": int(plan.get("selection_start", 0) or 0),
            "selection_end": int(plan.get("selection_end", 0) or 0),
            "selection_preview": plan.get("selection_preview", ""),
            "code_preview": plan.get("code_preview", ""),
            "diff_text": plan.get("diff_text", ""),
            "line_delta": int(plan.get("line_delta", 0) or 0),
            "note": plan.get("note", ""),
            "applied": bool(applied),
            "save_requested": bool(save_requested),
            "saved": bool(saved),
            "save_error": str(save_error or ""),
            "error": str(error or ""),
        }

    def _save_editor_document(self, editor_plugin, filename):
        """Save one edited file through Spyder's editor stack.

        Parameters
        ----------
        editor_plugin : object or None
            Spyder's Editor plugin.
        filename : str
            The edited file.

        Returns
        -------
        tuple of (bool, str)
            Whether it was saved, and the error when it was not.
        """
        # An untitled buffer has no file to save to.
        normalized_filename = str(filename or "").strip()
        if not normalized_filename or not os.path.isfile(normalized_filename):
            return (
                False,
                "The edited document does not map to an existing file on disk, "
                "so Spyder cannot save it automatically.",
            )

        editor_widget = (
            editor_plugin.get_widget() if editor_plugin is not None else None
        )
        # Save through the first editor stack that holds the file, so Spyder
        # runs its own save logic (encoding, line endings, hooks).
        editorstacks = getattr(editor_widget, "editorstacks", []) or []
        for editorstack in editorstacks:
            try:
                index = editorstack.get_index_from_filename(normalized_filename)
            except Exception:
                index = None
            if index is None:
                continue
            try:
                saved = bool(editorstack.save(index=index, force=False))
            except Exception as error:
                return False, f"Spyder failed to save the edited file: {error}"
            if saved:
                return True, ""
            return False, "Spyder reported that the edited file could not be saved."

        return False, "Spyder could not find an editor stack for the edited file."

    @staticmethod
    def _apply_code_into_editor(editor, code, plan):
        """Apply one previewed code change directly to an editor widget.

        Parameters
        ----------
        editor : CodeEditor
            The editor widget.
        code : str
            The code to write.
        plan : dict
            The apply plan.
        """
        apply_code_plan(editor, code, plan)

    @staticmethod
    def _hash_text(text):
        """Return one stable hash for compare-and-apply editor writes.

        The same fingerprint the chat review uses, so both mean the same
        thing by "the document that was previewed".

        Parameters
        ----------
        text : str
            The document text.

        Returns
        -------
        str
            Its hexadecimal SHA-256.
        """
        return document_sha256(text)


def _unavailable_edit_response(filename, error):
    """Return the response for an edit that could not reach a document.

    Parameters
    ----------
    filename : str
        The file the edit was meant for.
    error : str
        Why the edit could not be previewed or applied.

    Returns
    -------
    dict
        ``ok`` False, ``source`` "unavailable", the filename and the error.
    """
    return {
        "ok": False,
        "source": "unavailable",
        "filename": filename,
        "error": error,
    }


def _preview_conflict_error(expected_sha, current_sha):
    """Return why an apply does not match its preview, or "".

    Parameters
    ----------
    expected_sha : str
        The document hash the client resent from the preview.
    current_sha : str
        The hash of the document as it is now.

    Returns
    -------
    str
        The error for a missing or stale hash; "" when they match.
    """
    # Without the preview's hash there is no proof the client saw the text.
    if not expected_sha:
        return (
            "expected_document_sha256 is required. Preview the edit "
            "first and resend the returned hash when applying."
        )
    # A different hash means the document changed after the preview.
    if expected_sha != current_sha:
        return (
            "The target document changed after preview. Refresh the "
            "preview and confirm the new diff before applying."
        )
    return ""


def _optional_position(value, fallback):
    """Return one explicit editor position or the provided fallback.

    Parameters
    ----------
    value : object
        The requested position.
    fallback : int
        The editor's current position.

    Returns
    -------
    int
        ``value`` as an integer when it is a non-negative number, else
        ``fallback``.
    """
    try:
        normalized = int(value)
    except (TypeError, ValueError):
        return int(fallback)
    if normalized < 0:
        return int(fallback)
    return normalized


def _required_apply_positions(
    *,
    cursor_position=None,
    selection_start=None,
    selection_end=None,
):
    """Return the previewed editor positions required for apply confirmation.

    Parameters
    ----------
    cursor_position, selection_start, selection_end : object
        The positions the client resent from the preview.

    Returns
    -------
    tuple of (dict or None, str)
        The three positions and "", or None and the error when any is
        missing, not a number or negative.
    """
    # Every position must be a non-negative integer; the first bad one
    # refuses the whole request.
    positions = {}
    for name, value in (
        ("cursor_position", cursor_position),
        ("selection_start", selection_start),
        ("selection_end", selection_end),
    ):
        try:
            normalized = int(value)
        except (TypeError, ValueError):
            normalized = -1
        if normalized < 0:
            return None, (
                "Explicit cursor_position, selection_start, and selection_end "
                "are required when applying an MCP editor mutation. Call "
                "preview_file_edit first, then resend the exact positions "
                "returned by the preview together with confirm=true and "
                "expected_document_sha256."
            )
        positions[name] = normalized
    return positions, ""
