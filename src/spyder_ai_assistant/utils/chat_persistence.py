"""Persistence helpers for chat session state.

Phase 6 expands the storage model from "currently open tabs only" to a split
between:

- the tabs that should be restored on startup
- the broader saved session history that powers the history browser

The saved-state helpers keep that schema backward compatible with older files
that only stored ``sessions`` and ``active_index``.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from spyder.config.base import get_conf_path

from spyder_ai_assistant.utils.chat_inference import (
    make_chat_inference_record,
)
from spyder_ai_assistant.utils.prompt_library import (
    get_chat_prompt_preset,
    normalize_chat_prompt_preset,
)

logger = logging.getLogger(__name__)

# The levels a transcript notice can have, as the displays draw them.
NOTICE_LEVELS = ("info", "warning", "error")


# Schema version written into every saved file, the file name used when no
# project is open, and the file's place inside a Spyder project.
CHAT_SESSION_STATE_VERSION = 4
GLOBAL_CHAT_STATE_FILENAME = "spyder-ai-assistant-chat-sessions.json"
PROJECT_CHAT_STATE_RELATIVE_PATH = ".spyproject/ai-assistant/chat-sessions.json"


def get_chat_session_storage_path(project_path=None):
    """Return the storage path for chat sessions in the current scope.

    Parameters
    ----------
    project_path : str or None, optional
        Root of the open Spyder project, if any.

    Returns
    -------
    pathlib.Path
        The project's own chat file when a project is open, otherwise the
        global file in Spyder's configuration folder.
    """
    # Each project keeps its chats inside its own .spyproject folder.
    if project_path:
        return Path(project_path) / PROJECT_CHAT_STATE_RELATIVE_PATH
    return Path(get_conf_path(GLOBAL_CHAT_STATE_FILENAME))


def make_chat_session_record(
    title="",
    messages=None,
    session_id=None,
    created_at=None,
    updated_at=None,
    prompt_preset_id=None,
    temperature_override=None,
    max_tokens_override=None,
):
    """Return one normalized persisted chat session record.

    Parameters
    ----------
    title : str, optional
        The session title; non-strings become "".
    messages : list of dict, optional
        The session's messages.
    session_id : str, optional
        Stable id; a new random id is made when missing or blank.
    created_at, updated_at : str, optional
        ISO-8601 time stamps; ``updated_at`` defaults to ``created_at``, and
        ``created_at`` to now.
    prompt_preset_id : str, optional
        The chat mode; unknown ids become the default mode.
    temperature_override, max_tokens_override : object, optional
        The tab's sampling overrides.

    Returns
    -------
    dict
        A record with every field present and valid, ready to save.
    """
    # Keep only valid messages and a string title.
    normalized_messages = _normalize_messages(messages or [])
    normalized_title = title if isinstance(title, str) else ""

    # Bring both time stamps to UTC ISO-8601; a missing update time equals
    # the creation time.
    created = _normalize_timestamp(created_at)
    updated = _normalize_timestamp(updated_at, default=created)

    return {
        "session_id": _normalize_session_id(session_id),
        "title": normalized_title,
        "messages": normalized_messages,
        "created_at": created,
        "updated_at": updated,
        "prompt_preset_id": normalize_chat_prompt_preset(prompt_preset_id),
        **make_chat_inference_record(
            temperature_override=temperature_override,
            max_tokens_override=max_tokens_override,
        ),
    }


def merge_chat_session_history(open_sessions, history_sessions):
    """Merge the current open sessions into persisted history.

    ``open_sessions`` represent the tabs that should restore on startup.
    ``history_sessions`` represent the broader saved session archive. Closed
    sessions should remain in ``history_sessions`` unless the user deletes
    them intentionally from the history browser.
    """
    # Sessions keyed by id, and the order in which ids were first seen.
    merged = {}
    order = []

    # Start from the saved history.
    for session in _normalize_sessions(history_sessions):
        session_id = session["session_id"]
        merged[session_id] = session
        order.append(session_id)

    # Open tabs replace their older saved copy; empty tabs are not archived.
    for session in _normalize_sessions(open_sessions):
        if not session["messages"]:
            continue
        session_id = session["session_id"]
        merged[session_id] = session
        if session_id not in order:
            order.append(session_id)

    # Most recently updated sessions come first.
    sessions = [merged[session_id] for session_id in order if session_id in merged]
    sessions.sort(key=lambda item: item["updated_at"], reverse=True)
    return sessions


def remove_chat_session_from_history(history_sessions, session_id):
    """Remove one session from a normalized history list.

    Parameters
    ----------
    history_sessions : list of dict
        The saved session history.
    session_id : str
        Id of the session to remove.

    Returns
    -------
    tuple of (list of dict, bool)
        The remaining sessions and whether one was removed.
    """
    # Keep every session but the one named; a changed length means a removal.
    normalized = _normalize_sessions(history_sessions)
    remaining = [
        session for session in normalized if session["session_id"] != session_id
    ]
    return remaining, len(remaining) != len(normalized)


def build_chat_session_history_rows(history_sessions, open_session_ids=None):
    """Return browser-friendly session rows from persisted history.

    Parameters
    ----------
    history_sessions : list of dict
        The saved session history.
    open_session_ids : iterable of str, optional
        Ids of the sessions open as tabs right now.

    Returns
    -------
    list of dict
        One row per non-empty session, newest first, with its title,
        preview, message count, chat mode, update time and open state.
    """
    open_ids = set(open_session_ids or [])
    rows = []

    # Merging with no open tabs normalizes and sorts the history.
    for session in merge_chat_session_history([], history_sessions):
        # Sessions without messages have nothing to show.
        if not session["messages"]:
            continue

        # An untitled session is shown by its first user message.
        preview = _build_session_preview(session["messages"])
        preset = get_chat_prompt_preset(session.get("prompt_preset_id"))
        rows.append(
            {
                "session_id": session["session_id"],
                "title": session["title"] or preview or "Untitled chat",
                "preview": preview,
                "message_count": len(session["messages"]),
                "prompt_preset_id": preset["id"],
                "prompt_preset_label": preset["label"],
                "updated_at": session["updated_at"],
                "updated_label": _format_timestamp_label(session["updated_at"]),
                "is_open": session["session_id"] in open_ids,
            }
        )

    return rows


def filter_chat_session_history_rows(
    rows, search_text="", status_filter="all", sort_key="updated_desc"
):
    """Filter and sort session-history rows for the browser UI.

    Parameters
    ----------
    rows : list of dict
        Rows from :func:`build_chat_session_history_rows`.
    search_text : str, optional
        Case-insensitive text to look for in title, preview, mode and state.
    status_filter : str, optional
        "all", "open" (only open tabs) or "saved" (only closed sessions).
    sort_key : str, optional
        "updated_desc" (default), "updated_asc", "title_asc" or
        "messages_desc".

    Returns
    -------
    list of dict
        Copies of the matching rows in the requested order.
    """
    # Copy the rows and normalize the options so stray case or spaces from
    # the UI do not change the result.
    normalized_rows = [dict(row) for row in (rows or []) if isinstance(row, dict)]
    normalized_search = str(search_text or "").strip().lower()
    normalized_status = str(status_filter or "all").strip().lower()
    normalized_sort = str(sort_key or "updated_desc").strip().lower()

    filtered = []
    for row in normalized_rows:
        # Status filter: keep only open tabs, or only closed sessions.
        if normalized_status == "open" and not row.get("is_open"):
            continue
        if normalized_status == "saved" and row.get("is_open"):
            continue

        # Text filter: search the visible fields together, state word included.
        if normalized_search:
            haystack = "\n".join(
                [
                    str(row.get("title", "")),
                    str(row.get("preview", "")),
                    str(row.get("prompt_preset_label", "")),
                    "open" if row.get("is_open") else "saved",
                ]
            ).lower()
            if normalized_search not in haystack:
                continue

        filtered.append(row)

    # Sort by the requested key; ties are broken by update time.
    if normalized_sort == "updated_asc":
        return sorted(filtered, key=lambda row: row.get("updated_at", ""))
    if normalized_sort == "title_asc":
        return sorted(
            filtered,
            key=lambda row: (
                str(row.get("title", "")).lower(),
                str(row.get("updated_at", "")),
            ),
        )
    if normalized_sort == "messages_desc":
        return sorted(
            filtered,
            key=lambda row: (
                int(row.get("message_count", 0) or 0),
                str(row.get("updated_at", "")),
            ),
            reverse=True,
        )
    # Any other key sorts newest first.
    return sorted(
        filtered,
        key=lambda row: str(row.get("updated_at", "")),
        reverse=True,
    )


def load_chat_session_state(storage_path):
    """Load normalized chat session state from disk.

    Parameters
    ----------
    storage_path : str or pathlib.Path
        The chat session file.

    Returns
    -------
    dict
        ``version``, ``active_index``, ``sessions`` (tabs to restore) and
        ``history`` (all saved sessions); an empty dict when the file is
        missing, unreadable or malformed.
    """
    # No file yet means no saved chats.
    path = Path(storage_path)
    if not path.is_file():
        return {}

    # A file that cannot be read or parsed is logged and treated as empty,
    # so a damaged file never blocks the chat panel.
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        logger.warning("Failed to load chat session state from %s: %s", path, error)
        return {}

    if not isinstance(payload, dict):
        logger.warning("Ignoring malformed chat session state at %s", path)
        return {}

    # Files without a history list use their open sessions as the history.
    sessions = _normalize_sessions(payload.get("sessions", []))
    history = merge_chat_session_history(
        sessions,
        payload.get("history", sessions),
    )
    return {
        "version": CHAT_SESSION_STATE_VERSION,
        "active_index": _normalize_active_index(payload.get("active_index", 0)),
        "sessions": sessions,
        "history": history,
    }


def save_chat_session_state(storage_path, state):
    """Write chat session state atomically to disk.

    Parameters
    ----------
    storage_path : str or pathlib.Path
        The chat session file.
    state : dict
        ``sessions``, ``active_index`` and, optionally, ``history``. Without
        ``history`` the history already on disk is kept.

    Returns
    -------
    bool
        True when the file was written, False when writing failed.
    """
    path = Path(storage_path)
    state = state or {}
    sessions = _normalize_sessions(state.get("sessions", []))

    # Use the caller's history, or keep the one on disk when none is given.
    if "history" in state:
        history_source = state.get("history", [])
    else:
        history_source = load_chat_session_state(path).get("history", [])

    # Merge the open tabs into the history before saving.
    normalized_state = {
        "version": CHAT_SESSION_STATE_VERSION,
        "active_index": _normalize_active_index(state.get("active_index", 0)),
        "sessions": sessions,
        "history": merge_chat_session_history(sessions, history_source),
    }

    # Write to a temporary file, then swap it in, so a crash mid-write never
    # leaves a half-written chat file.
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = path.with_name(f"{path.name}.tmp")
        temp_path.write_text(
            json.dumps(normalized_state, indent=2),
            encoding="utf-8",
        )
        os.replace(temp_path, path)
    except OSError as error:
        logger.warning("Failed to save chat session state to %s: %s", path, error)
        return False

    return True


def _normalize_active_index(value):
    """Return the active tab index as a non-negative integer.

    Loading and saving share this rule, so a malformed value read from disk
    or passed by a caller becomes the first tab instead of an error.

    Parameters
    ----------
    value : object
        The stored or requested active tab index.

    Returns
    -------
    int
        ``value`` when it is an integer, at least 0; otherwise 0.
    """
    # Anything that is not an integer falls back to the first tab.
    if not isinstance(value, int):
        return 0
    return max(0, value)


def _normalize_sessions(sessions):
    """Return a normalized list of persisted chat sessions.

    Parameters
    ----------
    sessions : object
        The stored session list.

    Returns
    -------
    list of dict
        One normalized record per session dict; anything else is skipped.
    """
    # A non-list value holds no sessions.
    if not isinstance(sessions, list):
        return []

    normalized = []
    for session in sessions:
        # Skip entries that are not session dicts.
        if not isinstance(session, dict):
            continue

        # Rebuild each session through the one record builder.
        normalized.append(
            make_chat_session_record(
                title=session.get("title", ""),
                messages=session.get("messages", []),
                session_id=session.get("session_id"),
                created_at=session.get("created_at"),
                updated_at=session.get("updated_at"),
                prompt_preset_id=session.get("prompt_preset_id"),
                temperature_override=session.get("temperature_override"),
                max_tokens_override=session.get("max_tokens_override"),
            )
        )

    return normalized


def _normalize_messages(messages):
    """Return a normalized list of persisted chat messages.

    Parameters
    ----------
    messages : object
        The stored message list.

    Returns
    -------
    list of dict
        User and assistant messages with string content, plus their valid
        notices (replies) or attachments (user messages).
    """
    # A non-list value holds no messages.
    if not isinstance(messages, list):
        return []

    normalized = []
    for message in messages:
        # Skip entries that are not message dicts.
        if not isinstance(message, dict):
            continue

        # Keep only the visible roles, with their content as a string.
        role = message.get("role")
        content = message.get("content", "")
        if role not in {"user", "assistant"}:
            continue
        if not isinstance(content, str):
            content = str(content)

        entry = {"role": role, "content": content}
        # What the transcript showed about this reply (a proposed edit and
        # its outcome, a turn stopped at the limit), so a restored session
        # shows it again. Only replies carry notices.
        notices = (
            _normalize_notices(message.get("notices")) if role == "assistant" else []
        )
        if notices:
            entry["notices"] = notices
        # The files a user message mentioned, as they were read when it was
        # sent, so the model gets the same text again after a restore.
        attachments = (
            _normalize_attachments(message.get("attachments")) if role == "user" else []
        )
        if attachments:
            entry["attachments"] = attachments
        normalized.append(entry)

    return normalized


def _normalize_attachments(attachments):
    """Return the valid ``{"path", "lines", "text", "error"}`` attachments, in order.

    Parameters
    ----------
    attachments : object
        The stored attachment list of one user message.

    Returns
    -------
    list of dict
        The attachments whose four fields are all strings, with only those
        fields kept.
    """
    if not isinstance(attachments, list):
        return []
    # An attachment is kept only when all four fields are strings.
    keys = ("path", "lines", "text", "error")
    return [
        {key: item[key] for key in keys}
        for item in attachments
        if isinstance(item, dict)
        and all(isinstance(item.get(key), str) for key in keys)
    ]


def _normalize_notices(notices):
    """Return the valid ``{"level", "text"}`` notices of one reply, in order.

    Parameters
    ----------
    notices : object
        The stored notice list of one reply.

    Returns
    -------
    list of dict
        The notices with a known level and a string text.
    """
    if not isinstance(notices, list):
        return []
    # Keep notices the displays can draw: a known level and a text string.
    return [
        {"level": notice["level"], "text": notice["text"]}
        for notice in notices
        if isinstance(notice, dict)
        and notice.get("level") in NOTICE_LEVELS
        and isinstance(notice.get("text"), str)
    ]


def _normalize_session_id(value):
    """Return one stable session id string.

    Parameters
    ----------
    value : object
        The stored id.

    Returns
    -------
    str
        The stored id without surrounding spaces, or a new random hex id
        when it is missing or blank.
    """
    # Reuse a valid id so a session keeps its identity across saves.
    if isinstance(value, str) and value.strip():
        return value.strip()
    return uuid4().hex


def current_timestamp():
    """Return the current UTC time in the persisted ISO-8601 format.

    Returns
    -------
    str
        Now, in UTC, as ``YYYY-MM-DDTHH:MM:SS.ffffffZ``.
    """
    # An empty value makes the normalizer return the current time.
    return _normalize_timestamp(None)


def _normalize_timestamp(value, default=None):
    """Normalize timestamps to one UTC ISO-8601 format.

    Parameters
    ----------
    value : object
        A stored ISO-8601 time stamp, with or without a time zone.
    default : str, optional
        Returned when ``value`` cannot be parsed.

    Returns
    -------
    str
        The time in UTC ending in ``Z``; ``default`` when given and
        ``value`` is invalid; otherwise the current time.
    """
    if isinstance(value, str) and value.strip():
        # Python before 3.11 does not parse a trailing "Z", so spell it out.
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            parsed = None
        # A time without a zone is taken as UTC; others are converted to UTC.
        if parsed is not None:
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            else:
                parsed = parsed.astimezone(timezone.utc)
            return parsed.isoformat().replace("+00:00", "Z")

    # Invalid or missing value: the default when given, else now.
    if default is not None:
        return default

    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _build_session_preview(messages):
    """Return a short human-readable preview for a session.

    Parameters
    ----------
    messages : list of dict
        The session's normalized messages.

    Returns
    -------
    str
        The first user message (or the first message) on one line, cut to
        120 characters.
    """
    # The first user message says best what the chat is about.
    preview = ""
    for message in messages:
        if message.get("role") == "user":
            preview = message.get("content", "")
            break

    # Without one, use whatever message comes first.
    if not preview and messages:
        preview = messages[0].get("content", "")

    # Collapse whitespace and cut long previews with an ellipsis.
    preview = " ".join(preview.split())
    if len(preview) > 120:
        preview = f"{preview[:117]}..."
    return preview


def _format_timestamp_label(value):
    """Return one compact label for the history browser.

    Parameters
    ----------
    value : str
        A stored UTC ISO-8601 time stamp.

    Returns
    -------
    str
        The time in the local time zone as ``YYYY-MM-DD HH:MM``, or the raw
        value when it cannot be parsed.
    """
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except Exception:
        # Show an unparseable value as it is rather than hiding the row.
        return value or ""
    # Show the time in the user's own time zone.
    return parsed.astimezone().strftime("%Y-%m-%d %H:%M")
