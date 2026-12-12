"""Spyder MCP transport helpers.

Expose settings helpers eagerly, but keep the Qt-dependent bridge, server, and
launch helpers lazy so settings-only imports do not require a Qt environment.
"""

from importlib import import_module

# The settings helpers are plain Python with no Qt import, so they are
# re-exported eagerly: the preferences page and tests can use them anywhere.
from spyder_ai_assistant.mcp.settings import (
    DEFAULT_MCP_HOST,
    DEFAULT_MCP_PATH,
    DEFAULT_MCP_PORT,
    DEFAULT_MCP_SERVER_NAME,
    build_client_setup_snippets,
    build_claude_mcp_config,
    build_codex_mcp_override,
    build_mcp_endpoint_url,
    build_opencode_mcp_config,
    normalize_mcp_host,
    normalize_mcp_port,
)

# Public names of the package. The Qt-dependent ones listed here are resolved
# on first access by the module-level ``__getattr__`` below.
__all__ = [
    "DEFAULT_MCP_HOST",
    "DEFAULT_MCP_PATH",
    "DEFAULT_MCP_PORT",
    "DEFAULT_MCP_SERVER_NAME",
    "MCP_CLIENT_CLAUDE",
    "MCP_CLIENT_CODEX",
    "MCP_CLIENT_OPENCODE",
    "SUPPORTED_MCP_CLIENTS",
    "SpyderMCPBridge",
    "SpyderMCPServer",
    "build_client_setup_snippets",
    "build_claude_mcp_config",
    "build_codex_mcp_override",
    "build_mcp_endpoint_url",
    "build_opencode_mcp_config",
    "get_mcp_client_label",
    "launch_mcp_client_in_terminal",
    "normalize_mcp_host",
    "normalize_mcp_port",
]


def __getattr__(name):
    """Resolve Qt-dependent MCP helpers lazily.

    Python calls this module-level hook only when ``name`` is not already
    defined in the package, so the bridge, server and launch modules (which
    import Qt) load only when one of their names is first asked for.

    Parameters
    ----------
    name : str
        The attribute requested from the package.

    Returns
    -------
    object
        The class, constant or function exported under ``name``.

    Raises
    ------
    AttributeError
        When ``name`` is none of the lazily exported names.
    """
    # The bridge and server classes live in the two Qt-backed modules.
    if name in {"SpyderMCPBridge", "SpyderMCPServer"}:
        bridge = import_module("spyder_ai_assistant.mcp.bridge")
        server = import_module("spyder_ai_assistant.mcp.server")

        mapping = {
            "SpyderMCPBridge": bridge.SpyderMCPBridge,
            "SpyderMCPServer": server.SpyderMCPServer,
        }
        return mapping[name]

    # The client constants and the terminal launcher live in the launch
    # module, which imports Qt and Spyder to find paths and open a terminal.
    if name in {
        "MCP_CLIENT_CLAUDE",
        "MCP_CLIENT_CODEX",
        "MCP_CLIENT_OPENCODE",
        "SUPPORTED_MCP_CLIENTS",
        "get_mcp_client_label",
        "launch_mcp_client_in_terminal",
    }:
        launch = import_module("spyder_ai_assistant.mcp.launch")

        mapping = {
            "MCP_CLIENT_CLAUDE": launch.MCP_CLIENT_CLAUDE,
            "MCP_CLIENT_CODEX": launch.MCP_CLIENT_CODEX,
            "MCP_CLIENT_OPENCODE": launch.MCP_CLIENT_OPENCODE,
            "SUPPORTED_MCP_CLIENTS": launch.SUPPORTED_MCP_CLIENTS,
            "get_mcp_client_label": launch.get_mcp_client_label,
            "launch_mcp_client_in_terminal": launch.launch_mcp_client_in_terminal,
        }
        return mapping[name]

    # Any other name is a genuine missing attribute; fail like a normal module.
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
