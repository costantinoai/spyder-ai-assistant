"""Helpers for previewing and applying chat-generated code changes."""

from __future__ import annotations

import ast
import difflib
import hashlib
import re

from spyder_ai_assistant.utils.text_positions import python_index, utf16_length


APPLY_MODE_INSERT = "insert"
APPLY_MODE_REPLACE = "replace"
# Replace the top-level function/class in the document that has the same
# name as the one the code defines. Models usually answer with a whole
# rewritten definition; this applies it without selecting the old one.
APPLY_MODE_REPLACE_DEFINITION = "replace_definition"
VALID_APPLY_MODES = {
    APPLY_MODE_INSERT,
    APPLY_MODE_REPLACE,
    APPLY_MODE_REPLACE_DEFINITION,
}

_DEFINITION_RE = re.compile(
    r"^[ \t]*(?:@[^\n]*\n[ \t]*)*(?:async[ \t]+)?(def|class)[ \t]+([A-Za-z_][A-Za-z0-9_]*)",
    re.MULTILINE,
)
MAX_APPLY_PREVIEW_CHARS = 240


def normalize_apply_mode(mode, default=APPLY_MODE_INSERT):
    """Return a supported apply mode."""
    normalized = str(mode or "").strip().lower()
    if normalized in VALID_APPLY_MODES:
        return normalized
    return default


def leading_definition(code):
    """Return ``(kind, name)`` of the first def/class the code defines, or None.

    Uses the AST when the snippet parses; falls back to a regex so partial
    snippets (missing imports, unbalanced context) still work.
    """
    text = code or ""
    try:
        module = ast.parse(text)
    except SyntaxError:
        module = None
    if module is not None:
        for node in module.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                return "def", node.name
            if isinstance(node, ast.ClassDef):
                return "class", node.name
        return None
    match = _DEFINITION_RE.search(text)
    if match:
        return match.group(1), match.group(2)
    return None


def find_definition_span(document_text, code):
    """Locate the definition in ``document_text`` that ``code`` redefines.

    Returns ``None`` when the code does not start with a def/class or the
    document has no top-level definition of that name. Otherwise returns a
    dict with the definition ``kind``/``name``, 1-based ``start_line`` and
    ``end_line`` (decorators included), and Qt (UTF-16) ``start``/``end``
    positions covering those whole lines without the final newline.
    """
    definition = leading_definition(code)
    if definition is None:
        return None
    kind, name = definition
    try:
        module = ast.parse(document_text or "")
    except SyntaxError:
        return None
    wanted = (ast.FunctionDef, ast.AsyncFunctionDef) if kind == "def" else (ast.ClassDef,)
    for node in module.body:
        if not isinstance(node, wanted) or node.name != name:
            continue
        return definition_node_span(document_text, node)
    return None


def definition_node_span(document_text, node):
    """The span of one def/class node of ``document_text``'s AST.

    Returns ``kind`` ("def" or "class"), ``name``, 1-based ``start_line`` and
    ``end_line`` (decorators included), and Qt (UTF-16) ``start``/``end``
    positions covering those whole lines without the final newline. One
    place for this arithmetic: the apply dialog's "replace the definition of
    the same name" and the inline prompt's "the function around the cursor"
    both use it.
    """
    kind = "class" if isinstance(node, ast.ClassDef) else "def"
    first_line = min([node.lineno] + [d.lineno for d in node.decorator_list])
    last_line = getattr(node, "end_lineno", node.lineno)
    lines = (document_text or "").splitlines(keepends=True)
    before = "".join(lines[: first_line - 1])
    block = "".join(lines[first_line - 1:last_line]).rstrip("\r\n")
    return {
        "kind": kind,
        "name": node.name,
        "start_line": first_line,
        "end_line": last_line,
        "start": utf16_length(before),
        "end": utf16_length(before) + utf16_length(block),
    }


def enclosing_definition_span(document_text, line):
    """The span of the innermost def/class around 1-based ``line``, or None.

    A function inside a class wins over the class, so a cursor in a method
    targets the method. Lines of a decorator count as part of what it
    decorates. None when nothing encloses the line or the text does not
    parse.
    """
    try:
        module = ast.parse(document_text or "")
    except SyntaxError:
        return None
    best = None
    for node in ast.walk(module):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        first = min([node.lineno] + [d.lineno for d in node.decorator_list])
        last = getattr(node, "end_lineno", node.lineno)
        if first <= line <= last and (best is None or first >= best[0]):
            best = (first, node)
    return definition_node_span(document_text, best[1]) if best else None


