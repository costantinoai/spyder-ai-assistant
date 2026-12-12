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
    """One provider-aware chat model entry for the unified selector."""

    provider_id: str
    provider_label: str
    name: str
    provider_kind: str = ""
    profile_id: str = ""
    endpoint: str = ""
    family: str = ""
    parameter_size: str = ""
    quantization: str = ""
    size_gb: float = 0.0

    def to_payload(self):
        """Return one serializable dict for the UI layer."""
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
    """Small common interface for chat backends."""

    provider_id = ""
    provider_label = ""
    provider_kind = ""
    profile_id = ""
    endpoint = ""
    enabled = True

    def is_configured(self):
        """Return True when the provider should participate in discovery."""
        raise NotImplementedError

    def list_models(self):
        """Return available chat models as ``ChatProviderModel`` entries."""
        raise NotImplementedError

    def chat_stream(self, model, messages, options=None):
        """Yield streaming chat chunks in the worker's common format."""
        raise NotImplementedError

    def close(self):
        """Release network resources; providers without a client do nothing."""
        client = getattr(self, "_client", None)
        closer = getattr(client, "close", None)
        if callable(closer):
            try:
                closer()
            except Exception as error:  # pragma: no cover - best effort
                logger.debug("Ignoring provider client close error: %s", error)

    def describe(self):
        """Return one UI-facing provider diagnostic record."""
        return {
            "provider_id": self.provider_id,
            "provider_label": self.provider_label,
            "provider_kind": self.provider_kind or self.provider_id,
            "profile_id": self.profile_id,
            "endpoint": self.endpoint,
            "enabled": bool(self.enabled),
            "configured": bool(self.is_configured()),
        }
