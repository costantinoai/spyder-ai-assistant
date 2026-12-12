"""Dialog for deleting one exchange from the active chat session."""

from __future__ import annotations

from qtpy.QtCore import Qt
from qtpy.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QVBoxLayout,
)
from spyder_ai_assistant.widgets.table_rows import current_record, select_row_by_data


class ExchangeDeleteDialog(QDialog):
    """Browse and delete one exchange from the active conversation."""

    def __init__(self, rows, session_title="", parent=None):
        """Build the exchange table, the preview and the buttons.

        Parameters
        ----------
        rows : list of dict
            One row per exchange (title, previews, status, exchange index).
        session_title : str
            The tab's title, shown under the header; empty hides the line.
        parent : QWidget, optional
            The Qt parent.
        """
        super().__init__(parent)
        self.setWindowTitle("Delete Exchange")
        self.resize(860, 520)

        # The exchanges shown, and the one chosen for deletion on close.
        self._rows = list(rows or [])
        self._selected_exchange_index = None

        # One column: header, tab name, table, preview, buttons.
        layout = QVBoxLayout(self)

        header = QLabel(
            "Delete one exchange from the active chat tab. "
            "The saved session, exports, and future regenerations will use "
            "the updated conversation."
        )
        header.setWordWrap(True)
        layout.addWidget(header)

        # Name the tab, so the user knows which conversation is edited.
        if session_title:
            title_label = QLabel(f"Tab: {session_title}")
            title_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
            layout.addWidget(title_label)

        layout.addWidget(self._build_exchange_table())

        # The full text of the selected exchange, plain and read-only.
        preview_title = QLabel("Selected exchange")
        layout.addWidget(preview_title)

        self.preview = QTextEdit(self)
        self.preview.setReadOnly(True)
        self.preview.setAcceptRichText(False)
        layout.addWidget(self.preview, stretch=1)

        layout.addLayout(self._build_buttons())

        # Fill the table; the first exchange is selected and previewed.
        self._populate_rows()
        self._on_selection_changed()

    def _build_exchange_table(self):
        """Create the read-only table with one exchange per row.

        Returns
        -------
        QTableWidget
            The table; selecting a row previews that exchange.
        """
        # Whole rows are selected, one at a time, and never edited in place;
        # a double click asks to delete the exchange.
        self.table = QTableWidget(0, 3, self)
        self.table.setHorizontalHeaderLabels(["Turn", "Preview", "Status"])
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.itemSelectionChanged.connect(self._on_selection_changed)
        self.table.itemDoubleClicked.connect(lambda _item: self._confirm_delete())
        return self.table

    def _build_buttons(self):
        """Create the Delete and Close buttons.

        Returns
        -------
        QHBoxLayout
            The button row.
        """
        # Delete on the left, Close on the right.
        button_layout = QHBoxLayout()
        self.delete_btn = QPushButton("Delete")
        self.close_btn = QPushButton("Close")
        self.close_btn.clicked.connect(self.reject)
        self.delete_btn.clicked.connect(self._confirm_delete)
        button_layout.addWidget(self.delete_btn)
        button_layout.addStretch()
        button_layout.addWidget(self.close_btn)
        return button_layout

    def selected_exchange_index(self):
        """Return the selected exchange index when the dialog closes."""
        return self._selected_exchange_index

    def select_exchange_index(self, exchange_index):
        """Select one exchange row programmatically by exchange index."""
        # False when no row carries that index.
        if not select_row_by_data(self.table, exchange_index):
            return False
        self._on_selection_changed()
        return True

    def request_delete(self):
        """Accept the dialog programmatically as if Delete were clicked."""
        self._confirm_delete()

    def _populate_rows(self):
        """Fill the table with exchange rows."""
        self.table.setRowCount(len(self._rows))
        # One row per exchange; the first cell carries the exchange index,
        # so a selected row maps back to its exchange.
        for row_index, row in enumerate(self._rows):
            turn_item = QTableWidgetItem(row.get("title", "Turn"))
            turn_item.setData(Qt.UserRole, row.get("exchange_index"))
            preview_item = QTableWidgetItem(row.get("user_preview", ""))
            preview_item.setToolTip(row.get("preview", ""))
            status_item = QTableWidgetItem(row.get("status", ""))
            for column, item in enumerate((turn_item, preview_item, status_item)):
                self.table.setItem(row_index, column, item)

        # Fit the columns, then select the first exchange, if any.
        self.table.resizeColumnsToContents()
        if self.table.rowCount():
            self.table.selectRow(0)

    def _current_row(self):
        """Return the currently selected exchange row payload."""
        return current_record(self.table, self._rows)

    def _on_selection_changed(self):
        """Refresh preview and button state for the current exchange."""
        row = self._current_row()
        has_row = row is not None
        # Delete needs a selected exchange; without one the preview says why.
        self.delete_btn.setEnabled(has_row)
        if not has_row:
            self.preview.setPlainText(
                "No deletable exchanges are available in this tab."
            )
            return
        self.preview.setPlainText(row.get("preview", ""))

    def _confirm_delete(self):
        """Require confirmation before deleting a chat exchange."""
        # Nothing to delete without a selected exchange.
        row = self._current_row()
        if row is None:
            return

        # Ask first; No is the default answer.
        reply = QMessageBox.question(
            self,
            "Delete Exchange",
            (
                f"Delete {row.get('title', 'this exchange')} from the active chat?\n\n"
                "This updates the saved session immediately."
            ),
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return

        # Record the choice for the caller, then close.
        self._selected_exchange_index = row.get("exchange_index")
        self.accept()
