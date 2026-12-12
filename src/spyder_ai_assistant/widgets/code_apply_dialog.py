"""Review a change hunk by hunk before it reaches the editor.

``HunkReviewDialog`` is the review itself. ``CodeApplyDialog`` adds where a
code block from the chat would go (the apply mode). The resulting change is
taken apart into hunks. Each hunk can be accepted or rejected;
nothing reaches the editor until the person presses the apply button, and
then only the accepted hunks do.
"""

from __future__ import annotations

from qtpy.QtCore import Qt
from qtpy.QtGui import QColor, QFont, QKeySequence, QSyntaxHighlighter, QTextCharFormat
from qtpy.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QPushButton,
    QShortcut,
    QVBoxLayout,
)

from spyder_ai_assistant.utils.code_apply import (
    APPLY_MODE_INSERT,
    APPLY_MODE_REPLACE,
    APPLY_MODE_REPLACE_DEFINITION,
    apply_hunks,
    build_code_apply_plan,
    find_definition_span,
    format_hunk_review,
    split_into_hunks,
)
from spyder_ai_assistant.utils.ui_stylesheet import apply_dialog_theme
from spyder_ai_assistant.utils.ui_tokens import (
    MONO_FONT_CANDIDATES,
    composite,
    readable_on,
    resolve_font,
    tint,
)

# Starting points for the review colours. Each is adjusted against the
# view's own background before use, so it reads in dark and in light.
_ADDED_COLOR = "#2ea043"
_REMOVED_COLOR = "#f85149"
# Block states the highlighter carries from a hunk's header to its lines.
_STATE_ACCEPTED = 1
_STATE_REJECTED = 2


class HunkReviewHighlighter(QSyntaxHighlighter):
    """Colour the review text: added and removed lines, and rejected hunks.

    The text comes from ``format_hunk_review``: a header per hunk starting
    with ``[x]`` or ``[ ]``, then lines with a ``+``, ``-`` or blank margin.
    A rejected hunk is drawn dimmed, so a glance shows what will not happen.
    """

    def __init__(self, document, background, foreground):
        """Derive readable colours from the view's own background.

        ``background`` and ``foreground`` are the colours the view is drawn
        with; added and removed lines are solved for contrast against that
        background, so one pair of starting colours serves every theme.
        """
        super().__init__(document)
        self._header = QTextCharFormat()
        self._header.setFontWeight(QFont.Bold)
        self._added = QTextCharFormat()
        self._added.setForeground(QColor(readable_on(_ADDED_COLOR, background)))
        self._removed = QTextCharFormat()
        self._removed.setForeground(QColor(readable_on(_REMOVED_COLOR, background)))
        # Half way between the text and its background: present, but quiet.
        dimmed = QColor(foreground)
        dimmed.setAlpha(120)
        self._dimmed = QTextCharFormat()
        self._dimmed.setForeground(dimmed)

    def highlightBlock(self, text):
        """Format one line, remembering which hunk state it belongs to."""
        if text.startswith(("[x]", "[ ]")):
            state = _STATE_ACCEPTED if text.startswith("[x]") else _STATE_REJECTED
            self.setCurrentBlockState(state)
            self.setFormat(0, len(text), self._header)
            return
        state = self.previousBlockState()
        # The blank line between two hunks belongs to neither.
        self.setCurrentBlockState(state if text else -1)
        if state == _STATE_REJECTED:
            self.setFormat(0, len(text), self._dimmed)
        elif text.startswith("+"):
            self.setFormat(0, len(text), self._added)
        elif text.startswith("-"):
            self.setFormat(0, len(text), self._removed)


