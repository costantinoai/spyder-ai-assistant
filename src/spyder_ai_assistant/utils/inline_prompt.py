"""The inline prompt: what an instruction typed in the editor applies to,
what is sent to the model, and what is taken from its reply.

Pure functions, no widgets: the editor overlay and the plugin call them. The
reply never reaches the buffer from here; the plugin shows it through the
same review as a code block applied from the chat.
"""

from __future__ import annotations

import re

from spyder_ai_assistant.utils.code_apply import enclosing_definition_span
from spyder_ai_assistant.utils.context import truncate_file_content
from spyder_ai_assistant.utils.text_positions import python_index, utf16_length
from spyder_ai_assistant.utils.transcript import split_thinking

# One fenced block, its language tag optional; the body is what replaces the
# target.
_FENCE_RE = re.compile(r"```[^\n`]*\n(.*?)```", re.DOTALL)

# Written for a small local model: what to return and in what form, because a
# reply in any other form cannot be applied and costs the person a retry.
INLINE_SYSTEM_PROMPT = (
    "You edit code inside the user's editor. You are given one piece of a "
    "file (the target) and an instruction. Reply with the new version of the "
    "target only, as one fenced code block, nothing before or after it. Keep "
    "the target's indentation and leave out code outside it. If the "
    "instruction cannot be done, reply in one short sentence without a code "
    "block."
)


class InlineReplyError(ValueError):
    """A reply that cannot replace the target; the message says why."""


def resolve_inline_target(document_text, selection_start, selection_end, cursor_line):
    """Decide which text an inline instruction applies to.

    In order: the selection; else the innermost function or class around
    the cursor (decorators included); else the cursor's line. Positions are
    Qt (UTF-16) positions, as the editor gives and takes them; ``cursor_line``
    is 1-based.

    Returns ``{"kind", "name", "start", "end", "text"}`` where ``kind`` is
    "selection", "def", "class" or "line" and ``name`` is the definition's
    name or "".
    """
    document_text = document_text or ""
    # A non-empty selection always wins.
    if selection_end > selection_start:
        return _target("selection", "", document_text, selection_start, selection_end)

    # Otherwise the innermost function or class that holds the cursor.
    span = enclosing_definition_span(document_text, cursor_line)
    if span is not None:
        return _target(
            span["kind"], span["name"], document_text, span["start"], span["end"]
        )

    # The cursor's whole line, without its line ending.
    lines = document_text.splitlines(keepends=True)
    # Clamp the 1-based line to the document, then measure its start in Qt
    # (UTF-16) units from the text before it.
    index = min(max(cursor_line - 1, 0), max(len(lines) - 1, 0))
    before = "".join(lines[:index])
    line = lines[index].rstrip("\r\n") if lines else ""
    start = utf16_length(before)
    return _target("line", "", document_text, start, start + utf16_length(line))


def _target(kind, name, document_text, start, end):
    """One target dict, its text cut from the document by Qt positions.

    Parameters
    ----------
    kind : str
        "selection", "def", "class" or "line".
    name : str
        The definition's name, or "".
    document_text : str
        The whole editor text.
    start, end : int
        Qt (UTF-16) positions of the target in the document.

    Returns
    -------
    dict
        ``{"kind", "name", "start", "end", "text"}``.
    """
    # Convert Qt positions to Python string indices before slicing, since
    # characters outside the basic plane count twice in UTF-16.
    text = document_text[
        python_index(document_text, start) : python_index(document_text, end)
    ]
    return {"kind": kind, "name": name, "start": start, "end": end, "text": text}


def build_inline_messages(instruction, target, editor_context):
    """The messages of one inline request: the rules, then the task.

    ``editor_context`` is the dict ``context.get_editor_context`` returns
    (``basename``, ``language``, ``full_content``). The whole file goes along
    for context, within the chat's own file limit; the target is given apart
    so the model knows exactly what to rewrite.
    """
    # File name and fence language, with neutral fallbacks for unsaved files.
    basename = editor_context.get("basename") or "the current file"
    language = editor_context.get("language") or ""
    # How the target is named in the task: a selection or line, or the
    # definition by kind and name.
    what = {
        "selection": "the selected code",
        "line": "the current line",
    }.get(target["kind"], f"the {target['kind']} `{target['name']}`")
    # The task: instruction, then the target, then the whole file (cut to
    # the chat's file limit) marked as context only.
    user = (
        f"Instruction: {instruction.strip()}\n\n"
        f"Target ({what} in {basename}):\n"
        f"```{language}\n{target['text']}\n```\n\n"
        f"The whole file, for context only:\n"
        f"```{language}\n{truncate_file_content(editor_context.get('full_content') or '')}\n```"
    )
    return [
        {"role": "system", "content": INLINE_SYSTEM_PROMPT},
        {"role": "user", "content": user},
    ]


def extract_replacement_code(reply):
    """The code that replaces the target, taken from the model's reply.

    Exactly one fenced block with some code in it; reasoning (``<think>``)
    is ignored. Anything else raises ``InlineReplyError`` with what came
    back, so the overlay can say why nothing was applied.
    """
    # Drop any reasoning section and look only at the answer's code blocks.
    _thinking, answer, _closed = split_thinking(reply or "")
    blocks = _FENCE_RE.findall(answer)
    # No block: the model refused or explained; show the start of its words.
    if not blocks:
        raise InlineReplyError(
            "The model answered without code: " + (answer.strip()[:200] or "(nothing)")
        )
    # Several blocks: it is unclear which one replaces the target.
    if len(blocks) > 1:
        raise InlineReplyError(
            f"The model answered with {len(blocks)} code blocks; one replacement was expected."
        )
    # One block: strip trailing newlines and reject a block with no code.
    code = blocks[0].rstrip("\n")
    if not code.strip():
        raise InlineReplyError("The model answered with an empty code block.")
    return code
