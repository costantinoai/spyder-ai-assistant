"""Helpers for per-chat inference settings and resolved request options.

Each chat tab may override the global temperature and maximum response
length. These helpers clamp stored values to safe ranges and merge the
global defaults with a tab's overrides into the options sent to the model.
"""

from __future__ import annotations

import math

from spyder_ai_assistant.utils.coerce import bounded_int

# Defaults and allowed ranges for the two per-chat sampling options.
DEFAULT_CHAT_TEMPERATURE = 0.5
DEFAULT_CHAT_MAX_TOKENS = 1024
MIN_CHAT_TEMPERATURE = 0.0
MAX_CHAT_TEMPERATURE = 2.0
MIN_CHAT_MAX_TOKENS = 64
MAX_CHAT_MAX_TOKENS = 8192


def decode_chat_temperature_conf(value):
    """Decode global temperature: stored ints are x10, legacy floats literal.

    Parameters
    ----------
    value : object
        The temperature read from the Spyder configuration.

    Returns
    -------
    float
        The temperature clamped to the allowed range and rounded to two
        decimals, or the default when the value is not a finite number.
    """
    # Integers (but not booleans) are stored as tenths, so scale them down.
    if isinstance(value, int) and not isinstance(value, bool):
        value = value / 10.0
    # Anything that is not a finite number falls back to the default.
    if not isinstance(value, (int, float)) or not math.isfinite(value):
        return DEFAULT_CHAT_TEMPERATURE
    # Clamp to the range the model accepts.
    return round(max(MIN_CHAT_TEMPERATURE, min(MAX_CHAT_TEMPERATURE, value)), 2)


def normalize_chat_temperature(value):
    """Normalize stored chat temperature values to Ollama's expected range.

    The global preferences historically exposed ``temperature x10`` integers,
    so values greater than ``2.0`` are treated as legacy x10 inputs.

    Parameters
    ----------
    value : object
        A stored or user-entered temperature.

    Returns
    -------
    float
        The temperature in ``[0.0, 2.0]`` rounded to two decimals, or the
        default when the value is not a finite number.
    """
    # Non-numeric or infinite values cannot be used; return the default.
    if not isinstance(value, (int, float)) or not math.isfinite(value):
        return DEFAULT_CHAT_TEMPERATURE

    # Values above the maximum are read as tenths, then clamped to the range.
    normalized = float(value)
    if normalized > MAX_CHAT_TEMPERATURE:
        normalized = normalized / 10.0
    normalized = max(MIN_CHAT_TEMPERATURE, min(MAX_CHAT_TEMPERATURE, normalized))
    return round(normalized, 2)


def _normalize_override(value, normalize):
    """Return one per-tab override passed through ``normalize``, or ``None``.

    Parameters
    ----------
    value : object
        The tab's stored override; empty or ``None`` means no override.
    normalize : callable
        The setting's own normalizer (clamping and rounding).

    Returns
    -------
    object or None
        ``normalize(value)``, or ``None`` when the tab has no valid override
        and the global default applies.
    """
    # An empty value means the tab uses the global default.
    if value in (None, ""):
        return None
    # An invalid value is treated as no override rather than as the default.
    if not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return normalize(value)


def normalize_chat_temperature_override(value):
    """Return one normalized per-tab temperature override or ``None``.

    Parameters
    ----------
    value : object
        The tab's stored override; empty or ``None`` means no override.

    Returns
    -------
    float or None
        The normalized temperature, or ``None`` when the tab has no valid
        override and the global default applies.
    """
    return _normalize_override(value, normalize_chat_temperature)


def normalize_chat_max_tokens(value):
    """Return one clamped max-token value for chat responses.

    Parameters
    ----------
    value : object
        A stored or user-entered maximum response length in tokens.

    Returns
    -------
    int
        The value clamped to ``[64, 8192]``, or the default when it is not
        a number.
    """
    # Non-numeric values fall back to the default length.
    if not isinstance(value, (int, float)):
        return DEFAULT_CHAT_MAX_TOKENS
    # Convert to an integer inside the allowed token range.
    return bounded_int(
        value, DEFAULT_CHAT_MAX_TOKENS, MIN_CHAT_MAX_TOKENS, MAX_CHAT_MAX_TOKENS
    )


