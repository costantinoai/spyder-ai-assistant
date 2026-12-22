"""Provider-agnostic chat backends for the chat pane.

This module keeps chat transport details out of the Qt worker and widget
layers. Each provider exposes the same two operations:

- list available chat models
- stream a chat response as chunk dictionaries

The completion provider remains Ollama-specific and does not use this module.
"""

from __future__ import annotations

import json
import logging

import httpx

# The OpenAI request path and the URL builder shared with the settings page.
from spyder_ai_assistant.utils.provider_profiles import (
    CHAT_COMPLETIONS_PATH,
    compatible_api_url,
)

from spyder_ai_assistant.backend import cli_providers
from spyder_ai_assistant.backend.client import OllamaClient
from spyder_ai_assistant.backend.provider_base import (
    BaseChatProvider,
    ChatProviderModel,
)
from spyder_ai_assistant.backend.discovery import (
    candidate_urls,
    discover_servers,
    server_label,
)
from spyder_ai_assistant.utils.constants import DEFAULT_OLLAMA_HOST
from spyder_ai_assistant.utils.error_messages import describe_provider_failure
from spyder_ai_assistant.utils.provider_profiles import (
    DEFAULT_COMPATIBLE_PROFILE_LABEL,
    PROVIDER_KIND_OLLAMA,
    PROVIDER_KIND_OPENAI_COMPATIBLE,
    build_profile_provider_id,
    normalize_provider_profiles,
    parse_custom_headers,
    resolve_header_placeholders,
)

logger = logging.getLogger(__name__)


class OllamaChatProvider(BaseChatProvider):
    """Chat backend backed by the local Ollama API."""

    # One Ollama server per settings snapshot, so its id is the kind.
    provider_id = PROVIDER_KIND_OLLAMA
    provider_label = "Ollama"
    provider_kind = PROVIDER_KIND_OLLAMA

    def __init__(self, host):
        """Remember the host; the client is built on first use.

        Parameters
        ----------
        host : str
            Ollama URL; the default local URL when empty.
        """
        self._host = host or DEFAULT_OLLAMA_HOST
        self._client = None
        self.endpoint = self._host

    def _get_client(self):
        """Return the Ollama client, building it on first use.

        Returns
        -------
        OllamaClient
            The client for this provider's host.
        """
        if self._client is None:
            self._client = OllamaClient(host=self._host)
        return self._client

    def is_configured(self):
        """Ollama is always available when a host is configured.

        Returns
        -------
        bool
            True when a host is set.
        """
        return bool(self._host)

    def list_models(self):
        """Return local Ollama models for the chat selector.

        Returns
        -------
        list of ChatProviderModel
            The installed models with their size and quantization.
        """
        # Wrap each record of the Ollama client in the common entry type.
        return [
            ChatProviderModel(
                provider_id=self.provider_id,
                provider_label=self.provider_label,
                name=model["name"],
                provider_kind=self.provider_kind,
                endpoint=self.endpoint,
                family=model.get("family", ""),
                parameter_size=model.get("parameter_size", ""),
                quantization=model.get("quantization", ""),
                size_gb=model.get("size_gb", 0.0),
            )
            for model in self._get_client().list_models()
        ]

    def chat_stream(self, model, messages, options=None):
        """Proxy Ollama streaming chunks unchanged.

        Parameters
        ----------
        model : str
            Model name.
        messages : list of dict
            Chat history.
        options : dict, optional
            Ollama generation options.

        Yields
        ------
        dict
            The Ollama client's chunks, already in the common format.
        """
        yield from self._get_client().chat_stream(model, messages, options)


