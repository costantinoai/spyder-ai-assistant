"""Remember which discovered skills the user actually wants.

``skill_library`` reads every skill on the machine, including the ones other
agents installed: 29 of them on the development machine, most from plugin
marketplaces the user never intended to expose to Spyder. Dropping all of that
into the ``/`` popup would make the popup useless and would silently hand
foreign instructions to the chat model.

So a discovered skill is a *proposal*. It becomes invocable only once enrolled,
and a skill the user declined stays quiet without being deleted from disk --
it belongs to another tool, and this plugin has no business removing it. This
module owns that decision state and nothing else: it never reads skill files
and never scans directories, so the "what exists" and "what was decided about
it" halves can be reasoned about, and tested, separately.

Decisions are keyed by the skill's **resolved** directory rather than its name
or its symlink path: a name can collide across roots, and one real skill
directory here is a symlink into a notes repository, so the realpath is the
only stable identity for "this exact skill".
"""

from __future__ import annotations

import json
import logging
import os

from spyder_ai_assistant.utils.chat_persistence import current_timestamp
from spyder_ai_assistant.utils.skill_library import INSTALL_SOURCE_LABEL


logger = logging.getLogger(__name__)


SKILL_ENROLMENT_FILENAME = "spyder-ai-assistant-skills.json"
SKILL_ENROLMENT_STATE_VERSION = 1

# The two decisions a user can make about a proposed skill. A third state,
# "new", is not stored: it is the absence of a record, which is what makes
# "have I asked about this one yet" a question about the file and not about a
# flag that could drift out of step with it.
STATE_ENROLLED = "enrolled"
STATE_DECLINED = "declined"
_VALID_STATES = (STATE_ENROLLED, STATE_DECLINED)


def default_enrolment_path():
    """Return the path of the enrolment file.

    Global, never per project: a repository must not be able to ship its own
    pre-approvals for the skills it also ships.

    Mirrors ``utils.logging``'s fallback so the function still answers when
    Spyder is not importable (tests, tooling).
    """
    try:
        from spyder.config.base import get_conf_path

        return get_conf_path(SKILL_ENROLMENT_FILENAME)
    except Exception:  # pragma: no cover - only without a Spyder install
        return os.path.expanduser(
            os.path.join("~", ".config", "spyder-py3", SKILL_ENROLMENT_FILENAME)
        )


def empty_enrolment_state():
    """Return the state of a user who has never been asked about a skill."""
    return {"version": SKILL_ENROLMENT_STATE_VERSION, "skills": {}}


def load_enrolment_state(path=None):
    """Read the enrolment file, tolerating every way it can be unusable.

    A missing file is the first-run case. A corrupt one is treated the same
    way, loudly in the log: the alternative is refusing to list skills at all
    because a JSON file got truncated, and the cost of starting over is one
    review pass, not lost work.
    """
    target = path or default_enrolment_path()
    try:
        with open(target, "r", encoding="utf-8") as handle:
            loaded = json.load(handle)
    except FileNotFoundError:
        return empty_enrolment_state()
    except (OSError, ValueError) as error:
        logger.warning(
            "Unusable skill enrolment file at %s (%s); starting from empty",
            target,
            error,
        )
        return empty_enrolment_state()

    return _normalize_enrolment_state(loaded)


def _normalize_enrolment_state(loaded):
    """Return a well-formed state mapping from whatever was on disk."""
    if not isinstance(loaded, dict):
        return empty_enrolment_state()

    entries = loaded.get("skills")
    if not isinstance(entries, dict):
        return empty_enrolment_state()

    skills = {}
    for key, entry in entries.items():
        if not isinstance(entry, dict):
            continue
        state = str(entry.get("state", "")).strip().lower()
        if state not in _VALID_STATES:
            # An unrecognized state is the same as never having asked, which
            # means the user gets asked once more rather than a skill being
            # silently enabled or hidden by a value nothing understands.
            continue
        skills[str(key)] = {
            "name": str(entry.get("name", "")),
            "state": state,
            "first_seen": str(entry.get("first_seen", "")),
            "decided_at": str(entry.get("decided_at", "")),
        }

    return {"version": SKILL_ENROLMENT_STATE_VERSION, "skills": skills}


