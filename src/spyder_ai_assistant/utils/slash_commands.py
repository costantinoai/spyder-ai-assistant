"""The ``/`` vocabulary of the chat input: skills plus built-in commands.

Typing ``/`` in the chat input opens a filterable list. It offers the enrolled
skills *and* the chat actions that already exist behind buttons and menus,
because one keyboard-reachable surface is worth more than a second set of
buttons -- the pane deliberately keeps its visible controls few.

Everything here is pure: token parsing, filtering, resolution and even the
popup's geometry arithmetic. That is on purpose. Under an offscreen Qt
platform the screen is a fixed size and a widget has no screen at all before
it is shown, so geometry asserted against a live widget passes or fails for
reasons unrelated to the logic. Keeping the arithmetic here means the rules
are tested directly, and the widget test is left to check only what a widget
can: that the popup is visible, that the row moved, and that focus stayed in
the input.

The command table names *ids*, never widget methods. The chat widget owns the
mapping from id to behaviour, so this module never grows a dependency on Qt or
on the widget's private API.
"""

from __future__ import annotations

import logging

from spyder_ai_assistant.utils.prompt_library import list_chat_prompt_presets

logger = logging.getLogger(__name__)


# The character that opens the popup and starts a command or skill name.
SLASH_PREFIX = "/"

# The two kinds of row the popup shows. Skills come first: they are what the
# user installed and the reason the popup exists.
ENTRY_KIND_SKILL = "skill"
ENTRY_KIND_COMMAND = "command"

# Resolution outcomes for one submitted input.
RESOLUTION_NONE = "none"
RESOLUTION_SKILL = "skill"
RESOLUTION_COMMAND = "command"
RESOLUTION_UNKNOWN = "unknown"

# Command ids. Spelled once here and mapped to behaviour by the chat widget.
COMMAND_NEW_TAB = "new"
COMMAND_SESSIONS = "sessions"
COMMAND_EXPORT = "export"
COMMAND_MODE = "mode"
COMMAND_TAB_SETTINGS = "settings"
COMMAND_MANAGE_SKILLS = "skills"
COMMAND_CLEAR_SKILL = "skill-off"
COMMAND_REGENERATE = "regenerate"


def _prompt_preset_ids():
    """Return the valid chat mode ids, from the one module that owns them."""
    return tuple(preset["id"] for preset in list_chat_prompt_presets())


# Each row: the name typed after "/", what it does, an argument hint for the
# popup, and -- when the argument is a closed set -- the accepted values, so
# that "/mode nonsense" is refused in one place rather than at each call site.
_BUILTIN_COMMANDS = (
    {
        "id": COMMAND_NEW_TAB,
        "name": "new",
        "description": "Start a new chat tab",
        "argument_hint": "",
        "values": (),
    },
    {
        "id": COMMAND_SESSIONS,
        "name": "sessions",
        "description": "Browse and reopen saved chats",
        "argument_hint": "",
        "values": (),
    },
    {
        "id": COMMAND_MODE,
        "name": "mode",
        "description": "Switch the chat mode for this tab",
        "argument_hint": "coding | debugging | review | ...",
        # Resolved lazily through a callable rather than captured at import
        # time, so the mode list has exactly one owner.
        "values": _prompt_preset_ids,
    },
    {
        "id": COMMAND_MANAGE_SKILLS,
        "name": "skills",
        "description": "Manage installed skills",
        "argument_hint": "",
        "values": (),
    },
    {
        "id": COMMAND_CLEAR_SKILL,
        "name": "skill-off",
        "description": "Detach the active skill from this tab",
        "argument_hint": "",
        "values": (),
    },
    {
        "id": COMMAND_REGENERATE,
        "name": "regenerate",
        "description": "Re-run the last turn",
        "argument_hint": "",
        "values": (),
    },
    {
        "id": COMMAND_EXPORT,
        "name": "export",
        "description": "Export this chat as Markdown",
        "argument_hint": "",
        "values": (),
    },
    {
        "id": COMMAND_TAB_SETTINGS,
        "name": "settings",
        "description": "Open the settings for this tab",
        "argument_hint": "",
        "values": (),
    },
)


def list_builtin_commands():
    """Return the built-in ``/`` commands in popup order."""
    return list(_BUILTIN_COMMANDS)


def find_builtin_command(name):
    """Return the command with this name, or None."""
    # Names are matched without case and surrounding spaces.
    wanted = str(name or "").strip().lower()
    for command in _BUILTIN_COMMANDS:
        if command["name"] == wanted:
            return command
    return None


