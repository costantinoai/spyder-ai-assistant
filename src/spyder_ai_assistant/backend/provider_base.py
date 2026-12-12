"""What every chat provider is: the interface and the model entry.

Shared by the HTTP providers (``chat_providers``) and the command-line ones
(``cli_providers``), which the registry in ``chat_providers`` builds and
lists alike.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ChatProviderModel:
    """One provider-aware chat model entry for the unified selector.

    Frozen so that an entry can be shared between threads and used as a
    dictionary key without being changed by accident.
    """

    # Which provider serves the model, and the text shown for it in the UI.
    provider_id: str
    provider_label: str
    name: str
    # Optional details: the provider type, the profile and endpoint it came
    # from, and the model metadata shown in the selector tooltip.
    provider_kind: str = ""
    profile_id: str = ""
    endpoint: str = ""
    family: str = ""
    parameter_size: str = ""
    quantization: str = ""
    size_gb: float = 0.0

    def to_payload(self):
        """Return one serializable dict for the UI layer.

        Returns
        -------
        dict
            Every field of the entry; an empty ``provider_kind`` falls back to
            the provider id so the UI always has a kind to group by.
        """
        return {
            "provider_id": self.provider_id,
            "provider_label": self.provider_label,
            "name": self.name,
            "provider_kind": self.provider_kind or self.provider_id,
            "profile_id": self.profile_id,
            "endpoint": self.endpoint,
            "family": self.family,
            "parameter_size": self.parameter_size,
            "quantization": self.quantization,
            "size_gb": self.size_gb,
        }


class BaseChatProvider:
    """Small common interface for chat backends.

    Subclasses set the class attributes below and implement discovery,
    model listing and streaming; ``close`` and ``describe`` are shared.
    """

    # Identity of the provider, as shown in the model selector and logs.
    provider_id = ""
    provider_label = ""
    provider_kind = ""
    profile_id = ""
    endpoint = ""
    # A disabled provider stays listed in diagnostics but offers no models.
    enabled = True

    def is_configured(self):
        """Return True when the provider should participate in discovery.

        Returns
        -------
        bool
            Whether the provider has what it needs (a URL, a key, a binary).
        """
        raise NotImplementedError

    def list_models(self):
        """Return available chat models as ``ChatProviderModel`` entries.

        Returns
        -------
        list of ChatProviderModel
            The models this provider can chat with right now.
        """
        raise NotImplementedError

    def chat_stream(self, model, messages, options=None):
        """Yield streaming chat chunks in the worker's common format.

        Parameters
        ----------
        model : str
            Model name as listed by ``list_models``.
        messages : list of dict
            Chat history in ``{"role", "content"}`` form.
        options : dict, optional
            Generation options such as temperature.

        Yields
        ------
        dict
            One chunk with the text delta and, at the end, the usage data.
        """
        raise NotImplementedError

    def close(self):
        """Release network resources; providers without a client do nothing."""
        # Look the client and its close method up by name, so that providers
        # without an HTTP client (command-line ones) need no override.
        client = getattr(self, "_client", None)
        closer = getattr(client, "close", None)
        if callable(closer):
            # Closing happens at shutdown: a failure there is logged, never
            # raised, so that the other providers still get closed.
            try:
                closer()
            except Exception as error:  # pragma: no cover - best effort
                logger.debug("Ignoring provider client close error: %s", error)

    def describe(self):
        """Return one UI-facing provider diagnostic record.

        Returns
        -------
        dict
            Identity, endpoint and the enabled and configured flags.
        """
        # The kind falls back to the id, as in ``ChatProviderModel``.
        return {
            "provider_id": self.provider_id,
            "provider_label": self.provider_label,
            "provider_kind": self.provider_kind or self.provider_id,
            "profile_id": self.profile_id,
            "endpoint": self.endpoint,
            "enabled": bool(self.enabled),
            "configured": bool(self.is_configured()),
        }
