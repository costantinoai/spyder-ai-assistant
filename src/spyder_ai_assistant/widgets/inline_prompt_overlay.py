"""A one-line instruction box that floats in the editor under the cursor line.

The person types what they want done to the code at the cursor and presses
Enter. The overlay only collects the instruction and shows the request's
state; the plugin builds and sends the request and shows the result through
the apply review. Esc closes it, or cancels a request that is running, and
focus goes back to the editor.
"""

from __future__ import annotations

from qtpy.QtCore import QEvent, Qt, Signal
from qtpy.QtGui import QTextCursor
from qtpy.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
)

from spyder_ai_assistant.utils.ui_stylesheet import inline_prompt_qss

# How the overlay is laid out over the editor (logical pixels).
_MARGIN = 6  # gap to the cursor line and to the editor's edges
_MAX_WIDTH = 560


class InlinePromptOverlay(QFrame):
    """The instruction box and its state line, a child of one editor.

    States, in the ``state`` property (the stylesheet colours an error):
    "ready" (typing), "busy" (a request runs; the input is read-only and a
    Cancel button shows) and "error" (the message is shown, the text kept).
    """

    sig_submitted = Signal(str)
    sig_cancel_requested = Signal()
    sig_closed = Signal()

    def __init__(self, editor, target_label="", tokens=None):
        """Build the box as a child of ``editor``, in the ready state.

        Parameters
        ----------
        editor : QWidget
            The code editor the box floats over.
        target_label : str
            What the instruction applies to, for the state line.
        tokens : dict, optional
            Design tokens for the stylesheet; unstyled when None.
        """
        super().__init__(editor)
        self._editor = editor
        self._target_label = target_label

        # Two rows: the input with its Cancel button, then the state line.
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 6)
        layout.setSpacing(4)

        row = QHBoxLayout()
        self.input = QLineEdit(self)
        self.input.setPlaceholderText("Describe the change, then Enter")
        self.input.setAccessibleName("Instruction for the assistant")
        # Enter and Esc are read from the input itself and stopped there.
        # The box is a child of the editor: QLineEdit lets Enter travel on to
        # its parent after returnPressed, so sending would also have typed a
        # newline into the code, and the editor has its own Esc handling.
        self.input.installEventFilter(self)
        row.addWidget(self.input, stretch=1)
        self.cancel_button = QPushButton("Cancel", self)
        self.cancel_button.clicked.connect(self.sig_cancel_requested)
        row.addWidget(self.cancel_button)
        layout.addLayout(row)

        # The state line wraps, so a long error stays readable.
        self.status = QLabel(self)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)

        # Style from the theme when there is one, then start ready to type.
        if tokens is not None:
            self.setStyleSheet(inline_prompt_qss(tokens))
        self.set_ready()

    # --- states ---------------------------------------------------------------
    def set_ready(self):
        """Typing: say what the instruction applies to, and how to send it."""
        self._set_state("ready")
        self.input.setReadOnly(False)
        self.cancel_button.hide()
        applies_to = f"Applies to {self._target_label}. " if self._target_label else ""
        self.status.setText(f"{applies_to}Enter sends, Esc closes.")

    def set_busy(self, text):
        """A request runs: keep the instruction visible, offer to cancel it."""
        self._set_state("busy")
        self.input.setReadOnly(True)
        self.cancel_button.show()
        self.status.setText(text)

    def set_error(self, message):
        """The request failed or its answer was unusable: say so, keep the text."""
        self._set_state("error")
        self.input.setReadOnly(False)
        self.cancel_button.hide()
        self.status.setText(message)
        self.input.setFocus()

    def _set_state(self, state):
        """Record the state and let the stylesheet repaint for it.

        The status line is repolished as well: its colour comes from a rule on
        the overlay's state, and Qt re-reads a child's rules only when the
        child itself is polished again.
        """
        self.setProperty("state", state)
        for widget in (self, self.status):
            widget.style().unpolish(widget)
            widget.style().polish(widget)

    # --- opening and closing ---------------------------------------------------
    def open_at_cursor(self, position=None):
        """Show the box under a line and focus its input.

        ``position`` is a Qt position in the document; the box opens under
        its line. The caller gives the end of the code the instruction
        applies to, so that code stays in view; without it, the cursor's line.
        """
        width = min(_MAX_WIDTH, max(self._editor.width() - 2 * _MARGIN, 200))
        self.setFixedWidth(width)
        self.adjustSize()
        # cursorRect is in viewport coordinates; the overlay is a child of
        # the editor, whose viewport sits inside its frame and margins.
        anchor = self._editor.textCursor()
        if position is not None:
            anchor.setPosition(position)
        rect = self._editor.cursorRect(anchor)
        # Left edge at the start of that line, so the box lines up with the
        # code rather than with wherever the line happens to end.
        anchor.movePosition(QTextCursor.StartOfBlock)
        line_start = self._editor.cursorRect(anchor)
        viewport = self._editor.viewport().geometry()
        x = min(
            viewport.x() + line_start.left(), self._editor.width() - width - _MARGIN
        )
        y = viewport.y() + rect.bottom() + _MARGIN
        if y + self.height() > self._editor.height():
            # No room below the line: open above it instead.
            y = max(viewport.y() + rect.top() - self.height() - _MARGIN, 0)
        self.move(max(x, _MARGIN), y)
        self.show()
        self.raise_()
        self.input.setFocus()

    def close_overlay(self):
        """Hide the box and give the keyboard back to the editor."""
        self.hide()
        self._editor.setFocus()
        self.sig_closed.emit()

    # --- keys --------------------------------------------------------------------
    def _submit(self):
        """Enter: send a non-empty instruction, unless one is already running."""
        text = self.input.text().strip()
        if text and self.property("state") != "busy":
            self.sig_submitted.emit(text)

    def eventFilter(self, watched, event):
        """Keys of the input: Enter sends; Esc cancels a running request,
        else closes the box. Both are stopped here so the editor never sees
        them."""
        if watched is not self.input:
            return super().eventFilter(watched, event)
        # A shortcut on the editor or the window (Spyder has its own on Esc)
        # takes a key before the focused box sees it, unless the box claims
        # the key first: accepting ShortcutOverride does that.
        if event.type() == QEvent.ShortcutOverride and event.key() in (
            Qt.Key_Return,
            Qt.Key_Enter,
            Qt.Key_Escape,
        ):
            event.accept()
            return True
        if event.type() != QEvent.KeyPress:
            return super().eventFilter(watched, event)
        if event.key() in (Qt.Key_Return, Qt.Key_Enter):
            self._submit()
            return True
        if event.key() == Qt.Key_Escape:
            if self.property("state") == "busy":
                self.sig_cancel_requested.emit()
            else:
                self.close_overlay()
            return True
        return super().eventFilter(watched, event)
