"""Ask before running a script that came with a skill.

This dialog is the gate. A skill can arrive as a folder inside a cloned
repository, so its scripts are content written by someone else, and the model
asking to run one is not consent. The user is shown what would run -- the
command, where it came from, and the script's full text -- and nothing runs
unless they accept.

Three things it deliberately does:

* shows **Project** or **Global** scope prominently, because "this came with
  the repository I just cloned" is the single most important fact here;
* shows the script in full rather than a preview, since a confirmation the
  user cannot actually read is a formality, not a decision;
* defaults to Cancel, so a stray Return does not approve anything.

"Always allow" is remembered against the script's content hash, not its path,
so a script edited after approval is asked about again.
"""

from __future__ import annotations

import logging

from qtpy.QtCore import Qt
from qtpy.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QGroupBox,
    QLabel,
    QPlainTextEdit,
    QVBoxLayout,
)

from spyder_ai_assistant.utils.ui_stylesheet import apply_dialog_theme
from spyder_ai_assistant.utils.ui_tokens import MONO_FONT_CANDIDATES, resolve_font


logger = logging.getLogger(__name__)


# What the dialog returns, beyond the plain rejection.
RESULT_CANCELLED = "cancelled"
RESULT_RUN_ONCE = "run-once"
RESULT_ALWAYS_ALLOW = "always-allow"


class SkillScriptDialog(QDialog):
    """Confirm one skill script run, optionally remembering the answer."""

    def __init__(self, resolved, limits=(30, 65_536), tokens=None, parent=None):
        """Build the confirmation for one resolved script run.

        Parameters
        ----------
        resolved : dict
            The resolved run: skill, source, paths, interpreter, argv, root
            and the script's text.
        limits : tuple
            ``(timeout in seconds, maximum output bytes)``.
        tokens : dict, optional
            Design tokens for the dialog's look.
        parent : QWidget, optional
            The Qt parent.
        """
        super().__init__(parent)
        self.setWindowTitle("Run a skill script?")
        self.resize(680, 620)
        apply_dialog_theme(self, tokens)

        # Closing without a button press counts as cancelled.
        self._resolved = resolved
        self._choice = RESULT_CANCELLED
        timeout, max_bytes = limits

        # Who asks, what exactly would run, the script itself, the choices.
        layout = QVBoxLayout(self)
        layout.addWidget(self._build_intro(resolved))
        layout.addWidget(self._build_details_group(resolved, timeout, max_bytes))
        layout.addWidget(QLabel("The script that would run:", self))
        layout.addWidget(self._build_script_view(resolved), stretch=1)
        layout.addWidget(self._build_buttons())

    # --- construction -------------------------------------------------

    def _build_intro(self, resolved):
        """Return the sentence naming the skill and where it came from."""
        scope = (resolved.get("scope") or "").strip()
        origin = resolved.get("source_label") or "unknown source"
        intro = QLabel(
            f"The assistant wants to run a script bundled with the skill "
            f"'{resolved.get('skill', '')}', which came from {origin}"
            f"{f' ({scope} scope)' if scope else ''}.",
            self,
        )
        intro.setWordWrap(True)
        return intro

    def _build_details_group(self, resolved, timeout, max_bytes):
        """Return the exact command, paths and limits."""
        group = QGroupBox("What would run", self)
        form = QFormLayout(group)

        for label, value in (
            ("Script", resolved.get("relative", "")),
            ("Full path", resolved.get("absolute", "")),
            ("Interpreter", resolved.get("interpreter", "")),
            ("Command", " ".join(resolved.get("argv", ()))),
            ("Working directory", resolved.get("root", "")),
            ("Limits", f"{timeout}s, {max_bytes} bytes of output"),
        ):
            field = QLabel(str(value), group)
            field.setWordWrap(True)
            # Selectable so the user can copy a path out to inspect it
            # themselves before deciding.
            field.setTextInteractionFlags(Qt.TextSelectableByMouse)
            form.addRow(label, field)

        return group

    def _build_script_view(self, resolved):
        """Return the read-only view of the script's own text."""
        view = QPlainTextEdit(self)
        view.setReadOnly(True)
        view.setPlainText(resolved.get("text", ""))
        view.setLineWrapMode(QPlainTextEdit.NoWrap)
        # This is the code the person is asked to approve, so it is shown as
        # code: in a proportional font indentation and alignment are lost and
        # look-alike characters are harder to tell apart. A widget-level
        # sheet is used because the dialog's own sheet gives every text box
        # the interface font, and a plain setFont would lose to it.
        # Resolved against the installed families, like the rest of the
        # interface: the system's "fixed font" is not reliably fixed-pitch.
        family = resolve_font(MONO_FONT_CANDIDATES, fallback="monospace")
        view.setStyleSheet(f"QPlainTextEdit {{ font-family: '{family}'; }}")
        return view

    def _build_buttons(self):
        """Return the button row, with Cancel as the default.

        Cancel is the default button on purpose: the safe answer should be
        what a stray Return press gives.
        """
        buttons = QDialogButtonBox(parent=self)

        cancel = buttons.addButton("Cancel", QDialogButtonBox.RejectRole)
        run_once = buttons.addButton("Run once", QDialogButtonBox.AcceptRole)
        always = buttons.addButton(
            "Always allow this script", QDialogButtonBox.AcceptRole
        )

        run_once.clicked.connect(lambda: self._choose(RESULT_RUN_ONCE))
        always.clicked.connect(lambda: self._choose(RESULT_ALWAYS_ALLOW))
        cancel.clicked.connect(self.reject)

        always.setToolTip(
            "Remembered for this script's current contents. If the script "
            "changes, you will be asked again."
        )
        cancel.setDefault(True)
        cancel.setAutoDefault(True)
        return buttons

    def _choose(self, choice):
        """Record which kind of approval was given and close."""
        self._choice = choice
        logger.info(
            "Skill script %s approved (%s)",
            self._resolved.get("relative", ""),
            choice,
        )
        self.accept()

    # --- results ------------------------------------------------------

    def choice(self):
        """Return RESULT_CANCELLED, RESULT_RUN_ONCE or RESULT_ALWAYS_ALLOW."""
        return self._choice

    def should_remember(self):
        """Return whether the approval should be stored."""
        return self._choice == RESULT_ALWAYS_ALLOW

    def approved(self):
        """Return whether anything may run at all."""
        return self._choice in (RESULT_RUN_ONCE, RESULT_ALWAYS_ALLOW)


def build_script_refusal(resolved):
    """Return the observation the model gets when a run is declined.

    A refusal is a normal answer, not an error: the model needs to be told
    plainly so it continues without the script instead of asking again.
    """
    return (
        f"The user declined to run {resolved.get('relative', 'the script')}. "
        "Continue without it, and do not ask again for this task."
    )