def build_code_apply_plan(
    document_text,
    code,
    cursor_position,
    selection_start=None,
    selection_end=None,
    requested_mode=APPLY_MODE_INSERT,
    context_lines=3,
):
    """Build a previewable plan for inserting or replacing code."""
    document_text = document_text or ""
    code = code or ""
    requested_mode = normalize_apply_mode(requested_mode)

    # QTextCursor positions count UTF-16 units, while Python slices count
    # Unicode code points. Keep Qt positions in the plan used for mutation,
    # and convert only the indexes used to build the preview text.
    qt_length = utf16_length(document_text)
    cursor_position = _clamp_index(cursor_position, qt_length)
    selection_start = _clamp_index(selection_start, qt_length)
    selection_end = _clamp_index(selection_end, qt_length)
    if selection_end < selection_start:
        selection_start, selection_end = selection_end, selection_start

    has_selection = selection_end > selection_start
    cursor_index = python_index(document_text, cursor_position)
    start_index = python_index(document_text, selection_start)
    end_index = python_index(document_text, selection_end)
    effective_mode = requested_mode
    note = ""
    definition = (
        find_definition_span(document_text, code)
        if requested_mode == APPLY_MODE_REPLACE_DEFINITION
        else None
    )
    replace_start = replace_end = None

    if requested_mode == APPLY_MODE_REPLACE and has_selection:
        updated_text = (
            document_text[:start_index] + code + document_text[end_index:]
        )
        replace_start, replace_end = selection_start, selection_end
        mode_label = "Replace selection"
        note = "Apply the code by replacing the current editor selection."
    elif requested_mode == APPLY_MODE_REPLACE_DEFINITION and definition:
        replace_start, replace_end = definition["start"], definition["end"]
        def_start_index = python_index(document_text, replace_start)
        def_end_index = python_index(document_text, replace_end)
        # The span excludes the definition's final newline; drop one trailing
        # newline from the code so the block boundary is preserved as-is.
        replacement = code[:-1] if code.endswith("\n") else code
        updated_text = (
            document_text[:def_start_index] + replacement + document_text[def_end_index:]
        )
        mode_label = f"Replace {definition['kind']} {definition['name']}"
        note = (
            f"Apply the code by replacing the existing {definition['kind']} "
            f"'{definition['name']}' (lines {definition['start_line']}-"
            f"{definition['end_line']})."
        )
    else:
        effective_mode = APPLY_MODE_INSERT
        updated_text = (
            document_text[:cursor_index] + code + document_text[cursor_index:]
        )
        mode_label = "Insert at cursor"
        if requested_mode == APPLY_MODE_REPLACE:
            note = (
                "No active selection is available, so replace-selection falls "
                "back to inserting at the current cursor position."
            )
        elif requested_mode == APPLY_MODE_REPLACE_DEFINITION:
            note = (
                "The document has no top-level definition matching the code, "
                "so replace-definition falls back to inserting at the cursor."
            )
        else:
            note = "Apply the code by inserting it at the current cursor position."

    return {
        "requested_mode": requested_mode,
        "effective_mode": effective_mode,
        "mode_label": mode_label,
        "has_selection": has_selection,
        # Qt positions of the range the code replaces; None when inserting.
        "replace_start": replace_start,
        "replace_end": replace_end,
        "definition": definition,
        "cursor_position": cursor_position,
        "selection_start": selection_start,
        "selection_end": selection_end,
        "selection_text": (
            document_text[start_index:end_index] if has_selection else ""
        ),
        "selection_preview": preview_text(
            document_text[start_index:end_index] if has_selection else ""
        ),
        "code_preview": preview_text(code),
        "document_text": document_text,
        "updated_text": updated_text,
        "diff_text": build_code_apply_diff(
            document_text,
            updated_text,
            context_lines=context_lines,
        ),
        "line_delta": updated_text.count("\n") - document_text.count("\n"),
        "note": note,
    }


def build_code_apply_diff(before_text, after_text, context_lines=3):
    """Return a unified diff preview for one editor mutation."""
    # keepends=True so a change that only adds or removes the final newline
    # is still a change (splitlines() alone would report "(no changes)").
    before_lines = (before_text or "").splitlines(keepends=True)
    after_lines = (after_text or "").splitlines(keepends=True)
    diff = list(
        difflib.unified_diff(
            before_lines,
            after_lines,
            fromfile="before",
            tofile="after",
            n=max(0, int(context_lines)),
        )
    )
    if not diff:
        return "(no changes)"
    rendered = []
    for line in diff:
        if line.endswith("\n"):
            rendered.append(line)
        else:
            # Same marker git uses, so the difference is visible.
            rendered.append(line + "\n\\ No newline at end of file\n")
    return "".join(rendered).rstrip("\n")


