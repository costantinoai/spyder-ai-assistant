"""Bounded, read-only project file and git access for the assistant.

One service backs three consumers so the boundary rules live in one place:

- the chat runtime-request protocol (the model asks for ``project.*`` or
  ``git.*`` tools mid-turn and receives an observation),
- the embedded MCP server (external agents call the same tools),
- one-click chat actions (for example "Review Changes").

Boundaries (project-wide access, always within limits):

- every path is resolved inside the project root (the active Spyder
  project, else the directory of the current file); ``..`` escapes and
  symlinks that leave the root are rejected,
- the same skip list as the project tree (``.git``, virtualenvs, caches,
  build output) applies to listing and search,
- files larger than ``MAX_FILE_BYTES`` or that look binary are not read,
  and returned text is capped at ``MAX_READ_CHARS``,
- git commands run with a timeout and their output is capped.

Nothing here writes to disk or to git.
"""

from __future__ import annotations

import fnmatch
import json
import logging
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from spyder_ai_assistant.utils.coerce import bounded_int
from spyder_ai_assistant.utils.bounded_process import run_bounded_command
from spyder_ai_assistant.utils.project_files import (
    SKIP_DIRS,
    MAX_WALK_ENTRIES,
    WalkBudget,
    resolve_project_path,
    walk_project_files,
)
from spyder_ai_assistant.utils.tool_protocol import (
    FAMILY_PROJECT,
    FAMILY_SKILL,
    tool_family,
    tool_result,
    TOOL_GIT_DIFF,
    TOOL_GIT_LOG,
    TOOL_GIT_STATUS,
    TOOL_PROJECT_LIST_FILES,
    TOOL_PROJECT_READ_FILE,
    TOOL_PROJECT_SEARCH,
)

logger = logging.getLogger(__name__)

# Limits of the read, list and search tools: characters returned, file size,
# entries listed, matches, files and bytes scanned, pattern length, seconds.
MAX_READ_CHARS = 20_000
MAX_FILE_BYTES = 2_000_000
MAX_LIST_ENTRIES = 300
MAX_SEARCH_RESULTS = 50
MAX_SEARCH_FILES = 2_000
MAX_SEARCH_BYTES = 256_000_000
MAX_SEARCH_PATTERN_CHARS = 2_000
SEARCH_TIMEOUT_S = 3.0
# Limits of the git tools: characters returned, log entries, seconds.
MAX_GIT_CHARS = 20_000
MAX_GIT_LOG_COUNT = 50
GIT_TIMEOUT_S = 8

# How much of a file is read to decide whether it is binary.
_BINARY_SNIFF_BYTES = 4096


def dispatch_chat_tool_request(
    request, runtime_executor, project_executor, skill_executor=None
):
    """Route one chat tool request to the executor for its family.

    The chat turn controller only knows "an executor"; this keeps the
    families separate without teaching the controller about any of them.

    ``skill_executor`` is optional so a caller that does not offer the
    attached skill's files -- the MCP bridge, which has no chat tab and so no
    attached skill -- keeps working unchanged.

    Parameters
    ----------
    request : dict
        The tool request, with ``tool`` and ``args``.
    runtime_executor : callable
        Runs runtime tools; also the default for anything else.
    project_executor : callable
        Runs project and git tools.
    skill_executor : callable or None
        Runs skill tools, when a skill is attached.

    Returns
    -------
    object
        Whatever the chosen executor returns.
    """
    # Pick the executor by the tool's family; skill requests without a skill
    # executor fall through to the runtime one, which refuses them.
    family = tool_family((request or {}).get("tool", ""))
    if family == FAMILY_PROJECT:
        return project_executor(request)
    if family == FAMILY_SKILL and skill_executor is not None:
        return skill_executor(request)
    return runtime_executor(request)


@dataclass
class PreparedToolRequest:
    """One project tool request after its GUI-thread preparation.

    Splitting a request in two is what lets the work run off the GUI
    thread: resolving the project root reads Spyder's active project and
    editor, while the file and git access that follows is plain I/O.

    ``result`` is already filled in when the request cannot run at all
    (project access disabled, no project root, unknown tool). Otherwise
    ``root`` holds the resolved project root and the request is ready to
    run on any thread.
    """

    tool: str
    args: dict = field(default_factory=dict)
    root: str = ""
    result: Optional[dict] = None


