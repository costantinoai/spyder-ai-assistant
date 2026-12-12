"""Embedded HTTP MCP server for Spyder.

External coding agents (Claude Code, Codex, OpenCode) connect to this server
over HTTP with the Model Context Protocol and call tools that read Spyder's
editor, project and IPython consoles, preview and apply editor edits, and run
code in a console. The server runs uvicorn on a daemon thread with its own
event loop; every tool goes through the Qt bridge for Spyder state.

The web dependencies are optional: when one is missing, the module still
imports and the server reports the import error instead of starting.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
from functools import partial, wraps
from typing import Any

# Optional web stack: remember each import error so start() can report it.
try:
    import uvicorn
except Exception as error:  # pragma: no cover - import guard
    uvicorn = None
    _UVICORN_IMPORT_ERROR = error
else:  # pragma: no cover - import guard
    _UVICORN_IMPORT_ERROR = None

try:
    import anyio
    from mcp.server.fastmcp import FastMCP
except Exception as error:  # pragma: no cover - import guard
    FastMCP = None
    _MCP_IMPORT_ERROR = error
else:  # pragma: no cover - import guard
    _MCP_IMPORT_ERROR = None

try:
    from starlette.applications import Starlette
    from starlette.routing import Mount
except Exception as error:  # pragma: no cover - import guard
    Starlette = None
    Mount = None
    _STARLETTE_IMPORT_ERROR = error
else:  # pragma: no cover - import guard
    _STARLETTE_IMPORT_ERROR = None

from spyder_ai_assistant.utils.tool_protocol import (
    RUNTIME_RESULT_METADATA_FIELDS,
    TOOL_GIT_DIFF,
    TOOL_GIT_LOG,
    TOOL_GIT_STATUS,
    TOOL_PROJECT_LIST_FILES,
    TOOL_PROJECT_READ_FILE,
    TOOL_PROJECT_SEARCH,
    TOOL_RUNTIME_EXECUTE_CODE,
    TOOL_RUNTIME_GET_CONSOLE_TAIL,
    TOOL_RUNTIME_GET_LATEST_ERROR,
    TOOL_RUNTIME_INSPECT_VARIABLE,
    TOOL_RUNTIME_LIST_SHELLS,
    TOOL_RUNTIME_LIST_VARIABLES,
)
from spyder_ai_assistant.mcp.settings import (
    DEFAULT_MCP_HOST,
    DEFAULT_MCP_PATH,
    DEFAULT_MCP_PORT,
    build_mcp_endpoint_url,
    normalize_mcp_host,
    normalize_mcp_port,
)

logger = logging.getLogger(__name__)

# Seconds to wait for the server to start listening, and to stop.
SERVER_START_TIMEOUT_SECS = 5.0
SERVER_STOP_TIMEOUT_SECS = 5.0


@contextlib.contextmanager
def _preserve_root_logging():
    """Keep FastMCP from replacing the host application's logging setup.

    FastMCP 1.x calls ``logging.basicConfig`` from its constructor.  When
    Spyder has no root handlers yet, that installs a Rich stderr handler and
    lowers the root level to INFO.  Spyder interprets that stderr output as an
    internal error, so restore the exact root state after construction.
    """
    # Remember the root logger's handlers and level before the body runs.
    root_logger = logging.getLogger()
    original_handlers = list(root_logger.handlers)
    original_level = root_logger.level
    try:
        yield
    finally:
        # Put back exactly the original handlers and level, and close any
        # handler the body added so it releases its stream.
        added_handlers = [
            handler
            for handler in root_logger.handlers
            if handler not in original_handlers
        ]
        for handler in list(root_logger.handlers):
            root_logger.removeHandler(handler)
        for handler in original_handlers:
            root_logger.addHandler(handler)
        root_logger.setLevel(original_level)
        for handler in added_handlers:
            handler.close()


class SpyderMCPServer:
    """Run an embedded MCP server beside the Spyder UI."""

    def __init__(self, bridge, host=DEFAULT_MCP_HOST, port=DEFAULT_MCP_PORT):
        """Store the address and the bridge; nothing starts yet.

        Parameters
        ----------
        bridge : SpyderMCPBridge
            Runs Spyder operations on the Qt main thread.
        host : str
            Listen host; normalized, loopback by default.
        port : int
            Listen port; normalized, the default port when invalid.
        """
        self._bridge = bridge
        self._host = normalize_mcp_host(host)
        self._port = normalize_mcp_port(port)
        self._path = DEFAULT_MCP_PATH
        # Server thread state: the uvicorn server, and events that signal
        # "startup finished" and "stop requested" across threads.
        self._thread = None
        self._uvicorn_server = None
        self._startup_complete = threading.Event()
        self._stop_requested = threading.Event()
        self._startup_error = None
        self._last_error = ""
        self._fastmcp = None
        self._app = None

    @property
    def endpoint_url(self):
        """Return the client connection URL."""
        return build_mcp_endpoint_url(
            host=self._host,
            port=self._port,
            path=self._path,
        )

    @property
    def host(self):
        """Return the configured listen host."""
        return self._host

    @property
    def port(self):
        """Return the configured listen port."""
        return self._port

    @property
    def last_error(self):
        """Return the last startup or dependency error, if any."""
        return self._last_error

    def start(self, *, block=True):
        """Start HTTP serving; GUI callers can return before it is ready.

        Parameters
        ----------
        block : bool
            Wait until the server listens (up to the start timeout) when
            True; return right after launching the thread when False.

        Returns
        -------
        bool
            True when the server runs (or was launched, without blocking);
            False with ``last_error`` set otherwise.
        """
        # Already running is success; a thread still shutting down blocks a
        # second server on the same port.
        if self.is_running():
            return True
        if self._thread is not None and self._thread.is_alive():
            self._last_error = "The previous MCP server thread is still stopping."
            return False

        # Without the optional web stack there is nothing to start.
        dependency_error = self._get_dependency_error()
        if dependency_error:
            self._last_error = str(dependency_error)
            logger.warning(
                "Spyder MCP server is disabled because dependencies are unavailable: %s",
                dependency_error,
            )
            return False

        # Reset the start state, then build the application on this thread
        # so construction errors are reported here.
        self._startup_complete.clear()
        self._stop_requested.clear()
        self._startup_error = None
        self._last_error = ""
        try:
            self._fastmcp = self._build_fastmcp()
            self._app = self._build_asgi_app(self._fastmcp)
        except Exception as error:
            self._last_error = str(error)
            logger.exception("Failed to construct the Spyder MCP application")
            return False
        # Serve on a daemon thread so it never keeps Spyder from exiting.
        self._thread = threading.Thread(
            target=self._run_server,
            name="SpyderMCPServer",
            daemon=True,
        )
        self._thread.start()
        if not block:
            return True
        # Wait for the startup watcher, then report a crash or a timeout.
        self._startup_complete.wait(timeout=SERVER_START_TIMEOUT_SECS)
        return self._confirm_startup()

    def _confirm_startup(self):
        """Report whether the server came up after the startup wait.

        Returns
        -------
        bool
            True when it listens; False with ``last_error`` set when it
            crashed or did not finish starting (it is then asked to stop).
        """
        # A crash on the server thread was recorded by _run_server.
        if self._startup_error is not None:
            self._last_error = str(self._startup_error)
            logger.warning(
                "Spyder MCP server failed to start on %s: %s",
                self.endpoint_url,
                self._startup_error,
            )
            return False

        # No crash but not listening yet: give up and ask it to stop.
        if not self.is_running():
            self._last_error = (
                f"The MCP server did not finish startup on {self.endpoint_url}."
            )
            logger.warning(
                "Spyder MCP server did not finish startup on %s",
                self.endpoint_url,
            )
            self.stop(block=False)
            return False

        self._last_error = ""
        return True

    def stop(self, block=True):
        """Stop the background HTTP MCP server.

        Parameters
        ----------
        block : bool
            Wait for the thread to end (with a forced exit as last resort)
            when True; only request the stop when False.
        """
        # Ask uvicorn to exit at its next loop iteration.
        server = self._uvicorn_server
        thread = self._thread
        self._stop_requested.set()
        if server is None and thread is None:
            return

        if server is not None:
            server.should_exit = True

        # Avoid deadlocking Spyder shutdown if a request is already blocked on
        # a queued call back into the Qt main thread.
        if not block:
            logger.info("Spyder MCP server shutdown requested")
            return

        # Wait for a graceful exit, then force one and wait briefly again.
        if thread is not None and thread.is_alive():
            thread.join(timeout=SERVER_STOP_TIMEOUT_SECS)

        if thread is not None and thread.is_alive() and server is not None:
            server.force_exit = True
            thread.join(timeout=1.0)

        if thread is not None and thread.is_alive():
            logger.warning("Spyder MCP server thread did not stop cleanly")
            # Retain ownership until termination; dropping these references
            # would allow a second server to start beside the first one.
            return
        else:
            logger.info("Spyder MCP server stopped")

        # The thread ended: drop every reference so a new start is clean.
        self._thread = None
        self._uvicorn_server = None
        self._fastmcp = None
        self._app = None
        self._startup_error = None
        self._startup_complete.clear()

    def is_running(self):
        """Return True when the HTTP server is accepting requests.

        Returns
        -------
        bool
            True when the thread lives, uvicorn reports started, and no stop
            was requested.
        """
        thread = self._thread
        server = self._uvicorn_server
        return bool(
            thread is not None
            and thread.is_alive()
            and server is not None
            and getattr(server, "started", False)
            and not self._stop_requested.is_set()
        )

    def is_stopping(self):
        """Return whether a stopped service still owns a live thread.

        Returns
        -------
        bool
            True between a stop request and the thread's end.
        """
        return bool(
            self._stop_requested.is_set() and self._thread and self._thread.is_alive()
        )

    def _get_dependency_error(self):
        """Return the import error of the first missing web dependency.

        Returns
        -------
        Exception or None
            The import error of MCP, Starlette or uvicorn, or None when all
            three are available.
        """
        if FastMCP is None:
            return _MCP_IMPORT_ERROR
        if Starlette is None or Mount is None:
            return _STARLETTE_IMPORT_ERROR
        if uvicorn is None:
            return _UVICORN_IMPORT_ERROR
        return None

    def _run_server(self):
        """Thread body: run the server's event loop until it exits.

        A crash during startup is recorded for :meth:`start` to report, and
        the startup event is always set so no caller waits forever.
        """
        try:
            asyncio.run(self._serve())
        except (Exception, SystemExit) as error:
            self._startup_error = error
            self._last_error = str(error)
            logger.exception("Spyder MCP server crashed during startup")
        finally:
            self._startup_complete.set()

    async def _serve(self):
        """Configure uvicorn and serve until a stop is requested.

        Records a startup error when uvicorn exits without ever listening
        (for example, when the port is taken).
        """
        config = uvicorn.Config(
            app=self._app,
            host=self._host,
            port=self._port,
            log_level="warning",
            # Never let uvicorn install its own dictConfig: inside Spyder
            # stdout is redirected to the internal console and uvicorn's
            # default formatter fails to build there ("Unable to configure
            # formatter 'default'"). The package logger already exists.
            log_config=None,
            access_log=False,
            lifespan="on",
        )
        # Publish the server so stop() can reach it; a stop requested in the
        # meantime ends here before serving.
        server = uvicorn.Server(config)
        self._uvicorn_server = server
        if self._stop_requested.is_set():
            return

        # Watch for "started" beside the server, and always end the watcher.
        startup_task = asyncio.create_task(self._watch_startup(server))
        try:
            await server.serve()
            if (
                not getattr(server, "started", False)
                and self._startup_error is None
                and not self._stop_requested.is_set()
            ):
                self._startup_error = RuntimeError(
                    "Uvicorn exited before the MCP server became ready."
                )
                self._last_error = str(self._startup_error)
                logger.warning("MCP server failed to start: %s", self._last_error)
        finally:
            startup_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await startup_task

    async def _watch_startup(self, server):
        """Wait until uvicorn listens, or give up at the start timeout.

        Parameters
        ----------
        server : uvicorn.Server
            The server being started.
        """
        # Poll every 50 ms; stop polling when the server exits, and ask it to
        # exit when the deadline passes.
        loop = asyncio.get_running_loop()
        deadline = loop.time() + SERVER_START_TIMEOUT_SECS
        while not getattr(server, "started", False):
            if getattr(server, "should_exit", False):
                break
            if loop.time() >= deadline:
                self._startup_error = RuntimeError(
                    f"The MCP server did not finish startup on {self.endpoint_url}."
                )
                self._last_error = str(self._startup_error)
                server.should_exit = True
                logger.warning("%s", self._last_error)
                break
            await asyncio.sleep(0.05)
        if getattr(server, "started", False) and not self._stop_requested.is_set():
            logger.info("Spyder MCP server listening on %s", self.endpoint_url)
        self._startup_complete.set()

    def _build_fastmcp(self):
        """Build the FastMCP application and register every Spyder tool.

        The registration order is the order clients list the tools in, so
        the helpers below are called in a fixed sequence.

        Returns
        -------
        FastMCP
            The configured MCP application.
        """
        # Create the application and point it at this server's address.
        mcp = self._create_fastmcp()

        # Every tool runs its blocking work on a bounded worker pool.
        tool = self._make_tool_decorator(mcp)

        # Register the tools, family by family: editor and project context,
        # project files and git, runtime inspection, editor edits, and the
        # explicit console execution.
        self._register_context_tools(tool)
        self._register_project_tools(tool)
        self._register_runtime_tools(tool)
        self._register_editor_edit_tools(tool)
        self._register_console_execution_tool(tool)
        return mcp

    def _create_fastmcp(self):
        """Create the FastMCP application with this server's settings.

        Returns
        -------
        FastMCP
            The application, with no tools registered yet.
        """
        # FastMCP's constructor touches root logging; undo that afterwards.
        with _preserve_root_logging():
            mcp = FastMCP(
                "Spyder",
                instructions=(
                    "Access the current Spyder editor, project, and IPython "
                    "runtime state. Editor writes require preview + explicit "
                    "confirmation using the previewed hash and positions, and "
                    "runtime writes target one explicit or active Spyder "
                    "IPython console."
                ),
                stateless_http=True,
                json_response=True,
                streamable_http_path=self._path,
            )
        self._configure_fastmcp_settings(mcp)
        return mcp

    @staticmethod
    def _make_tool_decorator(mcp):
        """Return the decorator that registers one tool on ``mcp``.

        MCP requests arrive on an asynchronous event loop, but the tools
        block (they wait for the Qt main thread or read files). The decorator
        wraps each tool so it runs on a worker thread, at most four at a
        time, keeping the event loop free to accept other requests.

        Parameters
        ----------
        mcp : FastMCP
            The application to register tools on.

        Returns
        -------
        callable
            A decorator that registers a synchronous tool function.
        """
        # At most four tool calls run at once.
        limiter = anyio.CapacityLimiter(4)

        def tool(function):
            """Keep blocking bridge/I/O work off the transport event loop."""

            # ``wraps`` keeps the function's name, signature and docstring,
            # which FastMCP turns into the tool's name, schema and text.
            @wraps(function)
            async def run_off_event_loop(**kwargs):
                """Run the tool on a worker thread and await its result."""
                return await anyio.to_thread.run_sync(
                    partial(function, **kwargs),
                    limiter=limiter,
                )

            return mcp.tool()(run_off_event_loop)

        return tool

    def _register_context_tools(self, tool):
        """Register the tools that read the editor and project context.

        Parameters
        ----------
        tool : callable
            The decorator from :meth:`_make_tool_decorator`.
        """

        @tool
        def get_current_file() -> dict[str, Any]:
            """Get the active Spyder editor file, full content, cursor, and selection."""
            return self._bridge.get_current_file()

        @tool
        def get_open_files() -> list[dict[str, Any]]:
            """Get summaries of the other files currently open in Spyder."""
            return self._bridge.get_open_files()

        @tool
        def get_project_tree() -> dict[str, Any]:
            """Get the active Spyder project root and a bounded file-tree listing."""
            return self._bridge.get_project_tree()

    def _register_project_tools(self, tool):
        """Register the read-only project file and git tools, in that order.

        Parameters
        ----------
        tool : callable
            The decorator from :meth:`_make_tool_decorator`.
        """
        self._register_project_file_tools(tool)
        self._register_git_tools(tool)

    def _register_project_file_tools(self, tool):
        """Register the tools that list, read and search project files.

        Parameters
        ----------
        tool : callable
            The decorator from :meth:`_make_tool_decorator`.
        """

        @tool
        def list_project_files(
            subdir: str = "", glob: str = "", max_entries: int = 300
        ) -> dict[str, Any]:
            """List files under the Spyder project root (bounded, skips caches/VCS dirs)."""
            return self._normalize_runtime_result(
                self._bridge.execute_project_request(
                    TOOL_PROJECT_LIST_FILES,
                    subdir=subdir,
                    glob=glob,
                    max_entries=max_entries,
                )
            )

        @tool
        def read_project_file(
            path: str, start_line: int = 1, end_line: int = 0, max_chars: int = 20000
        ) -> dict[str, Any]:
            """Read one text file under the Spyder project root (relative path, optional line range)."""
            # end_line 0 means "to the end of the file", so it is left out.
            args = {"path": path, "start_line": start_line, "max_chars": max_chars}
            if end_line > 0:
                args["end_line"] = end_line
            return self._normalize_runtime_result(
                self._bridge.execute_project_request(TOOL_PROJECT_READ_FILE, **args)
            )

        @tool
        def search_project(
            pattern: str, glob: str = "", max_results: int = 50
        ) -> dict[str, Any]:
            """Regex-search text files under the Spyder project root."""
            return self._normalize_runtime_result(
                self._bridge.execute_project_request(
                    TOOL_PROJECT_SEARCH,
                    pattern=pattern,
                    glob=glob,
                    max_results=max_results,
                )
            )

    def _register_git_tools(self, tool):
        """Register the read-only git tools (status, diff, log).

        Parameters
        ----------
        tool : callable
            The decorator from :meth:`_make_tool_decorator`.
        """

        @tool
        def git_status() -> dict[str, Any]:
            """Short git status (with branch) of the Spyder project."""
            return self._normalize_runtime_result(
                self._bridge.execute_project_request(TOOL_GIT_STATUS)
            )

        @tool
        def git_diff(
            path: str = "", staged: bool = False, max_chars: int = 20000
        ) -> dict[str, Any]:
            """Uncommitted (or staged) git diff of the Spyder project, optionally for one path."""
            return self._normalize_runtime_result(
                self._bridge.execute_project_request(
                    TOOL_GIT_DIFF,
                    path=path,
                    staged=staged,
                    max_chars=max_chars,
                )
            )

        @tool
        def git_log(max_count: int = 10, path: str = "") -> dict[str, Any]:
            """Recent git commits of the Spyder project, optionally for one path."""
            return self._normalize_runtime_result(
                self._bridge.execute_project_request(
                    TOOL_GIT_LOG,
                    max_count=max_count,
                    path=path,
                )
            )

    def _register_runtime_tools(self, tool):
        """Register the read-only IPython console inspection tools.

        Parameters
        ----------
        tool : callable
            The decorator from :meth:`_make_tool_decorator`.
        """

        @tool
        def get_consoles() -> dict[str, Any]:
            """List the available Spyder IPython console targets."""
            result = self._bridge.execute_runtime_request(TOOL_RUNTIME_LIST_SHELLS)
            return self._normalize_runtime_result(result)

        @tool
        def get_variables(limit: int = 12, shell_id: str = "") -> dict[str, Any]:
            """List visible variables from a Spyder IPython console."""
            result = self._bridge.execute_runtime_request(
                TOOL_RUNTIME_LIST_VARIABLES,
                limit=limit,
                shell_id=shell_id,
            )
            return self._normalize_runtime_result(result)

        @tool
        def inspect_variable(name: str, shell_id: str = "") -> dict[str, Any]:
            """Inspect one named variable from a Spyder IPython console."""
            result = self._bridge.execute_runtime_request(
                TOOL_RUNTIME_INSPECT_VARIABLE,
                name=name,
                shell_id=shell_id,
            )
            # Also expose the single variable under its own key.
            variables = (result.get("payload") or {}).get("variables", [])
            normalized = self._normalize_runtime_result(result)
            normalized["variable"] = variables[0] if variables else {}
            return normalized

        @tool
        def get_traceback(shell_id: str = "") -> dict[str, Any]:
            """Get the latest traceback or error from a Spyder IPython console."""
            result = self._bridge.execute_runtime_request(
                TOOL_RUNTIME_GET_LATEST_ERROR,
                shell_id=shell_id,
            )
            return self._normalize_runtime_result(result)

        @tool
        def get_console_output(
            max_chars: int = 3000, shell_id: str = ""
        ) -> dict[str, Any]:
            """Get the recent visible console output from a Spyder IPython console."""
            result = self._bridge.execute_runtime_request(
                TOOL_RUNTIME_GET_CONSOLE_TAIL,
                max_chars=max_chars,
                shell_id=shell_id,
            )
            return self._normalize_runtime_result(result)

    def _register_editor_edit_tools(self, tool):
        """Register the preview and confirmed-apply editor tools.

        Parameters
        ----------
        tool : callable
            The decorator from :meth:`_make_tool_decorator`.
        """

        @tool
        def preview_file_edit(
            code: str,
            mode: str = "insert",
            filename: str = "",
            cursor_position: int = -1,
            selection_start: int = -1,
            selection_end: int = -1,
        ) -> dict[str, Any]:
            """Preview an editor mutation (mode: insert, replace, replace_definition) without changing the document."""
            return self._bridge.preview_file_edit(
                code,
                filename=filename,
                requested_mode=mode,
                cursor_position=cursor_position,
                selection_start=selection_start,
                selection_end=selection_end,
            )

        @tool
        def apply_file_edit(
            code: str,
            mode: str = "insert",
            filename: str = "",
            cursor_position: int = -1,
            selection_start: int = -1,
            selection_end: int = -1,
            expected_document_sha256: str = "",
            confirm: bool = False,
            save: bool = False,
        ) -> dict[str, Any]:
            """Apply one previewed editor mutation (mode: insert, replace, replace_definition) after confirmation."""
            return self._bridge.apply_file_edit(
                code,
                filename=filename,
                requested_mode=mode,
                cursor_position=cursor_position,
                selection_start=selection_start,
                selection_end=selection_end,
                expected_document_sha256=expected_document_sha256,
                confirm=confirm,
                save=save,
            )

    def _register_console_execution_tool(self, tool):
        """Register the explicit console code execution tool.

        Parameters
        ----------
        tool : callable
            The decorator from :meth:`_make_tool_decorator`.
        """

        @tool
        def execute_console_code(
            code: str,
            shell_id: str = "",
            hidden: bool = False,
        ) -> dict[str, Any]:
            """Submit explicit code to the active or selected Spyder IPython console."""
            result = self._bridge.execute_runtime_request(
                TOOL_RUNTIME_EXECUTE_CODE,
                code=code,
                shell_id=shell_id,
                hidden=hidden,
            )
            return self._normalize_runtime_result(result)

    def _configure_fastmcp_settings(self, mcp):
        """Copy this server's host, port and path into FastMCP's settings.

        Parameters
        ----------
        mcp : FastMCP
            The application to configure.
        """
        # Older FastMCP versions have no settings object or some fields;
        # whatever cannot be set is skipped.
        settings = getattr(mcp, "settings", None)
        if settings is None:
            return

        for attr, value in (
            ("host", self._host),
            ("port", self._port),
            ("streamable_http_path", self._path),
        ):
            with contextlib.suppress(Exception):
                setattr(settings, attr, value)

    def _build_asgi_app(self, mcp):
        """Wrap the MCP application in a Starlette app with its lifespan.

        Parameters
        ----------
        mcp : FastMCP
            The MCP application.

        Returns
        -------
        Starlette
            The ASGI app uvicorn serves.
        """

        @contextlib.asynccontextmanager
        async def lifespan(app):
            """Run FastMCP's session manager for the app's lifetime."""
            del app
            async with mcp.session_manager.run():
                yield

        return Starlette(
            routes=[Mount("/", app=mcp.streamable_http_app())],
            lifespan=lifespan,
        )

    @staticmethod
    def _normalize_runtime_result(result):
        """Flatten one runtime result into the shape MCP clients receive.

        The envelope keeps ``ok`` and the shared metadata fields, drops
        ``tool`` (the client knows which tool it called) and merges the
        payload into the top level. The field list lives in
        ``utils.tool_protocol`` so it cannot drift from the builder.
        """
        # Start from ok and the metadata fields, then merge the payload.
        source = result or {}
        payload = dict(source.get("payload") or {})
        normalized = {"ok": bool(source.get("ok", False))}
        normalized.update(
            {field: source.get(field, "") for field in RUNTIME_RESULT_METADATA_FIELDS}
        )
        normalized.update(payload)
        return normalized
