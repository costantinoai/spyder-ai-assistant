"""Let the model read the files bundled with the attached skill.

A skill's ``SKILL.md`` goes into the system prompt when the user attaches it,
but the specification's whole point is progressive disclosure: the body stays
short and points at ``references/`` and ``scripts/`` for the detail. Without a
way to read those, a skill written for Claude Code loses half of itself here.

So one tool, ``skill.read_file``, scoped to the attached skill's directory and
nothing else. The scope is the security property, and it is enforced the way
``project_tools`` enforces the project root: resolve the candidate to a real
path and refuse anything that does not land inside the root. That catches
absolute paths, ``..`` segments, and symlinks pointing out of the skill --
which matters here more than for the project root, because a skill directory
can *itself* be a symlink into another tree, so the root has to be resolved
too or every read inside it would be refused.

Mirrors ``ProjectToolsService``'s prepare/run split: the half that reads which
skill is attached touches session state and runs on the GUI thread, while the
file access that follows is plain I/O and runs on the worker pool.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from typing import Optional

from spyder_ai_assistant.utils.project_files import resolve_project_path
from spyder_ai_assistant.utils.skill_library import (
    IGNORED_ENTRY_NAMES,
    SKILL_FILENAME,
)
from spyder_ai_assistant.utils.tool_protocol import TOOL_SKILL_READ_FILE, tool_result

logger = logging.getLogger(__name__)


# Same cap as the project file tool: a reference file is prose, and anything
# past this is not something to paste into a turn.
MAX_SKILL_READ_CHARS = 20_000
MAX_SKILL_FILE_BYTES = 2_000_000

# Extensions worth handing to a model. A skill may bundle images or archives
# as assets; reading those as text produces noise, not information.
READABLE_SUFFIXES = frozenset(
    {
        ".md",
        ".markdown",
        ".txt",
        ".rst",
        ".py",
        ".sh",
        ".bash",
        ".js",
        ".ts",
        ".json",
        ".yaml",
        ".yml",
        ".toml",
        ".ini",
        ".cfg",
        ".csv",
        ".tsv",
        ".sql",
        ".html",
        ".css",
        ".xml",
    }
)


@dataclass
class PreparedSkillRequest:
    """One skill tool request after its GUI-thread preparation.

    ``result`` is already filled in when the request cannot run at all -- no
    skill attached, unknown tool, skills switched off -- and ``root`` holds
    the resolved skill directory otherwise.
    """

    tool: str
    args: dict = field(default_factory=dict)
    root: str = ""
    skill_name: str = ""
    result: Optional[dict] = None


class SkillToolsService:
    """Read files inside whichever skill is attached to the active chat tab."""

    def __init__(self, active_skill_resolver, enabled_resolver=None):
        """Store how to find the attached skill and whether skills are on.

        Parameters
        ----------
        active_skill_resolver : callable
            Returns the attached skill's record, or None.
        enabled_resolver : callable or None
            Returns whether skills are enabled; None means always.
        """
        # Returns the attached skill's record, or None. Asked per request
        # rather than captured, because the user can detach a skill or switch
        # tabs between one turn and the next.
        self._active_skill_resolver = active_skill_resolver
        self._enabled_resolver = enabled_resolver or (lambda: True)

    # --- public entry points ------------------------------------------

    def prepare_request(self, request) -> PreparedSkillRequest:
        """Resolve one request against the attached skill, without running it.

        This half reads which skill the active tab is using, which is GUI
        state. The file access does not, which is why it lives in
        ``run_prepared``.

        Parameters
        ----------
        request : dict
            The tool request, with ``tool`` and ``args``.

        Returns
        -------
        PreparedSkillRequest
            The request with its skill folder, or with a ready error result.
        """
        # Read the tool name and its arguments, tolerating a missing mapping.
        tool = str((request or {}).get("tool", "") or "")
        args = (request or {}).get("args") or {}
        if not isinstance(args, dict):
            args = {}
        # Copied so the worker thread reads a snapshot the caller cannot
        # mutate underneath it.
        args = dict(args)

        # Refuse early, in this order: unknown tool, skills switched off, no
        # skill attached, skill folder gone.
        if tool != TOOL_SKILL_READ_FILE:
            return PreparedSkillRequest(
                tool, args, result=self.error_result(tool, f"Unsupported tool: {tool}")
            )

        if not self._enabled_resolver():
            return PreparedSkillRequest(
                tool,
                args,
                result=self.error_result(
                    tool, "Skills are switched off in Assistant Settings."
                ),
            )

        record = self._resolve_active_skill()
        if not record:
            return PreparedSkillRequest(
                tool,
                args,
                result=self.error_result(
                    tool,
                    "No skill is attached to this chat tab, so there are no "
                    "skill files to read.",
                ),
            )

        # The *resolved* directory: a skill directory can be a symlink into
        # another tree, and resolve_project_path compares real paths, so the
        # link path as root would refuse every file in the skill.
        root = record.get("resolved_directory") or record.get("directory") or ""
        if not root or not os.path.isdir(root):
            return PreparedSkillRequest(
                tool,
                args,
                result=self.error_result(
                    tool, f"The skill directory {root} is no longer available."
                ),
            )

        return PreparedSkillRequest(
            tool, args, root=os.path.realpath(root), skill_name=record.get("name", "")
        )

    def run_prepared(self, prepared: PreparedSkillRequest) -> dict:
        """Execute one prepared request. Safe to call off the GUI thread.

        Returns the same envelope shape as the project and runtime tools, so
        the chat observation formatter treats all three alike.

        Parameters
        ----------
        prepared : PreparedSkillRequest
            The request from :meth:`prepare_request`.

        Returns
        -------
        dict
            The tool result envelope.
        """
        # A request refused during preparation already carries its answer.
        if prepared.result is not None:
            return prepared.result

        logger.info(
            "Executing skill tool request: tool=%s skill=%s args=%s",
            prepared.tool,
            prepared.skill_name,
            prepared.args,
        )
        # A ValueError is a refusal written for the model; anything else is
        # an unexpected failure that is also logged.
        try:
            payload, note = self._read_file(prepared.root, prepared.args)
        except ValueError as error:
            return self.error_result(prepared.tool, str(error), root=prepared.root)
        except Exception as error:  # pragma: no cover - defensive
            logger.exception("Skill tool %s failed", prepared.tool)
            return self.error_result(
                prepared.tool, f"{prepared.tool} failed: {error}", root=prepared.root
            )

        logger.info("Skill tool %s completed (%s)", prepared.tool, note or "ok")
        return tool_result(
            "skill", prepared.tool, root=prepared.root, payload=payload, query_note=note
        )

    def execute_request(self, request) -> dict:
        """Prepare and run in one call, for callers on a single thread.

        Parameters
        ----------
        request : dict
            The tool request.

        Returns
        -------
        dict
            The tool result envelope.
        """
        return self.run_prepared(self.prepare_request(request))

    @staticmethod
    def error_result(tool, message, root=""):
        """Return the failure envelope for one skill tool call.

        Parameters
        ----------
        tool : str
            The tool name.
        message : str
            The failure message.
        root : str
            The skill folder, when known.

        Returns
        -------
        dict
            A failed tool result envelope.
        """
        return tool_result("skill", tool, root=root, error=message)

    # --- internals ----------------------------------------------------

    def _resolve_active_skill(self):
        """Return the attached skill's record, or None."""
        # A failing resolver means "no skill", not an error for the caller.
        try:
            return self._active_skill_resolver() or None
        except Exception as error:
            logger.debug("Active skill resolver failed: %s", error)
            return None

    def _read_file(self, root, args):
        """Return the text of one file inside the skill directory.

        Parameters
        ----------
        root : str
            The skill folder, resolved.
        args : dict
            ``path`` and optional ``max_chars``.

        Returns
        -------
        tuple of (dict, str)
            ``{"path", "content", "truncated"}`` and a note.

        Raises
        ------
        ValueError
            When the file is missing, outside the skill, not text or too big.
        """
        # The path is required.
        relative = str(args.get("path", "") or "").strip()
        if not relative:
            raise ValueError(f"{TOOL_SKILL_READ_FILE} needs a 'path' argument.")

        # The containment check. Shared with the project tools rather than
        # written again, because this is the one rule that must not have two
        # implementations that can drift apart.
        absolute = resolve_project_path(root, relative)

        # Only regular files that are not tool metadata, have a text
        # extension and fit the size limit are read.
        if not os.path.isfile(absolute):
            raise ValueError(f"No such file in the skill: {relative}")

        name = os.path.basename(absolute)
        if name in IGNORED_ENTRY_NAMES:
            raise ValueError(f"{relative} is not a readable skill file.")

        suffix = os.path.splitext(absolute)[1].lower()
        if suffix not in READABLE_SUFFIXES:
            raise ValueError(
                f"{relative} is not a text file the assistant can read "
                f"(allowed: {', '.join(sorted(READABLE_SUFFIXES))})."
            )

        size = os.path.getsize(absolute)
        if size > MAX_SKILL_FILE_BYTES:
            raise ValueError(
                f"{relative} is {size} bytes, over the "
                f"{MAX_SKILL_FILE_BYTES} byte limit."
            )

        # Read one character more than the cap, to know whether it was cut.
        max_chars = _bounded_max_chars(args.get("max_chars"))
        with open(absolute, "r", encoding="utf-8", errors="replace") as handle:
            text = handle.read(max_chars + 1)

        truncated = len(text) > max_chars
        if truncated:
            text = text[:max_chars]

        note = f"truncated at {max_chars} characters" if truncated else ""
        payload = {
            "path": relative,
            "content": text,
            "truncated": truncated,
        }
        return payload, note


