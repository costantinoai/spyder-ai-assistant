"""The inline prompt from the key press to the review.

One box per editor. Opening it pauses ghost text (so a suggestion is never
part of the code the instruction applies to) and works out the target. Enter
sends a detached request through the chat pane, which is not a chat turn:
the transcript is untouched. A usable answer goes to the review the caller
provides, against the target; an unusable answer, a failure or a document
that changed while waiting is said in the box. Esc cancels a running request
or closes the box; closing resumes ghost text.
"""

from __future__ import annotations

import logging

from qtpy.QtCore import QObject

from spyder_ai_assistant.utils.inline_prompt import (
    InlineReplyError,
    build_inline_messages,
    extract_replacement_code,
    resolve_inline_target,
)
from spyder_ai_assistant.utils.text_positions import python_index
from spyder_ai_assistant.widgets.inline_prompt_overlay import InlinePromptOverlay

logger = logging.getLogger(__name__)


def describe_target(target):
    """How the box names what the instruction applies to.

    Parameters
    ----------
    target : dict
        The target from ``resolve_inline_target``: ``kind`` and, for a
        function or class, ``name``.

    Returns
    -------
    str
        A short phrase such as "the selection" or "the function `f`".
    """
    # A selection and a line have no name; a block is named by its kind.
    if target["kind"] == "selection":
        return "the selection"
    if target["kind"] == "line":
        return "the current line"
    return f"the {target['kind']} `{target['name']}`"