# --- Hunks: reviewing a change piece by piece --------------------------------
def split_into_hunks(before_text, after_text):
    """Take a change apart into the separate edits a person can judge.

    Each run of lines that differs between the two texts is one hunk, in
    document order. Unchanged lines between two edits keep them apart, so
    two fixes in one function are two decisions, not one.

    A hunk is a dict:
        index: its position in the list, the name a decision refers to.
        before_start: 1-based line in the original where it begins. An
            insertion covers no original line and sits before this line.
        before_count: how many original lines it replaces (0 = insertion).
        after_start, after_count: the same for the proposed text.
        before_lines, after_lines: the lines themselves, each with its own
            line ending, so Windows endings and a missing final newline are
            carried through untouched.
    """
    before_lines = (before_text or "").splitlines(keepends=True)
    after_lines = (after_text or "").splitlines(keepends=True)
    # autojunk off: its heuristic drops "popular" lines in long files, which
    # would merge unrelated edits into one large hunk.
    matcher = difflib.SequenceMatcher(None, before_lines, after_lines, autojunk=False)
    hunks = []
    for tag, before_from, before_to, after_from, after_to in matcher.get_opcodes():
        if tag == "equal":
            continue
        hunks.append({
            "index": len(hunks),
            "before_start": before_from + 1,
            "before_count": before_to - before_from,
            "after_start": after_from + 1,
            "after_count": after_to - after_from,
            "before_lines": before_lines[before_from:before_to],
            "after_lines": after_lines[after_from:after_to],
        })
    return hunks


def apply_hunks(before_text, hunks, accepted):
    """Return the original text with only the accepted hunks applied.

    ``accepted`` holds hunk indexes. Every hunk is checked against the text
    before anything is built: a hunk whose original lines are not where it
    says they are was made for a different text, and applying it would
    write the change to the wrong place. That raises ``ValueError``; a
    caller shows it as "the document changed since the preview".
    """
    lines = (before_text or "").splitlines(keepends=True)
    accepted = set(accepted)
    result = []
    position = 0
    for hunk in sorted(hunks, key=lambda item: item["before_start"]):
        start = hunk["before_start"] - 1
        end = start + hunk["before_count"]
        if start < position or end > len(lines) or lines[start:end] != hunk["before_lines"]:
            raise ValueError(
                "Hunk %d does not match the text it is applied to." % hunk["index"]
            )
        # The untouched lines up to this hunk, then one side of the hunk.
        result.extend(lines[position:start])
        chosen = "after_lines" if hunk["index"] in accepted else "before_lines"
        result.extend(hunk[chosen])
        position = end
    result.extend(lines[position:])
    return "".join(result)


def format_hunk_review(before_text, hunks, accepted, context_lines=2):
    """Render every hunk as text a person can read and decide on.

    Returns ``(text, header_lines)``: the review text, and for each hunk the
    0-based line of its header in that text, so a view can scroll to it.

    Each hunk gets a header saying whether it will be applied, then a few
    unchanged lines for orientation (two-space margin), the lines it removes
    (``- ``) and the lines it adds (``+ ``). A rejected hunk is shown in
    full as well: a person has to see what they are turning down.
    """
    lines = (before_text or "").splitlines(keepends=True)
    accepted = set(accepted)
    total = len(hunks)
    output = []
    header_lines = []

    def emit(marker, raw_lines):
        """Add lines to the output under one margin marker."""
        output.extend(f"{marker} {raw.rstrip(chr(13) + chr(10))}" for raw in raw_lines)

    for number, hunk in enumerate(hunks, start=1):
        start = hunk["before_start"] - 1
        end = start + hunk["before_count"]
        state = "[x]" if hunk["index"] in accepted else "[ ]"
        header = f"{state} Change {number} of {total} \u00b7 line {hunk['before_start']}"
        if hunk["index"] not in accepted:
            header += " (rejected: stays as it is)"
        if output:
            output.append("")
        header_lines.append(len(output))
        output.append(header)
        emit(" ", lines[max(0, start - context_lines):start])
        emit("-", hunk["before_lines"])
        emit("+", hunk["after_lines"])
        emit(" ", lines[end:end + context_lines])
    return "\n".join(output), header_lines


def document_sha256(text):
    """One stable fingerprint of a document's text.

    The chat review and the MCP edit tools both refuse to apply a change to
    a document that is no longer the one that was previewed; they compare
    this value so that "the same document" means the same thing in both.
    """
    return hashlib.sha256(str(text or "").encode("utf-8")).hexdigest()