def _bounded_max_chars(value):
    """Return a usable character cap from whatever the model asked for.

    Parameters
    ----------
    value : object
        The requested ``max_chars``.

    Returns
    -------
    int
        A cap between 1 and ``MAX_SKILL_READ_CHARS``; the maximum when the
        value is not a number.
    """
    try:
        requested = int(value)
    except (TypeError, ValueError):
        return MAX_SKILL_READ_CHARS
    return max(1, min(requested, MAX_SKILL_READ_CHARS))


def build_skill_tools_instructions(record):
    """Return the system-prompt section describing ``skill.read_file``.

    Built only when a skill is attached, and naming that skill's own files.
    Advertising the tool unconditionally would put instructions about reading
    a directory that does not exist into every turn of every session, which
    is exactly the prompt bloat the explicit-invocation design avoids.

    Parameters
    ----------
    record : dict or None
        The attached skill's record.

    Returns
    -------
    str
        The prompt section, or "" when there is nothing to read.
    """
    if not record:
        return ""

    from spyder_ai_assistant.utils.runtime_bridge import RUNTIME_REQUEST_TAG

    # Offer only the files the tool would actually read.
    inventory = [
        entry
        for entry in _skill_file_names(record)
        if os.path.splitext(entry)[1].lower() in READABLE_SUFFIXES
    ]
    if not inventory:
        # Nothing to read: a skill whose instructions are self-contained
        # should not be told about a tool it cannot use.
        return ""

    example = (
        f"<{RUNTIME_REQUEST_TAG}>\n"
        f'{{"tool":"{TOOL_SKILL_READ_FILE}","args":{{"path":"{inventory[0]}"}}}}\n'
        f"</{RUNTIME_REQUEST_TAG}>"
    )
    return (
        f"The active skill '{record.get('name', '')}' bundles files you may "
        "read through the same request block, by relative path:\n"
        f"- {TOOL_SKILL_READ_FILE} args: path, max_chars\n"
        "Example:\n"
        f"{example}\n"
        "Read one only when the skill's instructions point at it. Paths "
        "outside the skill's own directory are refused."
    )


def _skill_file_names(record):
    """Return the skill's own files, one level deep, as relative paths.

    Parameters
    ----------
    record : dict
        The skill's record.

    Returns
    -------
    list of str
        Files in the skill root (except SKILL.md) and in its direct
        subfolders, in name order.
    """
    root = record.get("resolved_directory") or record.get("directory") or ""
    names = []
    try:
        entries = sorted(os.scandir(root), key=lambda entry: entry.name)
    except OSError:
        return names

    # Skip hidden and ignored entries; list a subfolder's visible files.
    for entry in entries:
        if entry.name.startswith(".") or entry.name in IGNORED_ENTRY_NAMES:
            continue
        if entry.is_dir():
            try:
                children = sorted(os.scandir(entry.path), key=lambda c: c.name)
            except OSError:
                continue
            names.extend(
                f"{entry.name}/{child.name}"
                for child in children
                if child.is_file() and not child.name.startswith(".")
            )
        elif entry.name != SKILL_FILENAME:
            names.append(entry.name)
    return names
