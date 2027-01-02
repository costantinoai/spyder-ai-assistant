"""Protocol helpers for on-demand Spyder runtime inspection.

The chat model does not receive live kernel state by default. Instead, the
system prompt advertises a small read-only protocol that the frontend can
intercept and satisfy against the active Spyder IPython console.
"""

from __future__ import annotations

import json
import re

from spyder_ai_assistant.utils.runtime_context import (
    format_runtime_shell,
    format_runtime_variable,
)
from spyder_ai_assistant.utils.tool_protocol import (
    PROJECT_EDIT_TOOL_NAMES,
    PROJECT_TOOL_NAMES,
    RUNTIME_REQUEST_TAG,
    RUNTIME_TOOL_NAMES,
    SKILL_TOOL_NAMES,
    TOOL_PROJECT_PROPOSE_EDIT,
    TOOL_PROJECT_READ_FILE,
    format_request_block,
    is_project_tool,
    TOOL_RUNTIME_GET_CONSOLE_TAIL,
    TOOL_RUNTIME_GET_LATEST_ERROR,
    TOOL_RUNTIME_INSPECT_VARIABLE,
    TOOL_RUNTIME_INSPECT_VARIABLES,
    TOOL_RUNTIME_LIST_SHELLS,
    TOOL_RUNTIME_LIST_VARIABLES,
    TOOL_RUNTIME_STATUS,
)

# Upper bound on tool round trips in one chat turn, so a model that keeps
# asking cannot loop forever.
MAX_RUNTIME_TOOL_CALLS_PER_TURN = 4

# Every tool the chat model may request through the request block. The
# skill family is included here -- the parser has to accept the name --
# while the *instructions* for it are added per turn, and only when a
# skill is attached, by skill_tools.build_skill_tools_instructions.
# The edit tool is here for the same reason as the skill family: the parser
# has to accept the name. Whether the model is told about it, and whether a
# request for it is honoured, both follow the setting.
REQUESTABLE_TOOL_NAMES = (
    RUNTIME_TOOL_NAMES + PROJECT_TOOL_NAMES + SKILL_TOOL_NAMES + PROJECT_EDIT_TOOL_NAMES
)

# Mark a request in a reply, whatever stands around it.
_OPENING_TAG = f"<{RUNTIME_REQUEST_TAG}>"
_CLOSING_TAG = f"</{RUNTIME_REQUEST_TAG}>"
# The start of a request object whose opening tag is missing.
_UNTAGGED_REQUEST_RE = re.compile(r'\{\s*"tool"\s*:')
# What may follow such an object at the end of a reply: white space, the end
# of a code fence and a closing tag.
_REQUEST_TAIL_RE = re.compile(rf"[\s`]*(?:{_CLOSING_TAG}[\s`]*)?")
# Reads one JSON object and ignores what follows it. ``strict=False`` accepts
# line breaks inside strings, which models write in file edits instead of \n.
_REQUEST_DECODER = json.JSONDecoder(strict=False)

# Sent with the refusal of a request that could not be read. The names are
# placeholders, so the note does not suggest one particular tool.
REQUEST_FORM_NOTE = "Write a request in exactly this form:\n" + format_request_block(
    "tool.name", {"argument": "value"}
)


def build_project_tools_instructions():
    """Return the system-prompt section describing project file/git tools.

    Returns
    -------
    str
        The instruction text: the tool list, one example request and the
        arguments of each tool.
    """
    # List every project tool, then show one complete request the model
    # can copy.
    tool_names = "\n".join(f"- {tool_name}" for tool_name in PROJECT_TOOL_NAMES)
    example = format_request_block(
        TOOL_PROJECT_READ_FILE,
        {"path": "src/app.py", "start_line": 1, "end_line": 120},
    )
    return (
        "Read-only project access is available through the same request "
        "block, for files under the current project root and its git "
        "history:\n"
        f"{tool_names}\n"
        "Example:\n"
        f"{example}\n"
        "- `project.list_files` args: subdir, glob, max_entries.\n"
        "- `project.read_file` args: path (relative to the project root), "
        "start_line, end_line, max_chars.\n"
        "- `project.search` args: pattern (regex), glob, max_results.\n"
        "- `git.status` (no args), `git.diff` args: path, staged, max_chars; "
        "`git.log` args: max_count, path.\n"
        "Use these when the answer depends on files that are not already in "
        "the context, or on uncommitted changes / recent commits. Paths "
        "outside the project are refused."
    )