def normalize_chat_max_tokens_override(value):
    """Return one normalized per-tab max-token override or ``None``.

    Parameters
    ----------
    value : object
        The tab's stored override; empty or ``None`` means no override.

    Returns
    -------
    int or None
        The clamped token limit, or ``None`` when the tab has no valid
        override and the global default applies.
    """
    return _normalize_override(value, normalize_chat_max_tokens)


def make_chat_inference_record(temperature_override=None, max_tokens_override=None):
    """Return one normalized persisted inference-settings payload.

    Parameters
    ----------
    temperature_override : object, optional
        The tab's temperature override.
    max_tokens_override : object, optional
        The tab's maximum-token override.

    Returns
    -------
    dict
        ``temperature_override`` and ``max_tokens_override``, each
        normalized or ``None``, ready to store with the chat session.
    """
    # Normalize both overrides so the stored record is always valid.
    return {
        "temperature_override": normalize_chat_temperature_override(
            temperature_override
        ),
        "max_tokens_override": normalize_chat_max_tokens_override(max_tokens_override),
    }


def resolve_chat_inference_options(
    default_temperature,
    default_max_tokens,
    temperature_override=None,
    max_tokens_override=None,
):
    """Resolve global defaults plus optional per-tab overrides.

    Parameters
    ----------
    default_temperature : object
        The global temperature from the preferences.
    default_max_tokens : object
        The global maximum response length from the preferences.
    temperature_override : object, optional
        The tab's temperature override, if any.
    max_tokens_override : object, optional
        The tab's maximum-token override, if any.

    Returns
    -------
    dict
        The effective ``temperature`` and ``num_predict`` (the Ollama option
        name for the token limit), where each came from (``"override"`` or
        ``"default"``), the normalized overrides and the normalized defaults.
    """
    # Normalize the global defaults first; they apply when no override exists.
    defaults = {
        "temperature": normalize_chat_temperature(default_temperature),
        "num_predict": normalize_chat_max_tokens(default_max_tokens),
    }
    # Normalize the tab's overrides the same way they are stored.
    overrides = make_chat_inference_record(
        temperature_override=temperature_override,
        max_tokens_override=max_tokens_override,
    )
    temperature = overrides["temperature_override"]
    num_predict = overrides["max_tokens_override"]

    # An override wins when present; the source fields tell the UI which won.
    return {
        "temperature": (
            temperature if temperature is not None else defaults["temperature"]
        ),
        "num_predict": (
            num_predict if num_predict is not None else defaults["num_predict"]
        ),
        "temperature_source": ("override" if temperature is not None else "default"),
        "num_predict_source": ("override" if num_predict is not None else "default"),
        "temperature_override": temperature,
        "max_tokens_override": num_predict,
        "default_temperature": defaults["temperature"],
        "default_num_predict": defaults["num_predict"],
    }


def describe_chat_inference_source(source):
    """Return a small human-readable source label for one option.

    Parameters
    ----------
    source : str
        ``"override"`` or ``"default"``, as given by
        :func:`resolve_chat_inference_options`.

    Returns
    -------
    str
        ``"tab override"`` or ``"global default"``.
    """
    # Any value other than "override" is shown as the global default.
    return "tab override" if source == "override" else "global default"


def format_chat_temperature(value):
    """Format one normalized temperature for UI and export metadata.

    Parameters
    ----------
    value : object
        A normalized temperature.

    Returns
    -------
    str
        The temperature in compact ``:g`` form (``0.5``, ``1``), or the
        default when the value is not a number.
    """
    # Show the default when no numeric temperature is available.
    if not isinstance(value, (int, float)):
        return f"{DEFAULT_CHAT_TEMPERATURE:g}"
    return f"{float(value):g}"
