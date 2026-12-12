"""Find OpenAI-compatible model servers running on this machine.

llama.cpp's server, LM Studio, vLLM, Jan and text-generation front ends all
answer ``GET /v1/models`` on a well-known local port. When the model list is
refreshed, those ports (and any extra URLs the person adds) are tried, and
each server that answers is offered like a provider profile. Ollama is left
out: it has its own provider. Written for the chat worker's thread: plain
sockets and HTTP, no Qt.
"""

from __future__ import annotations

import socket
from urllib.parse import urlsplit

import httpx

# Where local servers listen by default: llama.cpp 8080, LM Studio 1234,
# vLLM 8000, Jan 1337, text-generation-webui 5000, LocalAI/KoboldCpp 5001.
DEFAULT_DISCOVERY_PORTS = (8080, 1234, 8000, 1337, 5000, 5001)
# A refresh must stay quick when nothing listens: a refused port answers at
# once; these bound a port that takes the connection but answers slowly.
CONNECT_TIMEOUT_S = 0.3
MODELS_TIMEOUT_S = 1.5


def normalize_base_url(url):
    """``http://host:port`` without a trailing slash or ``/v1``.

    Parameters
    ----------
    url : str or None
        A base URL as typed by the person or built from a port.

    Returns
    -------
    str
        The URL in one canonical form, so the same server is not tried twice.
    """
    # Treat a missing URL as empty text and drop surrounding spaces and slashes.
    url = str(url or "").strip().rstrip("/")
    # The API path is added by the callers, so strip it when the person typed it.
    if url.endswith("/v1"):
        url = url[: -len("/v1")]
    return url


def _host_port(url):
    """``(host, port)`` of a URL, ``localhost`` read as ``127.0.0.1``; None if malformed.

    A URL that does not parse (a port that is not a number) is skipped by
    the callers: one bad address must not stop the others being found.

    Parameters
    ----------
    url : str
        A base URL.

    Returns
    -------
    tuple of (str, int) or None
        Host and port, with the scheme's default port when none is given.
    """
    # Parse the URL; a port that is not a number raises ValueError here.
    try:
        parts = urlsplit(normalize_base_url(url))
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError:
        return None
    # A URL without a host name cannot be reached.
    host = parts.hostname or ""
    if not host:
        return None
    # ``localhost`` and ``127.0.0.1`` are one server: give them one key.
    return ("127.0.0.1" if host == "localhost" else host), port


def candidate_urls(extra_urls_text, configured_urls=(), ollama_host=""):
    """The base URLs to try: default local ports, then the extra URLs, once each.

    An endpoint already set up as a provider profile, and Ollama's, are left
    out: they are listed already.

    Parameters
    ----------
    extra_urls_text : str
        Extra base URLs typed by the person, one per line.
    configured_urls : iterable of str
        Endpoints of the provider profiles already set up.
    ollama_host : str
        The Ollama host, which has its own provider.

    Returns
    -------
    list of str
        Normalized base URLs, in the order they should be tried.
    """
    # Servers already listed elsewhere, keyed by host and port.
    known = {_host_port(url) for url in [*configured_urls, ollama_host] if url}
    # One extra URL per non-empty line of the setting.
    extras = [line for line in str(extra_urls_text or "").splitlines() if line.strip()]
    # Default ports first, then the extras; keep each server once and skip
    # malformed URLs and servers that are already known.
    urls, seen = [], set()
    for url in [
        f"http://127.0.0.1:{port}" for port in DEFAULT_DISCOVERY_PORTS
    ] + extras:
        url = normalize_base_url(url)
        key = _host_port(url)
        if key is None or key in known or key in seen:
            continue
        seen.add(key)
        urls.append(url)
    return urls


def _accepts_connections(url):
    """Whether something listens at the URL's host and port (a quick TCP try).

    Parameters
    ----------
    url : str
        A base URL that ``_host_port`` can parse.

    Returns
    -------
    bool
        True when a TCP connection opens within ``CONNECT_TIMEOUT_S``.
    """
    host, port = _host_port(url)
    # Open and close a connection at once; any socket error means nobody listens.
    try:
        with socket.create_connection((host, port), timeout=CONNECT_TIMEOUT_S):
            return True
    except OSError:
        return False


def discover_servers(candidates):
    """The candidate base URLs whose ``/v1/models`` returns a model list.

    Parameters
    ----------
    candidates : iterable of str
        Base URLs from ``candidate_urls``.

    Returns
    -------
    list of str
        The URLs of the servers that answered like an OpenAI-compatible API.
    """
    found = []
    for url in candidates:
        # A quick TCP check first, so closed ports cost no HTTP timeout.
        if not _accepts_connections(url):
            continue
        # Ask for the model list; a non-200 answer or a body that is not JSON
        # means the port belongs to some other kind of server.
        try:
            response = httpx.get(f"{url}/v1/models", timeout=MODELS_TIMEOUT_S)
            payload = response.json() if response.status_code == 200 else {}
        except (httpx.HTTPError, ValueError):
            continue
        # The OpenAI format puts the models in a ``data`` list.
        if isinstance(payload, dict) and isinstance(payload.get("data"), list):
            found.append(url)
    return found


def server_label(url):
    """How a found server is named in the model list.

    Parameters
    ----------
    url : str
        Base URL of a found server.

    Returns
    -------
    str
        A label naming the host and port.
    """
    host, port = _host_port(url)
    return f"Local server ({host}:{port})"