def command_values(command):
    """Return a command's accepted argument values, resolving the callable."""
    # "values" is either a fixed tuple or a callable that returns one.
    values = (command or {}).get("values") or ()
    return tuple(values() if callable(values) else values)


# --- Token parsing ---------------------------------------------------------


def resolve_slash_token(text, cursor_position=None):
    """Return the live ``/`` token in the input, or None when there is none.

    The token is live only when the input *starts* with a slash and the caret
    is on the token. Three alternatives were rejected:

    * "position 0 of an empty input" -- a leading newline or a stray space
      then kills the popup for no reason the user can see;
    * "after any whitespace" -- ``and/or``, ``src/app.py`` and every URL in a
      pasted traceback would open the list mid-sentence;
    * "anywhere a slash appears" -- worse again.

    Leading whitespace is tolerated, and the token ends at the first
    whitespace, so everything past it is argument text rather than filter
    text. That is what makes clicking back into an already-typed name reopen
    the popup, and moving past the first space close it.

    Returns:
        A dict with "token", "name", "filter_text", "start", "end" and
        "arguments", or None.
    """
    raw = text or ""
    # Only an input that starts with "/" (after leading spaces) has a token.
    stripped = raw.lstrip()
    if not stripped.startswith(SLASH_PREFIX):
        return None

    # The token runs from the slash to the first whitespace; positions are
    # counted in the raw text so they match the caret.
    offset = len(raw) - len(stripped)
    token = stripped.split(None, 1)[0]
    start = offset
    end = offset + len(token)

    if cursor_position is not None and not start <= int(cursor_position) <= end:
        # The caret has moved off the token -- typing arguments, or editing an
        # earlier line -- so the popup should not be open.
        return None

    # The name is the token without its slash; the rest is argument text.
    name = token[len(SLASH_PREFIX) :]
    remainder = stripped[len(token) :].strip()

    return {
        "token": token,
        "name": name.lower(),
        "filter_text": name,
        "start": start,
        "end": end,
        "arguments": remainder,
    }


# --- Popup rows ------------------------------------------------------------


def build_slash_entries(skills=(), commands=None):
    """Return the unfiltered popup rows.

    Skills first, then commands: the skills are the user's own and are what
    the popup was added for, while the commands are a convenience that already
    has a home in the toolbar.
    """
    entries = []

    # One row per enrolled skill.
    for record in skills or ():
        entries.append(
            {
                "kind": ENTRY_KIND_SKILL,
                "name": record.get("name", ""),
                "description": record.get("description", ""),
                # The source is shown because a skill can come from another
                # tool's directory, and which one matters to trust.
                "detail": record.get("source_label", ""),
                "record": record,
            }
        )

    # Then one row per built-in command (or the commands the caller passes).
    for command in list_builtin_commands() if commands is None else commands:
        entries.append(
            {
                "kind": ENTRY_KIND_COMMAND,
                "name": command.get("name", ""),
                "description": command.get("description", ""),
                "detail": command.get("argument_hint", ""),
                "command": command,
            }
        )

    return entries


def filter_slash_entries(entries, filter_text):
    """Return the rows matching ``filter_text``, best match first.

    Substring rather than prefix matching, on the name and the description
    both: a user who remembers "calendar" should not have to remember whether
    the skill is called ``kuleuven-calendar`` or ``calendar-tools``. Rows
    whose name starts with the text still sort first, so the obvious match
    stays at the top and Enter does the obvious thing.
    """
    # An empty filter shows every row in its original order.
    needle = str(filter_text or "").strip().lower()
    if not needle:
        return list(entries or ())

    matches = []
    for entry in entries or ():
        name = str(entry.get("name", "")).lower()
        description = str(entry.get("description", "")).lower()
        if needle in name:
            # 0 for a prefix hit, 1 for a hit later in the name.
            rank = 0 if name.startswith(needle) else 1
        elif needle in description:
            # A hit only in the description ranks below any name hit.
            rank = 2
        else:
            continue
        matches.append((rank, name, entry))

    # Best rank first, then alphabetical within a rank.
    matches.sort(key=lambda item: (item[0], item[1]))
    return [entry for _, _, entry in matches]


# --- Submission ------------------------------------------------------------


