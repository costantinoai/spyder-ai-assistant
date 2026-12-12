"""Review an edit the chat model proposes to a project file.

The model names a file, a piece of its text and the replacement
(``project.propose_edit``); ``utils.project_edits`` turns that into the
file's text before and after. This dialog shows the difference hunk by hunk,
with the same review as a code block applied from the chat, and the person
accepts all of it, part of it, or none. It changes nothing itself: the
plugin applies what was accepted to the editor buffer, as one undo step.
"""

from __future__ import annotations

from qtpy.QtCore import Qt
from qtpy.QtWidgets import QDialogButtonBox, QFormLayout, QGroupBox, QLabel

from spyder_ai_assistant.widgets.code_apply_dialog import HunkReviewDialog


class ProjectEditDialog(HunkReviewDialog):
    """Show one proposed file edit and collect the person's decision.

    ``proposal`` is the dict ``resolve_project_edit`` returns: ``relative``,
    ``absolute``, ``is_new_file``, ``before_text`` and ``after_text``.
    """

    def __init__(self, proposal, tokens=None, parent=None):
        """Build the review of one proposed edit.

        Parameters
        ----------
        proposal : dict
            The resolved edit (see the class docstring).
        tokens : dict, optional
            Design tokens for the dialog's look.
        parent : QWidget, optional
            The Qt parent.
        """
        # Stored before the base class builds the sections, which read it.
        self._proposal = dict(proposal)
        super().__init__(
            title="Proposed Edit",
            header_text=(
                "The assistant proposes a change to a file in your project. "
                "Nothing is written unless you apply it, and you can apply "
                "only some of the changes."
            ),
            tokens=tokens,
            parent=parent,
        )
        # The cancel button is the refusal; it says so.
        self.reject_button = self.button_box.button(QDialogButtonBox.Cancel)
        self.reject_button.setText("Reject")

        is_new_file = bool(self._proposal["is_new_file"])
        # Where the accepted text ends up, said before the person decides:
        # an existing file is changed in the editor and left for them to
        # save; a new file is written to disk and opened.
        self.summary_label.setText(
            "A new file proposed by the assistant. Accepting creates it on "
            "disk and opens it in the editor."
            if is_new_file
            else "Changes proposed by the assistant. Accepted changes go into "
            "the editor as one undo step; the file is not saved."
        )
        # The difference, hunk by hunk, with the accept button named for
        # what accepting does.
        self._show_change(
            self._proposal["before_text"],
            self._proposal["after_text"],
            "Create file" if is_new_file else "Apply to editor",
        )

    def _build_target_section(self, layout):
        """The file the edit is for: relative to the project, and in full.

        Parameters
        ----------
        layout : QVBoxLayout
            The dialog's layout, which receives the group.
        """
        group = QGroupBox("Target", self)
        form = QFormLayout(group)
        self.file_label = QLabel(self._proposal["relative"])
        form.addRow("File", self.file_label)
        # The full path in plain sight: where the project root is depends on
        # what Spyder has open, and the person should see exactly which file
        # on their disk they are approving a change to.
        self.path_label = QLabel(self._proposal["absolute"])
        self.path_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        form.addRow("Location", self.path_label)
        layout.addWidget(group)