class HunkReviewDialog(QDialog):
    """A change taken apart into hunks, each accepted or rejected.

    The shared part of every review: the count of changes that will be
    applied with "Accept all" and "Reject all", one checkable row per hunk,
    the hunks themselves in a fixed-pitch view, and the buttons. A subclass
    adds what is being changed above the review (``_build_target_section``)
    and calls ``_show_change`` with the text before and after.

    Nothing is applied here: the caller reads ``hunks()`` and
    ``accepted_hunk_indexes()`` once the dialog is accepted.
    """

    def __init__(self, *, title, header_text, tokens=None, parent=None):
        """Build the review: header, target section, hunk list, diff, buttons.

        The review is empty until the subclass calls ``_show_change``.

        Parameters
        ----------
        title : str
            The window title.
        header_text : str
            The sentence at the top saying what is reviewed.
        tokens : dict, optional
            Design tokens for the dialog's theme and the review colours.
        parent : QWidget, optional
            The Qt parent.
        """
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(920, 720)
        # The dialog themes itself, like the assistant's other dialogs, and
        # keeps the tokens: the review colours are solved against them.
        self._tokens = tokens
        apply_dialog_theme(self, tokens)
        # The change under review, filled by _show_change.
        self._before_text = ""
        self._apply_label = "Apply"
        self._hunks = []
        self._header_lines = []
        self._highlighter = None

        # One column, top to bottom.
        layout = QVBoxLayout(self)
        header = QLabel(header_text)
        header.setWordWrap(True)
        layout.addWidget(header)

        # What is changed, and how: the subclass's own section.
        self._build_target_section(layout)

        # A sentence on what accepting does, then the count and all/none.
        self.summary_label = QLabel("")
        self.summary_label.setWordWrap(True)
        layout.addWidget(self.summary_label)

        layout.addLayout(self._build_review_header())

        # One checkable row per hunk. A list gives the keyboard for free:
        # arrows move between changes and Space accepts or rejects the one
        # in focus.
        self.hunk_list = QListWidget(self)
        self.hunk_list.setAccessibleName("Changes to review")
        self.hunk_list.setMaximumHeight(96)
        self.hunk_list.itemChanged.connect(self._on_decision_changed)
        self.hunk_list.currentRowChanged.connect(self._scroll_to_hunk)
        layout.addWidget(self.hunk_list)

        # The hunks as text, taking the free height; then the keys that work
        # anywhere in the dialog, and the buttons.
        layout.addWidget(self._build_diff_view(), stretch=1)
        self._install_review_shortcuts()
        layout.addWidget(self._build_button_box())

    # --- building blocks ---------------------------------------------------
    def _build_diff_view(self):
        """Create the read-only, fixed-pitch view of the hunks.

        Returns
        -------
        QPlainTextEdit
            The view, unwrapped so code lines keep their shape.
        """
        self.diff_view = QPlainTextEdit(self)
        self.diff_view.setReadOnly(True)
        self.diff_view.setLineWrapMode(QPlainTextEdit.NoWrap)
        self.diff_view.setAccessibleName("The changes, line by line")
        # Code is reviewed as code: aligned, in a fixed-pitch font. A
        # widget-level rule, because the dialog's sheet gives every text box
        # the interface font and a plain setFont would lose to it.
        family = resolve_font(MONO_FONT_CANDIDATES, fallback="monospace")
        self.diff_view.setStyleSheet(f"QPlainTextEdit {{ font-family: '{family}'; }}")
        return self.diff_view

    def _build_button_box(self):
        """Create Ok (the apply button, renamed later) and Cancel.

        Returns
        -------
        QDialogButtonBox
            The buttons; ``apply_button`` is kept for relabelling.
        """
        self.button_box = QDialogButtonBox(
            QDialogButtonBox.Cancel | QDialogButtonBox.Ok,
            parent=self,
        )
        self.button_box.accepted.connect(self.accept)
        self.button_box.rejected.connect(self.reject)
        self.apply_button = self.button_box.button(QDialogButtonBox.Ok)
        return self.button_box

    def _build_target_section(self, layout):
        """Add the widgets that say what is being changed. Subclasses fill it."""

    def _build_review_header(self):
        """The row above the changes: how many will be applied, and all/none."""
        row = QHBoxLayout()
        self.review_label = QLabel("")
        row.addWidget(self.review_label, stretch=1)
        self.accept_all_button = QPushButton("Accept all", self)
        self.accept_all_button.setToolTip("Accept every change (Ctrl+Shift+A)")
        self.accept_all_button.clicked.connect(lambda: self._set_all(Qt.Checked))
        self.reject_all_button = QPushButton("Reject all", self)
        self.reject_all_button.setToolTip("Reject every change (Ctrl+Shift+R)")
        self.reject_all_button.clicked.connect(lambda: self._set_all(Qt.Unchecked))
        row.addWidget(self.accept_all_button)
        row.addWidget(self.reject_all_button)
        return row

    def _install_review_shortcuts(self):
        """Keys that work wherever the focus is inside the dialog.

        The dialog is modal, so these cannot collide with Spyder's own
        shortcuts. Moving between changes mirrors the up and down controls
        other editors put on a pending edit.
        """
        bindings = (
            ("Alt+Down", lambda: self._step_hunk(1)),
            ("Alt+Up", lambda: self._step_hunk(-1)),
            ("Ctrl+Shift+A", lambda: self._set_all(Qt.Checked)),
            ("Ctrl+Shift+R", lambda: self._set_all(Qt.Unchecked)),
        )
        for keys, action in bindings:
            shortcut = QShortcut(QKeySequence(keys), self)
            shortcut.setContext(Qt.WidgetWithChildrenShortcut)
            shortcut.activated.connect(action)

    # --- what the caller reads back ----------------------------------------
    def hunks(self):
        """The hunks of the change currently shown, in document order."""
        return list(self._hunks)

    def accepted_hunk_indexes(self):
        """Indexes of the hunks the person has left accepted."""
        return {
            self._hunks[row]["index"]
            for row in range(self.hunk_list.count())
            if self.hunk_list.item(row).checkState() == Qt.Checked
        }

    def all_accepted(self):
        """True when nothing was rejected, which is also true of no hunks.

        A caller can then apply the change the way it would without a
        review; the apply dialog relies on that, so cursor placement and
        the MCP tools' behaviour are untouched by the review.
        """
        return len(self.accepted_hunk_indexes()) == len(self._hunks)

    def result_text(self):
        """The text as it will read once the accepted hunks are applied."""
        return apply_hunks(self._before_text, self._hunks, self.accepted_hunk_indexes())

    # --- showing a change ----------------------------------------------------
    def _show_change(self, before_text, after_text, apply_label):
        """Take a change apart into hunks and show each one accepted.

        ``apply_label`` is the button's text while every hunk is accepted.
        A new change replaces the previous one, so earlier decisions do not
        carry over.
        """
        self._before_text = before_text or ""
        self._apply_label = apply_label
        self._hunks = split_into_hunks(self._before_text, after_text)
        # Filling the list must not be read as the person deciding.
        self.hunk_list.blockSignals(True)
        self.hunk_list.clear()
        for number, hunk in enumerate(self._hunks, start=1):
            item = QListWidgetItem(self._hunk_row_text(number, hunk))
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Checked)
            self.hunk_list.addItem(item)
        self.hunk_list.blockSignals(False)
        if self._hunks:
            self.hunk_list.setCurrentRow(0)
        self._render_review()

    def _hunk_row_text(self, number, hunk):
        """One line naming a hunk: where it is and how much it changes."""
        parts = []
        if hunk["before_count"]:
            parts.append(f"{hunk['before_count']} removed")
        if hunk["after_count"]:
            parts.append(f"{hunk['after_count']} added")
        return (
            f"Change {number} of {len(self._hunks)} \u00b7 "
            f"line {hunk['before_start']} \u00b7 {', '.join(parts)}"
        )

    def _render_review(self):
        """Show the hunks with their current decisions, and what Apply will do."""
        accepted = self.accepted_hunk_indexes()
        if self._hunks:
            text, self._header_lines = format_hunk_review(
                self._before_text, self._hunks, accepted
            )
        else:
            text, self._header_lines = "(no changes)", []
        if self._highlighter is None:
            self._highlighter = HunkReviewHighlighter(
                self.diff_view.document(), *self._review_colours()
            )
        position = self.diff_view.verticalScrollBar().value()
        self.diff_view.setPlainText(text)
        self.diff_view.verticalScrollBar().setValue(position)

        total = len(self._hunks)
        self.review_label.setText(
            f"{len(accepted)} of {total} changes will be applied"
            if total
            else "Nothing to review"
        )
        # With everything accepted the button keeps the wording people know;
        # a partial apply says so, and an empty one cannot be confirmed.
        if len(accepted) == total:
            self.apply_button.setText(self._apply_label)
        else:
            self.apply_button.setText(f"Apply {len(accepted)} of {total} changes")
        self.apply_button.setEnabled(total == 0 or bool(accepted))

    def _review_colours(self):
        """Background and text colour the review text is drawn with.

        A stylesheet's colours do not show up in a widget's palette, so for
        a themed dialog they are taken from the tokens: the sheet gives
        text boxes a faint tint of the text colour over the dialog's pane.
        An unthemed dialog is drawn from the palette, which is then right.
        """
        if self._tokens is not None:
            background = composite(tint(self._tokens.text, 0.06), self._tokens.pane)
            return background.name(), QColor(self._tokens.text)
        palette = self.diff_view.palette()
        return (
            palette.color(self.diff_view.backgroundRole()).name(),
            palette.color(self.diff_view.foregroundRole()),
        )

    # --- decisions -------------------------------------------------------------
    def _on_decision_changed(self, _item):
        """A hunk was accepted or rejected: redraw the review."""
        self._render_review()

    def _set_all(self, state):
        """Accept or reject every hunk in one step, with one redraw."""
        self.hunk_list.blockSignals(True)
        for row in range(self.hunk_list.count()):
            self.hunk_list.item(row).setCheckState(state)
        self.hunk_list.blockSignals(False)
        self._render_review()

    def _step_hunk(self, step):
        """Move to the next or previous hunk, stopping at the ends."""
        if not self._hunks:
            return
        row = min(max(self.hunk_list.currentRow() + step, 0), len(self._hunks) - 1)
        self.hunk_list.setCurrentRow(row)

    def _scroll_to_hunk(self, row):
        """Bring the hunk chosen in the list to the top of the review text."""
        if not 0 <= row < len(self._header_lines):
            return
        block = self.diff_view.document().findBlockByNumber(self._header_lines[row])
        cursor = self.diff_view.textCursor()
        cursor.setPosition(block.position())
        self.diff_view.setTextCursor(cursor)
        self.diff_view.centerCursor()


