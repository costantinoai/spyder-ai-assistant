"""Shared assistant settings defaults and normalization helpers.

Every option of the assistant has one default here, one range when it is a
number, and one normalization rule. ``AssistantSettings`` is the immutable,
normalized snapshot the plugin, the chat pane, the completion provider and the
MCP server all read, so a value typed in the preferences or found in an old
config file is cleaned in one place.
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass

from spyder_ai_assistant.mcp.settings import (
    DEFAULT_MCP_HOST,
    DEFAULT_MCP_PORT,
    normalize_mcp_host,
    normalize_mcp_port,
)
from spyder_ai_assistant.utils.coerce import bounded_int
from spyder_ai_assistant.utils.constants import DEFAULT_OLLAMA_HOST
from spyder_ai_assistant.utils.chat_inference import (
    DEFAULT_CHAT_MAX_TOKENS,
    MAX_CHAT_MAX_TOKENS,
    MAX_CHAT_TEMPERATURE,
    MIN_CHAT_MAX_TOKENS,
    MIN_CHAT_TEMPERATURE,
    normalize_chat_max_tokens,
    decode_chat_temperature_conf,
)
from spyder_ai_assistant.utils.provider_profiles import (
    PROVIDER_KIND_OLLAMA,
    normalize_provider_profiles,
    serialize_provider_profiles,
)
from spyder_ai_assistant.utils.skill_library import DEFAULT_MAX_SKILL_BODY_CHARS

# DEFAULT_OLLAMA_HOST is imported above from utils.constants and re-exported
# here, so the callers that already import settings keep working.
# Default models and inline completion behaviour.
DEFAULT_CHAT_MODEL = "qwen3-coder-next"
DEFAULT_COMPLETION_MODEL = "qwen3-coder-next"
DEFAULT_COMPLETION_TEMPERATURE = 0.15
DEFAULT_COMPLETION_MAX_TOKENS = 256
DEFAULT_COMPLETIONS_ENABLED = True
DEFAULT_DEBOUNCE_MS = 300
DEFAULT_COMPLETION_SHORTCUT = "Ctrl+Shift+Space"
# The inline prompt in the editor. Ctrl+I, the VS Code key, is Spyder's
# "inspect current object"; Ctrl+K is free in Spyder 6.1.
DEFAULT_INLINE_PROMPT_SHORTCUT = "Ctrl+K"
# Sends the editor selection to the chat as an @ mention. Ctrl+L is Spyder's
# "go to line" and Ctrl+Shift+L its "switch to history log"; Ctrl+Alt+L locks
# the screen on KDE. Ctrl+Shift+M ("mention") is free in Spyder 6.1 and on
# GNOME and KDE by default.
DEFAULT_SEND_SELECTION_SHORTCUT = "Ctrl+Shift+M"
DEFAULT_COMPLETION_ACCEPT_WORD_SHORTCUT = "Alt+Right"
DEFAULT_COMPLETION_ACCEPT_LINE_SHORTCUT = "Alt+Shift+Right"

# How inline AI suggestions share the editor with Spyder's own completion
# popup (pylsp, fallback, snippets). Only *automatic* popups (the ones Spyder
# opens by itself after "." or a few characters) are affected; an explicit
# Ctrl+Space popup always wins, whatever the policy.
NATIVE_POPUP_POLICY_AI_FIRST = "ai_first"
NATIVE_POPUP_POLICY_AI_REPLACES = "ai_replaces"
NATIVE_POPUP_POLICY_NATIVE_FIRST = "native_first"
NATIVE_POPUP_POLICIES = (
    NATIVE_POPUP_POLICY_AI_FIRST,
    NATIVE_POPUP_POLICY_AI_REPLACES,
    NATIVE_POPUP_POLICY_NATIVE_FIRST,
)
NATIVE_POPUP_POLICY_LABELS = {
    NATIVE_POPUP_POLICY_AI_FIRST: "AI suggestions only (Spyder popup on Ctrl+Space)",
    NATIVE_POPUP_POLICY_AI_REPLACES: "Show Spyder popup, replace it when the AI answers",
    NATIVE_POPUP_POLICY_NATIVE_FIRST: "Spyder popup first (AI waits until it closes)",
}
NATIVE_POPUP_POLICY_DESCRIPTIONS = {
    NATIVE_POPUP_POLICY_AI_FIRST: (
        "While AI completions are on and the model is available, Spyder's "
        "automatic completion popup stays hidden and ghost text is the only "
        "automatic suggestion. Press Ctrl+Space for the Spyder popup."
    ),
    NATIVE_POPUP_POLICY_AI_REPLACES: (
        "Spyder's automatic popup opens as usual while the AI is thinking; "
        "the ghost suggestion closes it when it arrives."
    ),
    NATIVE_POPUP_POLICY_NATIVE_FIRST: (
        "Spyder's automatic popup keeps priority: an AI suggestion arriving "
        "while it is open is dropped, and a visible ghost only blocks new "
        "automatic popups."
    ),
}
DEFAULT_NATIVE_POPUP_POLICY = NATIVE_POPUP_POLICY_AI_FIRST
# How long a thinking model reasons before it answers a chat. The reasoning
# counts toward "Max tokens", so at a model's own (often highest) level it can
# leave no room for the answer; low is therefore the default. The first three
# are Ollama's levels; "default" sends none and leaves the choice to the model.
THINKING_MODEL_DEFAULT = "default"
THINKING_LEVELS = ("low", "medium", "high", THINKING_MODEL_DEFAULT)
THINKING_LEVEL_LABELS = {
    "low": "Low (fastest answers)",
    "medium": "Medium",
    "high": "High",
    THINKING_MODEL_DEFAULT: "Model's own default",
}
DEFAULT_THINKING_LEVEL = "low"
# Default system prompt and the prompt templates of the editor actions;
# ``{filename}`` and ``{code}`` are filled in when an action runs.
DEFAULT_CHAT_SYSTEM_PROMPT = (
    "You are a helpful AI coding assistant working inside "
    "the Spyder IDE. Be concise and provide code examples "
    "when relevant."
)
DEFAULT_PROMPT_EXPLAIN = "Explain this code from {filename}:\n\n```\n{code}\n```"
DEFAULT_PROMPT_FIX = (
    "Find and fix bugs in this code from {filename}:\n\n```\n{code}\n```"
)
DEFAULT_PROMPT_DOCSTRING = (
    "Add a docstring to this code from {filename}:\n\n```\n{code}\n```"
)
DEFAULT_PROMPT_ASK = "Regarding this code from {filename}:\n\n```\n{code}\n```\n\n"
DEFAULT_CHAT_FONT_FAMILY = "sans-serif"
# Points, not pixels: Qt scales this by the screen DPI. Message bubbles carry
# their own padding, which leaves the text less room, so the size is larger
# than a plain document would need.
DEFAULT_CHAT_FONT_SIZE = 12
DEFAULT_CHAT_LINE_HEIGHT = 1.5
DEFAULT_CODE_FONT_FAMILY = "Courier New"
# Points. One below the chat font: monospace glyphs are wider and read larger
# than the prose around them, while a much smaller size makes inline code and
# code blocks look like footnotes.
DEFAULT_CODE_FONT_SIZE = 11
# Code highlighting styles, bubble geometry in pixels, and the colour theme.
DEFAULT_PYGMENTS_STYLE_DARK = "monokai"
DEFAULT_PYGMENTS_STYLE_LIGHT = "default"
DEFAULT_BUBBLE_PADDING = 12
DEFAULT_BUBBLE_BORDER_RADIUS = 8
DEFAULT_BUBBLE_SPACING = 4
DEFAULT_THEME_PRESET = "default"
DEFAULT_THEME_COLOR_OVERRIDES = "{}"
# Completion delays in milliseconds, and the provider profile defaults.
DEFAULT_IDLE_COMPLETION_DELAY_MS = 1000
DEFAULT_POST_ACCEPT_COMPLETION_DELAY_MS = 75
DEFAULT_PROVIDER_PROFILES = "[]"
DEFAULT_OPENAI_COMPATIBLE_BASE_URL = ""
DEFAULT_OPENAI_COMPATIBLE_API_KEY = ""

# Skills. The body cap is not duplicated here: skill_library owns it, having
# set it by measuring the skills actually installed on a developer machine.
DEFAULT_SKILLS_ENABLED = True
# Extra skill directories, one per line. Empty by default because the
# provider directories (Claude, Codex, OpenCode) are already scanned.
DEFAULT_SKILL_EXTRA_DIRS = ""
DEFAULT_SKILL_MAX_BODY_CHARS = DEFAULT_MAX_SKILL_BODY_CHARS
# A skill may ship scripts. Running one always needs explicit confirmation,
# so the switch controls whether the model may ask at all.
DEFAULT_SKILL_SCRIPTS_ENABLED = True
# The chat model may propose edits to project files. Every edit waits for the
# person's review, so this switch controls whether the model may ask at all
# (on by default).
DEFAULT_PROJECT_EDITS_ENABLED = True
DEFAULT_SKILL_SCRIPT_TIMEOUT_S = 30
DEFAULT_SKILL_SCRIPT_MAX_BYTES = 65_536


# Every option and its default, as stored in Spyder's config.
ASSISTANT_CONF_DEFAULTS = {
    "ollama_host": DEFAULT_OLLAMA_HOST,
    "chat_provider": PROVIDER_KIND_OLLAMA,
    "chat_provider_profile_id": "",
    "chat_model": DEFAULT_CHAT_MODEL,
    "provider_profiles": DEFAULT_PROVIDER_PROFILES,
    "openai_compatible_base_url": DEFAULT_OPENAI_COMPATIBLE_BASE_URL,
    "openai_compatible_api_key": DEFAULT_OPENAI_COMPATIBLE_API_KEY,
    "completion_model": DEFAULT_COMPLETION_MODEL,
    "mcp_enabled": True,
    "project_tools_enabled": True,
    # Local OpenAI-compatible servers (llama.cpp, LM Studio, vLLM, ...) found
    # on refresh, plus URLs the person adds, one per line.
    "discover_local_servers": True,
    # Claude Code and Codex in the model list, answer-only, when installed.
    "cli_agents_enabled": True,
    "discovery_extra_urls": "",
    "project_edits_enabled": DEFAULT_PROJECT_EDITS_ENABLED,
    "mcp_host": DEFAULT_MCP_HOST,
    "mcp_port": DEFAULT_MCP_PORT,
    # Stored as "temperature x10" for the current preferences UI.
    "chat_temperature": 5,
    "completion_temperature": DEFAULT_COMPLETION_TEMPERATURE,
    "max_tokens": DEFAULT_CHAT_MAX_TOKENS,
    "chat_thinking": DEFAULT_THINKING_LEVEL,
    "completion_max_tokens": DEFAULT_COMPLETION_MAX_TOKENS,
    "completions_enabled": DEFAULT_COMPLETIONS_ENABLED,
    # Suggestions only when asked for. Deliberately not in
    # GHOST_TEXT_OPTION_KEYS: that tuple's handler routes anything it does
    # not recognise into update_timing(), which expects milliseconds.
    "completion_manual_only": False,
    "completion_shortcut": DEFAULT_COMPLETION_SHORTCUT,
    "inline_prompt_shortcut": DEFAULT_INLINE_PROMPT_SHORTCUT,
    "send_selection_shortcut": DEFAULT_SEND_SELECTION_SHORTCUT,
    "completion_accept_word_shortcut": DEFAULT_COMPLETION_ACCEPT_WORD_SHORTCUT,
    "completion_accept_line_shortcut": DEFAULT_COMPLETION_ACCEPT_LINE_SHORTCUT,
    "chat_system_prompt": DEFAULT_CHAT_SYSTEM_PROMPT,
    "prompt_explain": DEFAULT_PROMPT_EXPLAIN,
    "prompt_fix": DEFAULT_PROMPT_FIX,
    "prompt_docstring": DEFAULT_PROMPT_DOCSTRING,
    "prompt_ask": DEFAULT_PROMPT_ASK,
    "chat_font_family": DEFAULT_CHAT_FONT_FAMILY,
    "chat_font_size": DEFAULT_CHAT_FONT_SIZE,
    "chat_line_height": DEFAULT_CHAT_LINE_HEIGHT,
    "code_font_family": DEFAULT_CODE_FONT_FAMILY,
    "code_font_size": DEFAULT_CODE_FONT_SIZE,
    "pygments_style_dark": DEFAULT_PYGMENTS_STYLE_DARK,
    "pygments_style_light": DEFAULT_PYGMENTS_STYLE_LIGHT,
    "bubble_padding": DEFAULT_BUBBLE_PADDING,
    "bubble_border_radius": DEFAULT_BUBBLE_BORDER_RADIUS,
    "bubble_spacing": DEFAULT_BUBBLE_SPACING,
    "theme_preset": DEFAULT_THEME_PRESET,
    "theme_color_overrides": DEFAULT_THEME_COLOR_OVERRIDES,
    "debounce_ms": DEFAULT_DEBOUNCE_MS,
    "idle_completion_delay_ms": DEFAULT_IDLE_COMPLETION_DELAY_MS,
    "post_accept_completion_delay_ms": DEFAULT_POST_ACCEPT_COMPLETION_DELAY_MS,
    "native_popup_policy": DEFAULT_NATIVE_POPUP_POLICY,
    "skills_enabled": DEFAULT_SKILLS_ENABLED,
    "skill_extra_dirs": DEFAULT_SKILL_EXTRA_DIRS,
    "skill_max_body_chars": DEFAULT_SKILL_MAX_BODY_CHARS,
    "skill_scripts_enabled": DEFAULT_SKILL_SCRIPTS_ENABLED,
    "skill_script_timeout_s": DEFAULT_SKILL_SCRIPT_TIMEOUT_S,
    "skill_script_max_bytes": DEFAULT_SKILL_SCRIPT_MAX_BYTES,
}

# Numeric bounds for the options the settings dialog edits with spin boxes.
# One owner for the clamps applied in ``from_mapping`` and the ranges the
# dialog gives its widgets, so the two cannot disagree. Values are
# ``(minimum, maximum)``.
ASSISTANT_OPTION_RANGES = {
    "chat_temperature": (MIN_CHAT_TEMPERATURE, MAX_CHAT_TEMPERATURE),
    "max_tokens": (MIN_CHAT_MAX_TOKENS, MAX_CHAT_MAX_TOKENS),
    "completion_temperature": (0.0, 2.0),
    "completion_max_tokens": (16, 4096),
    "debounce_ms": (0, 5000),
    "chat_font_size": (6, 24),
    "chat_line_height": (1.0, 3.0),
    "code_font_size": (6, 24),
    "bubble_padding": (4, 32),
    "bubble_border_radius": (0, 24),
    "bubble_spacing": (0, 16),
    "idle_completion_delay_ms": (100, 5000),
    "post_accept_completion_delay_ms": (0, 1000),
    # Enforced by ``normalize_mcp_port``; repeated here for the dialog widget.
    "mcp_port": (1, 65535),
    # A skill body under ~1000 characters would truncate almost every real
    # skill; the ceiling is a whole small-model context and is there to stop a
    # typo, not to be used.
    "skill_max_body_chars": (1_000, 200_000),
    "skill_script_timeout_s": (1, 300),
    "skill_script_max_bytes": (1_024, 1_048_576),
}

# Options every editor's ghost text manager reads directly (the plugin pushes
# changes to all managers; see ``on_ghost_option_changed``).
GHOST_TEXT_OPTION_KEYS = (
    "idle_completion_delay_ms",
    "post_accept_completion_delay_ms",
    "native_popup_policy",
)

# The options the completion provider reads, with their defaults, in the
# list-of-pairs form Spyder's completion provider API expects.
COMPLETION_PROVIDER_CONF_DEFAULTS = [
    ("ollama_host", ASSISTANT_CONF_DEFAULTS["ollama_host"]),
    ("chat_provider", ASSISTANT_CONF_DEFAULTS["chat_provider"]),
    ("chat_model", ASSISTANT_CONF_DEFAULTS["chat_model"]),
    ("chat_provider_profile_id", ASSISTANT_CONF_DEFAULTS["chat_provider_profile_id"]),
    ("provider_profiles", ASSISTANT_CONF_DEFAULTS["provider_profiles"]),
    (
        "openai_compatible_base_url",
        ASSISTANT_CONF_DEFAULTS["openai_compatible_base_url"],
    ),
    (
        "openai_compatible_api_key",
        ASSISTANT_CONF_DEFAULTS["openai_compatible_api_key"],
    ),
    ("completion_model", ASSISTANT_CONF_DEFAULTS["completion_model"]),
    (
        "completion_temperature",
        ASSISTANT_CONF_DEFAULTS["completion_temperature"],
    ),
    (
        "completion_max_tokens",
        ASSISTANT_CONF_DEFAULTS["completion_max_tokens"],
    ),
    ("completions_enabled", ASSISTANT_CONF_DEFAULTS["completions_enabled"]),
    (
        "completion_manual_only",
        ASSISTANT_CONF_DEFAULTS["completion_manual_only"],
    ),
    ("project_tools_enabled", ASSISTANT_CONF_DEFAULTS["project_tools_enabled"]),
    ("debounce_ms", ASSISTANT_CONF_DEFAULTS["debounce_ms"]),
]
COMPLETION_PROVIDER_OPTION_KEYS = tuple(
    key for key, _default in COMPLETION_PROVIDER_CONF_DEFAULTS
)

# Options that change how the chat transcript looks.
ASSISTANT_APPEARANCE_KEYS = (
    "chat_font_family",
    "chat_font_size",
    "chat_line_height",
    "code_font_family",
    "code_font_size",
    "pygments_style_dark",
    "pygments_style_light",
    "bubble_padding",
    "bubble_border_radius",
    "bubble_spacing",
    "theme_preset",
    "theme_color_overrides",
)


def _normalize_string(value, default="", *, default_on_blank=False):
    """Return one normalized string setting.

    Parameters
    ----------
    value : object
        The raw value.
    default : str
        Used when ``value`` is None (or blank, see below).
    default_on_blank : bool
        Also use ``default`` when ``value`` is only whitespace.

    Returns
    -------
    str
        The value as a string, not stripped.
    """
    if value is None:
        return str(default or "")
    normalized = str(value)
    if default_on_blank and not normalized.strip():
        return str(default or "")
    return normalized


def _normalize_choice(value, choices, default):
    """Return ``value`` when it is one of ``choices``, else ``default``.

    Parameters
    ----------
    value : object
        The raw value; compared stripped and lower-cased.
    choices : tuple of str
        The allowed values.
    default : str
        Used for anything else.

    Returns
    -------
    str
        One of ``choices`` or ``default``.
    """
    normalized = str(value or "").strip().lower()
    return normalized if normalized in choices else default


def _normalize_bool(value, default=False):
    """Return one normalized boolean setting.

    Parameters
    ----------
    value : object
        The raw value; None means "not set".
    default : bool
        Used when ``value`` is None.

    Returns
    -------
    bool
        The value's truth.
    """
    if value is None:
        return bool(default)
    return bool(value)


def _normalize_float(value, default, minimum=None, maximum=None, precision=2):
    """Return one normalized floating-point setting.

    Parameters
    ----------
    value : object
        The raw value.
    default : float
        Used when ``value`` is not a number.
    minimum, maximum : float or None
        Optional clamp bounds.
    precision : int
        Decimal places kept.

    Returns
    -------
    float
        The clamped, rounded value.
    """
    # Parse, clamp to the bounds that are given, then round.
    try:
        normalized = float(value)
    except (TypeError, ValueError):
        normalized = float(default)

    if minimum is not None:
        normalized = max(float(minimum), normalized)
    if maximum is not None:
        normalized = min(float(maximum), normalized)
    return round(normalized, int(precision))


def _normalize_chat_temperature_conf(value):
    """Return the canonical stored config representation for chat temperature.

    Parameters
    ----------
    value : object
        The stored value: the temperature times ten, or an older plain float.

    Returns
    -------
    int
        The temperature times ten, as the preferences store it.
    """
    return int(round(decode_chat_temperature_conf(value) * 10))


def _normalize_provider_profiles_value(raw_profiles):
    """Return one safe config-stored provider profile payload.

    Parameters
    ----------
    raw_profiles : str or list
        Profiles as stored JSON text, or as a list of mappings.

    Returns
    -------
    str
        JSON text of a profile list; the empty list when invalid.
    """
    # Stored JSON text is kept as is when it parses to a list.
    if isinstance(raw_profiles, str):
        try:
            loaded = json.loads(raw_profiles or DEFAULT_PROVIDER_PROFILES)
        except Exception:
            return DEFAULT_PROVIDER_PROFILES
        if not isinstance(loaded, list):
            return DEFAULT_PROVIDER_PROFILES
        return raw_profiles or DEFAULT_PROVIDER_PROFILES

    # A list is cleaned profile by profile and serialized.
    normalized = normalize_provider_profiles(
        raw_profiles,
        legacy_base_url="",
        legacy_api_key="",
    )
    if not normalized:
        return DEFAULT_PROVIDER_PROFILES
    return serialize_provider_profiles(normalized)


def parse_skill_extra_dirs(value):
    """Return the extra skill directories as a tuple of paths.

    Stored as one directory per line, which is what a multi-line text box in
    the settings dialog produces and what a user can paste into. Blank lines
    are dropped rather than becoming the current working directory, and ``~``
    is expanded here so no caller has to remember to.

    Parameters
    ----------
    value : str or None
        The stored multi-line text.

    Returns
    -------
    tuple of str
        One expanded path per non-blank line.
    """
    lines = str(value or "").replace("\r\n", "\n").split("\n")
    directories = []
    for line in lines:
        cleaned = line.strip()
        if cleaned:
            directories.append(os.path.expanduser(cleaned))
    return tuple(directories)


def _normalize_provider_options(values):
    """Normalize the chat provider, model and server discovery options.

    Hosts, provider and model names fall back to their defaults when blank;
    the profile id and the OpenAI-compatible base URL are stripped.

    Parameters
    ----------
    values : dict
        The raw settings mapping.

    Returns
    -------
    dict
        Keyword arguments for :class:`AssistantSettings`.
    """
    return dict(
        # Host, provider and model names: blank means the default.
        ollama_host=_normalize_string(
            values.get("ollama_host", DEFAULT_OLLAMA_HOST),
            DEFAULT_OLLAMA_HOST,
            default_on_blank=True,
        ),
        chat_provider=_normalize_string(
            values.get("chat_provider", PROVIDER_KIND_OLLAMA),
            PROVIDER_KIND_OLLAMA,
            default_on_blank=True,
        ),
        chat_provider_profile_id=_normalize_string(
            values.get("chat_provider_profile_id", ""),
            "",
        ).strip(),
        chat_model=_normalize_string(
            values.get("chat_model", DEFAULT_CHAT_MODEL),
            DEFAULT_CHAT_MODEL,
            default_on_blank=True,
        ),
        # Provider profiles and the single OpenAI-compatible endpoint.
        provider_profiles=_normalize_provider_profiles_value(
            values.get("provider_profiles", DEFAULT_PROVIDER_PROFILES)
        ),
        openai_compatible_base_url=_normalize_string(
            values.get(
                "openai_compatible_base_url",
                DEFAULT_OPENAI_COMPATIBLE_BASE_URL,
            ),
            DEFAULT_OPENAI_COMPATIBLE_BASE_URL,
        ).strip(),
        openai_compatible_api_key=_normalize_string(
            values.get(
                "openai_compatible_api_key",
                DEFAULT_OPENAI_COMPATIBLE_API_KEY,
            ),
            DEFAULT_OPENAI_COMPATIBLE_API_KEY,
        ),
        completion_model=_normalize_string(
            values.get("completion_model", DEFAULT_COMPLETION_MODEL),
            DEFAULT_COMPLETION_MODEL,
            default_on_blank=True,
        ),
        # Discovery of local servers and command-line agents.
        discover_local_servers=_normalize_bool(
            values.get("discover_local_servers", True), True
        ),
        cli_agents_enabled=_normalize_bool(
            values.get("cli_agents_enabled", True), True
        ),
        discovery_extra_urls=_normalize_string(values.get("discovery_extra_urls", "")),
    )


def _normalize_tool_options(values):
    """Normalize the project, MCP server and skill options.

    Switches become booleans, the MCP address is cleaned by the MCP settings
    helpers, and the skill limits are clamped to ``ASSISTANT_OPTION_RANGES``.

    Parameters
    ----------
    values : dict
        The raw settings mapping.

    Returns
    -------
    dict
        Keyword arguments for :class:`AssistantSettings`.
    """
    return dict(
        # Project file access and proposed edits.
        project_tools_enabled=_normalize_bool(
            values.get("project_tools_enabled", True),
        ),
        project_edits_enabled=_normalize_bool(
            values.get("project_edits_enabled", DEFAULT_PROJECT_EDITS_ENABLED),
            DEFAULT_PROJECT_EDITS_ENABLED,
        ),
        mcp_enabled=_normalize_bool(
            values.get("mcp_enabled", True),
            True,
        ),
        # Skills, their extra folders and the limits of skill scripts.
        skills_enabled=_normalize_bool(
            values.get("skills_enabled", DEFAULT_SKILLS_ENABLED),
            DEFAULT_SKILLS_ENABLED,
        ),
        skill_extra_dirs=_normalize_string(
            values.get("skill_extra_dirs", DEFAULT_SKILL_EXTRA_DIRS),
            DEFAULT_SKILL_EXTRA_DIRS,
        ),
        skill_max_body_chars=bounded_int(
            values.get("skill_max_body_chars", DEFAULT_SKILL_MAX_BODY_CHARS),
            DEFAULT_SKILL_MAX_BODY_CHARS,
            *ASSISTANT_OPTION_RANGES["skill_max_body_chars"],
        ),
        skill_scripts_enabled=_normalize_bool(
            values.get("skill_scripts_enabled", DEFAULT_SKILL_SCRIPTS_ENABLED),
            DEFAULT_SKILL_SCRIPTS_ENABLED,
        ),
        skill_script_timeout_s=bounded_int(
            values.get("skill_script_timeout_s", DEFAULT_SKILL_SCRIPT_TIMEOUT_S),
            DEFAULT_SKILL_SCRIPT_TIMEOUT_S,
            *ASSISTANT_OPTION_RANGES["skill_script_timeout_s"],
        ),
        skill_script_max_bytes=bounded_int(
            values.get("skill_script_max_bytes", DEFAULT_SKILL_SCRIPT_MAX_BYTES),
            DEFAULT_SKILL_SCRIPT_MAX_BYTES,
            *ASSISTANT_OPTION_RANGES["skill_script_max_bytes"],
        ),
        # The embedded MCP server's address.
        mcp_host=normalize_mcp_host(values.get("mcp_host", DEFAULT_MCP_HOST)),
        mcp_port=normalize_mcp_port(values.get("mcp_port", DEFAULT_MCP_PORT)),
    )


def _normalize_generation_options(values):
    """Normalize the chat and completion sampling options.

    Temperatures and token limits are clamped to their ranges.

    Parameters
    ----------
    values : dict
        The raw settings mapping.

    Returns
    -------
    dict
        Keyword arguments for :class:`AssistantSettings`.
    """
    return dict(
        # Sampling temperature and token limits of chat and completion.
        chat_temperature=_normalize_chat_temperature_conf(
            values.get("chat_temperature", 5)
        ),
        completion_temperature=_normalize_float(
            values.get(
                "completion_temperature",
                DEFAULT_COMPLETION_TEMPERATURE,
            ),
            DEFAULT_COMPLETION_TEMPERATURE,
            *ASSISTANT_OPTION_RANGES["completion_temperature"],
        ),
        max_tokens=normalize_chat_max_tokens(
            values.get("max_tokens", DEFAULT_CHAT_MAX_TOKENS)
        ),
        # How long a thinking model reasons before it answers.
        chat_thinking=_normalize_choice(
            values.get("chat_thinking", DEFAULT_THINKING_LEVEL),
            THINKING_LEVELS,
            DEFAULT_THINKING_LEVEL,
        ),
        completion_max_tokens=bounded_int(
            values.get(
                "completion_max_tokens",
                DEFAULT_COMPLETION_MAX_TOKENS,
            ),
            DEFAULT_COMPLETION_MAX_TOKENS,
            *ASSISTANT_OPTION_RANGES["completion_max_tokens"],
        ),
    )


def _normalize_inline_completion_options(values):
    """Normalize the inline completion switches, popup policy and delays.

    Delays are clamped to their ranges; the popup policy must be one of
    ``NATIVE_POPUP_POLICIES``.

    Parameters
    ----------
    values : dict
        The raw settings mapping.

    Returns
    -------
    dict
        Keyword arguments for :class:`AssistantSettings`.
    """
    return dict(
        # How AI suggestions share the editor with Spyder's own popup.
        native_popup_policy=_normalize_choice(
            values.get("native_popup_policy", DEFAULT_NATIVE_POPUP_POLICY),
            NATIVE_POPUP_POLICIES,
            DEFAULT_NATIVE_POPUP_POLICY,
        ),
        # Whether inline completions run, and only on request or not.
        completions_enabled=_normalize_bool(
            values.get("completions_enabled", DEFAULT_COMPLETIONS_ENABLED),
            DEFAULT_COMPLETIONS_ENABLED,
        ),
        completion_manual_only=_normalize_bool(
            values.get("completion_manual_only", False),
            False,
        ),
        # Delays, in milliseconds, before a completion request is sent.
        debounce_ms=bounded_int(
            values.get("debounce_ms", DEFAULT_DEBOUNCE_MS),
            DEFAULT_DEBOUNCE_MS,
            *ASSISTANT_OPTION_RANGES["debounce_ms"],
        ),
        idle_completion_delay_ms=bounded_int(
            values.get(
                "idle_completion_delay_ms",
                DEFAULT_IDLE_COMPLETION_DELAY_MS,
            ),
            DEFAULT_IDLE_COMPLETION_DELAY_MS,
            *ASSISTANT_OPTION_RANGES["idle_completion_delay_ms"],
        ),
        post_accept_completion_delay_ms=bounded_int(
            values.get(
                "post_accept_completion_delay_ms",
                DEFAULT_POST_ACCEPT_COMPLETION_DELAY_MS,
            ),
            DEFAULT_POST_ACCEPT_COMPLETION_DELAY_MS,
            *ASSISTANT_OPTION_RANGES["post_accept_completion_delay_ms"],
        ),
    )


def _normalize_shortcut_options(values):
    """Normalize the keyboard shortcut options.

    Shortcuts are stripped; the inline prompt and send-selection shortcuts
    also fall back to their defaults when blank.

    Parameters
    ----------
    values : dict
        The raw settings mapping.

    Returns
    -------
    dict
        Keyword arguments for :class:`AssistantSettings`.
    """
    return dict(
        completion_shortcut=_normalize_string(
            values.get("completion_shortcut", DEFAULT_COMPLETION_SHORTCUT),
            DEFAULT_COMPLETION_SHORTCUT,
        ).strip(),
        inline_prompt_shortcut=_normalize_string(
            values.get("inline_prompt_shortcut", DEFAULT_INLINE_PROMPT_SHORTCUT),
            DEFAULT_INLINE_PROMPT_SHORTCUT,
            default_on_blank=True,
        ).strip(),
        send_selection_shortcut=_normalize_string(
            values.get("send_selection_shortcut", DEFAULT_SEND_SELECTION_SHORTCUT),
            DEFAULT_SEND_SELECTION_SHORTCUT,
            default_on_blank=True,
        ).strip(),
        completion_accept_word_shortcut=_normalize_string(
            values.get(
                "completion_accept_word_shortcut",
                DEFAULT_COMPLETION_ACCEPT_WORD_SHORTCUT,
            ),
            DEFAULT_COMPLETION_ACCEPT_WORD_SHORTCUT,
        ).strip(),
        completion_accept_line_shortcut=_normalize_string(
            values.get(
                "completion_accept_line_shortcut",
                DEFAULT_COMPLETION_ACCEPT_LINE_SHORTCUT,
            ),
            DEFAULT_COMPLETION_ACCEPT_LINE_SHORTCUT,
        ).strip(),
    )


def _normalize_prompt_options(values):
    """Normalize the system prompt and the editor action prompt templates.

    Kept as written, blank values included: none of them falls back to its
    default when blank.

    Parameters
    ----------
    values : dict
        The raw settings mapping.

    Returns
    -------
    dict
        Keyword arguments for :class:`AssistantSettings`.
    """
    return dict(
        chat_system_prompt=_normalize_string(
            values.get("chat_system_prompt", DEFAULT_CHAT_SYSTEM_PROMPT),
            DEFAULT_CHAT_SYSTEM_PROMPT,
        ),
        prompt_explain=_normalize_string(
            values.get("prompt_explain", DEFAULT_PROMPT_EXPLAIN),
            DEFAULT_PROMPT_EXPLAIN,
        ),
        prompt_fix=_normalize_string(
            values.get("prompt_fix", DEFAULT_PROMPT_FIX),
            DEFAULT_PROMPT_FIX,
        ),
        prompt_docstring=_normalize_string(
            values.get("prompt_docstring", DEFAULT_PROMPT_DOCSTRING),
            DEFAULT_PROMPT_DOCSTRING,
        ),
        prompt_ask=_normalize_string(
            values.get("prompt_ask", DEFAULT_PROMPT_ASK),
            DEFAULT_PROMPT_ASK,
        ),
    )


def _normalize_font_options(values):
    """Normalize the chat and code font options and the code highlight styles.

    Family and style names fall back to their defaults when blank; sizes and
    the line height are clamped to their ranges.

    Parameters
    ----------
    values : dict
        The raw settings mapping.

    Returns
    -------
    dict
        Keyword arguments for :class:`AssistantSettings`.
    """
    return dict(
        # Chat prose font.
        chat_font_family=_normalize_string(
            values.get("chat_font_family", DEFAULT_CHAT_FONT_FAMILY),
            DEFAULT_CHAT_FONT_FAMILY,
            default_on_blank=True,
        ),
        chat_font_size=bounded_int(
            values.get("chat_font_size", DEFAULT_CHAT_FONT_SIZE),
            DEFAULT_CHAT_FONT_SIZE,
            *ASSISTANT_OPTION_RANGES["chat_font_size"],
        ),
        chat_line_height=_normalize_float(
            values.get("chat_line_height", DEFAULT_CHAT_LINE_HEIGHT),
            DEFAULT_CHAT_LINE_HEIGHT,
            *ASSISTANT_OPTION_RANGES["chat_line_height"],
            precision=1,
        ),
        # Code font and the highlight style for dark and light themes.
        code_font_family=_normalize_string(
            values.get("code_font_family", DEFAULT_CODE_FONT_FAMILY),
            DEFAULT_CODE_FONT_FAMILY,
            default_on_blank=True,
        ),
        code_font_size=bounded_int(
            values.get("code_font_size", DEFAULT_CODE_FONT_SIZE),
            DEFAULT_CODE_FONT_SIZE,
            *ASSISTANT_OPTION_RANGES["code_font_size"],
        ),
        pygments_style_dark=_normalize_string(
            values.get("pygments_style_dark", DEFAULT_PYGMENTS_STYLE_DARK),
            DEFAULT_PYGMENTS_STYLE_DARK,
            default_on_blank=True,
        ),
        pygments_style_light=_normalize_string(
            values.get("pygments_style_light", DEFAULT_PYGMENTS_STYLE_LIGHT),
            DEFAULT_PYGMENTS_STYLE_LIGHT,
            default_on_blank=True,
        ),
    )


def _normalize_bubble_theme_options(values):
    """Normalize the message bubble geometry and the colour theme options.

    Bubble sizes are clamped to their ranges; the theme preset and the colour
    overrides fall back to their defaults when blank.

    Parameters
    ----------
    values : dict
        The raw settings mapping.

    Returns
    -------
    dict
        Keyword arguments for :class:`AssistantSettings`.
    """
    return dict(
        # Bubble geometry in pixels.
        bubble_padding=bounded_int(
            values.get("bubble_padding", DEFAULT_BUBBLE_PADDING),
            DEFAULT_BUBBLE_PADDING,
            *ASSISTANT_OPTION_RANGES["bubble_padding"],
        ),
        bubble_border_radius=bounded_int(
            values.get("bubble_border_radius", DEFAULT_BUBBLE_BORDER_RADIUS),
            DEFAULT_BUBBLE_BORDER_RADIUS,
            *ASSISTANT_OPTION_RANGES["bubble_border_radius"],
        ),
        bubble_spacing=bounded_int(
            values.get("bubble_spacing", DEFAULT_BUBBLE_SPACING),
            DEFAULT_BUBBLE_SPACING,
            *ASSISTANT_OPTION_RANGES["bubble_spacing"],
        ),
        # Colour theme preset and the person's colour overrides (JSON).
        theme_preset=_normalize_string(
            values.get("theme_preset", DEFAULT_THEME_PRESET),
            DEFAULT_THEME_PRESET,
            default_on_blank=True,
        ),
        theme_color_overrides=_normalize_string(
            values.get("theme_color_overrides", DEFAULT_THEME_COLOR_OVERRIDES),
            DEFAULT_THEME_COLOR_OVERRIDES,
            default_on_blank=True,
        ),
    )


@dataclass(frozen=True, slots=True)
class AssistantSettings:
    """Canonical normalized assistant settings snapshot.

    Frozen, so one snapshot can be shared between threads and components
    without copies; build a new one with :meth:`from_mapping`.
    """

    ollama_host: str = DEFAULT_OLLAMA_HOST
    chat_provider: str = PROVIDER_KIND_OLLAMA
    chat_provider_profile_id: str = ""
    chat_model: str = DEFAULT_CHAT_MODEL
    provider_profiles: str = DEFAULT_PROVIDER_PROFILES
    openai_compatible_base_url: str = DEFAULT_OPENAI_COMPATIBLE_BASE_URL
    openai_compatible_api_key: str = DEFAULT_OPENAI_COMPATIBLE_API_KEY
    completion_model: str = DEFAULT_COMPLETION_MODEL
    mcp_enabled: bool = True
    project_tools_enabled: bool = True
    discover_local_servers: bool = True
    cli_agents_enabled: bool = True
    discovery_extra_urls: str = ""
    project_edits_enabled: bool = DEFAULT_PROJECT_EDITS_ENABLED
    mcp_host: str = DEFAULT_MCP_HOST
    mcp_port: int = DEFAULT_MCP_PORT
    chat_temperature: int = 5
    completion_temperature: float = DEFAULT_COMPLETION_TEMPERATURE
    max_tokens: int = DEFAULT_CHAT_MAX_TOKENS
    chat_thinking: str = DEFAULT_THINKING_LEVEL
    completion_max_tokens: int = DEFAULT_COMPLETION_MAX_TOKENS
    completions_enabled: bool = DEFAULT_COMPLETIONS_ENABLED
    completion_manual_only: bool = False
    completion_shortcut: str = DEFAULT_COMPLETION_SHORTCUT
    inline_prompt_shortcut: str = DEFAULT_INLINE_PROMPT_SHORTCUT
    send_selection_shortcut: str = DEFAULT_SEND_SELECTION_SHORTCUT
    completion_accept_word_shortcut: str = DEFAULT_COMPLETION_ACCEPT_WORD_SHORTCUT
    completion_accept_line_shortcut: str = DEFAULT_COMPLETION_ACCEPT_LINE_SHORTCUT
    chat_system_prompt: str = DEFAULT_CHAT_SYSTEM_PROMPT
    prompt_explain: str = DEFAULT_PROMPT_EXPLAIN
    prompt_fix: str = DEFAULT_PROMPT_FIX
    prompt_docstring: str = DEFAULT_PROMPT_DOCSTRING
    prompt_ask: str = DEFAULT_PROMPT_ASK
    chat_font_family: str = DEFAULT_CHAT_FONT_FAMILY
    chat_font_size: int = DEFAULT_CHAT_FONT_SIZE
    chat_line_height: float = DEFAULT_CHAT_LINE_HEIGHT
    code_font_family: str = DEFAULT_CODE_FONT_FAMILY
    code_font_size: int = DEFAULT_CODE_FONT_SIZE
    pygments_style_dark: str = DEFAULT_PYGMENTS_STYLE_DARK
    pygments_style_light: str = DEFAULT_PYGMENTS_STYLE_LIGHT
    bubble_padding: int = DEFAULT_BUBBLE_PADDING
    bubble_border_radius: int = DEFAULT_BUBBLE_BORDER_RADIUS
    bubble_spacing: int = DEFAULT_BUBBLE_SPACING
    theme_preset: str = DEFAULT_THEME_PRESET
    theme_color_overrides: str = DEFAULT_THEME_COLOR_OVERRIDES
    debounce_ms: int = DEFAULT_DEBOUNCE_MS
    idle_completion_delay_ms: int = DEFAULT_IDLE_COMPLETION_DELAY_MS
    native_popup_policy: str = DEFAULT_NATIVE_POPUP_POLICY
    post_accept_completion_delay_ms: int = DEFAULT_POST_ACCEPT_COMPLETION_DELAY_MS
    skills_enabled: bool = DEFAULT_SKILLS_ENABLED
    skill_extra_dirs: str = DEFAULT_SKILL_EXTRA_DIRS
    skill_max_body_chars: int = DEFAULT_SKILL_MAX_BODY_CHARS
    skill_scripts_enabled: bool = DEFAULT_SKILL_SCRIPTS_ENABLED
    skill_script_timeout_s: int = DEFAULT_SKILL_SCRIPT_TIMEOUT_S
    skill_script_max_bytes: int = DEFAULT_SKILL_SCRIPT_MAX_BYTES

    @classmethod
    def from_mapping(cls, values=None):
        """Build one canonical settings snapshot from a dict-like payload.

        Every option is read from ``values`` and normalized; a missing or
        invalid value falls back to its default, so the snapshot is always
        complete and in range.

        Parameters
        ----------
        values : dict, AssistantSettings or None
            Raw settings, for example from Spyder's config or a dialog.

        Returns
        -------
        AssistantSettings
            The normalized snapshot; ``values`` itself when it already is one.
        """
        # A snapshot is already normalized and immutable.
        if isinstance(values, cls):
            return values

        values = dict(values or {})
        # Normalize each group of options and build the snapshot. A key that
        # two groups both set raises a TypeError here instead of passing.
        return cls(
            **_normalize_provider_options(values),
            **_normalize_tool_options(values),
            **_normalize_generation_options(values),
            **_normalize_inline_completion_options(values),
            **_normalize_shortcut_options(values),
            **_normalize_prompt_options(values),
            **_normalize_font_options(values),
            **_normalize_bubble_theme_options(values),
        )

    @classmethod
    def from_conf(cls, get_conf):
        """Build one canonical settings snapshot from a Spyder config getter.

        Parameters
        ----------
        get_conf : callable
            Spyder's ``get_conf(key, default=...)``.

        Returns
        -------
        AssistantSettings
            The normalized snapshot.
        """
        # Read every option; a getter without the ``default`` keyword is
        # retried without it, and any failure uses the default.
        values = {}
        for key, default in ASSISTANT_CONF_DEFAULTS.items():
            try:
                values[key] = get_conf(key, default=default)
            except TypeError:
                try:
                    values[key] = get_conf(key)
                except Exception:
                    values[key] = default
            except Exception:
                values[key] = default
        return cls.from_mapping(values)

    def to_conf_dict(self):
        """Return one config-storable assistant settings payload.

        Returns
        -------
        dict
            Every option by its config key.
        """
        return asdict(self)

    def provider_profiles_list(self):
        """Return normalized provider profiles for runtime consumption.

        The single OpenAI-compatible URL and key are folded in as a profile,
        so a config written before profiles existed still works.

        Returns
        -------
        list of dict
            The provider profiles.
        """
        return normalize_provider_profiles(
            self.provider_profiles,
            legacy_base_url=self.openai_compatible_base_url,
            legacy_api_key=self.openai_compatible_api_key,
        )

    def chat_temperature_display_value(self):
        """Return the current chat temperature as a UI-friendly float.

        Returns
        -------
        float
            The temperature, for example 0.5.
        """
        return decode_chat_temperature_conf(self.chat_temperature)

    def chat_default_options(self):
        """Return the normalized default chat request options.

        Returns
        -------
        dict
            ``temperature``, ``num_predict`` (maximum tokens) and ``think``
            (the thinking level, None to leave it to the model).
        """
        # "Model's own default" means that no level is sent at all.
        think = self.chat_thinking
        return {
            "temperature": self.chat_temperature_display_value(),
            "num_predict": normalize_chat_max_tokens(self.max_tokens),
            "think": None if think == THINKING_MODEL_DEFAULT else think,
        }

    def chat_provider_settings(self):
        """Return the normalized chat-provider settings snapshot.

        Returns
        -------
        dict
            The options the chat backends read.
        """
        return {
            "ollama_host": self.ollama_host,
            "provider_profiles": self.provider_profiles_list(),
            "openai_compatible_base_url": self.openai_compatible_base_url,
            "openai_compatible_api_key": self.openai_compatible_api_key,
            "discover_local_servers": self.discover_local_servers,
            "cli_agents_enabled": self.cli_agents_enabled,
            "discovery_extra_urls": self.discovery_extra_urls,
        }

    def completion_provider_settings(self):
        """Return the completion-provider settings snapshot.

        Returns
        -------
        dict
            The options in ``COMPLETION_PROVIDER_OPTION_KEYS``.
        """
        return {key: getattr(self, key) for key in COMPLETION_PROVIDER_OPTION_KEYS}

    def mcp_server_config(self):
        """Return the embedded MCP server configuration snapshot.

        Returns
        -------
        dict
            ``enabled``, ``host`` and ``port``.
        """
        return {
            "enabled": self.mcp_enabled,
            "host": self.mcp_host,
            "port": self.mcp_port,
        }


# The option keys the chat backends depend on, derived from the snapshot so
# the two lists cannot drift apart.
CHAT_BACKEND_OPTION_KEYS = tuple(AssistantSettings().chat_provider_settings())
