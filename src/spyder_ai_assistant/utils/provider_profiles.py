"""Named chat-provider profiles: records, ids and endpoint checks.

A profile is one endpoint the person set up in the preferences (a label, an
endpoint kind, a base URL and an API key). Profiles are stored as JSON in
the Spyder config; this module builds, normalizes and serializes them, maps
a profile to the provider id the chat worker dispatches on, and turns a
malformed URL or a missing key into a short hint for the settings page.
"""

from __future__ import annotations

import json
import uuid
from urllib.parse import urlsplit

# Provider kinds: the local Ollama server and any OpenAI-compatible endpoint.
PROVIDER_KIND_OLLAMA = "ollama"
PROVIDER_KIND_OPENAI_COMPATIBLE = "openai_compatible"
# Claude Code and Codex: answer-only agents run through their own command.
PROVIDER_KIND_CLI = "cli"
# Label of a compatible profile the person did not name.
DEFAULT_COMPATIBLE_PROFILE_LABEL = "Compatible endpoint"


def make_provider_profile(
    *,
    profile_id=None,
    label="",
    provider_kind=PROVIDER_KIND_OPENAI_COMPATIBLE,
    base_url="",
    api_key="",
    custom_headers="",
    enabled=True,
):
    """Return one normalized provider-profile record.

    Parameters
    ----------
    profile_id : str, optional
        Stable id of the profile; a new random id is made when missing.
    label : str
        Name shown in the UI; a default is derived from the kind when empty.
    provider_kind : str
        One of the ``PROVIDER_KIND_*`` values.
    base_url : str
        Endpoint root or ``/v1`` URL.
    api_key : str
        API key, kept as typed (only converted to text).
    custom_headers : str
        Extra request headers, one ``Name: value`` pair per line; lines that
        cannot be sent are dropped by ``parse_custom_headers``.
    enabled : bool
        Whether the profile takes part in discovery.

    Returns
    -------
    dict
        The profile with every field present and stripped of spaces.
    """
    # An empty kind means an OpenAI-compatible endpoint.
    provider_kind = (
        str(provider_kind or PROVIDER_KIND_OPENAI_COMPATIBLE).strip()
        or PROVIDER_KIND_OPENAI_COMPATIBLE
    )
    # Give an unnamed profile a readable label from its kind.
    normalized_label = str(label or "").strip()
    if not normalized_label:
        if provider_kind == PROVIDER_KIND_OPENAI_COMPATIBLE:
            normalized_label = DEFAULT_COMPATIBLE_PROFILE_LABEL
        else:
            normalized_label = provider_kind.title()
    return {
        "profile_id": str(profile_id or _new_profile_id()).strip(),
        "label": normalized_label,
        "provider_kind": provider_kind,
        "base_url": str(base_url or "").strip(),
        "api_key": str(api_key or ""),
        # Kept as typed so the edit form shows exactly what was saved; the
        # providers parse it with ``parse_custom_headers`` on every use.
        "custom_headers": str(custom_headers or ""),
        "enabled": bool(enabled),
    }


def normalize_provider_profiles(raw_profiles, legacy_base_url="", legacy_api_key=""):
    """Return normalized provider profiles from config-backed raw data.

    Parameters
    ----------
    raw_profiles : str or list
        The stored profiles: JSON text or an already decoded list.
    legacy_base_url : str
        A single compatible endpoint from the older one-endpoint setting;
        it becomes a profile when no profile points at it yet.
    legacy_api_key : str
        API key of that endpoint.

    Returns
    -------
    list of dict
        Normalized profiles with unique ids.
    """
    # Decode stored JSON; unreadable or wrongly shaped data means no profiles.
    if isinstance(raw_profiles, str):
        try:
            raw_profiles = json.loads(raw_profiles or "[]")
        except Exception:
            raw_profiles = []
    if not isinstance(raw_profiles, list):
        raw_profiles = []

    profiles = []
    seen = set()
    for raw_profile in raw_profiles:
        # Skip entries that are not records.
        if not isinstance(raw_profile, dict):
            continue
        profile = make_provider_profile(
            profile_id=raw_profile.get("profile_id"),
            label=raw_profile.get("label", ""),
            provider_kind=raw_profile.get(
                "provider_kind",
                PROVIDER_KIND_OPENAI_COMPATIBLE,
            ),
            base_url=raw_profile.get("base_url", ""),
            api_key=raw_profile.get("api_key", ""),
            custom_headers=raw_profile.get("custom_headers", ""),
            enabled=raw_profile.get("enabled", True),
        )
        # Ids must be unique because the worker dispatches on them: a
        # repeated id gets a fresh one.
        if profile["profile_id"] in seen:
            profile["profile_id"] = _new_profile_id()
        seen.add(profile["profile_id"])
        profiles.append(profile)

    # Turn the single-endpoint setting into a profile unless one exists.
    legacy_base_url = str(legacy_base_url or "").strip()
    if legacy_base_url and not _legacy_profile_exists(profiles, legacy_base_url):
        profiles.append(
            make_provider_profile(
                profile_id="legacy-compatible",
                label=DEFAULT_COMPATIBLE_PROFILE_LABEL,
                provider_kind=PROVIDER_KIND_OPENAI_COMPATIBLE,
                base_url=legacy_base_url,
                api_key=legacy_api_key,
                enabled=True,
            )
        )

    return profiles