class OpenAICompatibleChatProvider(BaseChatProvider):
    """Generic OpenAI-compatible chat provider using direct HTTP calls.

    One instance per configured profile or discovered local server; the
    instance attributes set in ``__init__`` override the class defaults.
    """

    provider_id = PROVIDER_KIND_OPENAI_COMPATIBLE
    provider_label = "OpenAI-compatible"
    provider_kind = PROVIDER_KIND_OPENAI_COMPATIBLE

    def __init__(
        self,
        base_url,
        api_key="",
        *,
        provider_id=None,
        provider_label=None,
        profile_id="",
        enabled=True,
        custom_headers="",
    ):
        """Store the endpoint settings; the HTTP client is built on use.

        Parameters
        ----------
        base_url : str
            Endpoint root or ``/v1`` URL.
        api_key : str
            Bearer token; empty for servers without authentication.
        provider_id : str, optional
            Dispatch id; the class default when not given.
        provider_label : str, optional
            Name shown in the UI; the class default when not given.
        profile_id : str
            Id of the profile this provider was built from.
        enabled : bool
            Whether the profile is switched on.
        custom_headers : str or dict
            Extra request headers: ``Name: value`` lines as edited in the
            profiles dialog, or an already parsed mapping. The client sets
            them on every request; ``Authorization`` is reserved for the
            API key and cannot be overridden here.
        """
        self._base_url = (base_url or "").rstrip("/")
        self._api_key = api_key or ""
        # Parsed once so a malformed line can never break client creation.
        self._custom_headers = parse_custom_headers(custom_headers)
        self.provider_id = provider_id or self.provider_id
        self.provider_label = provider_label or self.provider_label
        self.profile_id = str(profile_id or "").strip()
        self.endpoint = self._base_url
        self.enabled = bool(enabled)
        self._client = None

    def _get_client(self):
        """Construct on use so one invalid profile cannot break the registry."""
        if self._client is None:
            # The custom headers first, with ``{APIKEY}`` in a value
            # replaced by the profile's key; then the key as a bearer token
            # only when one is set: Authorization is reserved, so the key
            # always wins over anything typed in the header field.
            headers = resolve_header_placeholders(self._custom_headers, self._api_key)
            if self._api_key:
                headers["Authorization"] = f"Bearer {self._api_key}"
            self._client = httpx.Client(
                base_url=compatible_api_url(self._base_url),
                headers=headers,
                timeout=30.0,
            )
        return self._client

    def is_configured(self):
        """Return True when a compatible endpoint has been configured.

        Returns
        -------
        bool
            True when the profile is enabled and has a base URL.
        """
        return bool(self.enabled and self._base_url)

    def list_models(self):
        """Fetch models from one OpenAI-compatible `/v1/models` endpoint.

        Returns
        -------
        list of ChatProviderModel
            The models sorted by name; empty when the profile is not usable.
        """
        if not self.is_configured():
            return []

        # An HTTP error status raises, so the registry reports it.
        response = self._get_client().get("/models")
        response.raise_for_status()
        payload = response.json()
        # The OpenAI format lists models under ``data``; ``owned_by`` is the
        # closest thing it has to a model family.
        models = []
        for item in payload.get("data", []):
            models.append(
                ChatProviderModel(
                    provider_id=self.provider_id,
                    provider_label=self.provider_label,
                    name=item.get("id", ""),
                    provider_kind=self.provider_kind,
                    profile_id=self.profile_id,
                    endpoint=self.endpoint,
                    family=item.get("owned_by", ""),
                )
            )
        models.sort(key=lambda model: model.name)
        return models

    def chat_stream(self, model, messages, options=None):
        """Stream an OpenAI-compatible `/v1/chat/completions` response.

        The server sends Server-Sent Events: lines ``data: <json>`` and a
        final ``data: [DONE]``. Each JSON chunk carries a text delta, and
        the last one a finish reason and, on most servers, token usage.

        Parameters
        ----------
        model : str
            Model id as listed by the endpoint.
        messages : list of dict
            Chat history in ``{"role", "content"}`` form.
        options : dict, optional
            ``temperature`` and ``num_predict`` are passed on; the rest is
            ignored by this provider.

        Yields
        ------
        dict
            ``{"content", "done"}`` chunks, then one final chunk with usage
            counts in the shape the Ollama client uses.
        """
        # A profile without an endpoint or switched off cannot answer.
        if not self.is_configured():
            raise RuntimeError("OpenAI-compatible provider is not configured")

        # Request body in the OpenAI format.
        payload = self._chat_payload(model, messages, options)

        # Token usage, updated whenever a chunk reports it.
        usage = {}
        with self._get_client().stream(
            "POST",
            CHAT_COMPLETIONS_PATH,
            json=payload,
        ) as response:
            response.raise_for_status()
            for raw_line in response.iter_lines():
                # Blank lines separate events.
                if not raw_line:
                    continue

                # Only ``data:`` lines carry chunks; comments and other
                # event fields are skipped.
                line = (
                    raw_line.decode("utf-8")
                    if isinstance(raw_line, bytes)
                    else str(raw_line)
                )
                if not line.startswith("data: "):
                    continue

                # The end-of-stream marker.
                data = line[6:].strip()
                if data == "[DONE]":
                    break

                # Read the text delta of the first choice and its finish
                # reason; keep the last usage reported.
                chunk = json.loads(data)
                usage = chunk.get("usage") or usage
                choice = (chunk.get("choices") or [{}])[0]
                delta = choice.get("delta") or {}
                content = delta.get("content", "") or ""
                finish_reason = choice.get("finish_reason")

                if content:
                    yield {"content": content, "done": False}

                # The answer is finished: report the usage and stop.
                if finish_reason:
                    yield self._final_chunk(usage)
                    return

        # The stream ended without a finish reason: still close the answer.
        yield self._final_chunk(usage)

    @staticmethod
    def _chat_payload(model, messages, options):
        """Build the request body of a streaming chat completion.

        Parameters
        ----------
        model : str
            Model id.
        messages : list of dict
            Chat history.
        options : dict or None
            Ollama-style options; ``num_predict`` maps to ``max_tokens``.

        Returns
        -------
        dict
            The JSON body to post.
        """
        options = dict(options or {})
        payload = {
            "model": model,
            "messages": messages,
            "stream": True,
        }
        # Only the options the OpenAI format knows are sent.
        if "temperature" in options:
            payload["temperature"] = options["temperature"]
        if "num_predict" in options:
            payload["max_tokens"] = options["num_predict"]
        return payload

    @staticmethod
    def _final_chunk(usage):
        """Return the closing chunk of a stream with its token counts.

        Parameters
        ----------
        usage : dict
            The ``usage`` record of the server, possibly empty.

        Returns
        -------
        dict
            A done chunk with Ollama-style counts; the duration is not
            reported by OpenAI-compatible servers, so it is 0.
        """
        return {
            "content": "",
            "done": True,
            "eval_count": int(usage.get("completion_tokens", 0) or 0),
            "eval_duration": 0,
            "prompt_eval_count": int(usage.get("prompt_tokens", 0) or 0),
        }