class InlinePromptController(QObject):
    """Open the box on an editor, run its request, hand the answer on.

    Args:
        pane: The chat pane, for ``send_detached_request``,
            ``cancel_detached_request``, ``current_model_label`` and the
            ``sig_detached_response`` / ``sig_detached_error`` signals.
        review: Called as ``review(editor, code, target)`` with a usable
            answer; it shows the change and applies what is accepted.
        pause_ghost, resume_ghost: Called with the editor when the box opens
            and closes.
        editor_context: Called with the editor; returns the dict of
            ``context.get_editor_context`` (file name, language, text).
        tokens_provider: Returns the current design tokens, or None; read
            when a box opens, so a theme change applies to the next box.
    """

    def __init__(
        self,
        pane,
        review,
        pause_ghost,
        resume_ghost,
        editor_context,
        tokens_provider=None,
        parent=None,
    ):
        """Store the collaborators and listen for detached answers.

        The parameters are described in the class docstring; ``parent`` is
        the Qt parent.
        """
        super().__init__(parent)
        self._pane = pane
        self._review = review
        self._pause_ghost = pause_ghost
        self._resume_ghost = resume_ghost
        self._editor_context = editor_context
        self._tokens_provider = tokens_provider or (lambda: None)
        # editor -> {"overlay", "target", "request_id"} for each open box.
        self._sessions = {}
        # Every detached answer passes here; those of other callers are
        # ignored by request id.
        pane.sig_detached_response.connect(self._on_response)
        pane.sig_detached_error.connect(self._on_error)

    # --- opening and closing -----------------------------------------------------
    def open(self, editor):
        """Open the box on ``editor``, or focus the one already open there."""
        # A box already open on this editor is brought back, not doubled.
        session = self._sessions.get(editor)
        if session is not None:
            session["overlay"].open_at_cursor(session["target"]["end"])
            return session["overlay"]

        # Ghost text first: a visible suggestion is text in the document and
        # would otherwise become part of the target.
        self._pause_ghost(editor)
        # The target: the selection, else the function, class or line at
        # the cursor (lines are counted from 1).
        cursor = editor.textCursor()
        target = resolve_inline_target(
            editor.toPlainText(),
            cursor.selectionStart(),
            cursor.selectionEnd(),
            cursor.blockNumber() + 1,
        )
        # The box names its target and takes the current theme.
        overlay = InlinePromptOverlay(
            editor, target_label=describe_target(target), tokens=self._tokens_provider()
        )
        self._sessions[editor] = {
            "overlay": overlay,
            "target": target,
            "request_id": "",
        }
        # The box's three events, each routed by its editor.
        overlay.sig_submitted.connect(lambda text: self._send(editor, text))
        overlay.sig_cancel_requested.connect(lambda: self._cancel(editor))
        overlay.sig_closed.connect(lambda: self._closed(editor))
        logger.info("Inline prompt opened on %s", describe_target(target))
        # Under the target's last line: the code it applies to stays in view.
        overlay.open_at_cursor(target["end"])
        return overlay

    def close(self, editor):
        """Close the box on ``editor``, cancelling its request if one runs."""
        # Closing the overlay emits sig_closed, which does the clean-up.
        session = self._sessions.get(editor)
        if session is not None:
            session["overlay"].close_overlay()

    def _closed(self, editor):
        """The box closed: drop its request, give ghost text back."""
        # Forget the box; a second close signal finds nothing to do.
        session = self._sessions.pop(editor, None)
        if session is None:
            return
        # An answer still on its way is no longer wanted.
        if session["request_id"]:
            self._pane.cancel_detached_request(session["request_id"])
        # Free the overlay and let suggestions appear again.
        session["overlay"].deleteLater()
        self._resume_ghost(editor)

    # --- the request ----------------------------------------------------------------
    def _send(self, editor, instruction):
        """Send the instruction about the target as a detached request."""
        session = self._sessions.get(editor)
        if session is None:
            # A box that already closed; its session is gone.
            return
        # The instruction, the target and the file's context as one request.
        messages = build_inline_messages(
            instruction, session["target"], self._editor_context(editor)
        )
        # No chat model selected: the pane refuses, and the box says why.
        try:
            session["request_id"] = self._pane.send_detached_request(messages)
        except RuntimeError as error:
            session["overlay"].set_error(str(error))
            return
        # Show which model is answering while the request runs.
        logger.info("Inline prompt request %s sent", session["request_id"])
        session["overlay"].set_busy(f"Asking {self._pane.current_model_label()}…")

    def _cancel(self, editor):
        """Stop the running request; the box stays open with its text."""
        # Nothing to stop in a closed box or one that is not waiting.
        session = self._sessions.get(editor)
        if session is None:
            return
        if session["request_id"]:
            self._pane.cancel_detached_request(session["request_id"])
            logger.info("Inline prompt request %s cancelled", session["request_id"])
            session["request_id"] = ""
        # The box takes input again.
        session["overlay"].set_ready()

    def _session_for(self, request_id):
        """The editor and session a request belongs to, or (None, None)."""
        # An empty id never matches, so an idle box is never picked.
        for editor, session in self._sessions.items():
            if request_id and session["request_id"] == request_id:
                return editor, session
        return None, None

    def _on_error(self, request_id, message):
        """A request failed: say why in its box."""
        # Another caller's request, or a box closed meanwhile: ignore it.
        editor, session = self._session_for(request_id)
        if session is None:
            return
        # The request is over; the box shows the error and takes input.
        session["request_id"] = ""
        session["overlay"].set_error(message)

    def _on_response(self, request_id, text):
        """An answer arrived: refuse it in the box, or hand it to the review."""
        # Another caller's answer, or a box closed meanwhile: ignore it.
        editor, session = self._session_for(request_id)
        if session is None:
            return
        session["request_id"] = ""
        overlay, target = session["overlay"], session["target"]
        # The answer must contain one usable code block.
        try:
            code = extract_replacement_code(text)
        except InlineReplyError as error:
            overlay.set_error(str(error))
            return
        # A change made while waiting would be overwritten: refuse instead.
        if not self._target_unchanged(editor, target):
            overlay.set_error(
                "The code changed while the model was answering; nothing was "
                "applied. Send the instruction again."
            )
            return
        logger.info(
            "Inline prompt answer for %s goes to review", describe_target(target)
        )
        # The review takes over: the box closes first, so the dialog has
        # the screen and focus returns to the editor after it.
        overlay.close_overlay()
        self._review(editor, code, target)

    @staticmethod
    def _target_unchanged(editor, target):
        """Whether the editor still holds the target text where it was."""
        # Target offsets are Qt positions; convert them before slicing.
        text = editor.toPlainText()
        start = python_index(text, target["start"])
        end = python_index(text, target["end"])
        return text[start:end] == target["text"]
