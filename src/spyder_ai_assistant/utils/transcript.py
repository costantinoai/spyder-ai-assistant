"""Appearance and text contracts shared by both Qt transcript views."""

from __future__ import annotations

import json
import re

from qtpy.QtCore import QUrl
from qtpy.QtGui import QDesktopServices

from spyder_ai_assistant.utils.assistant_settings import (
    ASSISTANT_APPEARANCE_KEYS,
    AssistantSettings,
)
from spyder_ai_assistant.utils.mentions import describe_attachments

# Both views batch streaming work and interpret proximity to the bottom alike.
STREAM_RENDER_INTERVAL_MS = 33
# Every stream frame re-renders the whole reply, so a frame costs more as
# the reply grows: measured in a live Spyder, 13 ms at 50 lines, 39 ms at 150
# and 113 ms at 500. At a fixed cadence a long reply is therefore redrawn
# back to back and the interface has no time left for anything else. A frame
# may instead take about one part in this factor of the time, and the wait
# is capped so that even a very long reply visibly moves twice a second.
STREAM_FRAME_COST_FACTOR = 4
STREAM_RENDER_INTERVAL_MAX_MS = 500
# How close to the bottom (in pixels) still counts as "following" the stream.
SCROLL_BOTTOM_THRESHOLD_PX = 30
# The appearance settings that change how the Markdown renderer draws code.
RENDERER_APPEARANCE_KEYS = (
    "code_font_family",
    "code_font_size",
    "pygments_style_dark",
    "pygments_style_light",
)
# Who a message is from. A notice is the assistant speaking about itself
# (an error, a tool that ran), so it sits on the assistant's side.
ROLE_USER = "user"
ROLE_ASSISTANT = "assistant"
ROLE_NOTICE = "notice"

# The only schemes a link in a message may open. Message text is model
# output: it must not be able to open local files or anything else the
# desktop would hand to another program.
WEB_LINK_SCHEMES = ("http", "https")

# The suggestions an empty chat offers: the button label, then the message
# that a click sends.
STARTER_ACTIONS = (
    ("Explain this file", "Explain what the open file does."),
    ("Find a bug", "Review the open file and point out likely bugs."),
    ("Write a docstring", "Write a docstring for the function at my cursor."),
)


def replay_messages(display, messages):
    """Draw a saved conversation onto a transcript, message by message.

    One loop for both transcripts, so a restored session reads the same in
    either. A reply's notices (a proposed edit and its outcome, a turn
    stopped at the limit) come before the reply, where they appeared while
    it was being written. A reply with no text, which is how a stopped turn
    is saved, shows its notices alone. A user message's attachments (its @
    mentions) are named in a notice after it. Other roles are not drawn.
    """
    for message in messages or []:
        role = message.get("role")
        content = message.get("content", "")
        # The user's own message, then what its mentions attached.
        if role == ROLE_USER:
            display.append_user_message(content)
            # What the message's @ mentions attached, as shown when it was sent.
            if message.get("attachments"):
                display.append_info(describe_attachments(message["attachments"]))
        # A reply: its notices first, then its text when it has any.
        elif role == ROLE_ASSISTANT:
            for notice in message.get("notices") or []:
                _NOTICE_DRAWERS[notice["level"]](display, notice["text"])
            if content:
                display.append_assistant_message(content)


# How each notice level is drawn, by the display's own method.
_NOTICE_DRAWERS = {
    "info": lambda display, text: display.append_info(text),
    "warning": lambda display, text: display.append_warning(text),
    "error": lambda display, text: display.append_error(text),
}


def next_stream_interval_ms(last_frame_cost_ms):
    """How long to wait before the next stream frame, given the last one's cost.

    Cheap frames keep the base cadence. An expensive frame buys a wait in
    proportion to its cost, up to the cap, so rendering never takes more
    than a fixed share of the interface thread's time.
    """
    # Clamp the cost-scaled wait between the base cadence and the cap.
    return min(
        STREAM_RENDER_INTERVAL_MAX_MS,
        max(STREAM_RENDER_INTERVAL_MS, last_frame_cost_ms * STREAM_FRAME_COST_FACTOR),
    )


def resolve_appearance(values=None):
    """Normalize appearance using the settings schema's defaults and bounds.

    Direct widget updates and configuration updates must have identical
    meaning. Font sizes are points and bubble geometry is pixels. A dict
    override is serialized before using the configuration normalizer.
    """
    values = dict(values or {})
    # The configuration stores colour overrides as JSON text; convert a dict
    # to that form so both routes go through the same normalizer.
    overrides = values.get("theme_color_overrides")
    if isinstance(overrides, dict):
        values["theme_color_overrides"] = json.dumps(overrides, sort_keys=True)
    # Normalize through the settings schema, then keep only appearance keys
    # plus the light/dark flag, which is not a stored setting.
    settings = AssistantSettings.from_mapping(values)
    result = {key: getattr(settings, key) for key in ASSISTANT_APPEARANCE_KEYS}
    result["is_dark"] = bool(values.get("is_dark", False))
    return result


