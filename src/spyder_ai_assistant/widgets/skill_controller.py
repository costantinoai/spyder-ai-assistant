"""Own skill discovery, the enrolment collection, and the active skill.

Extracted from ``chat_widget.py`` for the same reason ``session_controller``
and ``turn_controller`` were: the pane already carries enough, and "which
skills exist, which ones the user wants, and which one is attached to this
tab" is one coherent job with a testable boundary.

The controller holds no Qt widgets and draws nothing. It scans off the GUI
thread, caches what it found, and answers three questions for the pane: what
may the ``/`` popup offer, what should the banner say about newly found
skills, and what block belongs in this tab's system prompt.
"""

from __future__ import annotations

import logging

from qtpy.QtCore import QObject, Signal

from spyder_ai_assistant.utils.skill_enrolment import (
    classify_skills,
    describe_collection,
    empty_enrolment_state,
    load_enrolment_state,
    record_decisions,
    save_enrolment_state,
)
from spyder_ai_assistant.utils.skill_library import (
    DEFAULT_MAX_SKILL_BODY_CHARS,
    build_skill_prompt_block,
    default_install_dir,
    discover_skill_roots,
    find_skill,
    list_installed_skills,
    load_skill_record,
)


logger = logging.getLogger(__name__)


class SkillController(QObject):
    """Discover installed skills and resolve the one attached to a tab.

    Signals:
        sig_skills_changed: The set of invocable skills changed (a scan
            finished, or the user enrolled or ignored something).
        sig_new_skills_found: A scan found skills the user has never been
            asked about. Carries the grouped classification so the pane can
            offer them without re-deriving it.
    """

    sig_skills_changed = Signal()
    sig_new_skills_found = Signal(object)

    def __init__(
        self,
        *,
        project_path_resolver=None,
        settings_resolver=None,
        roots_provider=None,
        executor=None,
        enrolment_path=None,
        parent=None,
    ):
        """Store the collaborators; nothing is scanned until asked.

        Parameters
        ----------
        project_path_resolver : callable, optional
            Returns the active project root, or "".
        settings_resolver : callable, optional
            Returns the skill settings dict.
        roots_provider : callable, optional
            Returns the roots to scan instead of the standard ones.
        executor : BackgroundToolExecutor, optional
            Runs scans off the GUI thread; None scans inline.
        enrolment_path : str, optional
            Where the enrolment state (added and ignored skills) is saved.
        parent : QObject, optional
            The Qt parent.
        """
        super().__init__(parent)
        # Returns the roots to scan, overriding the standard table. Exists so
        # a test or a validation harness can scan a fixture tree *only*: the
        # default table includes the developer's own ~/.claude/skills, and a
        # test that inherits those is neither isolated nor reproducible.
        self._roots_provider = roots_provider
        # Returns the active project root, or "" when none is open. Project
        # skills come and go with the project, so this is asked per scan
        # rather than captured once.
        self._project_path_resolver = project_path_resolver or (lambda: "")
        # Returns the skill-related settings. Optional so the controller is
        # usable before the settings exist, and testable without Spyder conf.
        self._settings_resolver = settings_resolver or (lambda: {})
        # BackgroundToolExecutor, or None to scan inline. Scanning touches
        # other tools' directories and possibly a project on a network or
        # cloud-synced path, so it does not belong on the GUI thread; inline
        # is for tests, which want a synchronous answer.
        self._executor = executor
        self._enrolment_path = enrolment_path

        # Results of the last scan, grouped by enrolment state, and whether
        # a scan is running now.
        self._all_skills = []
        self._shadowed = []
        self._grouped = {"enrolled": [], "new": [], "declined": []}
        self._enrolment = empty_enrolment_state()
        self._roots = []
        self._scan_in_flight = False

    # --- state --------------------------------------------------------

    @property
    def skills(self):
        """Return the invocable (enrolled) skills, in discovery order."""
        return list(self._grouped.get("enrolled", []))

    @property
    def all_skills(self):
        """Return every discovered skill, enrolled or not."""
        return list(self._all_skills)

    @property
    def shadowed_skills(self):
        """Return skills that lost a name collision, for the manage dialog."""
        return list(self._shadowed)

    @property
    def grouped(self):
        """Return the enrolled/new/declined classification."""
        return {key: list(value) for key, value in self._grouped.items()}

    @property
    def roots(self):
        """Return the roots the last scan looked at."""
        return list(self._roots)

    @property
    def enrolment_state(self):
        """Return the current enrolment mapping."""
        return self._enrolment

    @property
    def install_dir(self):
        """Return the directory installs are written to.

        The plugin's own, never another tool's: this is where the Manage
        Skills dialog copies a folder or an archive, and the only place a
        skill may be deleted from.
        """
        return self._settings().get("skill_install_dir") or default_install_dir()

    def find(self, name):
        """Return one invocable skill record by name, or None."""
        return find_skill(self.skills, name)

    def set_roots_provider(self, provider):
        """Scan the roots this callable returns instead of the standard table.

        A public setter rather than a private attribute a caller pokes at: a
        live validation harness has to scan a fixture tree and *only* that,
        or it inherits whatever skills the developer happens to have
        installed, and ``tasks/lessons.md`` records how quietly a harness
        assigning to a private attribute fails.
        """
        self._roots_provider = provider

    # --- scanning -----------------------------------------------------

    def refresh(self, reason="manual"):
        """Re-scan the skill roots. Returns True when a scan was started.

        Scans are coalesced: a second request while one is in flight is
        dropped rather than queued, because the answer the in-flight scan is
        about to deliver is the same answer.
        """
        if not self._skills_enabled():
            # The user switched skills off: forget what was found so the
            # popup and the prompt stop offering anything immediately.
            self._apply_scan_result({"skills": [], "shadowed": [], "roots": []})
            return False

        if self._scan_in_flight:
            logger.debug("Skill scan already in flight; skipping %s scan", reason)
            return False

        # Resolved here, before any thread is involved: it reads the active
        # Spyder project, which is GUI state. The scan that follows is plain
        # filesystem work and does not care which thread it runs on.
        roots = self._resolve_roots()
        logger.info(
            "Scanning %d skill roots (%s)", len(roots), reason
        )

        if self._executor is None:
            self._apply_scan_result(_scan_skills(roots))
            return True

        self._scan_in_flight = True
        try:
            self._executor.submit(
                lambda: _scan_skills(roots),
                self._on_scan_finished,
            )
        except Exception as error:
            # A full or shut-down executor must not leave the flag stuck, or
            # skills would never be scanned again this session.
            self._scan_in_flight = False
            logger.warning("Could not schedule the skill scan: %s", error)
            return False
        return True

    def _on_scan_finished(self, output, error):
        """Receive one scan result on the GUI thread."""
        self._scan_in_flight = False
        if error is not None:
            logger.warning("Skill scan failed: %s", error)
            return
        self._apply_scan_result(output or {})

    def _apply_scan_result(self, payload):
        """Store a scan result, classify it, and announce what changed."""
        self._all_skills = list(payload.get("skills", []))
        self._shadowed = list(payload.get("shadowed", []))
        self._roots = list(payload.get("roots", []))
        self._enrolment = load_enrolment_state(self._enrolment_path)
        self._grouped = classify_skills(self._all_skills, self._enrolment)

        logger.info(
            "Skills available: %d enrolled, %d new, %d ignored, %d shadowed",
            len(self._grouped["enrolled"]),
            len(self._grouped["new"]),
            len(self._grouped["declined"]),
            len(self._shadowed),
        )

        self.sig_skills_changed.emit()
        if self._grouped["new"]:
            # The pane decides how to offer them; the controller only says
            # that there is something to offer, and what it would be called.
            logger.info("%s", describe_collection(self._grouped))
            self.sig_new_skills_found.emit(self.grouped)

    # --- enrolment ----------------------------------------------------

    def apply_decisions(self, records, decision):
        """Enrol or ignore several skills at once. Returns True when saved.

        One save per review pass rather than one per row, so an interrupted
        pass cannot leave half a decision on disk.
        """
        if not records:
            return False

        state = record_decisions(self._enrolment, records, decision)
        saved = save_enrolment_state(state, self._enrolment_path)
        if not saved:
            # Reject the in-memory change too: the user would otherwise see
            # their choice take effect and silently lose it on restart.
            logger.warning("Skill decisions were not saved; keeping prior state")
            return False

        self._enrolment = state
        self._grouped = classify_skills(self._all_skills, state)
        self.sig_skills_changed.emit()
        return True

    # --- the active skill ---------------------------------------------

    def build_active_skill_block(self, session):
        """Return the prompt block for the skill attached to ``session``.

        Returns a dict with "block" (possibly ""), "name" and "missing".
        ``missing`` is True when a skill is attached but can no longer be
        resolved -- deleted on disk, or its project closed -- so the pane can
        say so once instead of quietly running a skill-less turn.

        The skill file is re-read here rather than served from the scan cache,
        so editing a ``SKILL.md`` takes effect on the next turn. It is one
        small local read, and the alternative is a stale skill that looks
        active.
        """
        name = str(getattr(session, "active_skill_name", "") or "")
        if not name:
            return {"block": "", "name": "", "missing": False}

        cached = self.find(name)
        if cached is None:
            logger.info(
                "Active skill '%s' is no longer available for session %s",
                name,
                getattr(session, "session_id", "<unknown>"),
            )
            return {"block": "", "name": name, "missing": True}

        # Re-read under the root the scan found it through, so the refreshed
        # record keeps its scope and source label rather than inferring them.
        root = {
            "path": cached.get("root", ""),
            "scope": cached.get("scope", "user"),
            "source_label": cached.get("source_label", ""),
        }
        record = load_skill_record(cached["directory"], root) or cached
        arguments = str(getattr(session, "active_skill_arguments", "") or "")
        block = build_skill_prompt_block(
            record,
            arguments=arguments,
            max_body_chars=self._max_body_chars(),
        )
        return {"block": block, "name": name, "missing": False}

    # --- settings -----------------------------------------------------

    def _settings(self):
        """Return the skill settings mapping, never None."""
        try:
            return self._settings_resolver() or {}
        except Exception as error:
            logger.debug("Skill settings resolver failed: %s", error)
            return {}

    def _skills_enabled(self):
        """Return whether skills are switched on at all."""
        return bool(self._settings().get("skills_enabled", True))

    def _max_body_chars(self):
        """Return the injected-body cap."""
        value = self._settings().get("skill_max_body_chars")
        try:
            return max(1, int(value))
        except (TypeError, ValueError):
            return DEFAULT_MAX_SKILL_BODY_CHARS

    def _resolve_roots(self):
        """Return the roots to scan: the injected ones, or the standard table."""
        if self._roots_provider is not None:
            try:
                return list(self._roots_provider() or ())
            except Exception as error:
                logger.warning("Skill roots provider failed: %s", error)
                return []

        return discover_skill_roots(
            project_path=self._resolve_project_path() or None,
            extra_dirs=self._settings().get("skill_extra_dirs") or (),
            install_dir=self._settings().get("skill_install_dir") or None,
        )

    def _resolve_project_path(self):
        """Return the active project root, or "" when none is open."""
        try:
            return str(self._project_path_resolver() or "")
        except Exception as error:
            logger.debug("Project path resolver failed: %s", error)
            return ""


def _scan_skills(roots):
    """Read the given roots. Runs on a worker thread, so it touches no Qt state.

    Returns the roots alongside the records because the manage dialog reports
    which directories were looked at, including the ones that do not exist --
    "no skills found" is a different message from "nowhere to look".
    """
    result = list_installed_skills(roots)
    result["roots"] = list(roots)
    return result
