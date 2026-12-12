"""The ``/`` popup above the chat input, and the controller that drives it.

Typing ``/`` at the start of the input opens a filterable list of the enrolled
skills and the built-in chat commands. Picking one writes ``/name `` into the
input; Enter then sends it through the same resolution path a typed name
takes, so selecting from the list and typing the name by hand cannot diverge.

**Why a child widget rather than a popup window.** This follows Spyder's own
completion widget (``spyder/plugins/editor/widgets/completion.py``), which
uses ``Qt.SubWindow | Qt.FramelessWindowHint`` on a ``QListWidget`` parented to
an ancestor widget. No native window is created, so there is no
window-manager activation, no compositor placement, nothing left floating when
the dock is undocked, and -- the part that matters for testing -- the thing
renders and can be measured under an offscreen Qt platform.

A ``Qt.Popup`` window would instead take a keyboard grab, routing key events
to the popup rather than to the focused widget, which is what forces
``QCompleter`` into its focus-proxy dance; and a ``QMenu`` would run its own
event loop in ``exec_()``, the mechanic this project has already had hang a
live validation run. The cost of a child widget is that it cannot paint
outside the pane, which is acceptable here: it opens over the transcript,
which holds most of the splitter.

Geometry and filtering are not computed here. They live in
``utils.slash_commands`` as pure functions, because an offscreen widget has a
fixed screen size and no screen at all before it is shown, so geometry
asserted against a live widget passes or fails for reasons that have nothing
to do with the rules being tested.
"""

from __future__ import annotations

import logging

from qtpy.QtCore import QObject, QSize, Qt
from qtpy.QtGui import QColor, QFontMetrics
from qtpy.QtWidgets import (
    QListWidget,
    QListWidgetItem,
    QStyle,
    QStyledItemDelegate,
)

from spyder_ai_assistant.utils.slash_commands import (
    ENTRY_KIND_SKILL,
    SLASH_PREFIX,
    build_slash_entries,
    compute_popup_rect,
    filter_slash_entries,
    resolve_slash_token,
)
from spyder_ai_assistant.utils.mentions import MENTION_PREFIX, resolve_mention_token


logger = logging.getLogger(__name__)


# Rows are two lines: the name, then its description. Sized from the font
# rather than fixed, so it follows the interface font like everything else.
NAME_ROLE = Qt.UserRole + 1
DESCRIPTION_ROLE = Qt.UserRole + 2
DETAIL_ROLE = Qt.UserRole + 3
ENTRY_ROLE = Qt.UserRole + 4

# How many rows the list shows before it scrolls. Eight is about as many as
# stays scannable, and the height is clamped to the pane anyway.
MAX_VISIBLE_ROWS = 8

ROW_VERTICAL_PADDING = 6

# The highlighted row is a wash of the accent over whatever is behind it,
# rather than the accent itself: a solid accent fill is readable in one theme
# and not the other, while a low-alpha tint keeps the row's text at the same
# contrast it had unselected. 56/255 is the lightest wash that still reads as
# "this is the row Enter will act on".
SELECTION_ALPHA = 56


