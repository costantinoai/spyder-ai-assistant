"""Number and text coercion shared by settings, tools and previews.

Settings, project tools and runtime inspection all clamp numbers through
``bounded_int``, and code, selection and variable previews are all cut to one
line through ``one_line_preview``, so each rule is defined and corrected in a
single place.
"""

from __future__ import annotations


def bounded_int(value, default, minimum=None, maximum=None):
    """Return ``value`` as an integer inside the given bounds.

    Args:
        value: Raw value, typically from config or from a tool argument.
        default: Used when ``value`` is not a number.
        minimum: Lower bound, or None to leave the result unbounded below.
        maximum: Upper bound, or None to leave it unbounded above.

    Returns:
        The coerced, clamped integer.
    """
    # Parse the raw value; anything that is not a usable number (None, text,
    # infinity) falls back to the caller's default instead of raising.
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        number = int(default)

    # Clamp to each bound only when the caller gave one, so a missing bound
    # leaves that side open.
    if minimum is not None:
        number = max(int(minimum), number)
    if maximum is not None:
        number = min(int(maximum), number)
    return number


def one_line_preview(text, limit):
    """Return ``text`` on one line, cut to ``limit`` characters.

    Parameters
    ----------
    text : object
        The text to preview; converted with ``str``, None counts as empty.
    limit : int
        Longest preview before the ellipsis.

    Returns
    -------
    str
        The text with every whitespace run collapsed to one space, cut at
        ``limit`` (trailing spaces dropped) with ``...`` added when longer.
    """
    # Collapse all whitespace to single spaces, then cut at the limit.
    normalized = " ".join(str(text or "").split())
    if len(normalized) <= limit:
        return normalized
    return normalized[:limit].rstrip() + "..."