def build_project_edit_instructions():
    """Return the system-prompt section about proposing file edits.

    Written for a small local model: one tool, one example, and the three
    things that make a proposal fail spelled out, because each failure
    costs a whole round trip.
    """
    # One concrete request, with escaped newlines, because malformed JSON is
    # the most common way a proposal fails.
    example = format_request_block(
        TOOL_PROJECT_PROPOSE_EDIT,
        {
            "path": "src/app.py",
            "old_text": "    return total\n",
            "new_text": "    return round(total, 2)\n",
        },
    )
    return (
        "You can propose a change to a file in the project with "
        "`project.propose_edit`, through the same request block:\n"
        f"{example}\n"
        "- `path`: the file, relative to the project root.\n"
        "- `old_text`: the exact text to replace, copied from the file with "
        "its indentation. It must occur exactly once in the file; quote "
        "enough surrounding lines to make it unique, and no more.\n"
        "- `new_text`: what replaces it.\n"
        "- To create a new file, send an empty `old_text` and the whole "
        "file as `new_text`.\n"
        "- The request is JSON: write newlines inside the strings as \\n "
        'and double quotes as \\".\n'
        "The user is shown the change and decides. Nothing is written "
        "unless they approve it, and they may approve only part of it; you "
        "are told the outcome. Propose one edit per request, read a file "
        "before editing it, and use this only when the user asks for a "
        "change to their files. If they reject an edit, do not send it again."
    )


def build_runtime_bridge_instructions(
    include_project_tools=True, include_project_edits=False
):
    """Return the internal system-prompt instructions for runtime access.

    ``include_project_edits`` adds the section about proposing file edits.
    It is off unless the caller asks: a model that is never told the tool
    exists does not ask for it, which is what "switched off" should mean.

    Parameters
    ----------
    include_project_tools : bool
        Append the read-only project file/git tools section.
    include_project_edits : bool
        Append the section about proposing file edits.

    Returns
    -------
    str
        The full instruction text for the system prompt.
    """
    # The runtime tool list and one example request block.
    tool_names = "\n".join(f"- {tool_name}" for tool_name in RUNTIME_TOOL_NAMES)
    example = format_request_block(TOOL_RUNTIME_INSPECT_VARIABLE, {"name": "df"})
    # The runtime rules come first; the optional project sections are
    # appended after a blank line when they are switched on.
    return (
        "Live Spyder runtime access is available when needed.\n"
        "Do not assume current variable values, console output, or kernel "
        "state unless you inspect them.\n"
        "If the user asks about the current kernel, current variables, "
        "current console output, the latest traceback/error, what just ran, "
        "or asks you to debug live state, you MUST inspect runtime data "
        "before answering.\n"
        "Use runtime inspection only when the user's request depends on the "
        "current IPython session, recent errors, or live variable state.\n"
        "If you need runtime data, reply with ONLY one request block in this "
        "exact format:\n"
        f"{example}\n"
        "Allowed read-only tools:\n"
        f"{tool_names}\n"
        "Tool selection guidance:\n"
        "- Use `runtime.inspect_variable` for a named variable.\n"
        "- Use `runtime.list_variables` when you need to discover what exists.\n"
        "- Use `runtime.list_shells` when multiple Spyder consoles may matter.\n"
        "- Use `runtime.get_latest_error` for the current traceback/error.\n"
        "- Use `runtime.get_console_tail` for recent console output.\n"
        "- Use `runtime.status` when availability or freshness is the question.\n"
        "Rules:\n"
        "1. A runtime request must be the entire assistant message.\n"
        "2. Request only one tool at a time.\n"
        "3. Prefer the smallest tool that answers the question.\n"
        "4. After a runtime observation arrives, either answer normally or "
        "request one more tool if necessary.\n"
        "5. Do not ask for runtime data when file/project context is enough.\n"
        "6. Never invent runtime results.\n"
        "7. Do not answer questions about current runtime state from memory, "
        "guesswork, or file context alone."
        + ("\n\n" + build_project_tools_instructions() if include_project_tools else "")
        + ("\n\n" + build_project_edit_instructions() if include_project_edits else "")
    )


