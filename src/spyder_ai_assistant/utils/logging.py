"""Package-level logging helpers for Spyder AI Assistant.

The plugin writes its own log file in Spyder's configuration folder, so its
messages can be read after a session without Spyder's console.
"""

from __future__ import annotations

import logging
import os
from logging.handlers import RotatingFileHandler
from pathlib import Path

# Spyder knows where its configuration folder is; outside Spyder (tests,
# scripts) the import fails and the log path is built by hand instead.
try:
    from spyder.config.base import get_conf_path
except Exception:  # pragma: no cover - fallback outside Spyder envs
    get_conf_path = None


# Logger of the whole package, the name that marks our file handler, and the
# log file's name inside the configuration folder.
_LOGGER_NAME = "spyder_ai_assistant"
_HANDLER_NAME = "spyder_ai_assistant_file_handler"
_LOG_FILENAME = "spyder-ai-assistant.log"


def _resolve_log_path():
    """Return the package log file path.

    Returns
    -------
    pathlib.Path
        The log file in Spyder's configuration folder, or in the standard
        ``spyder-py3`` configuration folder when Spyder cannot say where it is.
    """
    # Prefer the folder Spyder itself reports.
    if get_conf_path is not None:
        try:
            return Path(get_conf_path(_LOG_FILENAME))
        except Exception:
            # Spyder could not give a path; build it by hand below.
            pass

    # Follow the XDG convention when set, else the usual ~/.config location.
    config_home = os.environ.get("XDG_CONFIG_HOME")
    if config_home:
        return Path(config_home) / "spyder-py3" / _LOG_FILENAME
    return Path.home() / ".config" / "spyder-py3" / _LOG_FILENAME


def configure_package_logging(level=logging.INFO):
    """Attach one rotating file handler to the package logger.

    Safe to call more than once: a second call finds the handler already in
    place and only updates the logger level.

    Parameters
    ----------
    level : int, optional
        Logging level for the package logger and its file handler.

    Returns
    -------
    logging.Logger
        The package logger, with or without the file handler (it is left out
        when the log file cannot be created).
    """
    package_logger = logging.getLogger(_LOGGER_NAME)
    package_logger.setLevel(level)

    # Do not add a second handler when the plugin is set up again.
    for handler in package_logger.handlers:
        if getattr(handler, "name", "") == _HANDLER_NAME:
            return package_logger

    # Create the log folder and a handler that keeps at most three old files
    # of 2 MB each, so the log never grows without bound.
    log_path = _resolve_log_path()
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(
            log_path,
            maxBytes=2 * 1024 * 1024,
            backupCount=3,
            encoding="utf-8",
        )
    except Exception:
        # A read-only or missing folder must not stop the plugin from loading.
        return package_logger

    # Name the handler so later calls recognize it, and give every line a
    # time stamp, level and source logger.
    handler.set_name(_HANDLER_NAME)
    handler.setLevel(level)
    handler.setFormatter(
        logging.Formatter(
            "%(asctime)s | %(levelname)s | %(name)s | %(message)s"
        )
    )
    # Keep the package's messages out of Spyder's own log handlers.
    package_logger.addHandler(handler)
    package_logger.propagate = False
    package_logger.info("Package logging initialized at %s", log_path)
    return package_logger
