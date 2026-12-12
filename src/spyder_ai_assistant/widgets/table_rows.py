"""Row lookups shared by the list dialogs (chat history, exchange deletion).

Both dialogs show one record per table row, keep the records in a list in the
same order, and store each record's id in the first cell's ``Qt.UserRole``.
"""

from __future__ import annotations

from qtpy.QtCore import Qt


def select_row_by_data(table, value):
    """Select the row whose first cell carries ``value``; return whether found.

    Parameters
    ----------
    table : QTableWidget
        The dialog's table.
    value : object
        The id stored in column 0 under ``Qt.UserRole``.

    Returns
    -------
    bool
        True when a row was selected.
    """
    # Scan the rows top to bottom; the first match is selected.
    for row in range(table.rowCount()):
        item = table.item(row, 0)
        if item is not None and item.data(Qt.UserRole) == value:
            table.selectRow(row)
            return True
    return False


def current_record(table, records):
    """Return the record of the table's current row, or None without one.

    Parameters
    ----------
    table : QTableWidget
        The dialog's table, filled from ``records`` in order.
    records : list
        The records shown, one per row.

    Returns
    -------
    object or None
        ``records[current row]``, or None when no valid row is current.
    """
    # -1 means no current row; a row past the list means the table and the
    # list are out of step, so neither has a record.
    row = table.currentRow()
    if row < 0 or row >= len(records):
        return None
    return records[row]