def serialize_provider_profiles(profiles):
    """Serialize provider profiles for Spyder config persistence.

    Parameters
    ----------
    profiles : list of dict
        Normalized profiles.

    Returns
    -------
    str
        Indented JSON with sorted keys, so the stored text is stable.
    """
    return json.dumps(list(profiles or []), indent=2, sort_keys=True)


def build_profile_provider_id(provider_kind, profile_id=""):
    """Return the concrete provider id used for worker dispatch.

    Parameters
    ----------
    provider_kind : str
        One of the ``PROVIDER_KIND_*`` values.
    profile_id : str
        The profile id, used only for compatible endpoints.

    Returns
    -------
    str
        ``"<kind>:<profile id>"`` for a compatible profile, else the kind
        (Ollama when no kind is given).
    """
    provider_kind = str(provider_kind or "").strip()
    profile_id = str(profile_id or "").strip()
    # Several compatible endpoints can exist, so their id carries the profile.
    if provider_kind == PROVIDER_KIND_OPENAI_COMPATIBLE and profile_id:
        return f"{provider_kind}:{profile_id}"
    return provider_kind or PROVIDER_KIND_OLLAMA


def resolve_preferred_profile(profiles, profile_id=""):
    """Return the preferred enabled compatible profile, if any.

    Parameters
    ----------
    profiles : list of dict
        Normalized profiles.
    profile_id : str
        Id of the profile the person chose, if any.

    Returns
    -------
    dict
        The chosen profile when it is enabled and has a URL, else the first
        usable profile, else an empty dict.
    """
    # Only enabled profiles with an endpoint can be used.
    normalized_profile_id = str(profile_id or "").strip()
    enabled_profiles = [
        profile
        for profile in profiles
        if profile.get("enabled") and profile.get("base_url")
    ]
    if not enabled_profiles:
        return {}
    # Prefer the chosen profile; fall back to the first usable one.
    if normalized_profile_id:
        for profile in enabled_profiles:
            if profile.get("profile_id") == normalized_profile_id:
                return profile
    return enabled_profiles[0]


def _legacy_profile_exists(profiles, base_url):
    """Return True when a profile already points at the legacy endpoint.

    Parameters
    ----------
    profiles : list of dict
        Normalized profiles.
    base_url : str
        The stripped single-endpoint URL.

    Returns
    -------
    bool
        Whether any profile has exactly that base URL.
    """
    for profile in profiles:
        if str(profile.get("base_url", "")).strip() == base_url:
            return True
    return False


def _new_profile_id():
    """Return a short random profile id.

    Returns
    -------
    str
        Ten hexadecimal characters, enough to keep ids unique per person.
    """
    return uuid.uuid4().hex[:10]


# The request path of a chat answer on an OpenAI-compatible endpoint, under
# the /v1 URL that compatible_api_url builds.
CHAT_COMPLETIONS_PATH = "/chat/completions"


def compatible_api_url(base_url):
    """Accept either an endpoint root or an explicit compatible /v1 URL.

    Parameters
    ----------
    base_url : str
        The URL as typed.

    Returns
    -------
    str
        The URL ending in ``/v1``, without a trailing slash.
    """
    # Append ``/v1`` only when the person did not type it.
    url = str(base_url or "").strip().rstrip("/")
    return url if url.endswith("/v1") else f"{url}/v1"


# Hosts that normally serve an unauthenticated endpoint, so a missing API
# key is not worth flagging for them.
_LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1", "0.0.0.0")


