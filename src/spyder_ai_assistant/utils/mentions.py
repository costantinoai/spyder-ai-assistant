"""@ file mentions in the chat: the token being typed, the rows offered, the
mentions a message holds, and the file text attached to it.

A mention is ``@path`` or ``@path:12-30`` (a line range), at the start of the
input or after whitespace, so an address such as ``user@host`` is never one.
The user's text is kept as typed; the files are read on send with the read
tool's own reader, stored on the message, and added for the model only.
"""

from __future__ import annotations

import re

from spyder_ai_assistant.utils.project_tools import read_project_file

# The character that opens a mention in the chat input.
MENTION_PREFIX = "@"
# At most this many files are attached to one message: each can be up to the
# read tool's character limit, and a small local model's context is finite.
MAX_MENTIONS = 8

# "@path" or "@path:start-end", at the start or after a space or an opening
# bracket. The path does not end in punctuation, so a sentence can go on
# after it: "and @a.py?" mentions a.py.
_MENTION_RE = re.compile(
    r"(?<![^\s(\[])@([^\s@:]*[^\s@:.,;!?)\]'\"])(?::(\d+)-(\d+))?(?![^\s.,;!?)\]'\"])"
)


def resolve_mention_token(text, cursor_position):
    """The ``@`` token the caret is on, or None.

    The token starts with ``@`` at the start of the text or after whitespace
    and runs to the caret; the caret must be on it. Returns ``{"start",
    "end", "filter_text"}`` (``end`` is the caret).
    """
    text = text or ""
    position = int(cursor_position)
    # Walk back from the caret to the start of the current word.
    start = position
    while start > 0 and not text[start - 1].isspace():
        start -= 1
    # Only a word that opens with "@" is a mention being typed.
    word = text[start:position]
    if not word.startswith(MENTION_PREFIX):
        return None
    # The caret must not be in the middle of a longer word.
    if position < len(text) and not text[position].isspace():
        return None
    return {"start": start, "end": position, "filter_text": word[len(MENTION_PREFIX) :]}


def build_mention_entries(open_files, project_files):
    """Rows for the popup: open editor files first, then the project's, once each."""
    entries, seen = [], set()
    # Open files come first and are marked "open"; a project file that is
    # also open is listed only once, with its "open" mark.
    for path, detail in [(p, "open") for p in open_files] + [
        (p, "") for p in project_files
    ]:
        if path in seen:
            continue
        seen.add(path)
        entries.append(
            {"kind": "file", "name": path, "description": "", "detail": detail}
        )
    return entries


def find_mentions(text):
    """The distinct mentions in a message, in order of first appearance."""
    mentions, seen = [], set()
    for match in _MENTION_RE.finditer(text or ""):
        # The same token typed twice attaches the file only once.
        if match.group(0) in seen:
            continue
        seen.add(match.group(0))
        # The optional ":start-end" suffix gives a 1-based line range.
        start, end = match.group(2), match.group(3)
        mentions.append(
            {
                "token": match.group(0),
                "path": match.group(1),
                "start_line": int(start) if start else None,
                "end_line": int(end) if end else None,
            }
        )
    return mentions


def read_mentions(root, mentions):
    """Read the mentioned files; returns one attachment per mention (at most MAX_MENTIONS).

    An attachment is ``{"path", "lines", "text", "error"}``: ``text`` when the
    file was read, else ``error`` says why (no project, not found, outside
    the project, binary, too large).
    """
    attachments = []
    # Mentions past the limit are dropped, to protect the model's context.
    for mention in mentions[:MAX_MENTIONS]:
        # The line range as shown to the user ("12-30"), or "" for the file.
        lines = (
            f"{mention['start_line']}-{mention['end_line']}"
            if mention["start_line"] is not None
            else ""
        )
        entry = {"path": mention["path"], "lines": lines, "text": "", "error": ""}
        # Without a project or file folder there is nothing to read from.
        if not root:
            entry["error"] = "no project or file folder is open"
            attachments.append(entry)
            continue
        # Ask the read tool's reader for the file, or only the range given.
        args = {"path": mention["path"]}
        if mention["start_line"] is not None:
            args.update(start_line=mention["start_line"], end_line=mention["end_line"])
        try:
            payload, _note = read_project_file(root, args)
        except (ValueError, OSError) as error:
            # A refused or failed read is kept with a short reason, so the
            # notice can tell the user why the file was not attached.
            entry["error"] = _short_reason(str(error))
        else:
            entry["text"] = payload["content"]
        attachments.append(entry)
    return attachments


def _short_reason(message):
    """The reader's refusal in the few words a notice has room for."""
    lowered = message.lower()
    # Map each known refusal, by a word in its message, to a short reason.
    for marker, reason in (
        ("not found", "not found"),
        ("outside the project", "outside the project"),
        ("binary", "binary file"),
        ("bytes", "too large"),
    ):
        if marker in lowered:
            return reason
    # An unknown message is shown as it is.
    return message


def _line_count(text):
    """Number of lines in an attached text.

    Parameters
    ----------
    text : str
        The attached file text.

    Returns
    -------
    int
        The line count, a last line without a newline included; 0 for an
        empty text.
    """
    return text.count("\n") + 1 if text else 0


def describe_attachments(attachments):
    """The notice under the user's message: what was attached, what was not."""
    attached, refused = [], []
    # Sort each attachment into attached (with its line count) or refused
    # (with its reason); the name carries the line range when one was given.
    for item in attachments:
        name = item["path"] + (f" lines {item['lines']}" if item["lines"] else "")
        if item["error"]:
            refused.append(f"{name} ({item['error']})")
        else:
            count = _line_count(item["text"])
            attached.append(f"{name} ({count} line{'s' if count != 1 else ''})")
    # Join the two lists into one sentence that starts with a capital letter.
    parts = []
    if attached:
        parts.append("Attached: " + ", ".join(attached))
    if refused:
        parts.append("not attached: " + ", ".join(refused))
    text = "; ".join(parts)
    return text[:1].upper() + text[1:] + "."


def format_attachments_for_model(attachments):
    """The block added to the user's message in the request: each file's text."""
    blocks = []
    # A read file goes in as a fenced block; a refused one as a one-line note,
    # so the model knows the user meant it but cannot see it.
    for item in attachments:
        name = item["path"] + (f" (lines {item['lines']})" if item["lines"] else "")
        if item["error"]:
            blocks.append(f"[{name}: could not be attached, {item['error']}]")
        else:
            blocks.append(f"[File {name}]\n```\n{item['text']}\n```")
    return "Files the user mentioned:\n\n" + "\n\n".join(blocks)