def parse_runtime_request(text):
    """Take the tool request out of one model reply.

    The model is asked to send the request block alone. Small models often
    write a sentence before it, and a server that looks for tool calls itself
    may remove the opening tag, so the request is taken out of whatever
    surrounds it instead of being refused for it.

    Parameters
    ----------
    text : str or None
        The full assistant reply.

    Returns
    -------
    dict or None
        ``None`` for an ordinary answer. Otherwise ``valid`` and ``raw_text``
        plus ``tool``, ``args`` and ``alone``, or ``error`` when the request
        cannot be served. ``raw_text`` is what the turn's history keeps as the
        model's message: the request alone, or the whole reply when it is not
        valid. ``alone`` says whether the reply was the request block and
        nothing else; otherwise the model may only have been quoting it.
    """
    stripped = (text or "").strip()

    # Without the opening tag only a request that ends the reply counts.
    tag_start = stripped.find(_OPENING_TAG)
    if tag_start < 0:
        payload = _untagged_request(stripped)
        if payload is None:
            return None
        return _checked_request(payload, stripped, alone=False)

    # With the tag, the request is the first JSON object after it. Anything
    # around that object, further requests included, is dropped: one tool
    # runs at a time, and the model goes on from that tool's result.
    start = stripped.find("{", tag_start)
    if start < 0:
        return _invalid_request("The request block has no JSON object.", stripped)
    try:
        payload, end = _REQUEST_DECODER.raw_decode(stripped, start)
    except json.JSONDecodeError as error:
        return _invalid_request(f"Invalid runtime request JSON: {error}", stripped)

    # Alone means that only the two tags stand around the object.
    around = (stripped[:start].strip(), stripped[end:].strip())
    return _checked_request(
        payload, stripped, alone=around == (_OPENING_TAG, _CLOSING_TAG)
    )


def _untagged_request(text):
    """Return the request object that ends a reply without an opening tag.

    JSON is also ordinary answer content, so it is read as a request only when
    nothing follows it and it names a tool of this plugin.

    Parameters
    ----------
    text : str
        The stripped reply.

    Returns
    -------
    dict or None
        The decoded object, or None when the reply is an ordinary answer.
    """
    # Try each place where a request object could start, first one first: a
    # later match may be text inside the arguments of an earlier one.
    for match in _UNTAGGED_REQUEST_RE.finditer(text):
        try:
            payload, end = _REQUEST_DECODER.raw_decode(text, match.start())
        except json.JSONDecodeError:
            continue
        if (
            _REQUEST_TAIL_RE.fullmatch(text, end)
            and payload["tool"] in REQUESTABLE_TOOL_NAMES
        ):
            return payload
    return None


def _checked_request(payload, reply, alone):
    """Check the tool and arguments of a decoded request.

    Parameters
    ----------
    payload : dict
        The decoded request object.
    reply : str
        The stripped reply it came from.
    alone : bool
        Whether the reply was the request block and nothing else.

    Returns
    -------
    dict
        The parse result described in :func:`parse_runtime_request`.
    """
    # Only tools the frontend knows how to answer are accepted.
    tool = payload.get("tool")
    if tool not in REQUESTABLE_TOOL_NAMES:
        return _invalid_request(
            f"Unsupported tool: {tool!r}. "
            f"Allowed tools: {', '.join(REQUESTABLE_TOOL_NAMES)}",
            reply,
        )

    # A null ``args`` means "no arguments"; any other non-object is invalid.
    args = payload.get("args")
    if args is None:
        args = {}
    if not isinstance(args, dict):
        return _invalid_request("Runtime request args must be a JSON object.", reply)

    # The history gets the request in its proper form, without the prose: the
    # person does not see that prose either, and the model's next request
    # follows the example of its last one.
    return {
        "valid": True,
        "tool": tool,
        "args": args,
        "alone": alone,
        "raw_text": format_request_block(tool, args),
    }


# Optional result fields copied into the observation header, in display
# order, as (result key, label shown to the model). Only fields with a
# truthy value are written, so the model is not shown empty metadata.
_OBSERVATION_METADATA_FIELDS = (
    ("source", "source"),
    ("shell_status", "shell status"),
    ("shell_label", "shell"),
    ("shell_id", "shell id"),
    ("active_shell_label", "active shell"),
    ("target_shell_label", "target shell"),
    ("shell_detail", "shell detail"),
    ("working_directory", "cwd"),
    ("last_refreshed_at", "last refreshed"),
    ("query_note", "note"),
    ("error", "error"),
)