def resolve_slash_input(text, skills=(), commands=None):
    """Resolve one submitted input into a skill, a command, or neither.

    Called on send, before the text reaches the transcript, because a command
    must not be recorded as a chat message and a skill invocation must become
    session state rather than a line the model has to interpret.

    Returns a dict whose "kind" is one of RESOLUTION_NONE (an ordinary
    message), RESOLUTION_SKILL, RESOLUTION_COMMAND or RESOLUTION_UNKNOWN. An
    unknown name carries a "message" written for the user: a typo has to say
    so, rather than being sent to the model as a prompt that begins with a
    slash.
    """
    # Text that does not start with "/" is an ordinary message.
    token = resolve_slash_token(text)
    if token is None:
        return {"kind": RESOLUTION_NONE}

    name = token["name"]
    arguments = token["arguments"]

    if not name:
        # A bare "/" is not an instruction; treat it as ordinary text so the
        # user can still send a message that is literally a slash.
        return {"kind": RESOLUTION_NONE}

    # Skills are checked before commands, so a skill of the same name wins.
    from spyder_ai_assistant.utils.skill_library import find_skill

    record = find_skill(skills, name)
    if record is not None:
        return {
            "kind": RESOLUTION_SKILL,
            "record": record,
            "arguments": arguments,
            "name": name,
        }

    # A built-in command: when its argument is a closed set, refuse values
    # outside it with a message for the user.
    command = find_builtin_command(name)
    if command is not None:
        accepted = command_values(command)
        if accepted and arguments and arguments.lower() not in accepted:
            return {
                "kind": RESOLUTION_COMMAND,
                "command": command,
                "arguments": arguments,
                "name": name,
                "message": (
                    f"'{arguments}' is not a valid {command['name']} value. "
                    f"Try one of: {', '.join(accepted)}."
                ),
            }
        # Closed-set arguments are lower-cased to match the accepted values;
        # free arguments are passed on as typed.
        return {
            "kind": RESOLUTION_COMMAND,
            "command": command,
            "arguments": arguments.lower() if accepted else arguments,
            "name": name,
        }

    # Neither a skill nor a command: tell the user instead of sending it.
    logger.info("Unknown slash name '%s' submitted", name)
    return {
        "kind": RESOLUTION_UNKNOWN,
        "name": name,
        "message": (
            f"No skill or command called '{name}'. Type / to see what is "
            "available, or use /skills to install one."
        ),
    }


# --- Popup geometry --------------------------------------------------------

# Below this the popup is not worth showing above the input; it flips instead.
MIN_POPUP_HEIGHT = 72
# The popup is never narrower than this, so names and descriptions fit.
MIN_POPUP_WIDTH = 240


def compute_popup_rect(anchor, content, bounds, min_height=MIN_POPUP_HEIGHT):
    """Return the popup rect, in the same coordinates it was given.

    The popup opens *above* the input, because the input sits at the bottom of
    a dock and a list hanging below it would be cut off by the dock edge or
    cover the send controls. When there is not enough room above -- a short
    dock, or an input grown to several lines -- it flips below instead, and
    either way the height is clamped to the room actually available.

    Args:
        anchor: (x, y, width, height) of the input.
        content: (width, height) the list would like.
        bounds: (x, y, width, height) of the area the popup must stay inside.
        min_height: Least height worth showing above the input.

    Returns:
        (x, y, width, height), all ints.
    """
    # Unpack every rectangle as integers, since Qt geometry takes ints.
    anchor_x, anchor_y, anchor_w, _anchor_h = (int(value) for value in anchor)
    content_w, content_h = (int(value) for value in content)
    bounds_x, bounds_y, bounds_w, bounds_h = (int(value) for value in bounds)

    # As wide as the input, but never uselessly narrow, and never wider than
    # the area it has to live in.
    width = max(content_w, anchor_w, MIN_POPUP_WIDTH)
    width = min(width, bounds_w)

    # Room left above and below the input inside the bounds.
    space_above = anchor_y - bounds_y
    space_below = (bounds_y + bounds_h) - (anchor_y + _anchor_h)

    # Enough room above: open above, as tall as the content allows.
    if space_above >= min(content_h, min_height):
        height = min(content_h, space_above)
        top = anchor_y - height
    # More room below: flip below the input.
    elif space_below > space_above:
        height = min(content_h, max(space_below, 0))
        top = anchor_y + _anchor_h
    else:
        # Neither side is comfortable: stay above and take what there is, so
        # the popup keeps its usual place instead of jumping sides for one row.
        height = max(min(content_h, space_above), 0)
        top = anchor_y - height

    # Left-align with the input, then pull back inside the right edge.
    left = min(anchor_x, bounds_x + bounds_w - width)
    left = max(left, bounds_x)
    top = max(top, bounds_y)

    return (left, top, width, height)
