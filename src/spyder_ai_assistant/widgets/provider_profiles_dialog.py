"""Dialog for managing named chat-provider profiles."""

from __future__ import annotations

from qtpy.QtCore import Qt
from qtpy.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from spyder_ai_assistant.utils.provider_profiles import (
    PROVIDER_KIND_OPENAI_COMPATIBLE,
    compatible_api_url,
    describe_api_key_problem,
    describe_base_url_problem,
    describe_custom_headers_problem,
    make_provider_profile,
)


class ProviderProfilesDialog(QDialog):
    """Manage named OpenAI-compatible chat profiles."""

    def __init__(
        self, profiles=None, diagnostics=None, parent=None, connection_tester=None
    ):
        """Build the profile table and the edit form, then select the first profile.

        Parameters
        ----------
        profiles : list of dict, optional
            The saved provider profiles; copied, so Cancel discards edits.
        diagnostics : list of dict, optional
            The latest status record per profile, keyed by ``profile_id``.
        parent : QWidget, optional
            The Qt parent.
        connection_tester : callable, optional
            ``tester(profile, on_result)`` that probes one endpoint off the
            GUI thread; without it the Test button stays disabled.
        """
        super().__init__(parent)
        self.setWindowTitle("Provider Profiles")
        self.resize(980, 620)

        # Work on copies; diagnostics are indexed by profile id for lookup.
        self._profiles = [dict(profile) for profile in (profiles or [])]
        self._diagnostics = {
            record.get("profile_id", ""): dict(record)
            for record in (diagnostics or [])
            if record.get("profile_id")
        }
        self._updating_form = False
        # Called as tester(profile, on_result). The probe runs off the GUI
        # thread, so the result arrives later; this dialog is modal and
        # would otherwise freeze for the whole request.
        self._connection_tester = connection_tester
        # Last probe outcome per profile id, so switching rows shows the
        # result that belongs to the row rather than the last one tested.
        self._test_results = {}
        self._test_in_flight = ""
        # A probe can outlive the dialog; see _on_test_result.
        self._closed = False

        # One column: intro, the profile table and its buttons, the form for
        # the selected profile, then Save and Cancel.
        layout = QVBoxLayout(self)

        intro = QLabel(
            "Manage named OpenAI-compatible endpoints here. "
            "These profiles are used by the shared chat and completion "
            "model selectors."
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)

        layout.addWidget(self._build_profile_table())
        layout.addLayout(self._build_table_buttons())
        layout.addWidget(self._build_profile_form())
        layout.addWidget(self._build_button_box())

        # Fill the table and load the first profile, if any, into the form.
        self._populate_rows()
        if self._profiles:
            self.table.selectRow(0)
        self._on_selection_changed()

    def _build_profile_table(self):
        """Create the read-only table listing one profile per row.

        Returns
        -------
        QTableWidget
            The table; selecting a row loads that profile into the form.
        """
        # Four columns; whole rows are selected, one at a time, and cells
        # are never edited in place (the form below does the editing).
        self.table = QTableWidget(0, 4, self)
        self.table.setHorizontalHeaderLabels(
            ["Profile", "Endpoint", "Enabled", "Status"]
        )
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.itemSelectionChanged.connect(self._on_selection_changed)
        return self.table

    def _build_table_buttons(self):
        """Create the New, Duplicate and Delete buttons under the table.

        Returns
        -------
        QHBoxLayout
            The button row, aligned to the left.
        """
        # The buttons are parented when the row joins the dialog's layout.
        button_row = QHBoxLayout()
        self.new_btn = QPushButton("New")
        self.duplicate_btn = QPushButton("Duplicate")
        self.delete_btn = QPushButton("Delete")
        self.new_btn.clicked.connect(self._create_profile)
        self.duplicate_btn.clicked.connect(self._duplicate_profile)
        self.delete_btn.clicked.connect(self._delete_profile)
        # Left-aligned, with the free space after them.
        button_row.addWidget(self.new_btn)
        button_row.addWidget(self.duplicate_btn)
        button_row.addWidget(self.delete_btn)
        button_row.addStretch()
        return button_row

    def _build_profile_form(self):
        """Create the form that edits the selected profile.

        Every field stores its value back into the profile as it changes;
        the notes under Base URL and API key appear only for a value that
        cannot work.

        Returns
        -------
        QGroupBox
            The "Selected profile" group.
        """
        form_group = QGroupBox("Selected profile", self)
        form = QFormLayout(form_group)
        # Each edit is written back to the selected profile at once.
        self.enabled_checkbox = QCheckBox("Enabled", self)
        self.enabled_checkbox.toggled.connect(self._store_current_profile)
        self.name_edit = QLineEdit(self)
        self.name_edit.textChanged.connect(self._store_current_profile)
        self.base_url_edit = QLineEdit(self)
        self.base_url_edit.textChanged.connect(self._store_current_profile)
        self.api_key_edit = QLineEdit(self)
        self.api_key_edit.setEchoMode(QLineEdit.Password)
        self.api_key_edit.textChanged.connect(self._store_current_profile)
        # One ``Name: value`` pair per line; sent with every request the
        # profile makes. A multi-line box because a header set is easier to
        # paste and read as lines than as one long string.
        self.custom_headers_edit = QPlainTextEdit(self)
        self.custom_headers_edit.setPlaceholderText("Name: value")
        self.custom_headers_edit.setFixedHeight(64)
        # Tab moves on to the next field, as in the rest of the form.
        self.custom_headers_edit.setTabChangesFocus(True)
        self.custom_headers_edit.textChanged.connect(self._store_current_profile)
        # Read-only diagnostics from the last model refresh, selectable to copy.
        self.status_label = QLabel("")
        self.status_label.setWordWrap(True)
        self.status_label.setTextInteractionFlags(Qt.TextSelectableByMouse)

        # Inline notes, shown only when the current value cannot work. A
        # malformed endpoint used to fail silently: the model list simply
        # came back empty with nothing said about why.
        self.base_url_note_label = QLabel(form_group)
        self.base_url_note_label.setWordWrap(True)
        self.base_url_note_label.setVisible(False)
        self.api_key_note_label = QLabel(form_group)
        self.api_key_note_label.setWordWrap(True)
        self.api_key_note_label.setVisible(False)
        self.headers_note_label = QLabel(form_group)
        self.headers_note_label.setWordWrap(True)
        self.headers_note_label.setVisible(False)

        # "Test connection" answers the question the diagnostics row cannot:
        # whether the endpoint being edited right now actually responds.
        self.test_btn = QPushButton("Test connection", form_group)
        self.test_btn.clicked.connect(self._test_connection)
        self.test_result_label = QLabel("", form_group)
        self.test_result_label.setWordWrap(True)
        self.test_result_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        test_row = QHBoxLayout()
        test_row.addWidget(self.test_btn)
        test_row.addStretch()

        # Each note row sits right under the field it explains.
        form.addRow(self.enabled_checkbox)
        form.addRow("Name", self.name_edit)
        form.addRow("Base URL", self.base_url_edit)
        form.addRow("", self.base_url_note_label)
        form.addRow("API Key", self.api_key_edit)
        form.addRow("", self.api_key_note_label)
        form.addRow("Custom Headers", self.custom_headers_edit)
        form.addRow("", self.headers_note_label)
        form.addRow("Diagnostics", self.status_label)
        form.addRow("", test_row)
        form.addRow("Test result", self.test_result_label)
        return form_group

    def _build_button_box(self):
        """Create the Save and Cancel buttons.

        Returns
        -------
        QDialogButtonBox
            The button box; the caller reads ``selected_profiles`` on Save.
        """
        self.button_box = QDialogButtonBox(
            QDialogButtonBox.Cancel | QDialogButtonBox.Save,
            parent=self,
        )
        # Save and Cancel close the dialog; the caller decides what to keep.
        self.button_box.accepted.connect(self.accept)
        self.button_box.rejected.connect(self.reject)
        return self.button_box

    def selected_profiles(self):
        """Return the normalized profile list when the dialog closes."""
        # Flush the form first, so an edit still being typed is included.
        self._store_current_profile()
        return [dict(profile) for profile in self._profiles]

    def replace_profiles(self, profiles):
        """Replace the entire profile list programmatically."""
        # Same reset as on opening: refill the table, select the first row.
        self._profiles = [dict(profile) for profile in (profiles or [])]
        self._populate_rows()
        if self._profiles:
            self.table.selectRow(0)
        self._on_selection_changed()

    def add_profile(
        self, *, label, base_url, api_key="", custom_headers="", enabled=True
    ):
        """Create one profile programmatically and select it."""
        # Build a normalized profile with a fresh id, then show it selected.
        profile = make_provider_profile(
            label=label,
            provider_kind=PROVIDER_KIND_OPENAI_COMPATIBLE,
            base_url=base_url,
            api_key=api_key,
            custom_headers=custom_headers,
            enabled=enabled,
        )
        self._profiles.append(profile)
        self._populate_rows()
        self.table.selectRow(len(self._profiles) - 1)
        self._on_selection_changed()
        return profile["profile_id"]

    def select_profile_by_label(self, label):
        """Select one profile row by label."""
        # The first profile with that label wins; False when none matches.
        for row_index, profile in enumerate(self._profiles):
            if profile.get("label") == label:
                self.table.selectRow(row_index)
                self._on_selection_changed()
                return True
        return False

    def update_selected_profile(
        self,
        *,
        label=None,
        base_url=None,
        api_key=None,
        custom_headers=None,
        enabled=None,
    ):
        """Update the currently selected profile programmatically."""
        # Nothing to update without a selected profile.
        row = self._current_row()
        if row < 0:
            return False
        # Fill only the fields that were given, through the form widgets,
        # so the stored profile and the notes follow as for typed input.
        if label is not None:
            self.name_edit.setText(label)
        if base_url is not None:
            self.base_url_edit.setText(base_url)
        if api_key is not None:
            self.api_key_edit.setText(api_key)
        if custom_headers is not None:
            self.custom_headers_edit.setPlainText(custom_headers)
        if enabled is not None:
            self.enabled_checkbox.setChecked(bool(enabled))
        self._store_current_profile()
        return True

    def _populate_rows(self):
        """Refresh the table from the current in-memory profile list."""
        self.table.setRowCount(len(self._profiles))
        # One row per profile: label, endpoint, enabled flag, last status.
        for row_index, profile in enumerate(self._profiles):
            diagnostic = self._diagnostics.get(profile.get("profile_id", ""), {})
            items = [
                QTableWidgetItem(profile.get("label", "")),
                QTableWidgetItem(profile.get("base_url", "")),
                QTableWidgetItem("Yes" if profile.get("enabled") else "No"),
                QTableWidgetItem(diagnostic.get("status", "Not checked")),
            ]
            # Cells are display-only; the form below does the editing.
            for item in items:
                item.setFlags(item.flags() & ~Qt.ItemIsEditable)
            for column, item in enumerate(items):
                self.table.setItem(row_index, column, item)
        self.table.resizeColumnsToContents()

    def _current_row(self):
        """Return the current table row index."""
        row = self.table.currentRow()
        # -1 when nothing is selected or the table is out of step.
        if row < 0 or row >= len(self._profiles):
            return -1
        return row

    def _on_selection_changed(self):
        """Load the selected profile into the edit form."""
        row = self._current_row()
        has_profile = row >= 0
        # Duplicate and Delete need a selected profile.
        self.duplicate_btn.setEnabled(has_profile)
        self.delete_btn.setEnabled(has_profile)
        # Loading fires the widgets' change signals; the guard keeps them
        # from writing the half-loaded form back into the profile.
        self._updating_form = True
        try:
            # No selection: clear the form.
            if not has_profile:
                self.enabled_checkbox.setChecked(False)
                self.name_edit.clear()
                self.base_url_edit.clear()
                self.api_key_edit.clear()
                self.custom_headers_edit.clear()
                self.status_label.setText("No profile selected.")
                self.test_result_label.setText("")
                self._refresh_validation_notes()
                return
            # Copy the selected profile's fields into the form.
            profile = self._profiles[row]
            diagnostic = self._diagnostics.get(profile.get("profile_id", ""), {})
            self.enabled_checkbox.setChecked(bool(profile.get("enabled", True)))
            self.name_edit.setText(profile.get("label", ""))
            self.base_url_edit.setText(profile.get("base_url", ""))
            self.api_key_edit.setText(profile.get("api_key", ""))
            self.custom_headers_edit.setPlainText(
                str(profile.get("custom_headers", "") or "")
            )
            # The last diagnostics for this profile, or a note that none exist.
            if diagnostic:
                self.status_label.setText(
                    "\n".join(
                        [
                            f"Status: {diagnostic.get('status', 'unknown')}",
                            f"Endpoint: {diagnostic.get('endpoint', '')}",
                            f"Message: {diagnostic.get('message', '')}",
                        ]
                    )
                )
            else:
                self.status_label.setText("No diagnostics collected yet.")
            self.test_result_label.setText(
                self._format_test_result(profile.get("profile_id", ""))
            )
        finally:
            self._updating_form = False
        # Outside the guard: the notes reflect the loaded values, and
        # _store_current_profile is what the guard exists to suppress.
        self._refresh_validation_notes()

    def done(self, result):
        """Record that the dialog is gone before Qt tears the widgets down."""
        self._closed = True
        super().done(result)

    def _refresh_validation_notes(self, *_args):
        """Show or hide the field notes for the current form values."""
        # The URL note: a missing scheme, host or similar mistake.
        base_url = self.base_url_edit.text().strip()
        url_problem = describe_base_url_problem(base_url)
        self.base_url_note_label.setText(url_problem)
        self.base_url_note_label.setVisible(bool(url_problem))

        # The key note: a key that does not fit the endpoint.
        key_problem = describe_api_key_problem(base_url, self.api_key_edit.text())
        self.api_key_note_label.setText(key_problem)
        self.api_key_note_label.setVisible(bool(key_problem))

        # The header note: the first line that cannot be sent. Only flagged
        # while typing; the parser drops such lines at send time.
        headers_text = self.custom_headers_edit.toPlainText()
        headers_problem = describe_custom_headers_problem(headers_text)
        self.headers_note_label.setText(headers_problem)
        self.headers_note_label.setVisible(bool(headers_problem))

        # Nothing to probe without an endpoint, nothing to probe with when
        # the dialog was opened without a tester, and no point probing a
        # URL we already know is malformed: the user would just read a
        # transport error instead of the note above.
        self.test_btn.setEnabled(
            bool(base_url)
            and not url_problem
            and callable(self._connection_tester)
            and not self._test_in_flight
        )

    def _test_connection(self):
        """Probe the selected profile's endpoint without blocking the dialog."""
        # Test what the form shows, so save the edit first; there is nothing
        # to test without a profile, a tester or a URL.
        self._store_current_profile()
        row = self._current_row()
        if row < 0 or not callable(self._connection_tester):
            return
        profile = dict(self._profiles[row])
        if not str(profile.get("base_url", "") or "").strip():
            return

        # Mark the probe as running: the button stays off until it answers.
        profile_id = profile.get("profile_id", "")
        self._test_in_flight = profile_id
        self.test_btn.setEnabled(False)
        self.test_result_label.setText(
            f"Testing {compatible_api_url(profile['base_url'])}..."
        )
        # A tester that cannot take the job reports it as a failed probe.
        try:
            self._connection_tester(
                profile, lambda result: self._on_test_result(profile_id, result)
            )
        except RuntimeError:
            self._on_test_result(
                profile_id,
                {
                    "ok": False,
                    "endpoint": compatible_api_url(profile["base_url"]),
                    "error": "Connection testing is busy or shutting down. Try again shortly.",
                },
            )

    def _on_test_result(self, profile_id, result):
        """Store and render one probe outcome.

        The probe runs on a worker, so by now the dialog may be closed or
        the user may have selected another profile; the result is kept
        either way and rendered only when its row is the visible one.
        """
        # The widgets of a closed dialog may already be gone.
        if self._closed:
            return
        # Keep the result, end the in-flight mark and re-enable the button.
        self._test_results[profile_id] = dict(result or {})
        if self._test_in_flight == profile_id:
            self._test_in_flight = ""
        self._refresh_validation_notes()
        # Show it only if its profile is still the selected one.
        row = self._current_row()
        if row >= 0 and self._profiles[row].get("profile_id", "") == profile_id:
            self.test_result_label.setText(self._format_test_result(profile_id))

    def _format_test_result(self, profile_id):
        """Return the display text for one stored probe outcome."""
        result = self._test_results.get(profile_id)
        if not result:
            return "Not tested yet."
        endpoint = result.get("endpoint", "")
        # Success lists the model count and a sample of names; failure the error.
        if result.get("ok"):
            count = result.get("model_count", 0)
            sample = ", ".join(result.get("models", []))
            text = f"Reached {endpoint}: {count} model(s)."
            return f"{text} {sample}" if sample else text
        return f"Failed against {endpoint or 'the endpoint'}: {result.get('error', '')}"

    def _store_current_profile(self):
        """Persist the current edit form back into the selected profile."""
        # Skip while the form is being loaded, or when nothing is selected.
        if self._updating_form:
            return
        row = self._current_row()
        if row < 0:
            return
        # An empty name falls back to a generic label.
        profile = self._profiles[row]
        profile["enabled"] = self.enabled_checkbox.isChecked()
        profile["label"] = self.name_edit.text().strip() or "Compatible endpoint"
        profile["base_url"] = self.base_url_edit.text().strip()
        profile["api_key"] = self.api_key_edit.text()
        # Kept as typed; the providers parse and validate it on every use.
        profile["custom_headers"] = self.custom_headers_edit.toPlainText()
        # Refresh the notes and the table row, keeping the row selected.
        self._refresh_validation_notes()
        self._populate_rows()
        self.table.selectRow(row)

    def _create_profile(self):
        """Append one blank compatible profile."""
        # Keep the current edit, add the profile and select it.
        self._store_current_profile()
        self._profiles.append(
            make_provider_profile(
                label="New compatible endpoint",
                provider_kind=PROVIDER_KIND_OPENAI_COMPATIBLE,
            )
        )
        self._populate_rows()
        self.table.selectRow(len(self._profiles) - 1)
        self._on_selection_changed()

    def _duplicate_profile(self):
        """Duplicate the selected profile with a fresh id."""
        row = self._current_row()
        if row < 0:
            return
        # Copy every field but the id, and mark the label as a copy.
        source = self._profiles[row]
        self._profiles.append(
            make_provider_profile(
                label=f"{source.get('label', 'Compatible endpoint')} Copy",
                provider_kind=source.get(
                    "provider_kind",
                    PROVIDER_KIND_OPENAI_COMPATIBLE,
                ),
                base_url=source.get("base_url", ""),
                api_key=source.get("api_key", ""),
                custom_headers=source.get("custom_headers", ""),
                enabled=source.get("enabled", True),
            )
        )
        self._populate_rows()
        self.table.selectRow(len(self._profiles) - 1)
        self._on_selection_changed()

    def _delete_profile(self):
        """Remove the selected profile."""
        self._store_current_profile()
        row = self._current_row()
        if row < 0:
            return
        self._profiles.pop(row)
        self._populate_rows()
        # Select the row now at the same place, or the last one.
        if self._profiles:
            self.table.selectRow(max(0, min(row, len(self._profiles) - 1)))
        self._on_selection_changed()