def _invalid_request(error, raw_text):
    """Return the parse result for a request block that cannot be served.

    Parameters
    ----------
    error : str
        What is wrong, worded for the model so it can correct the request.
    raw_text : str
        The stripped reply that was parsed.

    Returns
    -------
    dict
        ``{"valid": False, "error": error, "raw_text": raw_text}``.
    """
    return {
        "valid": False,
        "error": error,
        "raw_text": raw_text,
    }


def format_runtime_observation(request, result):
    """Format one runtime-tool result as a hidden follow-up user message.

    Parameters
    ----------
    request : dict
        The parsed request the model sent; its ``tool`` is used when the
        result does not name one.
    result : dict
        The tool result from the runtime or project service.

    Returns
    -------
    str
        The observation text: a header, the optional metadata lines, the
        tool payload between ``[data]`` markers, and a closing instruction.
    """
    # The header names the tool and whether it succeeded, so the model can
    # tell a failed lookup from an empty one.
    tool = result.get("tool") or request.get("tool", "runtime.unknown")
    lines = [
        "[Spyder Runtime Observation]",
        f"tool: {tool}",
        f"ok: {str(bool(result.get('ok', False))).lower()}",
    ]

    # Then the shell and freshness metadata that the result carries.
    lines.extend(_format_observation_metadata(result))

    # The tool-specific data goes between explicit markers so the model sees
    # where the observed data starts and ends.
    payload = result.get("payload") or {}
    payload_lines = _format_payload(tool, payload)
    if payload_lines:
        lines.append("[data]")
        lines.extend(payload_lines)
        lines.append("[end data]")

    # Close with the instruction that keeps the request loop going.
    lines.append(
        "Continue helping the user. If more live runtime data is required, "
        "request one more runtime tool. Otherwise answer normally."
    )
    return "\n".join(lines)


def _format_observation_metadata(result):
    """Return the ``label: value`` lines for the result's metadata fields.

    Parameters
    ----------
    result : dict
        The tool result.

    Returns
    -------
    list of str
        One line per field of ``_OBSERVATION_METADATA_FIELDS`` that has a
        truthy value in ``result``, in that order.
    """
    lines = []
    # Skip missing or empty fields: they carry nothing for the model.
    for key, label in _OBSERVATION_METADATA_FIELDS:
        value = result.get(key)
        if value:
            lines.append(f"{label}: {value}")
    return lines


def _format_project_payload(payload):
    """Render project/git payloads: scalars inline, multi-line text as blocks.

    Parameters
    ----------
    payload : dict or None
        The payload of a project or git tool result.

    Returns
    -------
    list of str
        The rendered lines, in the payload's key order.
    """
    lines = []
    for key, value in (payload or {}).items():
        # Lists (files, matches, commits) get a count header and one
        # indented line per entry; dict entries show every field.
        if isinstance(value, list):
            lines.append(f"{key} ({len(value)}):")
            for item in value:
                if isinstance(item, dict):
                    lines.append(
                        "  " + " | ".join(f"{k}: {v}" for k, v in item.items())
                    )
                else:
                    lines.append(f"  {item}")
        # Multi-line text (file content, diffs) is kept as a block under
        # its key so its own line structure survives.
        elif isinstance(value, str) and "\n" in value:
            lines.append(f"{key}:")
            lines.extend(value.split("\n"))
        # Everything else is a plain scalar on one line.
        else:
            lines.append(f"{key}: {value}")
    return lines