def apply_hunks_to_editor(editor, before_text, hunks, accepted):
    """Apply the accepted hunks to a Qt editor as one undo step.

    ``before_text`` is the text the hunks were made from. If the editor no
    longer holds it, nothing is touched and ``ValueError`` is raised: the
    line positions would point at other code.

    The hunks are applied from the last to the first, so replacing one
    never moves the position of another that is still to come. Positions
    are converted from Python string offsets to Qt's UTF-16 units, which
    differ as soon as the text holds a character outside the basic plane.
    """
    from qtpy.QtGui import QTextCursor

    if document_sha256(editor.toPlainText()) != document_sha256(before_text):
        raise ValueError("The document changed since the preview.")
    # Validates every hunk against the text before the first edit is made.
    apply_hunks(before_text, hunks, accepted)

    # Python offset of the start of every line, plus the end of the text.
    line_starts = [0]
    for line in (before_text or "").splitlines(keepends=True):
        line_starts.append(line_starts[-1] + len(line))

    chosen = [hunk for hunk in hunks if hunk["index"] in set(accepted)]
    cursor = editor.textCursor()
    cursor.beginEditBlock()
    try:
        for hunk in sorted(chosen, key=lambda item: item["before_start"], reverse=True):
            first = hunk["before_start"] - 1
            start = line_starts[first]
            end = line_starts[first + hunk["before_count"]]
            cursor.setPosition(utf16_length(before_text[:start]))
            cursor.setPosition(utf16_length(before_text[:end]), QTextCursor.KeepAnchor)
            cursor.insertText("".join(hunk["after_lines"]))
    finally:
        cursor.endEditBlock()
        editor.setTextCursor(cursor)


# What ``apply_reviewed_change`` reports when only some hunks were applied;
# a full apply reports the plan's own effective mode, as it always has.
APPLY_OUTCOME_PARTIAL = "partial"


def apply_reviewed_change(editor, code, plan, hunks, accepted):
    """Apply what a review accepted; return the mode that was applied.

    The one entry point after a confirmed review. It first refuses a
    document that is no longer the one the review showed (``ValueError``),
    for a full and for a partial apply alike. With every hunk accepted the
    plan goes through ``apply_code_plan`` exactly as before the review
    existed, so cursor placement and the MCP tools, which share that
    function, are unchanged. With a subset, only those hunks are written.
    """
    if document_sha256(editor.toPlainText()) != document_sha256(plan["document_text"]):
        raise ValueError("The document changed since the preview.")
    if len(set(accepted)) == len(hunks):
        return apply_code_plan(editor, code, plan)
    apply_hunks_to_editor(editor, plan["document_text"], hunks, accepted)
    return APPLY_OUTCOME_PARTIAL


def preview_text(text, limit=MAX_APPLY_PREVIEW_CHARS):
    """Return a bounded one-line preview of some code or selection text."""
    normalized = " ".join(str(text or "").split())
    if len(normalized) <= limit:
        return normalized
    return normalized[:limit].rstrip() + "..."


def _clamp_index(index, length):
    """Clamp a cursor or selection index into the document bounds."""
    try:
        numeric = int(index)
    except (TypeError, ValueError):
        numeric = 0
    return max(0, min(numeric, length))


def apply_code_plan(editor, code, plan):
    """Mutate ``editor`` according to a plan from ``build_code_apply_plan``.

    One implementation for the chat apply dialog and the MCP apply tool.
    Replacement ranges come from the plan (selection or definition span);
    everything else inserts at the plan's cursor position. The change is a
    single undo step and the cursor ends after the inserted code.
    """
    from qtpy.QtGui import QTextCursor

    cursor = editor.textCursor()
    cursor.beginEditBlock()
    try:
        if plan.get("replace_start") is not None and plan.get("replace_end") is not None:
            cursor.setPosition(int(plan["replace_start"]))
            cursor.setPosition(int(plan["replace_end"]), QTextCursor.KeepAnchor)
            text = code
            if plan.get("effective_mode") == APPLY_MODE_REPLACE_DEFINITION and code.endswith("\n"):
                text = code[:-1]
            cursor.insertText(text)
        else:
            cursor.clearSelection()
            cursor.setPosition(int(plan["cursor_position"]))
            editor.setTextCursor(cursor)
            cursor.insertText(code)
    finally:
        cursor.endEditBlock()
        editor.setTextCursor(cursor)
    return plan.get("effective_mode")
