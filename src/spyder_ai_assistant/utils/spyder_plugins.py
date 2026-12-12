"""Spyder plugin and editor lookups shared by the plugin and the MCP bridge.

Spyder's ``get_plugin`` raises when a plugin is unavailable, and only newer
releases accept ``error=False``. Handling both spellings was written out three
times: twice in ``plugin.py`` (once per plugin) and once in ``mcp/bridge.py``.

Finding the editor for a file, and opening the file when no editor shows it,
is needed by the MCP edit tools and by the chat's proposed edits alike.
"""

from __future__ import annotations

import os


def safe_get_plugin(owner, plugin_name):
    """Return one optional Spyder plugin, or None when it is unavailable.

    Args:
        owner: Any object exposing Spyder's ``get_plugin`` API.
        plugin_name: The ``Plugins`` constant to look up.

    Returns:
        The plugin instance, or None when it is missing or the lookup failed.
    """
    try:
        return owner.get_plugin(plugin_name, error=False)
    except TypeError:
        # Older Spyder releases have no ``error`` keyword.
        try:
            return owner.get_plugin(plugin_name)
        except Exception:
            return None
    except Exception:
        return None


def find_open_editor(editor_plugin, filename):
    """Return the editor already showing ``filename``, or None.

    Opens nothing: a caller that only wants to read what the person sees
    must not leave a new tab behind when it then decides to do nothing.
    """
    if editor_plugin is None or not filename:
        return None
    try:
        return editor_plugin.get_codeeditor_for_filename(os.path.abspath(filename))
    except Exception:
        return None


def resolve_editor_target(editor_plugin, filename=""):
    """Return the editor for ``filename``, opening the file if needed.

    With no filename, the current editor is returned. The answer is a dict
    ``{"editor", "filename", "error"}``: ``editor`` is None and ``error``
    says why when Spyder's Editor plugin is missing or the file cannot be
    opened. Shared by the MCP edit tools and the chat's proposed edits, so
    both reach a file the same way.
    """
    if editor_plugin is None:
        return {
            "editor": None,
            "filename": str(filename or "").strip(),
            "error": "Spyder's Editor plugin is not available.",
        }

    requested_filename = str(filename or "").strip()
    if requested_filename:
        normalized_filename = os.path.abspath(requested_filename)
        editor = find_open_editor(editor_plugin, normalized_filename)

        # Not open yet: open it in Spyder, then look it up again.
        if editor is None and os.path.isfile(normalized_filename):
            try:
                editor_plugin.load_edit(normalized_filename)
            except Exception:
                editor = None
            else:
                editor = find_open_editor(editor_plugin, normalized_filename)

        if editor is None:
            return {
                "editor": None,
                "filename": normalized_filename,
                "error": (
                    "The requested file is not available in Spyder's "
                    "editor and could not be opened."
                ),
            }
        return {"editor": editor, "filename": normalized_filename, "error": ""}

    editor = editor_plugin.get_current_editor()
    current_filename = ""
    with_filename = editor_plugin.get_current_filename()
    if with_filename:
        current_filename = str(with_filename)
    elif editor is not None:
        current_filename = str(getattr(editor, "filename", "") or "")
    return {
        "editor": editor,
        "filename": current_filename or "Untitled",
        "error": "" if editor is not None else "No active Spyder editor is available.",
    }