def base_url_host(base_url):
    """Return the host part of one base URL, or "" when it has none.

    Credentials, port and IPv6 brackets are stripped so the result can be
    compared against a plain host list.

    Parameters
    ----------
    base_url : str
        The URL as typed.

    Returns
    -------
    str
        The host name, or "" for a URL that does not parse.
    """
    try:
        return urlsplit(str(base_url or "").strip()).hostname or ""
    except ValueError:
        return ""


def describe_http_url_problem(base_url, example="https://api.example.com/v1"):
    """Validate the URL components used by both endpoint settings pages.

    Parameters
    ----------
    base_url : str
        The URL as typed.
    example : str
        A valid URL quoted in the hint.

    Returns
    -------
    str
        A short hint naming the first problem, or "" when the URL is usable
        or empty.
    """
    # An empty field is not an error here.
    text = str(base_url or "").strip()
    if not text:
        return ""
    # Spaces are never valid in a URL and are easy to paste by accident.
    if any(character.isspace() for character in text):
        return "Remove spaces and line breaks from the URL"
    # Scheme, host and port, in that order; ``parsed.port`` raises
    # ValueError for a port that is not a number or is out of range.
    try:
        parsed = urlsplit(text)
        if parsed.scheme.lower() not in {"http", "https"}:
            return f"Include the scheme, for example {example}"
        if not parsed.hostname:
            return f"Add the host, for example {example}"
        port = parsed.port
        if port is not None and not 1 <= port <= 65535:
            return "Use a port between 1 and 65535"
    except ValueError:
        return "Check the host, IPv6 brackets, and port (1 to 65535)"
    # The request path is built by the client, so extra URL parts would
    # end up in every request.
    if parsed.query or parsed.fragment:
        return "Remove the query or fragment; enter only the endpoint URL"
    return ""


def describe_base_url_problem(base_url):
    """Return a short problem description for a base URL, or "" when usable.

    Empty is not a problem: a profile with no endpoint is simply unused,
    and ``resolve_preferred_profile`` skips it. Anything else has to be a
    URL the compatible client can actually reach, because a malformed one
    would otherwise give an empty model list and no explanation.

    Parameters
    ----------
    base_url : str
        The URL as typed.

    Returns
    -------
    str
        A short hint, or "" when the URL is usable or empty.
    """
    text = str(base_url or "").strip()
    if not text:
        return ""
    # General URL problems first, then a full request path typed by mistake.
    problem = describe_http_url_problem(text)
    if problem:
        return problem
    lowered = text.rstrip("/").lower()
    if lowered.endswith("/models") or CHAT_COMPLETIONS_PATH in lowered:
        # compatible_api_url appends /v1 and the client then requests
        # /models, so a full request path here is requested twice over.
        return (
            "Enter the endpoint root or its /v1 URL; the request path is added for you"
        )
    return ""


# Placeholder a custom-header value can use to send the profile's API key
# in a header of the endpoint's choosing (``x-api-key`` and friends), while
# the key itself stays in the masked API Key field.
API_KEY_PLACEHOLDER = "{APIKEY}"

# Headers the custom-header field may not set, in lower case. Authorization
# carries the API key; the other two describe the request body, whose length
# changes with every request, so only the HTTP client can set them.
_RESERVED_HEADER_NAMES = frozenset(
    {"authorization", "content-length", "transfer-encoding"}
)

# Characters allowed in a header name (RFC 7230 "token").
_HEADER_TOKEN_CHARS = frozenset(
    "!#$%&'*+-.^_`|~0123456789" "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
)


def build_request_headers(custom_headers, api_key):
    """Return the headers one profile sends with every request.

    Chat, inline completions and the connection test all build their HTTP
    client from this, so they always send the same headers.

    Parameters
    ----------
    custom_headers : str or dict or None
        The custom-header field, or an already parsed mapping.
    api_key : str
        The profile's API key. White space around it is ignored: it is
        never part of a key, but is easily pasted along with one.

    Returns
    -------
    dict
        The custom headers with ``{APIKEY}`` replaced by the key. The key is
        also sent as a bearer token, unless a custom header already carries
        it: an endpoint that wants the key in its own header may refuse a
        request with a second credential.

    Raises
    ------
    ValueError
        When the key holds characters no header can carry. Checked here
        because the HTTP client's own error quotes the whole value, which
        would put the key in the log.
    """
    headers = parse_custom_headers(custom_headers)
    key = str(api_key or "").strip()
    # Without a key a leftover placeholder is sent as typed, so the mistake
    # shows up at the endpoint instead of becoming an empty header.
    if not key:
        return headers
    if not _is_sendable_value(key):
        raise ValueError(
            "The API key contains characters that cannot be sent in an HTTP header"
        )

    # Put the key where the custom headers ask for it, else send it the
    # standard way.
    key_has_own_header = any(API_KEY_PLACEHOLDER in value for value in headers.values())
    headers = {
        name: value.replace(API_KEY_PLACEHOLDER, key) for name, value in headers.items()
    }
    if not key_has_own_header:
        headers["Authorization"] = f"Bearer {key}"
    return headers


