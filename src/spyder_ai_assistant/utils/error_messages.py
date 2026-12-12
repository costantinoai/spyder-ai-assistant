"""One place that turns a provider failure into something actionable.

The chat worker (for the transcript), the provider registry (for the
diagnostics that the status tooltip renders) and the profile probe all
format provider failures through this module, so the same outage reads
the same way everywhere and no raw exception reaches the user.

Every message here says what failed *and* what to do about it, because
"Cannot connect to Ollama" leaves the reader to guess that the answer is
``ollama serve``. Raw exception text never reaches a user-facing string:
the exception type is kept as a handle and the detail stays in the log,
which each call site already writes.

Classification is by exception type and HTTP status, never by searching
the message text: a substring like "refused" is a property of one
library's wording, not of the failure.
"""

from __future__ import annotations

from spyder_ai_assistant.utils.provider_profiles import PROVIDER_KIND_OLLAMA


def format_provider_problem(provider_label, message):
    """Return one line naming a provider problem, without stuttering.

    Every message from ``describe_provider_failure`` already opens with the
    provider label, so prefixing the label again would show "Work GPU: Work
    GPU is not reachable at ..." on screen. The label is added only when
    the message does not already lead with it, which is the case for
    messages that come from elsewhere (a provider's own diagnostic text,
    for instance).

    Parameters
    ----------
    provider_label : str
        Name of the provider as shown to the user.
    message : str
        The problem text, possibly already starting with the label.

    Returns
    -------
    str
        One line that names the provider exactly once.
    """
    # Fall back to generic words when the label or the message is missing.
    label = str(provider_label or "").strip() or "Provider"
    text = str(message or "").strip()
    if not text:
        return f"{label} is unavailable."
    # The message already names the provider: show it as it is.
    if text.startswith(label):
        return text
    return f"{label}: {text}"


def _status_code(error):
    """Return the HTTP status code carried by ``error``, if any.

    Reads both shapes without importing either library: ``httpx``
    exceptions carry ``response.status_code`` and ollama's ``ResponseError``
    carries ``status_code`` directly.

    Parameters
    ----------
    error : Exception
        The exception raised by the provider call.

    Returns
    -------
    int or None
        The status code, or None when the error carries none.
    """
    # The httpx shape first, then the ollama shape.
    response = getattr(error, "response", None)
    code = getattr(response, "status_code", None)
    if code is None:
        code = getattr(error, "status_code", None)
    # A missing or non-numeric code means "no HTTP status".
    try:
        return int(code)
    except (TypeError, ValueError):
        return None


def _is_connection_failure(error):
    """Return whether ``error`` means the endpoint could not be reached.

    Parameters
    ----------
    error : Exception
        The exception raised by the provider call.

    Returns
    -------
    bool
        True for refused connections and timeouts, from Python or httpx.
    """
    # Built-in socket errors and timeouts.
    if isinstance(error, (ConnectionError, TimeoutError)):
        return True
    try:
        import httpx
    except ImportError:  # pragma: no cover - httpx is a hard dependency
        return False
    # The httpx exceptions for a failed connect and for a timed-out request.
    return isinstance(
        error,
        (
            httpx.ConnectError,
            httpx.ConnectTimeout,
            httpx.ReadTimeout,
            httpx.TimeoutException,
        ),
    )


def describe_provider_failure(
    error,
    *,
    provider_label="The provider",
    endpoint="",
    provider_kind="",
    model="",
):
    """Return one user-facing sentence for a provider failure.

    The failure is classified in a fixed order: invalid URL, unreachable
    endpoint, HTTP status, and last an unknown failure.

    Parameters
    ----------
    error : Exception
        The exception raised by the provider call.
    provider_label : str
        Name to show the user, e.g. "Ollama" or a profile label.
    endpoint : str
        The endpoint that was contacted, if known.
    provider_kind : str
        Used to pick the remedy; a local Ollama that is not running needs
        different advice from a remote endpoint.
    model : str
        The requested model, used for the "not installed" remedy.

    Returns
    -------
    str
        A sentence naming the failure and the next step. Never contains the
        raw exception message.
    """
    # Shared pieces of every message: where the failure happened, and
    # whether the Ollama-specific remedies apply.
    where = f" at {endpoint}" if endpoint else ""
    is_ollama = provider_kind == PROVIDER_KIND_OLLAMA

    # A URL that cannot even be parsed: the settings are wrong.
    import httpx

    if isinstance(error, httpx.InvalidURL):
        return (
            f"{provider_label} has an invalid endpoint{where}. "
            "Check the URL scheme, host, and port in the provider settings."
        )

    # Nothing answered at the endpoint.
    if _is_connection_failure(error):
        return _describe_unreachable(provider_label, where, is_ollama)

    # The endpoint answered with an HTTP error status.
    code = _status_code(error)
    if code is not None:
        return _describe_http_status(code, provider_label, where, is_ollama, model)

    # Unknown failure. The type is a useful handle for a bug report; the
    # message is not, and could be anything at all. The endpoint is kept
    # because it is the one detail that still helps the reader place the
    # failure.
    return (
        f"{provider_label} failed unexpectedly{where} "
        f"({type(error).__name__}). See the plugin log for details."
    )


def _describe_unreachable(provider_label, where, is_ollama):
    """Return the message for an endpoint that could not be reached.

    Parameters
    ----------
    provider_label : str
        Name to show the user.
    where : str
        `` at <endpoint>`` or an empty string.
    is_ollama : bool
        Whether the provider is Ollama, whose remedy is to start the server.

    Returns
    -------
    str
        The failure and the next step.
    """
    # A local Ollama that is not running is started with one command.
    if is_ollama:
        return (
            f"Ollama is not reachable{where}. Start it with "
            "`ollama serve`, then try again."
        )
    # Any other provider: the address or the service itself is at fault.
    return (
        f"{provider_label} is not reachable{where}. Check that the "
        "endpoint is correct and the service is running."
    )


def _describe_http_status(code, provider_label, where, is_ollama, model):
    """Return the message for an HTTP error status from the provider.

    Parameters
    ----------
    code : int
        The HTTP status code.
    provider_label : str
        Name to show the user.
    where : str
        `` at <endpoint>`` or an empty string.
    is_ollama : bool
        Whether the provider is Ollama, where a 404 means a missing model.
    model : str
        The requested model, named in the Ollama "not installed" remedy.

    Returns
    -------
    str
        The failure and the next step.
    """
    # Not found: for Ollama a model that is not pulled, elsewhere a wrong
    # base URL.
    if code == 404:
        if is_ollama:
            if model:
                return (
                    f"The model '{model}' is not installed. Install it with "
                    f"`ollama pull {model}`."
                )
            return (
                "Ollama does not have the requested model. Install it with "
                "`ollama pull <model>`."
            )
        return (
            f"{provider_label} has no endpoint{where}. Check the Base URL; "
            "the request path is added for you."
        )
    # Unauthorized or forbidden: the API key is missing or wrong.
    if code in (401, 403):
        return (
            f"{provider_label} rejected the credentials. Check the API key "
            "configured for it."
        )
    # Too many requests: the remedy is to wait.
    if code == 429:
        return (
            f"{provider_label} is rate limiting requests. Wait a moment and "
            "try again."
        )
    # Server-side errors: the endpoint is right but the service fails.
    if code >= 500:
        return (
            f"{provider_label} returned a server error (HTTP {code}). The "
            "endpoint is reachable but failing; try again shortly."
        )
    # Any other client error status.
    return (
        f"{provider_label} refused the request (HTTP {code}). Check the "
        "configured endpoint and model."
    )