def _format_payload(tool, payload):
    """Render a tool's payload as observation lines, chosen by tool name.

    Parameters
    ----------
    tool : str
        The tool name the result belongs to.
    payload : dict
        The payload of the tool result.

    Returns
    -------
    list of str
        The data lines for the observation; may be empty.
    """
    # Project and git tools share one generic renderer.
    if is_project_tool(tool):
        return _format_project_payload(payload)
    # Status is a flat mapping whose ``stale`` flag is shown as true/false.
    if tool == TOOL_RUNTIME_STATUS:
        return _format_simple_mapping(payload, ("stale",))

    if tool == TOOL_RUNTIME_LIST_SHELLS:
        return _format_shells_payload(payload)

    # The latest error shows a short summary first (exception and up to
    # three frames), then the full traceback text.
    if tool == TOOL_RUNTIME_GET_LATEST_ERROR:
        latest_error = payload.get("latest_error", "")
        summary = payload.get("summary") or {}
        lines = []
        exception_type = summary.get("exception_type", "")
        exception_message = summary.get("exception_message", "")
        if exception_type:
            if exception_message:
                lines.append(f"exception: {exception_type}: {exception_message}")
            else:
                lines.append(f"exception: {exception_type}")
        # Only the first three frames: enough to locate the error without
        # repeating the whole traceback that follows.
        for frame in summary.get("frames", [])[:3]:
            lines.append(
                "frame: "
                f"{frame.get('file', '?')}:{frame.get('line', '?')} "
                f"in {frame.get('function', '?')}"
            )
            if frame.get("code"):
                lines.append(f"code: {frame['code']}")
        # Say so explicitly when there is no traceback, so the model does not
        # read silence as missing data.
        if not latest_error:
            lines.append("No latest error is available.")
            return lines
        lines.append(latest_error)
        return lines

    # The console tail is one text block, or an explicit "nothing" line.
    if tool == TOOL_RUNTIME_GET_CONSOLE_TAIL:
        console_output = payload.get("console_output", "")
        if not console_output:
            return ["No recent console output is available."]
        return [console_output]

    if tool == TOOL_RUNTIME_LIST_VARIABLES:
        return _format_variables_payload(payload)

    if tool in {TOOL_RUNTIME_INSPECT_VARIABLE, TOOL_RUNTIME_INSPECT_VARIABLES}:
        return _format_inspect_payload(payload)

    # Any other tool: show its non-empty fields as they are.
    return _format_simple_mapping(payload, ())


def _format_variables_payload(payload):
    """Render the variable list of ``runtime.list_variables``.

    Parameters
    ----------
    payload : dict
        Holds ``variables`` (list of summaries) and optionally ``count``.

    Returns
    -------
    list of str
        One line per variable, preceded by the total count when known.
    """
    variables = payload.get("variables", [])
    if not variables:
        return ["No variables are currently available."]

    lines = [format_runtime_variable(variable) for variable in variables]
    # The total can exceed the listed variables when the list was capped,
    # so it is shown first when the result provides it.
    total_count = payload.get("count")
    if total_count not in ("", None):
        lines.insert(0, f"count: {total_count}")
    return lines


def _format_shells_payload(payload):
    """Render the console list of ``runtime.list_shells``.

    Parameters
    ----------
    payload : dict
        Holds ``shells`` (list of shell summaries) and optionally ``count``.

    Returns
    -------
    list of str
        One line per console, preceded by the total count when known.
    """
    shells = payload.get("shells", [])
    if not shells:
        return ["No Spyder IPython consoles are currently tracked."]

    lines = [format_runtime_shell(shell) for shell in shells]
    # Show the total first when the result provides it.
    total_count = payload.get("count")
    if total_count not in ("", None):
        lines.insert(0, f"count: {total_count}")
    return lines


def _format_inspect_payload(payload):
    """Render the result of inspecting one or more named variables.

    Parameters
    ----------
    payload : dict
        Holds ``variables`` (found summaries) and ``missing`` (names not
        found in the namespace).

    Returns
    -------
    list of str
        One line per found variable, then one line naming the missing ones.
    """
    lines = []
    # Found variables first, each as its one-line summary.
    variables = payload.get("variables", [])
    if variables:
        lines.extend(format_runtime_variable(variable) for variable in variables)

    # Then the names that do not exist, so the model does not guess them.
    missing = payload.get("missing", [])
    if missing:
        lines.append(f"missing: {', '.join(missing)}")

    if not lines:
        return ["No matching variables were found."]
    return lines


def _format_simple_mapping(payload, boolean_keys):
    """Render a flat mapping as ``key: value`` lines, skipping empty values.

    Parameters
    ----------
    payload : dict
        The mapping to render.
    boolean_keys : tuple of str
        Keys whose values are shown as lowercase ``true``/``false``.

    Returns
    -------
    list of str
        One line per non-empty field, in the mapping's order.
    """
    lines = []
    for key, value in payload.items():
        # Empty values carry no information for the model.
        if value in ("", None, []):
            continue
        if key in boolean_keys:
            value = str(bool(value)).lower()
        lines.append(f"{key}: {value}")
    return lines