def split_thinking(text):
    """Return leading reasoning, answer, and whether reasoning has closed.

    Only a leading tag is structural: tags inside example code stay literal.
    An unclosed reasoning block has no answer yet and cannot offer code to
    apply to the editor.
    """
    text = text or ""
    # No leading tag: the whole text is the answer.
    if not text.lstrip().startswith("<think>"):
        return "", text, False
    start = text.index("<think>") + len("<think>")
    end = text.find("</think>", start)
    # Still thinking: everything after the tag is reasoning so far.
    if end < 0:
        return text[start:], "", False
    # Closed: reasoning between the tags, the answer after the closing tag.
    return text[start:end], text[end + len("</think>") :].lstrip("\n"), True


def thinking_html(renderer, text, label, font_family, font_size):
    """Render reasoning without registering Copy/Apply code blocks."""
    # Reasoning is drawn one point smaller and in italics, in a box with a
    # side bar, so it reads as secondary to the answer.
    theme = renderer.theme
    size = max(7, font_size - 1)
    return (
        '<table width="100%" cellpadding="8" cellspacing="0"'
        ' style="margin-top:6px; margin-bottom:2px;">'
        f'<tr><td style="background-color:{theme["thinking_bg"]};'
        f' color:{theme["thinking_text"]}; font-family:{font_family};'
        f" font-size:{size}pt; font-style:italic;"
        f' border-left:3px solid {theme["thinking_border"]};">'
        f'<b style="font-style:normal; font-size:{max(7, size - 1)}pt;">'
        f"{label}</b><br>{renderer.render(text)}</td></tr></table>"
    )


def index_from_authority(host):
    """Undo Qt's reading of a bare number as an IPv4 address.

    ``QUrl("apply://300")`` reports the host ``0.0.1.44``: the index is
    spread over four base-256 labels. Taking only the last label gave
    ``300 % 256``, so the 257th code block of a conversation copied the
    first one. Four numeric labels are therefore folded back into the one
    number they encode; anything else is not an index and passes through
    for the caller to reject.
    """
    # Fold four numeric labels back into one base-256 number.
    labels = host.split(".")
    if len(labels) == 4 and all(label.isdigit() for label in labels):
        value = 0
        for label in labels:
            value = value * 256 + int(label)
        return str(value)
    return host


# A line that opens or closes a fenced code block, indentation allowed.
_FENCE_LINE_RE = re.compile(r"^[ \t]*```", re.MULTILINE)


def has_code_block(text):
    """Whether an assistant message's answer holds a fenced code block.

    Such a reply is given the whole width of the pane: code wraps badly in
    a narrow bubble and is where the lost quarter of the width hurts. Code
    quoted inside the model's reasoning does not count; the reasoning is
    not what the person came for.
    """
    _thinking, answer, _closed = split_thinking(text)
    return bool(_FENCE_LINE_RE.search(answer))


def split_anchor(url):
    """Return ``(scheme, payload)`` for an action anchor.

    A mouse click delivers a ``QUrl``; keyboard activation may deliver the
    anchor's plain string. Both must name the same code block, so the QUrl
    route recovers the index Qt rewrote (see ``index_from_authority``). An
    anchor spelled ``apply:1`` keeps its payload in the path instead.
    """
    # Plain string: split at the first colon and drop any leading slashes.
    if isinstance(url, str):
        scheme, _, rest = url.partition(":")
        return scheme.lower(), rest.lstrip("/")
    scheme = url.scheme().lower()
    # QUrl: "apply:1" keeps the index in the path, "apply://1" in the host.
    payload = url.path().lstrip("/")
    if not payload:
        payload = index_from_authority(url.host())
    return scheme, payload


def open_web_link(url):
    """Open an http(s) link in the system browser; say whether it was one.

    Both transcript views keep Qt from navigating on its own, because their
    anchors are mostly actions (Copy, Apply). A web link therefore has to be
    opened here, and only a web link: any other scheme is left alone.
    """
    # Refuse every scheme but http(s), so model output cannot open files.
    target = QUrl(url) if isinstance(url, str) else url
    if target.scheme().lower() not in WEB_LINK_SCHEMES:
        return False
    QDesktopServices.openUrl(target)
    return True


def dispatch_anchor(url, blocks, copy_code, apply_code, starter_action):
    """Run one transcript action; report whether the anchor belongs to us.

    Parameters
    ----------
    url : QUrl or str
        The clicked or activated anchor.
    blocks : sequence of str
        The conversation's code blocks, by index.
    copy_code, apply_code : callable
        Called with one code block for the Copy and Apply actions.
    starter_action : callable
        Called with the message text of a starter suggestion.

    Returns
    -------
    bool
        True when the anchor is one of our action schemes (even if its index
        is invalid), False when the caller should handle it.
    """
    scheme, payload = split_anchor(url)
    # Anchors of other schemes (web links) are left to the caller.
    if scheme not in ("copy", "apply", "starter"):
        return False
    # A malformed index is ours but does nothing.
    try:
        index = int(payload)
    except (TypeError, ValueError):
        return True
    # Run the action only for an index inside its list.
    if scheme == "starter":
        if 0 <= index < len(STARTER_ACTIONS):
            starter_action(STARTER_ACTIONS[index][1])
    elif 0 <= index < len(blocks):
        (copy_code if scheme == "copy" else apply_code)(blocks[index])
    return True