class CodeApplyDialog(HunkReviewDialog):
    """Preview one editor mutation before applying chat-generated code."""

    def __init__(
        self,
        *,
        filename,
        document_text,
        code,
        cursor_position,
        selection_start,
        selection_end,
        default_mode=None,
        tokens=None,
        parent=None,
    ):
        """Build the preview of applying ``code`` to the editor's text.

        Parameters
        ----------
        filename : str
            The editor's file name; "Untitled" when empty.
        document_text : str
            The editor's whole text.
        code : str
            The code from the chat.
        cursor_position, selection_start, selection_end : int
            The editor's cursor and selection, as Qt positions.
        default_mode : str, optional
            The apply mode the caller prefers, used when it is on offer.
        tokens : dict, optional
            Design tokens for the dialog's look.
        parent : QWidget, optional
            The Qt parent.
        """
        # The editor state is stored first: the base class builds the target
        # section, which reads it.
        self._filename = filename or "Untitled"
        self._document_text = document_text or ""
        self._code = code or ""
        self._cursor_position = int(cursor_position or 0)
        self._selection_start = int(selection_start or 0)
        self._selection_end = int(selection_end or 0)
        self._has_selection = self._selection_end > self._selection_start
        # A whole rewritten def/class that already exists in the file is the
        # most common shape of a chat answer; offer to replace it in place.
        self._definition = find_definition_span(self._document_text, self._code)
        # The mode the dialog opens on, from the editor and the caller.
        self._default_mode = self._opening_mode(default_mode)

        # The base builds the review around the target section below.
        super().__init__(
            title="Apply Code",
            header_text=(
                "Review the proposed editor change before mutating the file. "
                "The preview uses the current editor text, cursor, and selection."
            ),
            tokens=tokens,
            parent=parent,
        )

        # Open on the chosen mode and show its preview.
        self.mode_combo.setCurrentIndex(self.mode_combo.findData(self._default_mode))
        self._refresh_preview()
        # Connected only now, so building the combo does not redraw early.
        self.mode_combo.currentIndexChanged.connect(self._refresh_preview)

    def _opening_mode(self, default_mode):
        """Return the apply mode the dialog opens on.

        Parameters
        ----------
        default_mode : str or None
            The mode the caller asks for, if any.

        Returns
        -------
        str
            One of the apply modes this editor state offers.
        """
        # The mode the dialog opens on is read from the editor: a selection
        # is the clearest statement of where the code should go, then a
        # definition of the same name, then the cursor.
        if self._has_selection:
            mode = APPLY_MODE_REPLACE
        elif self._definition:
            mode = APPLY_MODE_REPLACE_DEFINITION
        else:
            mode = APPLY_MODE_INSERT
        # A caller may ask for a mode, and gets it when that mode is on
        # offer. It used to be applied unconditionally with "insert" as the
        # parameter's default, which overrode the choice above every time:
        # a rewritten function always opened on "Insert at cursor".
        available = {APPLY_MODE_INSERT}
        if self._has_selection:
            available.add(APPLY_MODE_REPLACE)
        if self._definition:
            available.add(APPLY_MODE_REPLACE_DEFINITION)
        if default_mode in available:
            mode = default_mode
        return mode

    def _build_target_section(self, layout):
        """The file, whether text is selected, and where the code goes."""
        metadata_group = QGroupBox("Target", self)
        metadata_form = QFormLayout(metadata_group)
        self.file_label = QLabel(self._filename)
        self.selection_label = QLabel(
            "Selection detected" if self._has_selection else "No active selection"
        )
        self.mode_combo = QComboBox(self)
        self.mode_combo.addItem("Insert at cursor", APPLY_MODE_INSERT)
        if self._has_selection:
            self.mode_combo.addItem("Replace selection", APPLY_MODE_REPLACE)
        if self._definition:
            self.mode_combo.addItem(
                f"Replace {self._definition['kind']} {self._definition['name']} "
                f"(lines {self._definition['start_line']}-{self._definition['end_line']})",
                APPLY_MODE_REPLACE_DEFINITION,
            )
        metadata_form.addRow("File", self.file_label)
        metadata_form.addRow("Selection", self.selection_label)
        metadata_form.addRow("Mode", self.mode_combo)
        layout.addWidget(metadata_group)

    def selected_plan(self):
        """Return the currently displayed apply plan."""
        return build_code_apply_plan(
            document_text=self._document_text,
            code=self._code,
            cursor_position=self._cursor_position,
            selection_start=self._selection_start,
            selection_end=self._selection_end,
            requested_mode=self.mode_combo.currentData(),
        )

    def select_mode(self, mode):
        """Select one apply mode programmatically."""
        index = self.mode_combo.findData(mode)
        if index < 0:
            return False
        self.mode_combo.setCurrentIndex(index)
        self._refresh_preview()
        return True

    def _refresh_preview(self):
        """Rebuild the plan and its hunks when the apply mode changes.

        A new mode is a new change, so earlier decisions do not carry over:
        every hunk of it starts accepted, as the dialog opens.
        """
        plan = self.selected_plan()
        # One sentence saying where the code goes. The mode is in the combo
        # above and the code is in the review below, so repeating them here
        # only took room from the review.
        self.summary_label.setText(plan["note"])
        self._show_change(
            plan["document_text"], plan["updated_text"], plan["mode_label"]
        )
