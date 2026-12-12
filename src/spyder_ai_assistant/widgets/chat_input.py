"""Custom text input widget for the chat panel.

Provides a QPlainTextEdit that sends on Enter and inserts newlines
on Shift+Enter, matching common chat application behavior. Auto-resizes
vertically as the user types more lines (up to a maximum height).
"""

from qtpy.QtCore import Qt, Signal
from qtpy.QtWidgets import QPlainTextEdit


# Height limits for the auto-resizing input area.
# MIN = single line + padding, MAX = ~6 lines before scrolling kicks in.
_MIN_HEIGHT = 56
_MAX_HEIGHT = 150


class ChatInput(QPlainTextEdit):
    """Text input field for the AI chat panel.

    Auto-resizes vertically to fit the content (up to _MAX_HEIGHT).
    Emits submit_requested when the user presses Enter (without Shift).
    Shift+Enter inserts a newline for multi-line input.

    Signals:
        submit_requested: Emitted when the user presses Enter to send.
    """

    submit_requested = Signal()

    # Emitted when the input loses focus. The "/" popup closes on it: the
    # popup itself never holds focus, so it cannot detect this for itself.
    focus_lost = Signal()

    def __init__(self, parent=None):
        """Create the input with its placeholder, size bounds and auto-resize.

        Parameters
        ----------
        parent : QWidget, optional
            The Qt parent.
        """
        super().__init__(parent)
        # Consulted before this widget's own key handling; see
        # set_key_interceptor. None until something installs one, so the input
        # keeps working on its own.
        self._key_interceptor = None
        self.setPlaceholderText(
            "Ask about your code…"
        )
        # Name the input for screen readers, and show the send keys on hover.
        self.setAccessibleName("Message to AI assistant")
        self.setToolTip("Enter to send · Shift+Enter for a new line")
        self.setMaximumHeight(_MAX_HEIGHT)
        self.setMinimumHeight(_MIN_HEIGHT)

        # Auto-resize when content changes. textChanged fires on every
        # edit (typing, paste, clear), so the height stays in sync.
        self.textChanged.connect(self._auto_resize)

    def _auto_resize(self):
        """Adjust height to fit the current content.

        Calculates the ideal height from the document's line count and
        the font's line spacing, clamped to [_MIN_HEIGHT, _MAX_HEIGHT].
        This gives a smooth grow/shrink as the user types or deletes lines.
        """
        # Document height = content height in pixels
        # QPlainTextDocumentLayout reports height in lines, not pixels.
        # Count wrapped visual lines and convert with the active font metrics.
        block = self.document().begin()
        lines = 0
        while block.isValid():
            lines += max(1, block.layout().lineCount())
            block = block.next()
        doc_height = lines * self.fontMetrics().lineSpacing()
        # Add margins (top + bottom frame + internal padding)
        margins = self.contentsMargins()
        target = doc_height + margins.top() + margins.bottom() + 8

        # Clamp to allowed range
        target = max(_MIN_HEIGHT, min(target, _MAX_HEIGHT))
        self.setFixedHeight(target)

    def resizeEvent(self, event):
        """Recalculate wrapped-line height when the dock changes width."""
        super().resizeEvent(event)
        if event.oldSize().width() != event.size().width():
            self._auto_resize()

    def focusOutEvent(self, event):
        """Report losing focus so an attached popup can close itself."""
        super().focusOutEvent(event)
        self.focus_lost.emit()

    def set_key_interceptor(self, interceptor):
        """Install a callable consulted before this widget handles a key.

        Called as ``interceptor(event) -> bool``; returning True means the
        event was consumed and this widget should ignore it. The ``/`` popup
        uses it so Enter can accept the highlighted row instead of sending the
        message, which requires being asked *before* the Enter branch below.

        A callable rather than an event filter: Qt runs filters newest-first,
        which has already caused a misdiagnosis in this project, a
        ``QPlainTextEdit`` would need the filter on its viewport as well, and
        an override can be driven directly with a crafted ``QKeyEvent`` in a
        headless test, where synthetic key presses are unreliable.

        Args:
            interceptor: The callable, or None to remove one.
        """
        self._key_interceptor = interceptor

    def keyPressEvent(self, event):
        """Handle Enter to submit, Shift+Enter for newline."""
        # Asked first, so a visible popup owns navigation and acceptance.
        # Anything it does not consume falls through untouched, which is how
        # typing keeps filtering the list.
        if self._key_interceptor is not None and self._key_interceptor(event):
            return

        if event.key() in (Qt.Key_Return, Qt.Key_Enter):
            if event.modifiers() & Qt.ShiftModifier:
                # Shift+Enter: insert a newline for multi-line messages
                super().keyPressEvent(event)
            else:
                # Enter without modifier: submit the message
                self.submit_requested.emit()
        else:
            super().keyPressEvent(event)

    def get_text_and_clear(self):
        """Return the current input text and clear the field.

        Convenience method used by the chat widget when sending a
        message. Strips leading/trailing whitespace and resets the
        input height back to minimum.

        Returns:
            The input text, stripped of whitespace.
        """
        text = self.toPlainText().strip()
        self.clear_text()
        return text

    def peek_text(self):
        """Return the current stripped text without mutating the widget."""
        return self.toPlainText().strip()

    def clear_text(self):
        """Clear the input field and reset its compact height."""
        self.clear()
        self.setFixedHeight(_MIN_HEIGHT)
