"""Shared MCP settings and client setup helpers.

The embedded MCP (Model Context Protocol) server listens on a local HTTP
endpoint. This module owns its default address, cleans user-entered host and
port values, and builds the setup commands and config snippets that the
supported coding clients (Claude Code, Codex, OpenCode) need to connect to it.
It imports no Qt, so preferences and tests can use it anywhere.
"""

from __future__ import annotations

import json

# Defaults: listen on the loopback interface only, so the server is never
# reachable from other machines, on a fixed port and the standard MCP path.
DEFAULT_MCP_HOST = "127.0.0.1"
DEFAULT_MCP_PORT = 8769
DEFAULT_MCP_PATH = "/mcp"
DEFAULT_MCP_SERVER_NAME = "spyder"
# JSON schema URL that OpenCode expects at the top of its config files.
OPENCODE_CONFIG_SCHEMA_URL = "https://opencode.ai/config.json"


def normalize_mcp_host(host):
    """Return one normalized listen host for the embedded MCP server.

    Parameters
    ----------
    host : str or None
        The host the user typed in the preferences.

    Returns
    -------
    str
        The stripped host, or the loopback default when it is empty.
    """
    # Blank or missing values fall back to the safe loopback default.
    normalized = str(host or "").strip()
    return normalized or DEFAULT_MCP_HOST


def normalize_mcp_port(port):
    """Return one safe listen port for the embedded MCP server.

    Parameters
    ----------
    port : int, str or None
        The port the user typed in the preferences.

    Returns
    -------
    int
        The port as an integer when it is a valid TCP port (1-65535),
        otherwise the default port.
    """
    # A value that is not a number cannot be a port: use the default.
    try:
        normalized = int(port)
    except (TypeError, ValueError):
        return DEFAULT_MCP_PORT

    # Keep the number only when it lies in the valid TCP port range.
    if 1 <= normalized <= 65535:
        return normalized
    return DEFAULT_MCP_PORT


def build_mcp_endpoint_url(host=None, port=None, path=DEFAULT_MCP_PATH):
    """Return the HTTP endpoint URL for the embedded MCP server.

    Parameters
    ----------
    host : str or None
        Listen host; normalized with :func:`normalize_mcp_host`.
    port : int, str or None
        Listen port; normalized with :func:`normalize_mcp_port`.
    path : str
        URL path of the MCP endpoint.

    Returns
    -------
    str
        The full ``http://host:port/path`` URL.
    """
    # Force exactly one leading slash on the path so the URL is well formed.
    normalized_path = "/" + str(path or DEFAULT_MCP_PATH).lstrip("/")
    return (
        f"http://{normalize_mcp_host(host)}:"
        f"{normalize_mcp_port(port)}{normalized_path}"
    )


def build_claude_mcp_add_command(url, name=DEFAULT_MCP_SERVER_NAME):
    """Return the Claude Code command for adding the Spyder MCP server.

    Parameters
    ----------
    url : str
        The MCP endpoint URL.
    name : str
        The server name the client registers.

    Returns
    -------
    str
        A shell command the user can paste into a terminal.
    """
    return f"claude mcp add --transport http {name} {url}"


def build_claude_mcp_config(url, name=DEFAULT_MCP_SERVER_NAME):
    """Return a Claude-compatible MCP config payload.

    Parameters
    ----------
    url : str
        The MCP endpoint URL.
    name : str
        The server name the client registers.

    Returns
    -------
    dict
        An ``mcpServers`` mapping in the format Claude Code reads.
    """
    # Empty names fall back to the default so the mapping key is never blank.
    return {
        "mcpServers": {
            str(name or DEFAULT_MCP_SERVER_NAME): {
                "type": "http",
                "url": str(url or ""),
            },
        },
    }


def build_codex_mcp_add_command(url, name=DEFAULT_MCP_SERVER_NAME):
    """Return the Codex CLI command for adding the Spyder MCP server.

    Parameters
    ----------
    url : str
        The MCP endpoint URL.
    name : str
        The server name the client registers.

    Returns
    -------
    str
        A shell command the user can paste into a terminal.
    """
    return f"codex mcp add {name} --url {url}"


def build_codex_mcp_override(url, name=DEFAULT_MCP_SERVER_NAME):
    """Return one inline Codex config override for the Spyder MCP server.

    Codex accepts ``-c key=value`` overrides in TOML syntax, so the URL is
    written as a quoted TOML string.

    Parameters
    ----------
    url : str
        The MCP endpoint URL.
    name : str
        The server name used as the TOML table key.

    Returns
    -------
    str
        The ``mcp_servers.<name>.url="<url>"`` override.
    """
    # Drop quotes from the key and escape backslashes and quotes in the
    # value, so neither can break out of the TOML string.
    encoded_name = str(name or DEFAULT_MCP_SERVER_NAME).replace('"', "")
    encoded_url = str(url or "").replace("\\", "\\\\").replace('"', '\\"')
    return f'mcp_servers.{encoded_name}.url="{encoded_url}"'


def build_opencode_mcp_payload(url, name=DEFAULT_MCP_SERVER_NAME):
    """Return an OpenCode MCP payload for the Spyder MCP server.

    Parameters
    ----------
    url : str
        The MCP endpoint URL.
    name : str
        The server name used as the key under ``mcp``.

    Returns
    -------
    dict
        An OpenCode config with one enabled remote MCP server.
    """
    # OpenCode calls an HTTP server a "remote" MCP server.
    return {
        "$schema": OPENCODE_CONFIG_SCHEMA_URL,
        "mcp": {
            str(name or DEFAULT_MCP_SERVER_NAME): {
                "type": "remote",
                "url": str(url or ""),
                "enabled": True,
            },
        },
    }


def build_opencode_mcp_config(url, name=DEFAULT_MCP_SERVER_NAME):
    """Return an OpenCode config snippet for the Spyder MCP server.

    Parameters
    ----------
    url : str
        The MCP endpoint URL.
    name : str
        The server name used as the key under ``mcp``.

    Returns
    -------
    str
        The payload of :func:`build_opencode_mcp_payload` as indented JSON.
    """
    payload = build_opencode_mcp_payload(url, name=name)
    return json.dumps(payload, indent=2)


def build_client_setup_snippets(host=None, port=None, name=DEFAULT_MCP_SERVER_NAME):
    """Return the endpoint URL plus copy-ready client setup snippets.

    Parameters
    ----------
    host : str or None
        Listen host of the embedded server.
    port : int, str or None
        Listen port of the embedded server.
    name : str
        The server name every client registers.

    Returns
    -------
    dict
        ``name``, ``url`` and one setup snippet per supported client.
    """
    # Build the URL once so every snippet points at the same endpoint.
    url = build_mcp_endpoint_url(host=host, port=port)
    return {
        "name": str(name or DEFAULT_MCP_SERVER_NAME),
        "url": url,
        "claude_command": build_claude_mcp_add_command(url, name=name),
        "codex_command": build_codex_mcp_add_command(url, name=name),
        "opencode_config": build_opencode_mcp_config(url, name=name),
    }
