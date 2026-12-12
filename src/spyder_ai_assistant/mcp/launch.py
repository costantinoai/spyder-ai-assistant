"""Helpers for launching MCP-aware external CLIs from Spyder.

The preferences offer to open Claude Code, Codex or OpenCode in a new terminal
already connected to the embedded MCP server. This module finds the client's
executable, writes its MCP config and a small launcher script into a
temporary folder, and opens that launcher in the platform's terminal.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from qtpy.QtCore import QStandardPaths

from spyder.utils.programs import run_python_script_in_terminal

from spyder_ai_assistant.mcp.settings import (
    DEFAULT_MCP_SERVER_NAME,
    build_claude_mcp_config,
    build_codex_mcp_override,
    build_opencode_mcp_payload,
)

# Identifiers of the supported clients, as used in settings and menus.
MCP_CLIENT_CLAUDE = "claude"
MCP_CLIENT_CODEX = "codex"
MCP_CLIENT_OPENCODE = "opencode"
SUPPORTED_MCP_CLIENTS = (
    MCP_CLIENT_CLAUDE,
    MCP_CLIENT_CODEX,
    MCP_CLIENT_OPENCODE,
)

# Display names and executable names of each client.
_CLIENT_LABELS = {
    MCP_CLIENT_CLAUDE: "Claude Code",
    MCP_CLIENT_CODEX: "Codex",
    MCP_CLIENT_OPENCODE: "OpenCode",
}
_CLIENT_EXECUTABLES = {
    MCP_CLIENT_CLAUDE: "claude",
    MCP_CLIENT_CODEX: "codex",
    MCP_CLIENT_OPENCODE: "opencode",
}
# Linux terminals tried in order, each with the flag that makes it run a
# command; x-terminal-emulator is the Debian/Ubuntu user's chosen default.
_LINUX_TERMINAL_CANDIDATES = (
    ("x-terminal-emulator", ["-e"]),
    ("gnome-terminal", ["--"]),
    ("konsole", ["-e"]),
    ("xfce4-terminal", ["-x"]),
    ("xterm", ["-e"]),
)


@dataclass(frozen=True)
class MCPClientLaunchSpec:
    """Concrete launch plan for one MCP-aware external CLI.

    Parameters
    ----------
    client_id : str
        The client identifier.
    display_name : str
        The client's readable name.
    executable_path : str
        The client's resolved executable.
    working_dir : str
        The folder the client starts in.
    endpoint_url : str
        The MCP server URL the client connects to.
    launcher_path : str
        The generated Python launcher script.
    command_preview : str
        A readable form of the command, for the user.
    config_path : str
        The generated config file, or "" when the client needs none.
    """

    client_id: str
    display_name: str
    executable_path: str
    working_dir: str
    endpoint_url: str
    launcher_path: str
    command_preview: str
    config_path: str = ""


def get_mcp_client_label(client_id):
    """Return the human-readable label for one supported client.

    Parameters
    ----------
    client_id : str
        The client identifier.

    Returns
    -------
    str
        The label, or "MCP client" for an unknown identifier.
    """
    # Unknown identifiers get a generic label rather than an error.
    return _CLIENT_LABELS.get(str(client_id or "").strip(), "MCP client")


def find_mcp_client_executable(client_id):
    """Return the resolved executable path for one supported client.

    Parameters
    ----------
    client_id : str
        The client identifier.

    Returns
    -------
    str
        The executable's full path, or "" when unknown or not on the PATH.
    """
    # Qt's lookup searches the PATH the same way on every platform.
    executable_name = _CLIENT_EXECUTABLES.get(str(client_id or "").strip(), "")
    if not executable_name:
        return ""
    return QStandardPaths.findExecutable(executable_name)


def _normalize_working_dir(working_dir):
    """Return one existing working directory for launched clients.

    Parameters
    ----------
    working_dir : str or None
        The requested folder.

    Returns
    -------
    str
        Its absolute path when it exists, else the current folder.
    """
    # Use the requested folder only when it exists; else the current one.
    candidate = str(working_dir or "").strip()
    if candidate:
        candidate = os.path.abspath(candidate)
        if os.path.isdir(candidate):
            return candidate
    return os.getcwd()


def _write_json(path, payload):
    """Write one JSON payload to disk.

    Parameters
    ----------
    path : str
        The file to write.
    payload : dict
        The data to write, as indented JSON.
    """
    Path(path).write_text(
        json.dumps(payload, indent=2) + "\n",
        encoding="utf-8",
    )


def _write_launcher_script(path, *, args, env_updates, working_dir):
    """Write the small Python shim executed inside the external terminal.

    The shim sets the environment and working folder, runs the client, and
    keeps the terminal open with a message when the client is missing. When
    the client exits it removes its own launch folder (the shim and the
    client config), so no per-launch temporary folder is left behind.

    Parameters
    ----------
    path : str or pathlib.Path
        The script file to write.
    args : list of str
        The client's argv.
    env_updates : dict or None
        Extra environment variables for the client.
    working_dir : str
        The folder the client runs in.
    """
    # Values are embedded as JSON literals, which are valid Python literals
    # for lists, dicts and strings, so no quoting can break the script.
    script = f"""#!/usr/bin/env python3
