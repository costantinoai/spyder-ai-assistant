"""Review the skills found on this machine and choose which ones to use.

Discovery finds every skill installed for Claude Code, Codex and OpenCode --
29 of them on the development machine, most from plugin marketplaces the user
never meant to expose to Spyder. This dialog is where that list becomes a
decision: skills start as proposals under **New**, and only what the user adds
becomes invocable from the ``/`` popup.

It is also the one place that explains where skills come from, which is worth
a dialog on its own: a user who sees three skills when they know they have
eleven needs to be told that the rest are awaiting review, ignored, shadowed
by a same-named skill in a higher-priority directory, or excluded because they
are another product's internals.

Takes everything by injection and stays Qt-only, like the other dialogs here,
so it is testable without a running plugin.
"""

from __future__ import annotations

import logging
import os

from qtpy.QtCore import Qt
from qtpy.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QTabWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from spyder_ai_assistant.utils.skill_enrolment import (
    STATE_DECLINED,
    STATE_ENROLLED,
    skill_key,
)
from spyder_ai_assistant.utils.skill_install import (
    SkillInstallError,
    install_skill_from_archive,
    install_skill_from_directory,
)
from spyder_ai_assistant.utils.ui_stylesheet import apply_dialog_theme


logger = logging.getLogger(__name__)


RECORD_ROLE = Qt.UserRole + 1

# The three groups, as (key, tab label, what this group means).
GROUP_SPECS = (
    ("new", "New", "Found on this machine, not yet added to your collection."),
    ("enrolled", "Available", "Invocable from the chat input with /name."),
    ("declined", "Ignored", "Found, but left out of the / popup."),
)