def save_enrolment_state(state, path=None):
    """Write the enrolment file atomically. Returns whether it was written.

    Atomic for the same reason the chat session state is: the file is rewritten
    on every review pass, and a truncated write would cost the user their
    whole collection.
    """
    target = path or default_enrolment_path()
    normalized = _normalize_enrolment_state(state or {})
    temp_path = f"{target}.tmp"

    try:
        os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
        with open(temp_path, "w", encoding="utf-8") as handle:
            json.dump(normalized, handle, indent=2)
        os.replace(temp_path, target)
    except OSError as error:
        logger.warning("Failed to save skill enrolment to %s: %s", target, error)
        return False

    return True


def skill_key(record):
    """Return the enrolment key for one skill record.

    The resolved directory, so a symlinked skill keeps one identity no matter
    which root it was reached through.
    """
    if not record:
        return ""
    return str(
        record.get("resolved_directory") or record.get("directory") or ""
    )


def is_auto_enrolled(record):
    """Return whether a skill needs no asking.

    Only the directory this plugin installs into: putting a skill there is
    already the user saying yes.
    """
    return (record or {}).get("source_label") == INSTALL_SOURCE_LABEL


def classify_skills(skills, state):
    """Split discovered skills by what the user has decided about them.

    Args:
        skills: Records from ``skill_library.list_installed_skills``.
        state: A state mapping from ``load_enrolment_state``.

    Returns:
        A dict with "enrolled" (invocable now), "new" (never asked about, so
        the pane should offer them) and "declined" (left alone). Every record
        appears in exactly one list, and order is preserved from discovery so
        precedence stays visible in the UI.
    """
    entries = (state or {}).get("skills", {})
    grouped = {"enrolled": [], "new": [], "declined": []}

    for record in skills or ():
        if is_auto_enrolled(record):
            grouped["enrolled"].append(record)
            continue
        entry = entries.get(skill_key(record))
        if entry is None:
            grouped["new"].append(record)
        elif entry["state"] == STATE_ENROLLED:
            grouped["enrolled"].append(record)
        else:
            grouped["declined"].append(record)

    return grouped


def enrolled_skills(skills, state):
    """Return just the invocable skills, in discovery order.

    The one function the ``/`` popup and the prompt builder need, so neither
    has to know how the grouping works.
    """
    return classify_skills(skills, state)["enrolled"]


def record_decision(state, record, decision):
    """Record one enrol/decline decision. Returns the updated state.

    The state mapping is copied rather than mutated in place so a caller can
    build up a review pass and only then save, and so a failed save leaves the
    in-memory state matching the file.
    """
    if decision not in _VALID_STATES:
        raise ValueError(f"Unknown skill decision: {decision!r}")

    key = skill_key(record)
    if not key:
        return state or empty_enrolment_state()

    updated = _normalize_enrolment_state(state or {})
    existing = updated["skills"].get(key, {})
    now = current_timestamp()

    updated["skills"][key] = {
        "name": str((record or {}).get("name", "")),
        "state": decision,
        # Kept across decisions: when the skill was first offered is the
        # useful fact, and a re-decision should not rewrite that history.
        "first_seen": existing.get("first_seen") or now,
        "decided_at": now,
    }

    logger.info("Skill %s at %s marked %s", record.get("name"), key, decision)
    return updated


def record_decisions(state, records, decision):
    """Record the same decision for several skills at once.

    The review pass enrols or ignores a batch, and doing that through one
    function keeps the "copy, update, save once" shape rather than saving the
    file per row.
    """
    updated = _normalize_enrolment_state(state or {})
    for record in records or ():
        updated = record_decision(updated, record, decision)
    return updated


def forget_skill(state, record):
    """Drop a skill's decision so it is offered again. Returns new state.

    Used by the Manage Skills dialog's reset, not by discovery: a skill whose
    directory has merely gone missing keeps its record, so that reconnecting an
    external drive or reopening a project does not re-ask about skills the user
    already judged.
    """
    updated = _normalize_enrolment_state(state or {})
    updated["skills"].pop(skill_key(record), None)
    return updated


def describe_collection(grouped):
    """Return a one-line summary of a classification, for logs and the banner.

    Phrased for a person: the banner is the only place the user learns that
    skills were found at all, so the wording lives next to the counting rather
    than being assembled in the widget.
    """
    new_count = len(grouped.get("new", ()))
    if not new_count:
        return ""
    if new_count == 1:
        name = grouped["new"][0].get("name", "one skill")
        return f"Found a new skill: {name}"
    return f"Found {new_count} new skills"