import os
import shutil
import subprocess
import sys

ARGS = {json.dumps(list(args))}
ENV_UPDATES = {json.dumps(dict(env_updates or {}))}
WORKDIR = {json.dumps(str(working_dir))}
LAUNCH_DIR = {json.dumps(str(Path(path).resolve().parent))}


def main():
    env = os.environ.copy()
    env.update(ENV_UPDATES)
    os.chdir(WORKDIR)
    try:
        return subprocess.call(ARGS, cwd=WORKDIR, env=env)
    except FileNotFoundError as error:
        print(f"Executable not found: {{error.filename or ARGS[0]}}", file=sys.stderr)
        print("Verify the CLI is installed and available to Spyder's environment.", file=sys.stderr)
        try:
            input("Press Enter to close...")
        except EOFError:
            pass
        return 1
    finally:
        shutil.rmtree(LAUNCH_DIR, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
"""
    # Write the script and make it readable, writable and executable by the
    # owner.
    launcher_path = Path(path)
    launcher_path.write_text(script, encoding="utf-8")
    # Add owner read, write and execute permission to the file mode.
    launcher_path.chmod(
        launcher_path.stat().st_mode | stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR
    )


def prepare_mcp_client_launch(
    client_id,
    endpoint_url,
    *,
    working_dir=None,
    server_name=DEFAULT_MCP_SERVER_NAME,
):
    """Generate one launchable external-client session plan.

    Writes a fresh temporary folder holding the client's MCP config (when it
    needs a file) and a small Python launcher that starts the client with
    that config in the chosen working folder.

    Parameters
    ----------
    client_id : str
        One of ``SUPPORTED_MCP_CLIENTS``.
    endpoint_url : str
        The embedded MCP server's URL.
    working_dir : str or None
        The folder the client starts in; invalid or empty means the
        current folder.
    server_name : str
        The name the client registers the server under.

    Returns
    -------
    MCPClientLaunchSpec
        Paths, the command preview and the launcher to run.

    Raises
    ------
    ValueError
        When the client is not supported.
    RuntimeError
        When the client's executable cannot be found.
    """
    # Only known clients, and only when their executable is on the PATH.
    normalized_client_id = str(client_id or "").strip()
    if normalized_client_id not in SUPPORTED_MCP_CLIENTS:
        raise ValueError(f"Unsupported MCP client: {client_id}")

    executable_path = find_mcp_client_executable(normalized_client_id)
    if not executable_path:
        raise RuntimeError(
            f"{get_mcp_client_label(normalized_client_id)} is not installed "
            "or is not visible to Spyder's environment."
        )

    # A private temporary folder per launch holds the config and launcher.
    resolved_working_dir = _normalize_working_dir(working_dir)
    launch_dir = Path(tempfile.mkdtemp(prefix=f"spyder-ai-mcp-{normalized_client_id}-"))
    launcher_path = launch_dir / "launch_client.py"

    # Build the client's own command line and any config it reads.
    args, command_preview, config_path, env_updates = _build_client_command(
        normalized_client_id,
        executable_path,
        endpoint_url,
        server_name=server_name,
        launch_dir=launch_dir,
        working_dir=resolved_working_dir,
    )

    # Write the launcher the terminal will run, then describe the plan.
    _write_launcher_script(
        launcher_path,
        args=args,
        env_updates=env_updates,
        working_dir=resolved_working_dir,
    )
    return MCPClientLaunchSpec(
        client_id=normalized_client_id,
        display_name=get_mcp_client_label(normalized_client_id),
        executable_path=executable_path,
        working_dir=resolved_working_dir,
        endpoint_url=str(endpoint_url or ""),
        launcher_path=str(launcher_path),
        command_preview=command_preview,
        config_path=config_path,
    )


def _build_client_command(
    client_id, executable_path, endpoint_url, *, server_name, launch_dir, working_dir
):
    """Return the argv, preview, config path and environment for one client.

    Each client takes the MCP server differently: Claude Code reads a JSON
    config file given on the command line, Codex takes an inline ``-c``
    override, and OpenCode reads a config file named by an environment
    variable.

    Parameters
    ----------
    client_id : str
        A supported client identifier.
    executable_path : str
        The client's resolved executable.
    endpoint_url : str
        The embedded MCP server's URL.
    server_name : str
        The name the client registers the server under.
    launch_dir : pathlib.Path
        The launch's temporary folder, where config files are written.
    working_dir : str
        The folder the client starts in.

    Returns
    -------
    tuple of (list of str, str, str, dict)
        The argv, a readable command preview, the config file path ("" when
        none) and extra environment variables.
    """
    config_path = ""
    env_updates = {}

    if client_id == MCP_CLIENT_CLAUDE:
        # Claude Code: a config file, and --strict-mcp-config so only this
        # server is loaded for the session.
        config_path = str(launch_dir / "claude-mcp.json")
        _write_json(
            config_path,
            build_claude_mcp_config(endpoint_url, name=server_name),
        )
        args = [
            executable_path,
            "--mcp-config",
            config_path,
            "--strict-mcp-config",
        ]
        command_preview = (
            f"{os.path.basename(executable_path)} --mcp-config {config_path} "
            "--strict-mcp-config"
        )
    elif client_id == MCP_CLIENT_CODEX:
        # Codex: one inline config override, no file needed.
        override = build_codex_mcp_override(endpoint_url, name=server_name)
        args = [executable_path, "-c", override]
        command_preview = f"{os.path.basename(executable_path)} -c {override}"
    else:
        # OpenCode: a config file named by OPENCODE_CONFIG, and the project
        # folder as its argument.
        config_path = str(launch_dir / "opencode.json")
        _write_json(
            config_path,
            build_opencode_mcp_payload(endpoint_url, name=server_name),
        )
        env_updates["OPENCODE_CONFIG"] = config_path
        args = [executable_path, working_dir]
        command_preview = (
            f"OPENCODE_CONFIG={config_path} "
            f"{os.path.basename(executable_path)} {working_dir}"
        )
    return args, command_preview, config_path, env_updates


def _find_linux_terminal():
    """Return one Linux terminal command plus its execute arguments.

    Returns
    -------
    tuple of (str, list of str)
        The first installed terminal and its run-a-command flag, or
        ``("", [])`` when none is installed.
    """
    # The first candidate found on the PATH wins.
    for executable, execute_args in _LINUX_TERMINAL_CANDIDATES:
        resolved = QStandardPaths.findExecutable(executable)
        if resolved:
            return resolved, list(execute_args)
    return "", []


def _open_python_launcher_in_terminal(spec):
    """Open the generated Python launcher in an external system terminal.

    Parameters
    ----------
    spec : MCPClientLaunchSpec
        The launch plan.

    Raises
    ------
    RuntimeError
        On Linux, when no supported terminal is installed.
    """
    # Windows: a new console window that stays open after the client exits.
    if os.name == "nt":
        cmd = f'start cmd.exe /K "{sys.executable}" "{spec.launcher_path}"'
        subprocess.Popen(cmd, cwd=spec.working_dir, shell=True)
        return

    # Linux: the first installed terminal from the candidate list.
    if sys.platform.startswith("linux"):
        terminal_path, execute_args = _find_linux_terminal()
        if not terminal_path:
            raise RuntimeError(
                "No supported external terminal was found. Install "
                "gnome-terminal, xterm, or another compatible terminal."
            )
        subprocess.Popen(
            [terminal_path, *execute_args, sys.executable, spec.launcher_path],
            cwd=spec.working_dir,
        )
        return

    # Other platforms (macOS): Spyder's own terminal helper.
    run_python_script_in_terminal(
        spec.launcher_path,
        spec.working_dir,
        args="",
        interact=False,
        debug=False,
        python_args="",
        executable=sys.executable,
    )


def launch_mcp_client_in_terminal(
    client_id,
    endpoint_url,
    *,
    working_dir=None,
    server_name=DEFAULT_MCP_SERVER_NAME,
):
    """Prepare and launch one MCP-aware external CLI in a new terminal.

    Parameters
    ----------
    client_id : str
        One of ``SUPPORTED_MCP_CLIENTS``.
    endpoint_url : str
        The embedded MCP server's URL.
    working_dir : str or None
        The folder the client starts in.
    server_name : str
        The name the client registers the server under.

    Returns
    -------
    MCPClientLaunchSpec
        The plan that was launched.
    """
    # Write the config and launcher, then open them in a terminal.
    spec = prepare_mcp_client_launch(
        client_id,
        endpoint_url,
        working_dir=working_dir,
        server_name=server_name,
    )
    _open_python_launcher_in_terminal(spec)
    return spec
