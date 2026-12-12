"""Session history browser dialog for the chat pane."""

from __future__ import annotations

from qtpy.QtCore import Qt
from qtpy.QtGui import QPalette
from qtpy.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QVBoxLayout,
)

from spyder_ai_assistant.utils.chat_persistence import (
    filter_chat_session_history_rows,
)
from spyder_ai_assistant.widgets.table_rows import current_record, select_row_by_data


class SessionHistoryDialog(QDialog):
    """Browse, reopen, duplicate, or delete saved chat sessions."""

    def __init__(self, rows, scope_info, parent=None):
        """Build the browser over the saved sessions and select the first one.

        Parameters
        ----------
        rows : list of dict
            One history row per saved session (title, preview, mode,
            update time, message count, open flag, session id).
        scope_info : dict
            ``scope_label`` (which history this is) and ``storage_path``
            (where it is saved), shown at the top.
        parent : QWidget, optional
            The Qt parent.
        """
        super().__init__(parent)
        self.setWindowTitle("Chat History")
        self.resize(860, 520)

        # The full list, the filtered list shown, and the choice made on close.
        self._all_rows = list(rows or [])
        self._visible_rows = []
        self._selected_action = ""
        self._selected_session_id = ""

        # Without scope information the history is the global one.
        scope_label = (scope_info or {}).get("scope_label", "Global")
        storage_path = (scope_info or {}).get("storage_path", "")

        # One column: scope and path, filters, table, preview, buttons.
        layout = QVBoxLayout(self)

        self._build_scope_header(layout, scope_label, storage_path)
        layout.addLayout(self._build_filter_controls())
        layout.addWidget(self._build_session_table())
        self._build_preview(layout)
        layout.addLayout(self._build_action_buttons())

        # Show the rows for the default filters and select the first one.
        self._apply_filters()
        self._on_selection_changed()

    def _build_scope_header(self, layout, scope_label, storage_path):
        """Add the scope line and, when known, the dimmed storage path.

        Parameters
        ----------
        layout : QVBoxLayout
            The dialog's layout.
        scope_label : str
            Which history is shown (global or a project).
        storage_path : str
            Where the history is saved; empty hides the line.
        """
        # Both lines are selectable, so the path can be copied.
        header_label = QLabel(f"Scope: {scope_label}")
        header_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        layout.addWidget(header_label)

        if storage_path:
            path_label = QLabel(storage_path)
            path_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
            # Dimmed through the palette rather than a fixed grey. This was
            # "color: #666", which ignores the interface theme entirely and
            # is close to unreadable on a dark one.
            dimmed_palette = path_label.palette()
            dimmed_text = dimmed_palette.color(QPalette.WindowText)
            dimmed_text.setAlpha(160)
            dimmed_palette.setColor(QPalette.WindowText, dimmed_text)
            path_label.setPalette(dimmed_palette)
            layout.addWidget(path_label)

    def _build_filter_controls(self):
        """Create the search box, the status and sort combos and the row count.

        Returns
        -------
        QHBoxLayout
            The filter row; every change re-filters the table.
        """
        controls = QHBoxLayout()
        self.search_edit = QLineEdit(self)
        self.search_edit.setPlaceholderText("Search title, preview, or mode")
        self.search_edit.textChanged.connect(self._apply_filters)
        # Which sessions: all, the ones open as tabs, or only saved ones.
        self.status_combo = QComboBox(self)
        self.status_combo.addItem("All sessions", "all")
        self.status_combo.addItem("Open tabs", "open")
        self.status_combo.addItem("Saved only", "saved")
        self.status_combo.currentIndexChanged.connect(self._apply_filters)
        # Sort order, each keyed by the id the history filter understands.
        self.sort_combo = QComboBox(self)
        self.sort_combo.addItem("Updated (newest)", "updated_desc")
        self.sort_combo.addItem("Updated (oldest)", "updated_asc")
        self.sort_combo.addItem("Title (A-Z)", "title_asc")
        self.sort_combo.addItem("Messages (most)", "messages_desc")
        self.sort_combo.currentIndexChanged.connect(self._apply_filters)
        self.count_label = QLabel("")
        # The search box takes the free width.
        controls.addWidget(self.search_edit, stretch=1)
        controls.addWidget(self.status_combo)
        controls.addWidget(self.sort_combo)
        controls.addWidget(self.count_label)
        return controls

    def _build_session_table(self):
        """Create the read-only table with one saved session per row.

        Returns
        -------
        QTableWidget
            The table; a double click opens the session.
        """
        # Whole rows are selected, one at a time, and never edited in place.
        self.table = QTableWidget(0, 5, self)
        self.table.setHorizontalHeaderLabels(
            ["Title", "Mode", "Updated", "Messages", "Status"]
        )
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.itemSelectionChanged.connect(self._on_selection_changed)
        self.table.itemDoubleClicked.connect(lambda _item: self._accept_action("open"))
        return self.table

    def _build_preview(self, layout):
        """Add the preview title, the metadata line and the preview text.

        Parameters
        ----------
        layout : QVBoxLayout
            The dialog's layout.
        """
        preview_title = QLabel("Preview")
        layout.addWidget(preview_title)
        self.preview_meta = QLabel("")
        self.preview_meta.setWordWrap(True)
        self.preview_meta.setTextInteractionFlags(Qt.TextSelectableByMouse)
        layout.addWidget(self.preview_meta)

        # Plain, read-only text that takes the remaining height.
        self.preview = QTextEdit(self)
        self.preview.setReadOnly(True)
        self.preview.setAcceptRichText(False)
        layout.addWidget(self.preview, stretch=1)

    def _build_action_buttons(self):
        """Create Open, Duplicate and Delete on the left and Close on the right.

        Returns
        -------
        QHBoxLayout
            The button row.
        """
        button_layout = QHBoxLayout()
        self.open_btn = QPushButton("Open")
        self.duplicate_btn = QPushButton("Duplicate")
        self.delete_btn = QPushButton("Delete")
        self.close_btn = QPushButton("Close")
        # Open and Duplicate close the dialog with that action; Delete asks
        # first.
        self.close_btn.clicked.connect(self.reject)
        self.open_btn.clicked.connect(lambda: self._accept_action("open"))
        self.duplicate_btn.clicked.connect(lambda: self._accept_action("duplicate"))
        self.delete_btn.clicked.connect(self._confirm_delete)
        for button in (
                self.open_btn,
                self.duplicate_btn,
                self.delete_btn):
            button_layout.addWidget(button)
        # Close sits on the far right, apart from the session actions.
        button_layout.addStretch()
        button_layout.addWidget(self.close_btn)
        return button_layout

    def selected_action(self):
        """Return the action chosen when the dialog closed."""
        return self._selected_action

    def selected_session_id(self):
        """Return the selected session id when the dialog closed."""
        return self._selected_session_id

    def visible_rows(self):
        """Return the rows currently visible after filtering."""
        return [dict(row) for row in self._visible_rows]

    def select_session_id(self, session_id):
        """Select one session row programmatically by id."""
        # False when the session is not among the visible rows.
        if not select_row_by_data(self.table, session_id):
            return False
        self._on_selection_changed()
        return True

    def request_action(self, action):
        """Accept the dialog programmatically with one action."""
        self._accept_action(action)

    def set_search_text(self, text):
        """Set the search box programmatically."""
        self.search_edit.setText(str(text or ""))

    def set_status_filter(self, status_filter):
        """Set the status filter programmatically."""
        # Find the entry by its key; False when the key is unknown.
        for index in range(self.status_combo.count()):
            if self.status_combo.itemData(index) == status_filter:
                self.status_combo.setCurrentIndex(index)
                return True
        return False

    def set_sort_key(self, sort_key):
        """Set the sort mode programmatically."""
        # Find the entry by its key; False when the key is unknown.
        for index in range(self.sort_combo.count()):
            if self.sort_combo.itemData(index) == sort_key:
                self.sort_combo.setCurrentIndex(index)
                return True
        return False

    def _apply_filters(self):
        """Rebuild the table from the current filter state."""
        # Remember the selected session, to keep it selected if still shown.
        selected_session_id = ""
        row = self._current_row()
        if row is not None:
            selected_session_id = row.get("session_id", "")

        # Filter and sort with the shared history rules, then redraw.
        self._visible_rows = filter_chat_session_history_rows(
            self._all_rows,
            search_text=self.search_edit.text(),
            status_filter=self.status_combo.currentData(),
            sort_key=self.sort_combo.currentData(),
        )
        self._populate_rows()
        self.count_label.setText(f"{len(self._visible_rows)} shown")

        # Reselect the remembered session, else the first row, if any.
        if selected_session_id and self.select_session_id(selected_session_id):
            return
        if self.table.rowCount():
            self.table.selectRow(0)
        self._on_selection_changed()

    def _populate_rows(self):
        """Fill the table with session history rows."""
        self.table.setRowCount(len(self._visible_rows))
        # One row per session; the title cell carries the session id, so a
        # selection can be mapped back to its session.
        for row_index, row in enumerate(self._visible_rows):
            title_item = QTableWidgetItem(row.get("title", "Untitled chat"))
            title_item.setData(Qt.UserRole, row.get("session_id", ""))
            title_item.setToolTip(row.get("preview", ""))
            mode_item = QTableWidgetItem(row.get("prompt_preset_label", "Coding"))
            updated_item = QTableWidgetItem(row.get("updated_label", ""))
            messages_item = QTableWidgetItem(str(row.get("message_count", 0)))
            status_item = QTableWidgetItem("Open" if row.get("is_open") else "Saved")
            # Place the five cells in column order.
            for column, item in enumerate(
                    (
                        title_item,
                        mode_item,
                        updated_item,
                        messages_item,
                        status_item,
                    )):
                self.table.setItem(row_index, column, item)

        self.table.resizeColumnsToContents()

    def _current_row(self):
        """Return the currently selected history row payload."""
        return current_record(self.table, self._visible_rows)

    def _on_selection_changed(self):
        """Refresh the preview and button state from the current row."""
        row = self._current_row()
        has_row = row is not None
        # The session actions need a selected session.
        self.open_btn.setEnabled(has_row)
        self.duplicate_btn.setEnabled(has_row)
        self.delete_btn.setEnabled(has_row)
        # Without a selection, say why the preview is empty: nothing picked,
        # or nothing matches the filters.
        if not has_row:
            if self._visible_rows:
                self.preview.setPlainText("Select a saved session to preview it.")
                self.preview_meta.setText("")
            else:
                self.preview.setPlainText(
                    "No matching chat sessions are visible for the current filters."
                )
                self.preview_meta.setText("Adjust the search or filters to broaden the list.")
            return
        # The metadata line, then the session's preview text.
        self.preview_meta.setText(
            "Mode: {mode} | Updated: {updated} | Messages: {count} | {status}".format(
                mode=row.get("prompt_preset_label", "Coding"),
                updated=row.get("updated_label", ""),
                count=row.get("message_count", 0),
                status="Open" if row.get("is_open") else "Saved",
            )
        )
        self.preview.setPlainText(row.get("preview", ""))

    def _accept_action(self, action):
        """Close the dialog and report one selected action."""
        # Nothing to act on without a selected session.
        row = self._current_row()
        if row is None:
            return
        # Record the choice for the caller, then close.
        self._selected_action = action
        self._selected_session_id = row.get("session_id", "")
        self.accept()

    def _confirm_delete(self):
        """Require confirmation before deleting a saved session."""
        row = self._current_row()
        if row is None:
            return

        # Ask with the session's title; No is the default answer.
        title = row.get("title", "Untitled chat")
        reply = QMessageBox.question(
            self,
            "Delete Chat Session",
            (
                f"Delete the saved chat session '{title}'?\n\n"
                "If this session is currently open, its tab will be closed too."
            ),
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if reply == QMessageBox.Yes:
            self._accept_action("delete")