class SlashEntryDelegate(QStyledItemDelegate):
    """Paint one row as a name with its description beneath.

    A single-line row would have to choose between showing the name and
    showing what the thing does; with 29 installable skills on a developer
    machine, the description is what makes the list usable.
    """

    def __init__(self, parent=None, dim_color=None, selection_color=None):
        """Store the two colours the rows are painted with.

        Parameters
        ----------
        parent : QObject, optional
            The Qt parent.
        dim_color : str, optional
            Colour of the description line.
        selection_color : str, optional
            Fill of the highlighted row; the palette's when unusable.
        """
        super().__init__(parent)
        # Both passed in rather than read from the palette: the list never
        # holds focus, so palette-derived colours land in Qt's Inactive group
        # and the highlighted row -- the one Enter acts on -- would be the
        # hardest row to see.
        self._dim_color = dim_color
        self._selection_color = selection_color

    def selection_fill(self, option):
        """Return the brush for the highlighted row.

        Guards against being handed a colour Qt cannot parse. The theme's
        ``accent_soft`` token is a CSS ``rgba(...)`` string, which is valid in
        a stylesheet but makes an *invalid* QColor -- and an invalid QColor
        paints black, which is how the highlighted row once became an
        unreadable black band in the light theme. Anything unparseable falls
        back to the palette rather than painting over the text.
        """
        color = self._selection_color
        if color is None or not QColor(color).isValid():
            return option.palette.highlight()

        fill = QColor(color)
        fill.setAlpha(SELECTION_ALPHA)
        return fill

    def paint(self, painter, option, index):
        """Draw the selection background, then the two lines of text."""
        self.initStyleOption(option, index)
        painter.save()

        # QStyle.State_Selected, never a hand-written flag value: a literal
        # 0x1 here is State_Enabled, which every row has, so every row drew
        # itself as the selected one.
        if option.state & QStyle.State_Selected:
            painter.fillRect(option.rect, self.selection_fill(option))

        name = index.data(NAME_ROLE) or ""
        description = index.data(DESCRIPTION_ROLE) or ""
        detail = index.data(DETAIL_ROLE) or ""

        metrics = QFontMetrics(option.font)
        width = option.rect.width() - 16
        top = option.rect.top() + ROW_VERTICAL_PADDING // 2

        # First line: the name, and the source or argument hint to its right.
        name_font = option.font
        name_font.setBold(True)
        painter.setFont(name_font)
        painter.setPen(option.palette.text().color())
        name_rect = option.rect.adjusted(8, ROW_VERTICAL_PADDING // 2, -8, 0)
        name_rect.setHeight(metrics.height())
        painter.drawText(name_rect, Qt.AlignLeft | Qt.AlignVCenter, name)

        if detail:
            detail_font = option.font
            detail_font.setBold(False)
            painter.setFont(detail_font)
            if self._dim_color:
                painter.setPen(self._dim_color)
            painter.drawText(
                name_rect,
                Qt.AlignRight | Qt.AlignVCenter,
                metrics.elidedText(detail, Qt.ElideRight, width // 2),
            )

        # Second line: what it does, elided rather than wrapped, so every row
        # is the same height and the list does not reflow while filtering.
        if description:
            description_font = option.font
            description_font.setBold(False)
            painter.setFont(description_font)
            if self._dim_color:
                painter.setPen(self._dim_color)
            description_rect = option.rect.adjusted(8, metrics.height(), -8, 0)
            description_rect.setTop(top + metrics.height())
            description_rect.setHeight(metrics.height())
            painter.drawText(
                description_rect,
                Qt.AlignLeft | Qt.AlignVCenter,
                metrics.elidedText(description, Qt.ElideRight, width),
            )

        painter.restore()

    def sizeHint(self, option, index):
        """Return a two-line row height."""
        del index
        metrics = QFontMetrics(option.font)
        return QSize(0, metrics.height() * 2 + ROW_VERTICAL_PADDING)


class SlashPopup(QListWidget):
    """A keyboard-driven list floating above the chat input.

    Never takes focus: the caret, the input's auto-resize and its placeholder
    all keep behaving while the list is open, and the user keeps typing into
    the input to filter.
    """

    def __init__(self, parent=None, input_widget=None):
        """Create the hidden list as a frameless child that never takes focus.

        Parameters
        ----------
        parent : QWidget, optional
            The widget the list floats in.
        input_widget : QWidget, optional
            The chat input; focus that reaches the list is sent there.
        """
        super().__init__(parent)
        # Spyder's own completion widget's flags: a child, not a window.
        self.setWindowFlags(Qt.SubWindow | Qt.FramelessWindowHint)
        # On the list *and* its viewport: QAbstractItemView.mousePressEvent
        # calls setFocus(), which would pull the caret out of the input when a
        # row is clicked.
        self.setFocusPolicy(Qt.NoFocus)
        self.viewport().setFocusPolicy(Qt.NoFocus)
        if input_widget is not None:
            # Belt and braces for Qt's internal setFocus() paths: anything
            # that does focus the list redirects to the input.
            self.setFocusProxy(input_widget)
        # A click on the list must not reach the transcript underneath it.
        self.setAttribute(Qt.WA_NoMousePropagation, True)
        # Rows of one height, picked one at a time, no sideways scrolling;
        # hidden until there is something to list.
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setUniformItemSizes(True)
        self.setSelectionMode(QListWidget.SingleSelection)
        self.hide()

    def content_size(self):
        """Return the size the list would like, capped at MAX_VISIBLE_ROWS."""
        rows = self.count()
        if not rows:
            return (0, 0)

        row_height = self.sizeHintForRow(0)
        visible = min(rows, MAX_VISIBLE_ROWS)
        # Frame plus the padding from the stylesheet; small and constant.
        chrome = 10
        return (self.sizeHintForColumn(0) + chrome, row_height * visible + chrome)


class SlashPopupController(QObject):
    """Own the popup's lifecycle: when it opens, what it lists, what it picks.

    Kept out of ``ChatWidget`` because it is a self-contained interaction with
    three collaborators -- the input, the list, and the pure rules in
    ``utils.slash_commands`` -- and the pane is large enough already.
    """

    def __init__(self, chat_input, host, skills_provider=None, mention_provider=None,
                 parent=None):
        """Create the popup over ``host`` and wire it to the chat input.

        Parameters
        ----------
        chat_input : ChatInput
            The input the user types "/" and "@" into.
        host : QWidget
            The widget the popup floats in.
        skills_provider : callable, optional
            Returns the current invocable skills.
        mention_provider : callable, optional
            Returns the file rows offered after "@".
        parent : QObject, optional
            The Qt parent.
        """
        super().__init__(parent)
        self._input = chat_input
        self._host = host
        # Called for the file rows when an @ mention is being typed: the same
        # list, keys and placement serve "/" commands and "@" files.
        self._mention_provider = mention_provider or (lambda: [])
        # Called for the current invocable skills. A callable rather than a
        # list because the set changes as scans finish and as the user
        # enrols things, and the popup must never show a stale list.
        self._skills_provider = skills_provider or (lambda: [])
        # Set while accepting a row. Writing the completed name into the input
        # emits textChanged, and the recompute that follows sees a half-built
        # state -- the new text, but the caret not yet moved past the token --
        # which reopens the list on the row just chosen. This is the one place
        # the controller writes to the document, so it is also the only place
        # that needs the guard.
        self._applying = False
        # The list itself; a click accepts the row like Enter does.
        self._popup = SlashPopup(host, input_widget=chat_input)
        self._popup.itemClicked.connect(lambda item: self.accept_current())

        # Consulted before the input's own Enter handling, so Enter can act
        # on the highlighted row while the list is open.
        chat_input.set_key_interceptor(self.handle_input_key)
        chat_input.textChanged.connect(self.recompute)
        # The popup never holds focus, so it cannot notice focus leaving on
        # its own; the input tells it. Without this, clicking into the
        # transcript would leave the list floating over it.
        chat_input.focus_lost.connect(self.close)

    @property
    def popup(self):
        """Return the list widget, for tests and the pane's resize handler."""
        return self._popup

    def set_theme_colors(self, dim_color, selection_color):
        """Give the delegate the two colours it paints with.

        The delegate draws everything itself, so it cannot pick these up from
        the stylesheet; the pane hands them over whenever it re-themes.
        """
        self._popup.setItemDelegate(
            SlashEntryDelegate(self._popup, dim_color, selection_color)
        )

    # --- opening, filtering, closing ----------------------------------

    def recompute(self):
        """Open, refilter or close the popup after the input changed.

        Connected to ``textChanged`` after the input's own auto-resize, so Qt
        runs the resize first and this reads a settled document. It only reads
        the document, so the one re-entrancy to guard against is the
        controller's own write while a row is being accepted.
        """
        if self._applying:
            return

        text = self._input.toPlainText()
        position = self._input.textCursor().position()
        token = resolve_slash_token(text, position)
        if token is not None:
            source = build_slash_entries(self._skills_provider())
        else:
            # Not a "/" command: an @ file mention, if the caret is on one.
            token = resolve_mention_token(text, position)
            if token is None:
                self.close()
                return
            source = self._mention_provider()

        entries = filter_slash_entries(source, token["filter_text"])
        if not entries:
            # Nothing matches: the list would be an empty box over the
            # transcript, which says less than the input itself does.
            self.close()
            return

        self._fill(entries)
        self._place()
        if not self._popup.isVisible():
            logger.debug("Opening the slash popup with %d entries", len(entries))
            self._popup.show()
        self._popup.raise_()

    def close(self):
        """Hide the popup if it is open."""
        if self._popup.isVisible():
            self._popup.hide()
            self._popup.clear()

    def _fill(self, entries):
        """Replace the rows, keeping the first one highlighted."""
        self._popup.clear()
        for entry in entries:
            item = QListWidgetItem()
            # The delegate paints from the roles; the plain text is set too so
            # accessibility tooling and tests have something to read.
            item.setText(entry["name"])
            item.setData(NAME_ROLE, self._format_name(entry))
            item.setData(DESCRIPTION_ROLE, entry.get("description", ""))
            item.setData(DETAIL_ROLE, entry.get("detail", ""))
            item.setData(ENTRY_ROLE, entry)
            self._popup.addItem(item)
        # Enter should always have an obvious target.
        self._popup.setCurrentRow(0)

    @staticmethod
    def _format_name(entry):
        """Return the name as it is typed, so the row matches the input."""
        prefix = MENTION_PREFIX if entry.get("kind") == "file" else SLASH_PREFIX
        return f"{prefix}{entry['name']}"

    def _place(self):
        """Position and size the popup from the pure geometry rules."""
        content = self._popup.content_size()
        anchor = self._input.geometry()
        bounds = self._host.rect()
        left, top, width, height = compute_popup_rect(
            (anchor.x(), anchor.y(), anchor.width(), anchor.height()),
            content,
            (bounds.x(), bounds.y(), bounds.width(), bounds.height()),
        )
        self._popup.setGeometry(left, top, width, height)

    def reposition_or_hide(self):
        """Re-place an open popup after the pane changed size.

        The input grows as the user types and the dock can be resized, both of
        which move the anchor the popup is placed against.
        """
        if self._popup.isVisible():
            self._place()

    # --- keyboard -----------------------------------------------------

    def handle_input_key(self, event):
        """Handle one key press for the open popup. Returns True if consumed.

        Only navigation and acceptance are taken, and only while the list is
        open. Printable keys and Backspace deliberately fall through to the
        input so the character lands in the document first and ``recompute``
        narrows the list afterwards -- character first, filter second, which
        is what makes the list feel like part of the input rather than
        something in front of it.
        """
        if not self._popup.isVisible():
            return False

        key = event.key()

        if key == Qt.Key_Escape:
            self.close()
            return True

        if key in (Qt.Key_Up, Qt.Key_Down, Qt.Key_PageUp, Qt.Key_PageDown):
            self._move_selection(key)
            return True

        if key in (Qt.Key_Return, Qt.Key_Enter):
            if event.modifiers() & Qt.ShiftModifier:
                # Shift+Enter is "new line", which means the user is writing a
                # message rather than picking from the list.
                self.close()
                return False
            return self.accept_current()

        if key == Qt.Key_Tab:
            return self.accept_current()

        return False

    def _move_selection(self, key):
        """Move the highlighted row, wrapping at both ends."""
        count = self._popup.count()
        if not count:
            return

        current = self._popup.currentRow()
        if key == Qt.Key_Up:
            target = (current - 1) % count
        elif key == Qt.Key_Down:
            target = (current + 1) % count
        elif key == Qt.Key_PageUp:
            target = max(0, current - MAX_VISIBLE_ROWS)
        else:
            target = min(count - 1, current + MAX_VISIBLE_ROWS)

        self._popup.setCurrentRow(target)

    def _accept_mention(self, path):
        """Replace the @ token at the caret with ``@path`` and a space."""
        text = self._input.toPlainText()
        token = resolve_mention_token(text, self._input.textCursor().position())
        if token is None:
            return False
        mention = f"{MENTION_PREFIX}{path} "
        self._applying = True
        try:
            self._input.setPlainText(text[: token["start"]] + mention + text[token["end"]:])
            cursor = self._input.textCursor()
            cursor.setPosition(token["start"] + len(mention))
            self._input.setTextCursor(cursor)
        finally:
            self._applying = False
        self.close()
        logger.debug("Mention of '%s' accepted", path)
        return True

    def accept_current(self):
        """Write the highlighted entry into the input. Returns True when done.

        Picking a row completes the text rather than executing anything. The
        user then presses Enter, and the submission goes through the same
        resolution a hand-typed name goes through, so the popup cannot become
        a second way to run a command that behaves differently from the first.
        """
        item = self._popup.currentItem()
        if item is None:
            return False

        entry = item.data(ENTRY_ROLE) or {}
        name = entry.get("name", "")
        if not name:
            return False
        if entry.get("kind") == "file":
            return self._accept_mention(name)

        token = resolve_slash_token(
            self._input.toPlainText(), self._input.textCursor().position()
        )

        # Replace just the token, keeping any arguments already typed after
        # it, so completing a half-typed name does not discard them. The
        # guard holds across both the text and the caret, because the popup
        # would otherwise reopen on the row just chosen.
        self._applying = True
        try:
            text = self._input.toPlainText()
            if token is None:
                replacement = f"{SLASH_PREFIX}{name} "
                self._input.setPlainText(replacement)
            else:
                head = text[: token["start"]]
                tail = text[token["end"]:]
                replacement = f"{head}{SLASH_PREFIX}{name}"
                if not tail.startswith(" "):
                    replacement = f"{replacement} "
                self._input.setPlainText(f"{replacement}{tail}")

            # Caret after the name, ready for arguments.
            cursor = self._input.textCursor()
            cursor.setPosition(
                min(len(replacement), len(self._input.toPlainText()))
            )
            self._input.setTextCursor(cursor)
        finally:
            self._applying = False

        self.close()

        logger.debug(
            "Slash entry '%s' accepted (%s)",
            name,
            "skill" if entry.get("kind") == ENTRY_KIND_SKILL else "command",
        )
        return True