# How many model names one probe reports back, so a large catalogue does
# not fill the dialog.
PROBE_MODEL_SAMPLE = 5


def probe_compatible_profile(profile):
    """Fetch the model list for one profile and describe the outcome.

    Written for a worker thread: it builds its own client, touches no Qt
    object and no shared registry, and never raises -- the caller renders
    whatever dictionary comes back. That is what lets the modal profile
    dialog offer "Test connection" without freezing while the request is
    in flight.

    Parameters
    ----------
    profile : dict
        The profile as edited in the dialog (it may not be saved yet).

    Returns
    -------
    dict
        ``ok``, ``profile_id``, ``endpoint``, ``model_count``, a sample of
        ``models`` and a user-facing ``error`` (empty on success).
    """
    # The result starts as a failure and is filled as the probe goes.
    profile = dict(profile or {})
    base_url = str(profile.get("base_url", "") or "").strip()
    result = {
        "ok": False,
        "profile_id": str(profile.get("profile_id", "") or ""),
        "endpoint": compatible_api_url(base_url) if base_url else "",
        "model_count": 0,
        "models": [],
        "error": "",
    }
    # Nothing to test without an endpoint.
    if not base_url:
        result["error"] = "Add a Base URL before testing the connection."
        return result

    # Ask the endpoint for its models through a throwaway provider; any
    # failure becomes advice, and the client is closed either way.
    provider = None
    try:
        provider = OpenAICompatibleChatProvider(
            base_url=base_url,
            api_key=profile.get("api_key", ""),
            profile_id=result["profile_id"],
            enabled=True,
            # Probe with the same headers the real requests will carry.
            custom_headers=profile.get("custom_headers", ""),
        )
        models = provider.list_models()
    except Exception as error:
        result["error"] = describe_provider_failure(
            error,
            provider_label=str(profile.get("label") or "The endpoint"),
            endpoint=result["endpoint"],
            provider_kind=PROVIDER_KIND_OPENAI_COMPATIBLE,
        )
        return result
    finally:
        if provider is not None:
            provider.close()

    # Success: report the count and the first few names.
    result["ok"] = True
    result["model_count"] = len(models)
    result["models"] = [model.name for model in models[:PROBE_MODEL_SAMPLE]]
    return result


