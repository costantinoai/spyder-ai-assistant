"""The tool vocabulary and result fields shared by chat and MCP.

The chat runtime bridge and the embedded MCP server expose one set of tools.
Their names are used by the canonical tuples, the project dispatch table, the
runtime dispatch chain and every MCP tool registration. Spelled once here, a
typo fails at import as a missing name instead of passing silently as an
"unsupported tool", and a new tool is added in one place.

This module owns the spellings, including how a request is written in a model
reply. It imports nothing from the package, so every layer can use it,
including the latency-sensitive completion path.
"""

from __future__ import annotations

import json

# --- The request block of a chat reply -------------------------------------

# The XML-like tag that wraps a tool request in a model reply.
RUNTIME_REQUEST_TAG = "spyder-runtime-request"


def format_request_block(tool, args):
    """Write one tool request the way the model is asked to write it.

    The prompt examples, the error that corrects a model and the request kept
    in the turn's history all come from here, so the model only ever sees one
    form.

    Parameters
    ----------
    tool : str
        The tool name.
    args : dict
        The tool's arguments.

    Returns
    -------
    str
        The opening tag, the request as one line of JSON, the closing tag.
    """
    # Compact JSON, with non-ASCII text left readable for the model.
    payload = json.dumps(
        {"tool": tool, "args": args}, ensure_ascii=False, separators=(",", ":")
    )
    return f"<{RUNTIME_REQUEST_TAG}>\n{payload}\n</{RUNTIME_REQUEST_TAG}>"


# --- Project and git tools -------------------------------------------------

TOOL_PROJECT_LIST_FILES = "project.list_files"
TOOL_PROJECT_READ_FILE = "project.read_file"
TOOL_PROJECT_SEARCH = "project.search"
TOOL_GIT_STATUS = "git.status"
TOOL_GIT_DIFF = "git.diff"
TOOL_GIT_LOG = "git.log"

PROJECT_TOOL_NAMES = (
    TOOL_PROJECT_LIST_FILES,
    TOOL_PROJECT_READ_FILE,
    TOOL_PROJECT_SEARCH,
    TOOL_GIT_STATUS,
    TOOL_GIT_DIFF,
    TOOL_GIT_LOG,
)

# Proposing an edit to a project file. Deliberately outside
# PROJECT_TOOL_NAMES: that tuple is the read-only set, registered as such by
# the MCP server and described as such to the model. An edit is requestable
# by the chat model, and the gate is the person's review: nothing is written
# until they accept, an invariant that lives in the plugin.
TOOL_PROJECT_PROPOSE_EDIT = "project.propose_edit"

PROJECT_EDIT_TOOL_NAMES = (TOOL_PROJECT_PROPOSE_EDIT,)

# Namespaces that route a request to the project tools rather than to the
# runtime bridge.
PROJECT_TOOL_PREFIXES = ("project.", "git.")

# --- Read-only runtime inspection ------------------------------------------

TOOL_RUNTIME_STATUS = "runtime.status"
TOOL_RUNTIME_LIST_SHELLS = "runtime.list_shells"
TOOL_RUNTIME_GET_LATEST_ERROR = "runtime.get_latest_error"
TOOL_RUNTIME_GET_CONSOLE_TAIL = "runtime.get_console_tail"
TOOL_RUNTIME_LIST_VARIABLES = "runtime.list_variables"
TOOL_RUNTIME_INSPECT_VARIABLE = "runtime.inspect_variable"
TOOL_RUNTIME_INSPECT_VARIABLES = "runtime.inspect_variables"

RUNTIME_TOOL_NAMES = (
    TOOL_RUNTIME_STATUS,
    TOOL_RUNTIME_LIST_SHELLS,
    TOOL_RUNTIME_GET_LATEST_ERROR,
    TOOL_RUNTIME_GET_CONSOLE_TAIL,
    TOOL_RUNTIME_LIST_VARIABLES,
    TOOL_RUNTIME_INSPECT_VARIABLE,
    TOOL_RUNTIME_INSPECT_VARIABLES,
)

# Explicit console execution. Deliberately outside RUNTIME_TOOL_NAMES: the
# chat model may not request it through the read-only request block, it is
# reachable only through the confirmed MCP action.
TOOL_RUNTIME_EXECUTE_CODE = "runtime.execute_code"

# --- The active skill's own files ------------------------------------------

# A skill ships its instructions in SKILL.md and, when it needs more, extra
# files beside it. Reading one is a separate family because it is scoped to
# one directory -- the attached skill's -- rather than to the project or the
# kernel, and because it is offered only while a skill is attached.
TOOL_SKILL_READ_FILE = "skill.read_file"