class SkillManagerDialog(QDialog):
    """Add, ignore, install and inspect the skills found on this machine."""

    def __init__(
        self,
        grouped,
        roots=(),
        shadowed=(),
        install_dir="",
        tokens=None,
        parent=None,
    ):
        """Build the three skill groups, the detail view and the buttons.

        ``grouped`` maps "new", "enrolled" and "declined" to skill records;
        ``roots`` and ``shadowed`` are the scanned folders and the skills
        hidden by a same-named one; ``install_dir`` receives installed
        skills; ``tokens`` theme the dialog; ``parent`` is the Qt parent.
        """
        super().__init__(parent)
        self.setWindowTitle("Skills")
        self.resize(620, 520)
        apply_dialog_theme(self, tokens)

        self._grouped = {key: list(value) for key, value in (grouped or {}).items()}
        self._roots = list(roots)
        self._shadowed = list(shadowed)
        self._install_dir = install_dir
        # Accumulated across the whole review pass and applied once on accept,
        # so an interrupted pass cannot leave half a decision on disk.
        self._decisions = {STATE_ENROLLED: [], STATE_DECLINED: []}
        self._installed = []

        layout = QVBoxLayout(self)
        layout.addWidget(self._build_intro())
        self._tabs = QTabWidget(self)
        self._lists = {}
        for key, label, description in GROUP_SPECS:
            self._tabs.addTab(self._build_group_page(key, description), label)
        layout.addWidget(self._tabs, stretch=3)

        self.detail = QTextEdit(self)
        self.detail.setReadOnly(True)
        self.detail.setMaximumHeight(150)
        self.detail.setPlaceholderText("Select a skill to see where it came from.")
        layout.addWidget(self.detail, stretch=1)

        layout.addLayout(self._build_action_row())

        buttons = QDialogButtonBox(
            QDialogButtonBox.Save | QDialogButtonBox.Cancel, parent=self
        )
        # "Save" rather than "OK": the dialog collects decisions and the
        # caller writes them, so the button should say what it does.
        buttons.button(QDialogButtonBox.Save).setText("Save changes")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self._refresh_all_groups()
        self._tabs.setCurrentIndex(self._first_useful_tab())
        self._tabs.currentChanged.connect(self._sync_action_buttons)
        self._sync_action_buttons()

    def _first_useful_tab(self):
        """Return the tab to open on: the first group with anything in it.

        Opening on an empty New tab makes the dialog look broken to someone
        who came to see what they already have.
        """
        for index, (key, _label, _description) in enumerate(GROUP_SPECS):
            if self._grouped.get(key):
                return index
        return 0

    # --- construction -------------------------------------------------

    def _build_intro(self):
        """Return the label explaining where skills come from."""
        intro = QLabel(
            "Skills are read from the same folders Claude Code, Codex and "
            "OpenCode use, so one skill folder works in every tool. A skill "
            "found here is only a suggestion: add it to make it invocable "
            "with /name in the chat input.",
            self,
        )
        intro.setWordWrap(True)
        return intro

    def _build_group_page(self, key, description):
        """Return one tab: a hint plus the checkable list for that group."""
        page = QWidget(self)
        page_layout = QVBoxLayout(page)

        hint = QLabel(description, page)
        hint.setWordWrap(True)
        page_layout.addWidget(hint)

        listing = QListWidget(page)
        listing.setSelectionMode(QAbstractItemView.ExtendedSelection)
        listing.currentItemChanged.connect(self._show_detail)
        page_layout.addWidget(listing)

        self._lists[key] = listing
        return page

    def _build_action_row(self):
        """Return the row of actions that apply to the current tab."""
        row = QHBoxLayout()

        self.add_button = QPushButton("Add to collection", self)
        self.add_button.clicked.connect(lambda: self._decide(STATE_ENROLLED))
        row.addWidget(self.add_button)

        self.ignore_button = QPushButton("Ignore", self)
        self.ignore_button.clicked.connect(lambda: self._decide(STATE_DECLINED))
        row.addWidget(self.ignore_button)

        self.reveal_button = QPushButton("Open folder", self)
        self.reveal_button.clicked.connect(self._reveal_selected)
        row.addWidget(self.reveal_button)

        row.addStretch()

        self.install_folder_button = QPushButton("Install folder...", self)
        self.install_folder_button.clicked.connect(self._install_from_folder)
        row.addWidget(self.install_folder_button)

        self.install_zip_button = QPushButton("Install .zip...", self)
        self.install_zip_button.clicked.connect(self._install_from_archive)
        row.addWidget(self.install_zip_button)

        return row

    # --- listing ------------------------------------------------------

    def _refresh_all_groups(self):
        """Rebuild every list and retitle the tabs with their counts."""
        for index, (key, label, _description) in enumerate(GROUP_SPECS):
            records = self._grouped.get(key, [])
            self._fill_group(key, records)
            self._tabs.setTabText(index, f"{label} ({len(records)})")

    # What an empty group means, which is not the same thing in each case.
    EMPTY_GROUP_TEXT = {
        "new": "Nothing new since you last looked.",
        "enrolled": "No skills added yet. Add one from the New tab.",
        "declined": "Nothing ignored.",
    }

    def _fill_group(self, key, records):
        """Fill one group's list with its records, or say why it is empty."""
        listing = self._lists[key]
        listing.clear()

        if not records:
            # A blank box leaves the user wondering whether the list failed to
            # load; one unselectable line says which of the three it is.
            placeholder = QListWidgetItem(self.EMPTY_GROUP_TEXT.get(key, ""))
            placeholder.setFlags(Qt.NoItemFlags)
            listing.addItem(placeholder)
            return

        for record in records:
            item = QListWidgetItem(self._format_row(record))
            item.setData(RECORD_ROLE, record)
            if record.get("warnings"):
                # Shown in the row, not only in the detail pane: a skill with
                # a problem should be visible while scanning the list.
                item.setToolTip("\n".join(record["warnings"]))
            listing.addItem(item)

    @staticmethod
    def _format_row(record):
        """Return one row's text: the name, its source, and any warning count."""
        parts = [record.get("name", "")]
        source = record.get("source_label", "")
        if source:
            parts.append(f"— {source}")
        warnings = record.get("warnings", [])
        if warnings:
            parts.append(f"({len(warnings)} warning{'s' if len(warnings) > 1 else ''})")
        return "  ".join(parts)

    def _current_list(self):
        """Return the list widget of the visible tab."""
        key = GROUP_SPECS[self._tabs.currentIndex()][0]
        return self._lists[key]

    def _selected_records(self):
        """Return the records selected in the visible tab."""
        return [
            item.data(RECORD_ROLE) for item in self._current_list().selectedItems()
        ]

    def _sync_action_buttons(self):
        """Enable only the actions that make sense for the visible tab.

        "Add" on an already-added skill and "Ignore" on an already-ignored one
        would both be no-ops, and a button that does nothing is worse than one
        that is clearly unavailable.
        """
        key = GROUP_SPECS[self._tabs.currentIndex()][0]
        self.add_button.setEnabled(key in ("new", "declined"))
        self.ignore_button.setEnabled(key in ("new", "enrolled"))

    # --- details ------------------------------------------------------

    def _show_detail(self, current, _previous=None):
        """Describe the selected skill: where it is, and anything odd about it."""
        if current is None:
            self.detail.setPlainText("")
            return

        record = current.data(RECORD_ROLE) or {}
        lines = [
            record.get("description", "") or "(no description)",
            "",
            f"Source: {record.get('source_label', '')} ({record.get('scope', '')})",
            f"Folder: {record.get('directory', '')}",
        ]

        resolved = record.get("resolved_directory", "")
        if resolved and resolved != record.get("directory"):
            # A symlinked skill: the real location is what actually gets read.
            lines.append(f"Links to: {resolved}")

        if record.get("compatibility"):
            lines.append(f"Compatibility: {record['compatibility']}")
        if record.get("allowed_tools"):
            # Shown as the author's declaration. It is not enforced: the field
            # is experimental in the specification, it is written in the same
            # file as the instructions, and this plugin's tool names are not
            # Claude Code's, so any mapping would be guesswork.
            lines.append(
                f"Declares allowed-tools: {record['allowed_tools']} "
                "(shown for information; not enforced here)"
            )
        if record.get("shadowed_by"):
            lines.append(f"Shadowed by the skill in: {record['shadowed_by']}")
        if record.get("warnings"):
            lines.append("")
            lines.append("Warnings:")
            lines.extend(f"  - {warning}" for warning in record["warnings"])

        self.detail.setPlainText("\n".join(lines))

    # --- decisions ----------------------------------------------------

    def _decide(self, decision):
        """Record a decision for the selected skills and move their rows."""
        records = self._selected_records()
        if not records:
            return False

        self._decisions[decision].extend(records)

        # Move them between groups immediately, so the counts and the lists
        # reflect what Save will do.
        #
        # Matched by key, not by object identity: a record read back out of a
        # QListWidgetItem has been round-tripped through Qt and is a different
        # dict than the one stored in the group, so an identity check silently
        # removed nothing and left the skill counted in both groups.
        target = "enrolled" if decision == STATE_ENROLLED else "declined"
        moved_keys = {skill_key(record) for record in records}
        for key in ("new", "enrolled", "declined"):
            self._grouped[key] = [
                existing
                for existing in self._grouped.get(key, [])
                if skill_key(existing) not in moved_keys
            ]
        self._grouped.setdefault(target, []).extend(records)

        self._refresh_all_groups()
        return True

    def decisions(self):
        """Return the decisions to apply, as {state: [records]}.

        Read by the caller after the dialog is accepted; the dialog itself
        writes nothing.
        """
        return {
            state: list(records) for state, records in self._decisions.items()
        }

    def installed_skills(self):
        """Return the skills installed while the dialog was open."""
        return list(self._installed)

    # --- folders and installing ---------------------------------------

    def _reveal_selected(self):
        """Open the selected skill's folder in the desktop file manager."""
        records = self._selected_records()
        if not records:
            return False

        # The resolved path, so a symlinked skill opens where its files
        # actually are rather than at the link.
        directory = records[0].get("resolved_directory") or records[0].get(
            "directory", ""
        )
        if not directory or not os.path.isdir(directory):
            return False

        from qtpy.QtCore import QUrl
        from qtpy.QtGui import QDesktopServices

        return QDesktopServices.openUrl(QUrl.fromLocalFile(directory))

    def _install_from_folder(self):
        """Install a skill from a directory the user picks."""
        directory = QFileDialog.getExistingDirectory(
            self, "Choose a skill folder", os.path.expanduser("~")
        )
        if not directory:
            return False
        return self._install(install_skill_from_directory, directory)

    def _install_from_archive(self):
        """Install a skill from a .zip the user picks."""
        archive, _filter = QFileDialog.getOpenFileName(
            self, "Choose a skill archive", os.path.expanduser("~"), "Zip (*.zip)"
        )
        if not archive:
            return False
        return self._install(install_skill_from_archive, archive)

    def _install(self, installer, source):
        """Run one installer, reporting its refusal rather than raising.

        An install can be refused for good reasons -- not a skill, a name
        already taken, an archive that tries to write outside the skills
        directory -- and each of those is something to tell the user, not a
        traceback.
        """
        try:
            result = installer(source, self._install_dir)
        except SkillInstallError as error:
            QMessageBox.warning(self, "Skill not installed", str(error))
            return False

        self._installed.append(result)
        message = (
            f"Installed '{result['name']}'. It is available from the / popup."
        )
        if result.get("warnings"):
            message = (
                f"{message}\n\nIt does not quite follow the skill "
                f"specification:\n" + "\n".join(
                    f"  - {warning}" for warning in result["warnings"]
                )
            )
        QMessageBox.information(self, "Skill installed", message)
        logger.info("Installed skill '%s' from %s", result["name"], source)
        return True

    # --- where skills were looked for ---------------------------------

    def scanned_roots_summary(self):
        """Return a line per scanned root, saying whether it exists.

        "No skills found" and "nowhere to look" are different answers, and a
        user who expected a skill to appear needs to know which they got.
        """
        lines = []
        for root in self._roots:
            path = root.get("path", "")
            marker = "found" if os.path.isdir(path) else "not present"
            lines.append(f"{root.get('source_label', '')}: {path} ({marker})")
        return lines
