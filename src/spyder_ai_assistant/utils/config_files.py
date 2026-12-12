"""Files the plugin keeps in Spyder's configuration folder.

One place answers where that folder is and how a JSON state file is written
there, so the chat sessions, the skill enrolment, the script approvals, the
skill installs and the log file all follow the same rules.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

logger = logging.getLogger(__name__)

# The folder name Spyder uses inside the user's configuration home.
SPYDER_CONF_FOLDER = "spyder-py3"


def spyder_conf_path(name=""):
    """Return a path inside Spyder's configuration folder.

    Spyder's own answer when Spyder is importable; otherwise (tests, tools)
    the conventional location, which follows ``XDG_CONFIG_HOME`` when it is
    set and ``~/.config`` when it is not.

    Parameters
    ----------
    name : str, optional
        A file or folder name inside the configuration folder; empty for the
        folder itself.

    Returns
    -------
    str
        The absolute path.
    """
    # Prefer the folder Spyder itself reports.
    try:
        from spyder.config.base import get_conf_path

        return get_conf_path(name) if name else get_conf_path()
    except Exception:  # pragma: no cover - only without a working Spyder
        # Spyder could not answer; build the usual location by hand.
        pass

    # Follow the XDG convention when set, else the usual ~/.config location.
    config_home = os.environ.get("XDG_CONFIG_HOME") or os.path.join(
        os.path.expanduser("~"), ".config"
    )
    folder = os.path.join(config_home, SPYDER_CONF_FOLDER)
    return os.path.join(folder, name) if name else folder


def write_json_atomic(path, data, what):
    """Write ``data`` as indented JSON to ``path`` without ever half-writing it.

    The JSON goes to a temporary file next to the target first, which is then
    renamed over the target, so a crash mid-write leaves the old file intact.

    Parameters
    ----------
    path : str or pathlib.Path
        The file to write; its folder is created when missing.
    data : object
        A JSON-serialisable value.
    what : str
        What the file holds, for the warning when writing fails.

    Returns
    -------
    bool
        True when the file was written, False when writing failed.
    """
    target = Path(path)
    temp_path = target.with_name(f"{target.name}.tmp")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        temp_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
        os.replace(temp_path, target)
    except OSError as error:
        logger.warning("Failed to save %s to %s: %s", what, target, error)
        return False
    return True
