"""Per-tab chat inference settings dialog."""

from __future__ import annotations

from qtpy.QtCore import Qt
from qtpy.QtWidgets import (
    QComboBox,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFormLayout,
    QGroupBox,
    QLabel,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
)

from spyder_ai_assistant.utils.prompt_library import (
    get_chat_prompt_preset,
    list_chat_prompt_presets,
    normalize_chat_prompt_preset,
)
from spyder_ai_assistant.utils.chat_inference import (
    format_chat_temperature,
    make_chat_inference_record,
)


class ChatSettingsDialog(QDialog):
    """Edit inference overrides for one chat tab."""

    def __init__(
        self,
        session_title,
        defaults,
        overrides=None,
        parent=None,
        prompt_preset_id=None,
    ):
        """Build the dialog for one tab, showing its current overrides.

        Parameters
        ----------
        session_title : str
            The tab's title, shown under the intro; empty hides the line.
        defaults : dict
            The global defaults: ``temperature`` and ``num_predict``.
        overrides : dict, optional
            The tab's overrides: ``temperature_override`` and
            ``max_tokens_override``, each ``None`` when not overridden.
        parent : QWidget, optional
            The Qt parent.
        prompt_preset_id : str, optional
            The tab's chat mode; normalized to a known preset.
        """
        super().__init__(parent)
        # One name for this concept across the pane: the menu item, this
        # title and the button marker all say "Tab settings".
        self.setWindowTitle("Tab settings")
        self.resize(440, 320)
        self._prompt_preset_id = normalize_chat_prompt_preset(prompt_preset_id)

        # Each spin box starts at the tab's override when there is one, and
        # at the global default otherwise.
        self._defaults = dict(defaults or {})
        self._overrides = dict(overrides or {})
        temperature_value = self._overrides.get("temperature_override")
        if temperature_value is None:
            temperature_value = self._defaults.get("temperature", 0.5)
        max_tokens_value = self._overrides.get("max_tokens_override")
        if max_tokens_value is None:
            max_tokens_value = self._defaults.get("num_predict", 1024)

        # One column: intro, tab name, chat mode, overrides, buttons.
        layout = QVBoxLayout(self)

        intro = QLabel(
            "These settings apply only to the active chat tab. "
            "Leave an option unchecked to keep using the global preference."
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)

        # Name the tab, so the user knows which one is being edited.
        if session_title:
            session_label = QLabel(f"Tab: {session_title}")
            layout.addWidget(session_label)

        layout.addWidget(self._build_mode_group())
        layout.addWidget(
            self._build_overrides_group(temperature_value, max_tokens_value)
        )
        layout.addWidget(self._build_button_box())

    def _build_mode_group(self):
        """Return the Chat mode group: the preset combo and its description.

        Returns
        -------
        QGroupBox
            The group, with ``mode_combo`` set to the tab's mode.
        """
        # Chat mode: a preset instruction block prepended to the system
        # prompt for this tab (coding, debugging, review, ...). Lives here
        # rather than in the toolbar: changed rarely, per tab.
        mode_group = QGroupBox("Chat mode", self)
        mode_form = QFormLayout(mode_group)
        self.mode_combo = QComboBox(mode_group)
        # Each preset is listed by its label, with its description as tooltip.
        for preset in list_chat_prompt_presets():
            self.mode_combo.addItem(preset["label"], preset["id"])
            self.mode_combo.setItemData(
                self.mode_combo.count() - 1, preset["description"], Qt.ToolTipRole
            )
        self.mode_combo.setCurrentIndex(
            max(0, self.mode_combo.findData(self._prompt_preset_id))
        )
        # The description under the combo follows the selection.
        self.mode_description = QLabel(mode_group)
        self.mode_description.setWordWrap(True)
        self.mode_combo.currentIndexChanged.connect(self._refresh_mode_description)
        self._refresh_mode_description()
        mode_form.addRow("Mode", self.mode_combo)
        mode_form.addRow("", self.mode_description)
        return mode_group

    def _build_overrides_group(self, temperature_value, max_tokens_value):
        """Return the Inference overrides group: temperature and max tokens.

        Each value has a checkbox that turns the override on; the spin box
        is editable only while it is checked, and the global default is
        shown under it.

        Parameters
        ----------
        temperature_value : float
            Temperature the spin box starts at.
        max_tokens_value : int
            Token budget the spin box starts at.

        Returns
        -------
        QGroupBox
            The group with both override rows.
        """
        group = QGroupBox("Inference overrides", self)
        form = QFormLayout(group)

        # Temperature override, checked when the tab already overrides it.
        self.temperature_checkbox = QCheckBox("Override temperature", group)
        self.temperature_spin = QDoubleSpinBox(group)
        self.temperature_spin.setDecimals(1)
        self.temperature_spin.setRange(0.0, 2.0)
        self.temperature_spin.setSingleStep(0.1)
        self.temperature_spin.setValue(float(temperature_value))
        self.temperature_checkbox.setChecked(
            self._overrides.get("temperature_override") is not None
        )
        self.temperature_spin.setEnabled(self.temperature_checkbox.isChecked())
        self.temperature_checkbox.toggled.connect(self.temperature_spin.setEnabled)
        self.temperature_default_label = QLabel(
            f"Global default: {format_chat_temperature(self._defaults.get('temperature', 0.5))}"
        )

        # Max tokens override, the same way.
        self.max_tokens_checkbox = QCheckBox("Override max tokens", group)
        self.max_tokens_spin = QSpinBox(group)
        self.max_tokens_spin.setRange(64, 8192)
        self.max_tokens_spin.setSingleStep(64)
        self.max_tokens_spin.setValue(int(max_tokens_value))
        self.max_tokens_checkbox.setChecked(
            self._overrides.get("max_tokens_override") is not None
        )
        self.max_tokens_spin.setEnabled(self.max_tokens_checkbox.isChecked())
        self.max_tokens_checkbox.toggled.connect(self.max_tokens_spin.setEnabled)
        self.max_tokens_default_label = QLabel(
            f"Global default: {int(self._defaults.get('num_predict', 1024))}"
        )

        # Each default sits right under the value it applies to.
        form.addRow(self.temperature_checkbox, self.temperature_spin)
        form.addRow("", self.temperature_default_label)
        form.addRow(self.max_tokens_checkbox, self.max_tokens_spin)
        form.addRow("", self.max_tokens_default_label)
        return group

    def _build_button_box(self):
        """Return the Save, Cancel and "Use Global Defaults" buttons.

        Returns
        -------
        QDialogButtonBox
            The button box; Reset clears the overrides without closing.
        """
        self.button_box = QDialogButtonBox(
            QDialogButtonBox.Cancel | QDialogButtonBox.Save,
            parent=self,
        )
        # The reset button sits in the box but only resets the widgets.
        self.reset_btn = QPushButton("Use Global Defaults", self)
        self.button_box.addButton(self.reset_btn, QDialogButtonBox.ResetRole)
        self.button_box.accepted.connect(self.accept)
        self.button_box.rejected.connect(self.reject)
        self.reset_btn.clicked.connect(self.reset_to_defaults)
        return self.button_box

    def _refresh_mode_description(self):
        """Explain what the selected chat mode adds to the system prompt."""
        preset = get_chat_prompt_preset(self.mode_combo.currentData())
        self.mode_description.setText(preset["description"])

    def selected_prompt_preset_id(self):
        """Return the chat mode chosen in the dialog."""
        return normalize_chat_prompt_preset(self.mode_combo.currentData())

    def reset_to_defaults(self):
        """Clear all overrides and show the global defaults again."""
        # Back to the default mode, both overrides off, spins at the defaults.
        self.mode_combo.setCurrentIndex(
            max(0, self.mode_combo.findData(normalize_chat_prompt_preset(None)))
        )
        self.temperature_checkbox.setChecked(False)
        self.temperature_spin.setValue(self._defaults.get("temperature", 0.5))
        self.max_tokens_checkbox.setChecked(False)
        self.max_tokens_spin.setValue(self._defaults.get("num_predict", 1024))

    def selected_overrides(self):
        """Return the normalized overrides chosen in the dialog."""
        # An unchecked override is stored as None: the tab follows the default.
        return make_chat_inference_record(
            temperature_override=(
                self.temperature_spin.value()
                if self.temperature_checkbox.isChecked()
                else None
            ),
            max_tokens_override=(
                self.max_tokens_spin.value()
                if self.max_tokens_checkbox.isChecked()
                else None
            ),
        )