def looks_binary(path):
    """Whether a file looks binary: a NUL byte in its first few kilobytes.

    Parameters
    ----------
    path : str
        The file to test.

    Returns
    -------
    bool
        True when a NUL byte occurs in the first ``_BINARY_SNIFF_BYTES``.
    """
    with open(path, "rb") as handle:
        chunk = handle.read(_BINARY_SNIFF_BYTES)
    return b"\x00" in chunk


def read_project_file(root, args):
    """Return the text of one project file (optionally a line range).

    The read tool's handler, and the one reader of project text: @ mentions
    in the chat use it too, so a mentioned file passes the same checks (inside
    the root, a file, within the size limit, not binary). ``args`` holds
    ``path`` and optionally ``start_line``, ``end_line``, ``max_chars``.
    Raises ``ValueError`` with the reason when the file cannot be read.

    Parameters
    ----------
    root : str
        The project root.
    args : dict
        ``path`` and optional ``start_line``, ``end_line``, ``max_chars``.

    Returns
    -------
    tuple of (dict, str)
        The file's lines and metadata, and a one-line note for the model.
    """
    # The path is required and must resolve to a file inside the root.
    relative = str(args.get("path", "") or "").strip()
    if not relative:
        raise ValueError(f"{TOOL_PROJECT_READ_FILE} needs a 'path' argument.")
    absolute = resolve_project_path(root, relative)
    if not os.path.isfile(absolute):
        raise ValueError(f"File not found in project: {relative}")
    # Refuse oversized and binary files before reading them whole.
    size = os.path.getsize(absolute)
    if size > MAX_FILE_BYTES:
        raise ValueError(
            f"{relative} is {size} bytes; files over {MAX_FILE_BYTES} bytes "
            "are not read."
        )
    if looks_binary(absolute):
        raise ValueError(f"{relative} looks like a binary file.")
    # Read one byte more than the limit, to catch a file that grew since the
    # size check.
    with open(absolute, "rb") as handle:
        data = handle.read(MAX_FILE_BYTES + 1)
    if len(data) > MAX_FILE_BYTES:
        raise ValueError(f"{relative} exceeds {MAX_FILE_BYTES} bytes; it is not read.")
    # Clamp the requested line range to the file and select it.
    lines = data.decode("utf-8", errors="replace").splitlines()
    total_lines = len(lines)
    start = bounded_int(args.get("start_line"), 1, 1, max(total_lines, 1))
    end = bounded_int(args.get("end_line"), total_lines, 1, max(total_lines, 1))
    if end < start:
        raise ValueError("end_line must not be smaller than start_line.")
    selected = lines[start - 1 : end]
    text = "\n".join(selected)
    # Cut the text at the character limit and say so in the note.
    max_chars = bounded_int(args.get("max_chars"), MAX_READ_CHARS, 1, MAX_READ_CHARS)
    truncated = len(text) > max_chars
    if truncated:
        text = text[:max_chars]
    note = f"lines {start}-{min(end, total_lines)} of {total_lines}"
    if truncated:
        note += f", truncated to {max_chars} chars"
    return {
        "path": os.path.relpath(absolute, root),
        "start_line": start,
        "end_line": min(end, total_lines),
        "total_lines": total_lines,
        "truncated": truncated,
        "content": text,
    }, note


def _search_child_environment():
    """Return the environment for the search child process.

    This package's folder goes first on the child's import path, so it
    imports the same code even when the plugin is not installed.

    Returns
    -------
    dict
        A copy of ``os.environ`` with ``PYTHONPATH`` extended.
    """
    environment = dict(os.environ)
    package_root = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
    environment["PYTHONPATH"] = os.pathsep.join(
        filter(
            None,
            (
                os.path.abspath(package_root),
                environment.get("PYTHONPATH", ""),
            ),
        )
    )
    return environment