class ChatProviderRegistry:
    """Build and dispatch the set of configured chat providers."""

    def __init__(self, settings=None):
        """Build the configured providers from one settings snapshot.

        Parameters
        ----------
        settings : dict, optional
            Snapshot of the plugin settings.
        """
        self._settings = dict(settings or {})
        self._providers = self._build_providers()
        # Providers for local servers found by discovery, rebuilt on every
        # model refresh: a server started or stopped since is picked up.
        self._discovered = {}

    def close(self):
        """Close every provider's client (called before a registry rebuild)."""
        for provider in [*self._providers.values(), *self._discovered.values()]:
            provider.close()

    def list_models(self):
        """Return all models from configured providers in one flat list.

        Returns
        -------
        list of dict
            Model payloads; the diagnostics are dropped.
        """
        models, _diagnostics = self.list_models_with_diagnostics()
        return models

    def list_models_with_diagnostics(self):
        """Return models plus one diagnostic record per configured provider.

        Local servers are looked for first (when discovery is on), so the
        list also holds every one that answers now.

        Returns
        -------
        models : list of dict
            Model payloads of every provider, sorted by provider label and
            model name.
        diagnostics : list of dict
            One record per provider with ``status``, ``model_count`` and a
            user-facing ``message``, sorted by kind and label.
        """
        # Find the local servers that answer now.
        self._refresh_discovered()
        models = []
        diagnostics = []
        for provider in [*self._providers.values(), *self._discovered.values()]:
            diagnostic = provider.describe()
            # One failing provider must not hide the models of the others,
            # so each is listed inside its own guard.
            try:
                # A disabled or unconfigured provider is reported, not asked.
                if not provider.is_configured():
                    self._mark_unconfigured(diagnostic)
                    diagnostics.append(diagnostic)
                    continue
                # Collect the provider's models and count them.
                self._append_model_payloads(models, provider)
                diagnostic["status"] = "ready"
                diagnostic["model_count"] = sum(
                    1
                    for model in models
                    if model.get("provider_id") == provider.provider_id
                )
                diagnostic["message"] = (
                    f"{diagnostic['model_count']} model(s) available"
                )
            except Exception as error:
                self._mark_failed(diagnostic, provider, error)
            diagnostics.append(diagnostic)
        # Stable order for the selector and the status tooltip.
        models.sort(key=lambda model: (model["provider_label"], model["name"]))
        diagnostics.sort(
            key=lambda record: (
                record.get("provider_kind", ""),
                record.get("provider_label", ""),
            )
        )
        return models, diagnostics

    @staticmethod
    def _mark_unconfigured(diagnostic):
        """Fill the diagnostic of a provider that is off or not set up.

        Parameters
        ----------
        diagnostic : dict
            Record from ``provider.describe()``, updated in place.
        """
        # "disabled" when the person switched it off, else "unconfigured".
        diagnostic["status"] = (
            "disabled" if not diagnostic.get("enabled") else "unconfigured"
        )
        diagnostic["model_count"] = 0
        diagnostic["message"] = (
            "Provider disabled"
            if not diagnostic.get("enabled")
            else "Provider is not configured"
        )

    @staticmethod
    def _append_model_payloads(models, provider):
        """Append the provider's models to ``models`` as UI payloads.

        Models are appended one by one, so the ones read before a failure
        stay in the list.

        Parameters
        ----------
        models : list of dict
            The shared model list, extended in place.
        provider : BaseChatProvider
            The provider to ask.
        """
        for model in provider.list_models():
            # ``ChatProviderModel`` entries know their own payload.
            if hasattr(model, "to_payload"):
                models.append(model.to_payload())
            else:
                # A plain dict: fill the provider fields it lacks.
                payload = dict(model or {})
                payload.setdefault("provider_id", provider.provider_id)
                payload.setdefault(
                    "provider_label",
                    provider.provider_label,
                )
                payload.setdefault(
                    "provider_kind",
                    provider.provider_kind or provider.provider_id,
                )
                payload.setdefault("profile_id", provider.profile_id)
                payload.setdefault("endpoint", provider.endpoint)
                models.append(payload)

    @staticmethod
    def _mark_failed(diagnostic, provider, error):
        """Log a failed model listing and fill the provider's diagnostic.

        Parameters
        ----------
        diagnostic : dict
            Record from ``provider.describe()``, updated in place.
        provider : BaseChatProvider
            The provider that failed.
        error : Exception
            The exception it raised.
        """
        logger.warning(
            "Failed to list models for provider %s: %s",
            provider.provider_id,
            error,
        )
        diagnostic["status"] = "error"
        diagnostic["model_count"] = 0
        # Rendered into the status tooltip, so it has to read like
        # advice rather than like an exception.
        diagnostic["message"] = describe_provider_failure(
            error,
            provider_label=provider.provider_label,
            endpoint=provider.endpoint,
            provider_kind=provider.provider_kind or provider.provider_id,
        )

    def chat_stream(self, provider_id, model, messages, options=None):
        """Stream one chat response from the requested provider.

        Parameters
        ----------
        provider_id : str
            Configured or discovered provider id.
        model : str
            Model name.
        messages : list of dict
            Chat history.
        options : dict, optional
            Generation options.

        Yields
        ------
        dict
            The provider's chunks.
        """
        # Configured providers first, then the discovered local servers.
        provider = self._providers.get(provider_id) or self._discovered.get(provider_id)
        if provider is None:
            raise RuntimeError(f"Unknown chat provider: {provider_id}")
        yield from provider.chat_stream(model, messages, options)

    def describe_provider(self, provider_id):
        """Return one provider diagnostic-like record without probing it.

        Parameters
        ----------
        provider_id : str
            Configured or discovered provider id.

        Returns
        -------
        dict
            The provider's ``describe()`` record, or empty when unknown.
        """
        provider = self._providers.get(provider_id) or self._discovered.get(provider_id)
        if provider is None:
            return {}
        return provider.describe()

    def _refresh_discovered(self):
        """Replace the discovered providers with the local servers answering now."""
        # Drop the previous servers and their connections.
        for provider in self._discovered.values():
            provider.close()
        self._discovered = {}
        # Discovery can be switched off in the preferences.
        if not self._settings.get("discover_local_servers", True):
            return
        # Leave out the endpoints already set up as profiles and Ollama.
        configured = [
            provider.endpoint
            for provider in self._providers.values()
            if provider.provider_kind == PROVIDER_KIND_OPENAI_COMPATIBLE
        ]
        candidates = candidate_urls(
            self._settings.get("discovery_extra_urls", ""),
            configured_urls=configured,
            ollama_host=self._settings.get("ollama_host", DEFAULT_OLLAMA_HOST),
        )
        # One provider per answering server, its id taken from host and port.
        for url in discover_servers(candidates):
            provider_id = f"local:{url.split('//', 1)[-1]}"
            self._discovered[provider_id] = OpenAICompatibleChatProvider(
                url, provider_id=provider_id, provider_label=server_label(url)
            )
        if self._discovered:
            logger.info(
                "Found %d local model server(s): %s",
                len(self._discovered),
                ", ".join(p.endpoint for p in self._discovered.values()),
            )

    def _build_providers(self):
        """Instantiate every known chat provider from one settings snapshot.

        Returns
        -------
        dict
            Provider id to provider: Ollama, the command-line agents when
            enabled, and one provider per compatible profile.
        """
        # Profiles, with the single-endpoint setting folded in.
        profiles = normalize_provider_profiles(
            self._settings.get("provider_profiles", []),
            legacy_base_url=self._settings.get("openai_compatible_base_url", ""),
            legacy_api_key=self._settings.get("openai_compatible_api_key", ""),
        )
        # Ollama is always present.
        providers = {
            OllamaChatProvider.provider_id: OllamaChatProvider(
                self._settings.get("ollama_host", DEFAULT_OLLAMA_HOST)
            )
        }
        # Claude Code and Codex, answer-only, when installed.
        if self._settings.get("cli_agents_enabled", True):
            providers.update(cli_providers.build_cli_providers())
        # One provider per OpenAI-compatible profile, under its own id.
        for profile in profiles:
            if profile.get("provider_kind") != PROVIDER_KIND_OPENAI_COMPATIBLE:
                continue
            provider_id = build_profile_provider_id(
                PROVIDER_KIND_OPENAI_COMPATIBLE,
                profile.get("profile_id", ""),
            )
            providers[provider_id] = OpenAICompatibleChatProvider(
                profile.get("base_url", ""),
                api_key=profile.get("api_key", ""),
                provider_id=provider_id,
                provider_label=profile.get("label", "")
                or DEFAULT_COMPATIBLE_PROFILE_LABEL,
                profile_id=profile.get("profile_id", ""),
                enabled=profile.get("enabled", True),
                custom_headers=profile.get("custom_headers", ""),
            )
        return providers