def parse_custom_headers(custom_headers):
    """Parse the custom-header field into a header dictionary.

    Lines that cannot be sent are skipped, so a half-typed entry never
    breaks a request; ``describe_custom_headers_problem`` tells the person
    about them in the dialog.

    Parameters
    ----------
    custom_headers : str or dict or None
        The field as stored (one ``Name: value`` pair per line), an already
        parsed mapping, or nothing.

    Returns
    -------
    dict
        The usable headers; empty when there are none. Header names are not
        case sensitive, so of two names that differ only in case the last
        one wins.
    """
    # Bring both input forms to (name, value) pairs. The value may itself
    # contain colons, so a line is split on the first one only.
    if isinstance(custom_headers, dict):
        pairs = custom_headers.items()
    else:
        pairs = (
            line.partition(":")[::2]
            for line in str(custom_headers or "").splitlines()
            if ":" in line
        )

    # Keyed by lower-case name, so a repeated header replaces the earlier one.
    usable = {}
    for raw_name, raw_value in pairs:
        name = str(raw_name).strip()
        value = str(raw_value).strip()
        if not _describe_header_problem(name, value):
            usable[name.lower()] = (name, value)
    return dict(usable.values())


def describe_custom_headers_problem(text):
    """Return a short hint for unusable custom-header lines, or "" when fine.

    Parameters
    ----------
    text : str
        The field as typed in the dialog.

    Returns
    -------
    str
        A hint naming the first problem line, or "" when every non-blank
        line is a usable ``Name: value`` pair. Never contains the value,
        which may be a secret.
    """
    for number, line in enumerate(str(text or "").splitlines(), start=1):
        # The parser ignores blank lines, so they are not a problem.
        if not line.strip():
            continue
        name, separator, value = line.partition(":")
        if not separator:
            return f"Header on line {number} needs a colon: Name: value"
        problem = _describe_header_problem(name.strip(), value.strip())
        if problem:
            return f"Header on line {number} {problem}"
    return ""


def _describe_header_problem(name, value):
    """Return why one custom header cannot be sent, or "" when it can.

    The parser and the dialog's note both use this check, so the note always
    matches what is sent.

    Parameters
    ----------
    name, value : str
        The header, without surrounding white space.

    Returns
    -------
    str
        The end of a sentence that starts with "Header on line N", or "".
    """
    if not name:
        return "has no name before the colon"
    if not all(character in _HEADER_TOKEN_CHARS for character in name):
        return "has a name with spaces or characters that are not allowed"
    if name.lower() in _RESERVED_HEADER_NAMES:
        return f"cannot be used: '{name}' is set by the plugin itself"
    if not _is_sendable_value(value):
        return f"cannot be sent: the value of '{name}' may only use plain ASCII text"
    return ""


def _is_sendable_value(value):
    """Return whether a header value holds only printable ASCII and tabs.

    Parameters
    ----------
    value : str
        The header value, without surrounding white space.

    Returns
    -------
    bool
        False for accents, line breaks and other control characters.
    """
    return all(character == "\t" or " " <= character <= "~" for character in value)


def describe_api_key_problem(base_url, api_key):
    """Return a note when a remote endpoint is configured with no API key.

    Local endpoints (llama.cpp, vLLM, LM Studio and friends) usually serve
    without authentication, so only remote hosts are flagged.

    Parameters
    ----------
    base_url : str
        The URL as typed.
    api_key : str
        The API key as typed.

    Returns
    -------
    str
        A note for a remote endpoint without a key, else "".
    """
    # Nothing to flag without a URL, or when a key is set.
    text = str(base_url or "").strip()
    if not text or str(api_key or "").strip():
        return ""
    # Local servers usually need no key.
    host = base_url_host(text)
    if not host or host.lower() in _LOCAL_HOSTS:
        return ""
    return "Most hosted endpoints reject requests without an API key"