class ProjectToolsService:
    """Read-only project file and git tools scoped to the project root."""

    def __init__(
        self,
        root_resolver: Callable[[], str],
        enabled_resolver: Optional[Callable[[], bool]] = None,
    ):
        """Store how to find the project root and whether access is on.

        Parameters
        ----------
        root_resolver : callable
            Returns the project root, or "" when nothing is open.
        enabled_resolver : callable or None
            Returns whether project access is enabled; None means always.
        """
        # Returns the absolute root directory, or "" when nothing is open.
        self._root_resolver = root_resolver
        # The user can switch project access off in Assistant Settings.
        self._enabled_resolver = enabled_resolver or (lambda: True)

    # --- public entry points --------------------------------------------

    def resolve_root(self) -> str:
        """Return the absolute project root or "" when none is available."""
        # A failing resolver means "no root", not an error for the caller.
        try:
            root = str(self._root_resolver() or "").strip()
        except Exception as error:
            logger.debug("Project root resolver failed: %s", error)
            return ""
        # Only an existing folder counts; symlinks are resolved once here.
        if not root or not os.path.isdir(root):
            return ""
        return os.path.realpath(root)

    def _handlers(self):
        """Return the tool name to handler mapping.

        One table, consulted by ``prepare_request`` to reject an unknown
        tool before any thread is involved and by ``run_prepared`` to do
        the work.
        """
        return {
            TOOL_PROJECT_LIST_FILES: self._list_files,
            TOOL_PROJECT_READ_FILE: read_project_file,
            TOOL_PROJECT_SEARCH: self._search,
            TOOL_GIT_STATUS: self._git_status,
            TOOL_GIT_DIFF: self._git_diff,
            TOOL_GIT_LOG: self._git_log,
        }

    def prepare_request(self, request) -> PreparedToolRequest:
        """Resolve one request against Spyder state, without running it.

        This half reads the active project and the current editor, so it
        must run on the GUI thread. The work itself does not, which is why
        it lives in ``run_prepared``.

        Parameters
        ----------
        request : dict
            The tool request, with ``tool`` and ``args``.

        Returns
        -------
        PreparedToolRequest
            The request with its root, or with a ready error result.
        """
        # Read the tool name and its arguments, tolerating a missing mapping.
        tool = str((request or {}).get("tool", "") or "")
        args = (request or {}).get("args") or {}
        if not isinstance(args, dict):
            args = {}
        # Copied so the worker thread reads a snapshot the caller cannot
        # mutate underneath it.
        args = dict(args)

        # Refuse early when access is off, no root exists or the tool is
        # unknown, so no worker thread is started for a request that fails.
        if not self._enabled_resolver():
            return PreparedToolRequest(
                tool,
                args,
                result=self.error_result(
                    tool,
                    "Project file access is disabled in Assistant Settings "
                    "(Advanced tab).",
                ),
            )
        root = self.resolve_root()
        if not root:
            return PreparedToolRequest(
                tool,
                args,
                result=self.error_result(
                    tool,
                    "No project or file is open in Spyder, so there is no "
                    "project root to read from.",
                ),
            )
        if tool not in self._handlers():
            return PreparedToolRequest(
                tool,
                args,
                root=root,
                result=self.error_result(
                    tool,
                    f"Unsupported project tool: {tool!r}",
                    root=root,
                ),
            )
        return PreparedToolRequest(tool, args, root=root)

    def run_prepared(self, prepared: PreparedToolRequest) -> dict[str, Any]:
        """Execute one prepared request. Safe to call off the GUI thread.

        Touches only the filesystem and git, never Qt or Spyder state, so
        the chat turn loop (via a worker) and the MCP server (on its own
        request thread) can both run this while the IDE stays responsive.

        Returns the same result shape as the runtime bridge so the chat
        observation formatter and MCP normaliser treat both alike.

        Parameters
        ----------
        prepared : PreparedToolRequest
            The request from :meth:`prepare_request`.

        Returns
        -------
        dict
            The tool result envelope.
        """
        # A request refused during preparation already carries its answer.
        if prepared.result is not None:
            return prepared.result

        tool = prepared.tool
        logger.info(
            "Executing project tool request: tool=%s args=%s",
            tool,
            prepared.args,
        )
        # Run the handler; a ValueError is a refusal written for the model,
        # anything else is an unexpected failure that is also logged.
        handler = self._handlers()[tool]
        try:
            payload, note = handler(prepared.root, prepared.args)
        except ValueError as error:
            return self.error_result(tool, str(error), root=prepared.root)
        except Exception as error:  # pragma: no cover - defensive
            logger.exception("Project tool %s failed", tool)
            return self.error_result(
                tool,
                f"{tool} failed: {error}",
                root=prepared.root,
            )
        logger.info("Project tool %s completed (%s)", tool, note or "ok")
        return tool_result(
            "project", tool, root=prepared.root, payload=payload, query_note=note
        )

    def execute_request(self, request) -> dict[str, Any]:
        """Execute one ``{"tool": ..., "args": {...}}`` request inline.

        The synchronous entry point, kept for callers that are already off
        the GUI thread or do not care (tests, the one-click chat actions).

        Parameters
        ----------
        request : dict
            The tool request.

        Returns
        -------
        dict
            The tool result envelope.
        """
        return self.run_prepared(self.prepare_request(request))

    # --- helpers shared by the handlers ----------------------------------

    @staticmethod
    def error_result(tool, message, root=""):
        """Return the failure envelope for one project tool call.

        Public because a caller that runs the work on a worker thread has
        to build this itself when the worker raises.

        Parameters
        ----------
        tool : str
            The tool name.
        message : str
            The failure message.
        root : str
            The project root, when known.

        Returns
        -------
        dict
            A failed tool result envelope.
        """
        return tool_result("project", tool, root=root, error=message)

    @staticmethod
    def _resolve_path(root, relative):
        """Return the absolute path for ``relative`` inside ``root``.

        Raises ``ValueError`` for anything that escapes the root, including
        absolute paths elsewhere, ``..`` segments and symlinks pointing out.
        """
        return resolve_project_path(root, relative)

    @staticmethod
    def _is_skipped_dir(name):
        """Return whether a folder name is a tool or hidden folder.

        Parameters
        ----------
        name : str
            The folder's base name.

        Returns
        -------
        bool
            True for names in ``SKIP_DIRS`` and names starting with a dot.
        """
        return name in SKIP_DIRS or name.startswith(".")

    def _walk(self, root, start, budget=None):
        """Yield (relative_path, absolute_path) for files under ``start``."""
        yield from walk_project_files(root, start, budget or WalkBudget())

    # --- handlers ----------------------------------------------------------

    def _list_files(self, root, args):
        """List files below an optional subdirectory (bounded).

        Parameters
        ----------
        root : str
            The project root.
        args : dict
            Optional ``subdir``, ``max_entries`` and ``glob``.

        Returns
        -------
        tuple of (dict, str)
            ``{"files", "truncated"}`` and a one-line note.
        """
        # The listing starts at a folder inside the root.
        subdir = self._resolve_path(root, args.get("subdir", ""))
        if not os.path.isdir(subdir):
            raise ValueError(f"Not a directory: {os.path.relpath(subdir, root)}")
        limit = bounded_int(
            args.get("max_entries"), MAX_LIST_ENTRIES, 1, MAX_LIST_ENTRIES
        )
        pattern = str(args.get("glob", "") or "").strip()
        files = []
        truncated = False
        budget = WalkBudget(max_entries=MAX_WALK_ENTRIES)
        # Keep files that match the glob until the entry limit is reached.
        for relative, _absolute in self._walk(root, subdir, budget):
            if pattern and not fnmatch.fnmatch(relative, pattern):
                continue
            if len(files) >= limit:
                truncated = True
                break
            files.append(relative)
        truncated = truncated or bool(budget.reason)
        note = f"{len(files)} file(s)" + (" (truncated)" if truncated else "")
        return {"files": files, "truncated": truncated}, note

    def _search(self, root, args):
        """Search in a process so regex and I/O can be stopped independently.

        A regular expression can take very long on some inputs and cannot be
        interrupted inside this process, so the scan runs in a child process
        that is killed at the deadline. The matches it streamed until then
        are kept.

        Parameters
        ----------
        root : str
            The project root.
        args : dict
            The search tool's arguments.

        Returns
        -------
        tuple of (dict, str)
            ``{"matches", "truncated"}`` and a one-line note.

        Raises
        ------
        ValueError
            When the child reports an error or fails without a result.
        """
        # The request the child reads from standard input.
        request = {
            "root": root,
            "args": args,
            "limits": {
                "max_files": MAX_SEARCH_FILES,
                "max_bytes": MAX_SEARCH_BYTES,
                "max_entries": MAX_WALK_ENTRIES,
                "timeout_s": SEARCH_TIMEOUT_S,
            },
        }
        timed_out = False
        environment = _search_child_environment()
        # Run the child under the timeout; on timeout keep its partial output.
        try:
            completed = subprocess.run(
                [sys.executable, "-m", "spyder_ai_assistant.utils.project_search"],
                input=json.dumps(request),
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=SEARCH_TIMEOUT_S,
                check=False,
                env=environment,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            output = completed.stdout
            if completed.returncode:
                logger.debug(
                    "Project search process failed: %s", completed.stderr[-2000:]
                )
                raise ValueError("The project search process failed.")
        except subprocess.TimeoutExpired as error:
            output = error.stdout or b""
            timed_out = True
        # Read one JSON record per line: matches, then a payload or an error.
        if isinstance(output, bytes):
            output = output.decode("utf-8", errors="replace")
        matches = []
        for line in output.splitlines():
            try:
                record = json.loads(line)
            except ValueError:
                continue  # A final record may have been interrupted by timeout.
            if "error" in record:
                raise ValueError(record["error"])
            if "match" in record:
                matches.append(record["match"])
            if "payload" in record:
                return record["payload"], record["note"]
        # Without a payload the child either failed or was stopped; only the
        # latter yields a (truncated) answer.
        if not timed_out:
            raise ValueError("The project search process returned no result.")
        return {"matches": matches, "truncated": True}, (
            f"{len(matches)} match(es); search stopped after {SEARCH_TIMEOUT_S:g}s (truncated)"
        )

    def _search_files(
        self,
        root,
        args,
        *,
        on_match=None,
        max_files=MAX_SEARCH_FILES,
        max_bytes=MAX_SEARCH_BYTES,
        max_entries=MAX_WALK_ENTRIES,
        timeout_s=SEARCH_TIMEOUT_S,
    ):
        """Search project text files for a pattern (regex, case-insensitive).

        Runs inside the search child process (``project_search``), which
        passes the limits and streams each match through ``on_match``.

        Parameters
        ----------
        root : str
            The project root to search.
        args : dict
            Tool arguments: ``pattern``, optional ``glob`` and ``max_results``.
        on_match : callable or None
            Called with each match as soon as it is found.
        max_files : int
            Most files scanned.
        max_bytes : int
            Most bytes read over all files.
        max_entries : int
            Most directory entries visited by the walk.
        timeout_s : float
            Seconds the whole search may take.

        Returns
        -------
        tuple of (dict, str)
            ``{"matches", "truncated"}`` and a one-line note for the model.

        Raises
        ------
        ValueError
            When the pattern is missing, too long or not a valid regex.
        """
        # Check and compile the pattern before touching any file.
        regex = self._compile_search_pattern(args)
        file_glob = str(args.get("glob", "") or "").strip()
        limit = bounded_int(
            args.get("max_results"), MAX_SEARCH_RESULTS, 1, MAX_SEARCH_RESULTS
        )
        # Running totals that the limits are checked against.
        matches = []
        scanned = 0
        used_bytes = 0
        truncated = False
        budget = WalkBudget(max_entries=max_entries, timeout_s=timeout_s)
        # Walk the whole project; each file passes the glob, then the file
        # and byte limits, then is read and scanned line by line.
        for relative, absolute in self._walk(root, root, budget):
            if file_glob and not fnmatch.fnmatch(relative, file_glob):
                continue
            if scanned >= max_files or used_bytes >= max_bytes:
                truncated = True
                break
            scanned += 1
            try:
                # Read what is left of the byte allowance; binary, oversized
                # and grown-past-the-limit files give no text.
                text, read_bytes, cut = self._read_file_for_search(
                    absolute, max_bytes - used_bytes
                )
                used_bytes += read_bytes
                if cut:
                    truncated = True
                if text is None:
                    continue
                # Scan the lines; stop when the result limit is reached.
                if self._collect_line_matches(
                    text, relative, regex, matches, limit, budget, on_match
                ):
                    truncated = True
            except OSError:
                # A file that vanished or cannot be read is skipped.
                continue
            # Stop the walk at the result limit or when time ran out.
            if len(matches) >= limit or budget.reason:
                break
        # Any exhausted budget also means the answer may be incomplete.
        truncated = truncated or bool(budget.reason)
        note = f"{len(matches)} match(es) in {scanned} file(s)"
        if truncated:
            note += " (truncated)"
        return {"matches": matches, "truncated": truncated}, note

    @staticmethod
    def _compile_search_pattern(args):
        """Return the compiled, case-insensitive search regex.

        Parameters
        ----------
        args : dict
            Tool arguments holding ``pattern``.

        Returns
        -------
        re.Pattern
            The compiled pattern.

        Raises
        ------
        ValueError
            When the pattern is blank, longer than the limit or invalid.
        """
        pattern = str(args.get("pattern", "") or "")
        # A blank pattern would match every line.
        if not pattern.strip():
            raise ValueError(f"{TOOL_PROJECT_SEARCH} needs a 'pattern' argument.")
        # Very long patterns are refused to bound compile and match cost.
        if len(pattern) > MAX_SEARCH_PATTERN_CHARS:
            raise ValueError(
                f"Search patterns are limited to {MAX_SEARCH_PATTERN_CHARS} characters."
            )
        try:
            return re.compile(pattern, re.IGNORECASE)
        except re.error as error:
            raise ValueError(f"Invalid search pattern: {error}") from error

    @staticmethod
    def _read_file_for_search(absolute, remaining_bytes):
        """Read one file for the search within the byte allowance.

        Parameters
        ----------
        absolute : str
            The file's resolved path.
        remaining_bytes : int
            Bytes still allowed for the whole search.

        Returns
        -------
        tuple of (str or None, int, bool)
            The decoded text (None when the file is skipped), the bytes
            counted against the allowance, and whether the read was cut.

        Raises
        ------
        OSError
            When the file cannot be read.
        """
        # Files over the per-file limit are skipped without reading.
        if os.path.getsize(absolute) > MAX_FILE_BYTES:
            return None, 0, False
        # Read one byte more than allowed, to tell whether the file was cut.
        allowance = min(MAX_FILE_BYTES, remaining_bytes)
        with open(absolute, "rb") as handle:
            data = handle.read(allowance + 1)
        read_bytes = min(len(data), allowance)
        cut = len(data) > allowance
        if cut and allowance == MAX_FILE_BYTES:
            return None, read_bytes, cut  # The file grew past the file-size limit.
        data = data[:allowance]
        # A NUL byte near the start marks a binary file: skip it.
        if b"\x00" in data[:_BINARY_SNIFF_BYTES]:
            return None, read_bytes, cut
        return data.decode("utf-8", errors="replace"), read_bytes, cut

    @staticmethod
    def _collect_line_matches(text, relative, regex, matches, limit, budget, on_match):
        """Append the matching lines of one file to ``matches``.

        Parameters
        ----------
        text : str
            The file's decoded text.
        relative : str
            The file's path relative to the project root.
        regex : re.Pattern
            The compiled search pattern.
        matches : list of dict
            Matches found so far; extended in place.
        limit : int
            Most matches the search returns.
        budget : WalkBudget
            The search's budget; its reason is set when time runs out.
        on_match : callable or None
            Called with each new match.

        Returns
        -------
        bool
            True when the result limit was reached.
        """
        for number, line in enumerate(text.splitlines(), start=1):
            # Check the deadline per line, so one huge file cannot overrun it.
            if time.monotonic() >= budget.deadline:
                budget.reason = "time budget"
                break
            # Record a match with its line text cut to 300 characters.
            if regex.search(line):
                match = {
                    "path": relative,
                    "line": number,
                    "text": line[:300],
                }
                matches.append(match)
                if on_match is not None:
                    on_match(match)
                if len(matches) >= limit:
                    return True
        return False

    def _git_status(self, root, args):
        """Return the short git status of the project, with its branch.

        Parameters
        ----------
        root : str
            The project root.
        args : dict
            Unused; the tool takes no arguments.

        Returns
        -------
        tuple of (dict, str)
            ``{"status", "truncated"}`` and a one-line note.
        """
        del args
        output, truncated = self._run_git(root, ["status", "--short", "--branch"])
        return {"status": output, "truncated": truncated}, "git status" + (
            " (truncated)" if truncated else ""
        )

    def _git_diff(self, root, args):
        """Return the working-tree or staged diff, optionally for one path.

        Parameters
        ----------
        root : str
            The project root.
        args : dict
            Optional ``staged``, ``path`` and ``max_chars``.

        Returns
        -------
        tuple of (dict, str)
            ``{"diff", "truncated"}`` and a one-line note.
        """
        # Plain diff: no colours, external diff tools or text conversion
        # filters, which could run configured programs.
        command = ["diff", "--no-color", "--no-ext-diff", "--no-textconv"]
        if bool(args.get("staged", False)):
            command.append("--cached")
        # A path is checked against the root before git sees it.
        path = str(args.get("path", "") or "").strip()
        if path:
            command.extend(
                ["--", os.path.relpath(self._resolve_path(root, path), root)]
            )
        max_chars = bounded_int(args.get("max_chars"), MAX_GIT_CHARS, 1, MAX_GIT_CHARS)
        output, truncated = self._run_git(root, command, max_chars=max_chars)
        note = "git diff" + (" (staged)" if "--cached" in command else "")
        if truncated:
            note += f", truncated to {max_chars} chars"
        return {"diff": output or "(no changes)", "truncated": truncated}, note

    def _git_log(self, root, args):
        """Return the latest commits, optionally for one path.

        Parameters
        ----------
        root : str
            The project root.
        args : dict
            Optional ``max_count`` and ``path``.

        Returns
        -------
        tuple of (dict, str)
            ``{"log", "truncated"}`` and a one-line note.
        """
        # One header line (hash, date, author) and the subject per commit.
        count = bounded_int(args.get("max_count"), 10, 1, MAX_GIT_LOG_COUNT)
        command = [
            "log",
            "--no-color",
            f"--max-count={count}",
            "--date=short",
            "--format=%h %ad %an%n    %s",
        ]
        path = str(args.get("path", "") or "").strip()
        if path:
            command.extend(
                ["--", os.path.relpath(self._resolve_path(root, path), root)]
            )
        output, truncated = self._run_git(root, command)
        return {
            "log": output or "(no commits)",
            "truncated": truncated,
        }, f"git log, last {count}" + (" (truncated)" if truncated else "")

    @staticmethod
    def _run_git(root, arguments, *, max_chars=MAX_GIT_CHARS):
        """Run one read-only git command in ``root`` and return its stdout.

        Parameters
        ----------
        root : str
            The project root.
        arguments : list of str
            The git subcommand and its arguments.
        max_chars : int
            Most characters of output returned.

        Returns
        -------
        tuple of (str, bool)
            The output and whether it was cut.

        Raises
        ------
        ValueError
            When git is missing, times out or fails.
        """
        # Never prompt for credentials, never take optional locks and never
        # start a filesystem monitor: the call must stay read-only and quick.
        try:
            environment = dict(
                os.environ, GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0"
            )
            code, data, byte_limited = run_bounded_command(
                [
                    "git",
                    "--no-pager",
                    "-c",
                    "core.fsmonitor=false",
                    "-C",
                    root,
                    *arguments,
                ],
                max_bytes=(max_chars + 1) * 4,
                timeout=GIT_TIMEOUT_S,
                env=environment,
            )
        except FileNotFoundError as error:
            raise ValueError("git is not installed or not on PATH.") from error
        except subprocess.TimeoutExpired as error:
            raise ValueError(f"git timed out after {GIT_TIMEOUT_S}s.") from error
        # Decode, then report a git failure in words the model can act on;
        # a byte-limited run is not a failure even though git was killed.
        output = data.decode("utf-8", errors="replace").rstrip("\n")
        truncated = byte_limited or len(output) > max_chars
        if code != 0 and not byte_limited:
            message = output.strip()
            if "not a git repository" in message.lower():
                raise ValueError("The project root is not a git repository.")
            raise ValueError(f"git failed: {message[:max_chars] or code}")
        return output[:max_chars], truncated
