"""Run a script bundled with the attached skill, once the user has agreed.

Skills may ship executable helpers, and several real ones do. Running them is
the most dangerous thing in this feature, because a skill can arrive as a
folder in a cloned repository: its instructions *and* its scripts are written
by whoever packed it, and this plugin reads skill directories belonging to
three other tools.

The whole design follows from that:

- the model may *ask*, but nothing runs until the user accepts a dialog that
  shows the resolved command and the script's full text;
- an acceptance is remembered against the script's content hash, not its path,
  so approve-then-edit cannot slip a changed script past the gate;
- approvals are stored globally and never in project state, so a repository
  cannot ship its own pre-approvals for the scripts it also ships;
- the interpreter comes from an extension table, never from a shebang, since
  honouring ``#!/bin/sh`` would hand a skill an arbitrary shell;
- the command is always a list argv, never a shell string;
- the run itself is bounded in output and wall-clock by the same helper the
  git calls use.

This module decides and remembers. It does not ask (that is the dialog) and it
does not run (that is the plugin, on the worker pool), so the policy is
testable without a screen or a subprocess.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sys

from spyder_ai_assistant.utils.chat_persistence import current_timestamp
from spyder_ai_assistant.utils.project_files import resolve_project_path
from spyder_ai_assistant.utils.skill_library import IGNORED_ENTRY_NAMES


logger = logging.getLogger(__name__)


SKILL_SCRIPT_TRUST_FILENAME = "spyder-ai-assistant-skill-scripts.json"
SKILL_SCRIPT_TRUST_VERSION = 1

# Which extensions may run, and with what. Python only for now, using the
# interpreter Spyder itself runs under: it is the one that certainly exists,
# and it is the environment a skill written for this IDE would expect.
#
# ``.sh`` is deliberately absent. A shell script is a request to run arbitrary
# shell, and nothing in the current feature needs it; adding it later is a
# decision to take on its own rather than a line to slip into a table.
INTERPRETERS = {".py": [sys.executable]}

# Output and wall-clock ceilings, overridable from settings within reason.
DEFAULT_SCRIPT_TIMEOUT_S = 30
DEFAULT_SCRIPT_MAX_BYTES = 65_536

# A script the user is asked to read has to be readable in a dialog. Past
# this, the confirmation would be a formality rather than a decision.
MAX_SCRIPT_PREVIEW_BYTES = 200_000


class SkillScriptError(Exception):
    """One script could not be prepared, with a reason fit to show a user."""


# --- the trust store ------------------------------------------------------

def default_trust_path():
    """Return the path of the approvals file.

    Global, never per project: a repository must not be able to ship
    pre-approvals for its own scripts.
    """
    try:
        from spyder.config.base import get_conf_path

        return get_conf_path(SKILL_SCRIPT_TRUST_FILENAME)
    except Exception:  # pragma: no cover - only without a Spyder install
        return os.path.expanduser(
            os.path.join("~", ".config", "spyder-py3", SKILL_SCRIPT_TRUST_FILENAME)
        )


def empty_trust_state():
    """Return the approvals of a user who has never approved a script."""
    return {"version": SKILL_SCRIPT_TRUST_VERSION, "scripts": {}}


def load_trust_state(path=None):
    """Read the approvals file, tolerating every way it can be unusable.

    A corrupt file is treated as empty, loudly in the log: the consequence is
    being asked again, which is the safe direction to fail in.
    """
    target = path or default_trust_path()
    try:
        with open(target, "r", encoding="utf-8") as handle:
            loaded = json.load(handle)
    except FileNotFoundError:
        return empty_trust_state()
    except (OSError, ValueError) as error:
        logger.warning(
            "Unusable skill script approvals at %s (%s); starting from empty",
            target,
            error,
        )
        return empty_trust_state()

    return _normalize_trust_state(loaded)


def _normalize_trust_state(loaded):
    """Return a well-formed approvals mapping from whatever was on disk."""
    if not isinstance(loaded, dict):
        return empty_trust_state()

    entries = loaded.get("scripts")
    if not isinstance(entries, dict):
        return empty_trust_state()

    scripts = {}
    for key, entry in entries.items():
        if not isinstance(entry, dict):
            continue
        digest = str(entry.get("sha256", "")).strip().lower()
        # An entry without a usable digest cannot authorise anything: the
        # digest *is* the approval, so this is the same as no record at all.
        if not digest:
            continue
        scripts[str(key)] = {
            "sha256": digest,
            "skill": str(entry.get("skill", "")),
            "approved_at": str(entry.get("approved_at", "")),
        }

    return {"version": SKILL_SCRIPT_TRUST_VERSION, "scripts": scripts}


def save_trust_state(state, path=None):
    """Write the approvals file atomically. Returns whether it was written."""
    target = path or default_trust_path()
    normalized = _normalize_trust_state(state or {})
    temp_path = f"{target}.tmp"

    try:
        os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
        with open(temp_path, "w", encoding="utf-8") as handle:
            json.dump(normalized, handle, indent=2)
        os.replace(temp_path, target)
    except OSError as error:
        logger.warning("Failed to save skill script approvals to %s: %s", target, error)
        return False

    return True


def script_digest(absolute_path):
    """Return the SHA-256 of one script's bytes.

    The content, not the path: an approval must not survive an edit, which is
    the whole reason this is hashed rather than remembered by name.
    """
    digest = hashlib.sha256()
    with open(absolute_path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65_536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def is_script_trusted(state, absolute_path, digest):
    """Return whether this exact script content has been approved before."""
    entry = (state or {}).get("scripts", {}).get(os.path.realpath(absolute_path))
    return bool(entry) and entry.get("sha256") == digest


def record_script_trust(state, absolute_path, digest, skill_name=""):
    """Remember an approval for this script content. Returns the new state."""
    updated = _normalize_trust_state(state or {})
    updated["scripts"][os.path.realpath(absolute_path)] = {
        "sha256": digest,
        "skill": str(skill_name or ""),
        "approved_at": current_timestamp(),
    }
    logger.info(
        "Approved skill script %s (%s) for skill '%s'",
        absolute_path,
        digest[:12],
        skill_name,
    )
    return updated


def forget_script_trust(state, absolute_path=None, skill_name=None):
    """Drop approvals, by script or for a whole skill. Returns the new state.

    Used by the Manage Skills dialog's reset, so a user who changes their mind
    about a skill can revoke what they allowed it to run without hunting
    through a JSON file.
    """
    updated = _normalize_trust_state(state or {})
    if absolute_path:
        updated["scripts"].pop(os.path.realpath(absolute_path), None)
    if skill_name:
        updated["scripts"] = {
            key: entry
            for key, entry in updated["scripts"].items()
            if entry.get("skill") != skill_name
        }
    return updated


# --- resolving a request --------------------------------------------------

def resolve_skill_script(record, relative, arguments=()):
    """Return everything needed to ask about, and then run, one script.

    Raises ``SkillScriptError`` when the request cannot be honoured at all,
    with a message written for the user rather than for a log.

    Returns a mapping with the resolved paths, the interpreter, the exact
    argv, the working directory, the content digest and the script's text --
    the dialog needs all of it, and the runner needs most of it, so it is
    resolved once here rather than twice in two places.
    """
    if not record:
        raise SkillScriptError(
            "No skill is attached to this chat tab, so there is no script to run."
        )

    relative = str(relative or "").strip()
    if not relative:
        raise SkillScriptError("A script path is required.")

    root = record.get("resolved_directory") or record.get("directory") or ""
    if not root or not os.path.isdir(root):
        raise SkillScriptError(
            f"The skill directory {root} is no longer available."
        )
    root = os.path.realpath(root)

    try:
        # The same containment rule as every other read: resolve and refuse
        # anything that lands outside the skill.
        absolute = resolve_project_path(root, relative)
    except ValueError as error:
        raise SkillScriptError(str(error)) from error

    if not os.path.isfile(absolute):
        raise SkillScriptError(f"No such script in the skill: {relative}")
    if os.path.basename(absolute) in IGNORED_ENTRY_NAMES:
        raise SkillScriptError(f"{relative} is not a runnable script.")

    suffix = os.path.splitext(absolute)[1].lower()
    interpreter = INTERPRETERS.get(suffix)
    if interpreter is None:
        raise SkillScriptError(
            f"{relative} cannot be run: only "
            f"{', '.join(sorted(INTERPRETERS))} scripts are supported."
        )

    size = os.path.getsize(absolute)
    if size > MAX_SCRIPT_PREVIEW_BYTES:
        # The user is being asked to approve something they cannot read.
        raise SkillScriptError(
            f"{relative} is {size} bytes, too large to review before running."
        )

    safe_arguments = _normalize_arguments(arguments)

    with open(absolute, "r", encoding="utf-8", errors="replace") as handle:
        text = handle.read()

    return {
        "skill": record.get("name", ""),
        "scope": record.get("scope", ""),
        "source_label": record.get("source_label", ""),
        "relative": relative,
        "absolute": absolute,
        "root": root,
        "interpreter": interpreter[0],
        # A list, never a shell string: nothing here is parsed by a shell.
        "argv": list(interpreter) + [absolute] + safe_arguments,
        "arguments": safe_arguments,
        "digest": script_digest(absolute),
        "text": text,
    }


def _normalize_arguments(arguments):
    """Return the model's arguments as a list of plain strings.

    Each becomes one argv element, so nothing needs quoting and nothing can
    inject a second command; a mapping or a nested list is not an argument
    list and is refused rather than stringified into something surprising.
    """
    if arguments in (None, ""):
        return []
    if isinstance(arguments, str):
        # A single string is one argument, not a command line to split: the
        # alternative invites shell-style quoting rules that do not exist here.
        return [arguments]
    if isinstance(arguments, (list, tuple)):
        normalized = []
        for item in arguments:
            if isinstance(item, (str, int, float, bool)):
                normalized.append(str(item))
            else:
                raise SkillScriptError(
                    "Script arguments must be strings or numbers."
                )
        return normalized
    raise SkillScriptError("Script arguments must be a list.")


def script_approval_needed(state, resolved):
    """Return whether the user still has to be asked about this script."""
    return not is_script_trusted(state, resolved["absolute"], resolved["digest"])


def bounded_script_limits(settings=None):
    """Return the (timeout, max bytes) a script run is held to."""
    settings = settings or {}
    try:
        timeout = max(1, int(settings.get("skill_script_timeout_s")))
    except (TypeError, ValueError):
        timeout = DEFAULT_SCRIPT_TIMEOUT_S
    try:
        max_bytes = max(1_024, int(settings.get("skill_script_max_bytes")))
    except (TypeError, ValueError):
        max_bytes = DEFAULT_SCRIPT_MAX_BYTES
    return timeout, max_bytes


def script_environment(resolved, base_env=None):
    """Return the environment one script runs with.

    A copy of the current one plus the skill's own directory, so a script can
    find its references without guessing where it was installed -- which is
    what a skill written for another tool's layout would otherwise have to do.
    """
    env = dict(base_env if base_env is not None else os.environ)
    env["SPYDER_AI_SKILL_DIR"] = resolved["root"]
    env["SPYDER_AI_SKILL_NAME"] = resolved.get("skill", "")
    return env


def build_skill_script_instructions(record, scripts_enabled=True):
    """Return the system-prompt section describing ``skill.run_script``.

    Returns "" when the skill ships no runnable script, or when the user has
    switched script execution off -- in which case the model is not told the
    tool exists, rather than being invited to ask for something that will
    always be refused.
    """
    if not record or not scripts_enabled:
        return ""

    from spyder_ai_assistant.utils.runtime_bridge import RUNTIME_REQUEST_TAG
    from spyder_ai_assistant.utils.tool_protocol import TOOL_SKILL_RUN_SCRIPT

    scripts = list_runnable_scripts(record)
    if not scripts:
        return ""

    example = (
        f"<{RUNTIME_REQUEST_TAG}>\n"
        f'{{"tool":"{TOOL_SKILL_RUN_SCRIPT}","args":'
        f'{{"path":"{scripts[0]}","arguments":[]}}}}\n'
        f"</{RUNTIME_REQUEST_TAG}>"
    )
    return (
        f"The active skill bundles scripts you may ask to run: "
        f"{', '.join(scripts)}\n"
        f"- {TOOL_SKILL_RUN_SCRIPT} args: path, arguments (a list of strings)\n"
        "Example:\n"
        f"{example}\n"
        "The user is shown the command and the script and must approve it "
        "before anything runs, so ask only when the skill's instructions "
        "call for it, and expect a refusal to be a normal answer."
    )


def list_runnable_scripts(record):
    """Return the skill's runnable scripts as relative paths.

    Looks through the whole skill rather than only ``scripts/``: real skills
    keep their helpers beside ``SKILL.md``, so requiring the conventional
    folder would hide every one of them.
    """
    root = record.get("resolved_directory") or record.get("directory") or ""
    found = []

    def walk(directory, prefix, depth):
        if depth > 2:
            return
        try:
            entries = sorted(os.scandir(directory), key=lambda entry: entry.name)
        except OSError:
            return
        for entry in entries:
            if entry.name.startswith(".") or entry.name in IGNORED_ENTRY_NAMES:
                continue
            relative = f"{prefix}{entry.name}"
            if entry.is_dir():
                walk(entry.path, f"{relative}/", depth + 1)
            elif os.path.splitext(entry.name)[1].lower() in INTERPRETERS:
                found.append(relative)

    walk(root, "", 1)
    return found
