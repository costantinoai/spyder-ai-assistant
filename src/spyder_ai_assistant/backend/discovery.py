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
    """``http://host:port`` without a trailing slash or ``/v1``."""
    url = str(url or "").strip().rstrip("/")
    if url.endswith("/v1"):
        url = url[: -len("/v1")]
    return url


def _host_port(url):
    """``(host, port)`` of a URL, ``localhost`` read as ``127.0.0.1``; None if malformed.

    A URL that does not parse (a port that is not a number) is skipped by
    the callers: one bad address must not stop the others being found.
    """
    try:
        parts = urlsplit(normalize_base_url(url))
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError:
        return None
    host = parts.hostname or ""
    if not host:
        return None
    return ("127.0.0.1" if host == "localhost" else host), port


def candidate_urls(extra_urls_text, configured_urls=(), ollama_host=""):
    """The base URLs to try: default local ports, then the extra URLs, once each.

    An endpoint already set up as a provider profile, and Ollama's, are left
    out: they are listed already.
    """
    known = {_host_port(url) for url in [*configured_urls, ollama_host] if url}
    extras = [line for line in str(extra_urls_text or "").splitlines() if line.strip()]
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
    """Whether something listens at the URL's host and port (a quick TCP try)."""
    host, port = _host_port(url)
    try:
        with socket.create_connection((host, port), timeout=CONNECT_TIMEOUT_S):
            return True
    except OSError:
        return False


def discover_servers(candidates):
    """The candidate base URLs whose ``/v1/models`` returns a model list."""
    found = []
    for url in candidates:
        if not _accepts_connections(url):
            continue
        try:
            response = httpx.get(f"{url}/v1/models", timeout=MODELS_TIMEOUT_S)
            payload = response.json() if response.status_code == 200 else {}
        except (httpx.HTTPError, ValueError):
            continue
        if isinstance(payload, dict) and isinstance(payload.get("data"), list):
            found.append(url)
    return found


def server_label(url):
    """How a found server is named in the model list."""
    host, port = _host_port(url)
    return f"Local server ({host}:{port})"
