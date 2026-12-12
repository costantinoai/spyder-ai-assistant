"""Helpers for browsing and deleting chat exchanges within one session.

An "exchange" is one user message plus the assistant reply that follows it
(or a lone message of either role). The chat panel lists exchanges so the
user can review a long conversation and remove one turn from it.
"""

from __future__ import annotations


def build_chat_exchange_rows(messages):
    """Return browser-friendly rows for the visible exchange list.

    Parameters
    ----------
    messages : list of dict or None
        Visible chat messages, each with ``role`` and ``content`` keys.

    Returns
    -------
    list of dict
        One row per exchange with its index, title, one-line preview, answer
        status, full preview text and the message range it covers.
    """
    rows = []
    # Walk the exchanges in transcript order; the index becomes the row id.
    for exchange_index, exchange in enumerate(_build_chat_exchanges(messages)):
        user_content = exchange.get("user_content", "")
        assistant_content = exchange.get("assistant_content", "")

        # Build the multi-line preview from whichever sides of the turn exist.
        preview_parts = []
        if user_content:
            preview_parts.append(f"You:\n{user_content}")
        if assistant_content:
            preview_parts.append(f"\nAI:\n{assistant_content}")
        preview = "\n".join(part for part in preview_parts if part)

        # A turn without an assistant reply is still waiting for an answer.
        status = "Answered" if assistant_content else "Pending"

        # The one-line preview falls back to the reply when no user text exists.
        rows.append(
            {
                "exchange_index": exchange_index,
                "title": f"Turn {exchange_index + 1}",
                "user_preview": _preview_text(user_content or assistant_content),
                "status": status,
                "preview": preview.strip(),
                "start_index": exchange["start_index"],
                "end_index": exchange["end_index"],
            }
        )
    return rows


def delete_chat_exchange(messages, exchange_index):
    """Delete one exchange from a visible chat transcript.

    Parameters
    ----------
    messages : list of dict or None
        Visible chat messages.
    exchange_index : int
        Index of the exchange to remove, as given by
        :func:`build_chat_exchange_rows`.

    Returns
    -------
    tuple of (list of dict, bool)
        The updated message list and whether an exchange was removed. An
        invalid index returns the messages unchanged and ``False``.
    """
    # Copy the input so the caller's list is never changed in place.
    normalized = list(messages or [])
    rows = build_chat_exchange_rows(normalized)

    # Reject indices that are not integers or fall outside the exchange list.
    if not isinstance(exchange_index, int):
        return normalized, False
    if exchange_index < 0 or exchange_index >= len(rows):
        return normalized, False

    # Cut out the message range that this exchange covers.
    row = rows[exchange_index]
    start_index = row["start_index"]
    end_index = row["end_index"]
    updated = normalized[:start_index] + normalized[end_index:]
    return updated, True


def _build_chat_exchanges(messages):
    """Return normalized exchange ranges from a visible message list.

    Parameters
    ----------
    messages : list of dict or None
        Visible chat messages.

    Returns
    -------
    list of dict
        One entry per exchange with ``start_index`` and ``end_index`` (a
        half-open range into the filtered user/assistant message list) and
        the normalized user and assistant text.
    """
    exchanges = []
    # Keep only user and assistant messages; system or tool entries are not
    # part of the visible turns.
    normalized = [
        message for message in list(messages or [])
        if isinstance(message, dict)
        and message.get("role") in {"user", "assistant"}
    ]

    # Scan the messages once, grouping each user message with the reply
    # that directly follows it.
    index = 0
    while index < len(normalized):
        start_index = index
        message = normalized[index]
        user_content = ""
        assistant_content = ""

        if message.get("role") == "user":
            # A user message opens a turn; take the next message as its reply
            # only when it comes from the assistant.
            user_content = message.get("content", "")
            index += 1
            if (
                index < len(normalized)
                and normalized[index].get("role") == "assistant"
            ):
                assistant_content = normalized[index].get("content", "")
                index += 1
        else:
            # An assistant message with no user message before it forms a
            # turn of its own.
            assistant_content = message.get("content", "")
            index += 1

        # Record the half-open range this turn covers and its text.
        exchanges.append(
            {
                "start_index": start_index,
                "end_index": index,
                "user_content": _normalize_text(user_content),
                "assistant_content": _normalize_text(assistant_content),
            }
        )

    return exchanges


def _normalize_text(value):
    """Return one safe message body string.

    Parameters
    ----------
    value : object
        A message body, usually a string.

    Returns
    -------
    str
        The value itself when it is a string, otherwise its string form
        (``""`` for falsy values such as ``None``).
    """
    # Non-string bodies are converted so later string operations never fail.
    if not isinstance(value, str):
        return str(value or "")
    return value


def _preview_text(value, max_length=72):
    """Return one short single-line preview for a message.

    Parameters
    ----------
    value : object
        The message body.
    max_length : int, optional
        Longest preview in characters, ellipsis included.

    Returns
    -------
    str
        The body with all whitespace runs collapsed to single spaces, cut
        with ``...`` when longer than ``max_length``.
    """
    # Collapse newlines and repeated spaces so the preview fits on one line.
    preview = " ".join(_normalize_text(value).split())
    # Truncate long previews, leaving room for the three-dot ellipsis.
    if len(preview) > max_length:
        return f"{preview[:max_length - 3]}..."
    return preview