# Running a script the skill ships. Unlike runtime.execute_code, this one *is*
# requestable: the point of supporting bundled scripts is that the model can
# reach for them. The gate is not the vocabulary but the confirmation -- the
# user is shown the resolved command and the script's text, and nothing runs
# until they accept. That invariant lives in the plugin, where the only call
# path to the runner is inside the accepted branch.
TOOL_SKILL_RUN_SCRIPT = "skill.run_script"

SKILL_TOOL_NAMES = (TOOL_SKILL_READ_FILE, TOOL_SKILL_RUN_SCRIPT)

SKILL_TOOL_PREFIXES = ("skill.",)

# --- Result envelopes ------------------------------------------------------

# Metadata every runtime result carries besides "ok", "tool" and "payload".
# The MCP normalizer returns exactly these plus "ok", with the payload
# flattened into the same mapping.
RUNTIME_RESULT_METADATA_FIELDS = (
    "source",
    "shell_status",
    "shell_detail",
    "shell_id",
    "shell_label",
    "active_shell_id",
    "active_shell_label",
    "target_shell_id",
    "target_shell_label",
    "working_directory",
    "last_refreshed_at",
    "query_note",
    "error",
)

# Shown when no IPython console can serve a runtime request.
NO_ACTIVE_CONSOLE_MESSAGE = "No active IPython console is available."


# --- Routing and status vocabulary -----------------------------------------


FAMILY_PROJECT = "project"
FAMILY_RUNTIME = "runtime"
FAMILY_SKILL = "skill"


def tool_family(tool):
    """Return which family executes ``tool``.

    The families are executed very differently -- project and skill tools are
    filesystem work that runs on a worker thread, runtime tools talk to a
    kernel client on the GUI thread -- so the test for "which family" lives
    here rather than being spelled out at each dispatch site.

    Runtime is the default rather than a fourth answer: an unknown name has
    already been refused by the request parser, and the runtime executor
    returns the "unsupported tool" error for anything that slips through.

    Parameters
    ----------
    tool : str
        The tool name.

    Returns
    -------
    str
        ``FAMILY_PROJECT``, ``FAMILY_SKILL`` or ``FAMILY_RUNTIME``.
    """
    # The family is read from the name's namespace prefix.
    name = str(tool or "")
    if name.startswith(PROJECT_TOOL_PREFIXES):
        return FAMILY_PROJECT
    if name.startswith(SKILL_TOOL_PREFIXES):
        return FAMILY_SKILL
    return FAMILY_RUNTIME


def is_project_tool(tool):
    """Return whether ``tool`` belongs to the project/git family.

    Kept as a thin wrapper over ``tool_family`` because it reads better at
    the call sites that only care about that one family (the payload
    formatter, the MCP bridge).

    Parameters
    ----------
    tool : str
        The tool name.

    Returns
    -------
    bool
        True for ``project.*`` and ``git.*`` tools.
    """
    return tool_family(tool) == FAMILY_PROJECT


def is_project_edit_tool(tool):
    """Return whether ``tool`` proposes a change to a project file.

    It shares the project family's prefix and executor entry, and is told
    apart there because it needs the person's consent before anything runs.

    Parameters
    ----------
    tool : str
        The tool name.

    Returns
    -------
    bool
        True only for the edit-proposal tool.
    """
    return str(tool or "") in PROJECT_EDIT_TOOL_NAMES


def describe_tool_activity(tool):
    """Return a short status line for one in-flight tool call.

    Shown while the call runs so the user can tell a slow project search
    from a stalled model, instead of watching an unexplained spinner.

    Kept to the bare tool name because it shares a narrow footer with the
    input hint, and the dock can be resized narrower still; the tool name
    is the part that carries the information.

    Parameters
    ----------
    tool : str
        The tool name.

    Returns
    -------
    str
        The status line: the project tool's name, or a generic runtime line.
    """
    # Project tools show their own name; runtime tools share one line.
    name = str(tool or "")
    if is_project_tool(name):
        return f"{name}..."
    return "Inspecting runtime..."


def tool_result(source, tool, *, root="", payload=None, query_note="", error=""):
    """Return the result envelope of one project or skill tool call.

    One shape for both services and both outcomes, so the observation
    formatter and the transcript read every result the same way.

    Parameters
    ----------
    source : str
        "project" or "skill": which service ran the tool.
    tool : str
        The tool name.
    root : str
        The folder the tool worked in.
    payload : dict, optional
        What the tool returned; empty on failure.
    query_note : str
        A short note on how the request was read (limits applied, ...).
    error : str
        The failure message; empty means success.

    Returns
    -------
    dict
        ``ok``, ``tool``, ``source``, ``root``, ``payload``, ``query_note``, ``error``.
    """
    # Success is defined as "no error message".
    return {
        "ok": not error,
        "tool": tool,
        "source": source,
        "root": root,
        "payload": payload if payload is not None else {},
        "query_note": query_note,
        "error": error,
    }
