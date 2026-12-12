"""Rules for an edit the chat model proposes to a project file.

The model names a file, a piece of its text and the replacement. This module
decides whether that proposal is well formed and what the file would read
like if it were accepted. It writes nothing and opens no window: applying an
accepted proposal is the plugin's job, behind the person's review.

The shape is exact search and replace on purpose. A local model misquotes a
few lines of text far less often than it miscounts line numbers, and "this
text, once" is a claim that can be checked before anything is shown.
"""

from __future__ import annotations

import os

from spyder_ai_assistant.utils.project_files import SKIP_DIRS, resolve_project_path
from spyder_ai_assistant.utils.project_tools import MAX_FILE_BYTES
from spyder_ai_assistant.utils.tool_protocol import TOOL_PROJECT_PROPOSE_EDIT

# How much of a file is read to decide whether it is text.
_BINARY_SNIFF_BYTES = 4096


class ProjectEditError(ValueError):
    """A proposal that cannot be shown to the person.

    The message is written for the model: it is sent back as the tool's
    answer, so it says what to do differently.
    """


def locate_edit_target(root, relative_path, max_bytes=MAX_FILE_BYTES):
    """Decide where a proposed edit would go, or refuse it.

    Returns ``{"relative", "absolute", "exists"}``. The path must be inside
    the project root by the same check the read tools use (no ``..``, no
    absolute path elsewhere, no symlink leading out). An existing target
    must be a text file within the size limit; a target that does not exist
    yet is a new file. Nothing inside version-control, environment, cache or
    editor-settings folders (``SKIP_DIRS``) is a target.

    Called again just before an accepted edit is written, so a path that
    changed while the person was reviewing it is refused rather than
    followed.
    """
    if not root:
        raise ProjectEditError(
            "Edits need an open Spyder project, or a current file inside a git "
            "repository; neither is open, so there is nothing edits could apply to."
        )
    candidate = relative_path.strip() if isinstance(relative_path, str) else ""
    if not candidate:
        raise ProjectEditError(
            "`path` must be the file's path relative to the project root."
        )
    try:
        absolute = resolve_project_path(root, candidate)
    except ValueError as error:
        raise ProjectEditError(str(error)) from error

    if os.path.isdir(absolute) or candidate.endswith(("/", os.sep)):
        raise ProjectEditError(f"{candidate!r} is a folder; name a file.")
    relative = os.path.relpath(absolute, os.path.realpath(root))
    # Version control, environments, caches and editor settings are not the
    # person's code: a file there can run on the next commit or import. The
    # folders are the ones the read tools never list (SKIP_DIRS), checked on
    # the resolved path so a link cannot hide them.
    # Compared case-folded: on macOS and Windows ".GIT" is ".git".
    skipped = {name.casefold() for name in SKIP_DIRS}
    hidden = [part for part in relative.split(os.sep) if part.casefold() in skipped]
    if hidden:
        raise ProjectEditError(
            f"{relative} is inside {hidden[0]!r}, which edits may not touch. "
            "Propose changes to the project's own files only."
        )
    if not os.path.exists(absolute):
        return {"relative": relative, "absolute": absolute, "exists": False}

    if os.path.getsize(absolute) > max_bytes:
        raise ProjectEditError(
            f"{relative} is too large to edit this way "
            f"(limit {max_bytes} bytes)."
        )
    with open(absolute, "rb") as handle:
        if b"\x00" in handle.read(_BINARY_SNIFF_BYTES):
            raise ProjectEditError(f"{relative} is a binary file and cannot be edited.")
    return {"relative": relative, "absolute": absolute, "exists": True}


def replace_exactly_once(before_text, old_text, new_text):
    """Return ``before_text`` with its one occurrence of ``old_text`` replaced.

    "Exactly once" is the whole safety of the format. Text that is not there
    means the model is working from a stale or imagined copy of the file;
    text that is there several times means the proposal does not say which
    place it means. Both are refused, each with what would fix it.
    """
    if not old_text:
        raise ProjectEditError(
            "`old_text` is empty. To change an existing file, quote the exact "
            "text to replace; an empty `old_text` is only for a new file."
        )
    if old_text == new_text:
        raise ProjectEditError("`old_text` and `new_text` are the same; nothing would change.")
    count = before_text.count(old_text)
    if count == 0:
        raise ProjectEditError(
            "`old_text` was not found in the file. Read it with "
            "project.read_file and quote the text exactly, including indentation."
        )
    if count > 1:
        raise ProjectEditError(
            f"`old_text` occurs {count} times in the file. Quote more of the "
            "surrounding lines so that it matches one place only."
        )
    return before_text.replace(old_text, new_text, 1)


def resolve_project_edit(root, args, read_text):
    """Turn one proposal into the text before and after, or refuse it.

    ``args`` is the request's argument mapping (``path``, ``old_text``,
    ``new_text``). ``read_text`` returns the current text of an existing
    file given its absolute path; the plugin passes the editor buffer's
    text, which is what the person sees and may hold unsaved work.

    Returns ``{"relative", "absolute", "is_new_file", "before_text",
    "after_text"}``.
    """
    args = args if isinstance(args, dict) else {}
    old_text, new_text = args.get("old_text"), args.get("new_text")
    if not isinstance(old_text, str) or not isinstance(new_text, str):
        raise ProjectEditError(
            "`old_text` and `new_text` must both be given, as strings."
        )
    target = locate_edit_target(root, args.get("path"))

    if not target["exists"]:
        if old_text:
            raise ProjectEditError(
                f"{target['relative']} does not exist. To create it, send an "
                "empty `old_text` and the whole file as `new_text`."
            )
        if not new_text.strip():
            raise ProjectEditError("A new file needs some content in `new_text`.")
        before_text, after_text = "", new_text
    else:
        before_text = read_text(target["absolute"])
        after_text = replace_exactly_once(before_text, old_text, new_text)

    return {
        "relative": target["relative"],
        "absolute": target["absolute"],
        "is_new_file": not target["exists"],
        "before_text": before_text,
        "after_text": after_text,
    }


def build_edit_observation(relative, accepted, total, is_new_file):
    """What the model is told once the person has answered a proposal.

    Said plainly, because the model decides from it whether to go on: a
    rejection is not an invitation to send the same edit again, and an
    applied edit sits in the editor, unsaved, where the person can still
    change it.
    """
    if accepted == 0:
        return (
            f"The user reviewed the proposed edit to {relative} and rejected it. "
            "Nothing was changed. Do not propose the same edit again; ask what "
            "they would prefer, or answer without editing."
        )
    if is_new_file:
        return f"The user accepted the proposal: {relative} was created and opened in the editor."
    amount = (
        f"applied all {total} changes" if accepted == total
        else f"applied {accepted} of {total} changes and rejected the rest"
    )
    return (
        f"The user reviewed the proposed edit to {relative} and {amount}. "
        "The file is changed in the editor and not saved yet."
    )


def build_edit_result(proposal, root, accepted, total):
    """The tool result for a proposal the person has answered.

    Successful as a tool call whether the edit was applied or rejected: the
    model asked, the person decided, and ``outcome`` says what they decided
    in the words of ``build_edit_observation``. A refusal (bad proposal,
    changed document) is an error envelope instead, built by the caller.
    """
    return {
        "ok": True,
        "tool": TOOL_PROJECT_PROPOSE_EDIT,
        "source": "project",
        "root": root,
        "payload": {
            "path": proposal["relative"],
            "accepted": accepted,
            "total": total,
            "new_file": bool(proposal["is_new_file"]),
            "outcome": build_edit_observation(
                proposal["relative"], accepted, total, proposal["is_new_file"]
            ),
        },
        "query_note": "",
        "error": "",
    }


def describe_edit_notice(request, result):
    """The transcript notice for one proposal and its outcome.

    Written for the person, unlike ``build_edit_observation``, which is
    written for the model: what happened to which file, and for an applied
    edit that it sits unsaved in the editor. Returns ``{"level", "text"}``;
    a refusal is a warning with its reason, anything the person decided is
    information.
    """
    payload = result.get("payload") or {}
    path = payload.get("path") or ((request or {}).get("args") or {}).get("path") or "a file"
    if not result.get("ok"):
        return {
            "level": "warning",
            "text": f"Proposed edit to {path} not applied: {result.get('error', '')}".rstrip(),
        }
    accepted, total = payload.get("accepted", 0), payload.get("total", 0)
    if not accepted:
        text = f"Edit to {path} proposed and rejected; nothing changed."
    elif payload.get("new_file"):
        text = f"Created {path} and opened it in the editor."
    else:
        text = f"Edit to {path}: {accepted} of {total} changes applied in the editor, not saved."
    return {"level": "info", "text": text}
