"""Shared helpers for provider-aware model dropdowns.

The chat toolbar and the Assistant Settings dialog both list discovered
models (payload dicts from the provider registry), label them, and pick a
"best" entry from configured preferences. Keeping that logic here means one
labelling scheme and one selection priority everywhere.

Payload keys used: ``name``, ``provider_id``, ``provider_kind``,
``provider_label``, ``profile_id``, ``parameter_size``, ``size_gb``,
``family``, ``quantization``, ``endpoint``.
"""

from __future__ import annotations

from qtpy.QtCore import Qt

from spyder_ai_assistant.utils.provider_profiles import (
    PROVIDER_KIND_CLI,
    PROVIDER_KIND_OPENAI_COMPATIBLE,
)


def format_model_display(payload, show_provider=True):
    """Return the dropdown label for one model.

    The provider prefix only earns its space when models from more than one
    provider are listed; with a single provider it just truncates the model
    name in a narrow dock.
    """
    # Name, then size details in brackets when the provider reports any.
    provider_label = payload.get("provider_label", "Provider")
    name = payload.get("name", "")
    parameter_size = payload.get("parameter_size", "")
    size_gb = payload.get("size_gb", 0) or 0

    details = []
    if parameter_size:
        details.append(str(parameter_size))
    if size_gb:
        details.append(f"{size_gb}GB")
    label = f"{name} ({', '.join(details)})" if details else name
    # The provider prefix comes first, so models group visually.
    if show_provider:
        return f"[{provider_label}] {label}"
    return label


def format_model_tooltip(payload):
    """Return the detailed tooltip for one provider-aware model entry."""
    # One "Field: value" line each; missing values read "unknown".
    lines = [
        f"Provider: {payload.get('provider_label', 'unknown')}",
        f"Kind: {payload.get('provider_kind', payload.get('provider_id', 'unknown'))}",
        f"Model: {payload.get('name', '')}",
        f"Family: {payload.get('family', 'unknown') or 'unknown'}",
        f"Parameters: {payload.get('parameter_size', 'unknown') or 'unknown'}",
        f"Quantization: {payload.get('quantization', 'unknown') or 'unknown'}",
        f"Size: {payload.get('size_gb', 0) or 0} GB",
    ]
    # The endpoint only for models that have one (remote profiles).
    if payload.get("endpoint"):
        lines.append(f"Endpoint: {payload.get('endpoint', '')}")
    return "\n".join(lines)


def provider_key(payload):
    """Return the key that groups models served by the same provider setup."""
    # Kind, profile and provider id together tell two endpoints of the same
    # kind apart.
    return (
        payload.get("provider_kind", payload.get("provider_id", "")),
        payload.get("profile_id", ""),
        payload.get("provider_id", ""),
    )


def uses_multiple_providers(models):
    """True when the discovered models come from more than one provider."""
    return len({model.get("provider_id", "") for model in models}) > 1


def populate_model_combo(combo, models, show_provider=None, placeholder=""):
    """Fill ``combo`` with model payloads (label, payload data, tooltip).

    ``show_provider`` defaults to "only when several providers are listed".
    With no models, ``placeholder`` (if given) is added as a single disabled
    row so the control still explains itself.
    """
    # Copies of the valid payloads; the provider prefix only when needed.
    models = [dict(model) for model in (models or []) if isinstance(model, dict)]
    if show_provider is None:
        show_provider = uses_multiple_providers(models)
    # Refill silently: the caller selects a model afterwards and only that
    # selection should reach the combo's listeners.
    combo.blockSignals(True)
    try:
        combo.clear()
        # Each row: the label, the payload as data, the details as tooltip.
        for payload in models:
            combo.addItem(format_model_display(payload, show_provider), payload)
            combo.setItemData(
                combo.count() - 1, format_model_tooltip(payload), Qt.ToolTipRole
            )
        if not models and placeholder:
            combo.addItem(placeholder, None)
    finally:
        combo.blockSignals(False)
    return models


def _combo_payloads(combo):
    """Yield ``(index, payload)`` for each combo row that holds a model.

    Parameters
    ----------
    combo : QComboBox
        A model combo filled by ``populate_model_combo``.

    Yields
    ------
    tuple
        The row index and its payload dict; placeholder rows are skipped.
    """
    # A placeholder row carries None instead of a payload dict.
    for index in range(combo.count()):
        payload = combo.itemData(index)
        if isinstance(payload, dict):
            yield index, payload


def find_model_index(combo, name="", provider_kind="", profile_id="", previous=None):
    """Return the index of the best matching model row, or -1 when empty.

    Priority: the previously selected payload (identity across a refresh),
    then an exact name + provider kind (+ profile for compatible endpoints),
    then any model of the preferred compatible profile, then the name on any
    provider, then the first row that is not an agent.

    Claude Code and Codex send the conversation to a cloud service on the
    person's plan, so they are chosen only by name: when the stored model is
    gone, the fallback is a local or configured model, and with only agents
    listed nothing is chosen (-1) until the person picks one.
    """
    # 1. The same payload as before the refresh.
    if isinstance(previous, dict):
        for index, payload in _combo_payloads(combo):
            if payload == previous:
                return index

    # 2. The stored name on the stored provider kind (and profile, for a
    # compatible endpoint). Without a name this pass matches nothing.
    for index, payload in _combo_payloads(combo):
        if name and payload.get("name") != name:
            continue
        kind = payload.get("provider_kind", payload.get("provider_id", ""))
        if provider_kind and kind != provider_kind:
            continue
        if (
            kind == PROVIDER_KIND_OPENAI_COMPATIBLE
            and profile_id
            and payload.get("profile_id") != profile_id
        ):
            continue
        if name:
            return index

    # 3. Any model of the stored compatible profile.
    if provider_kind == PROVIDER_KIND_OPENAI_COMPATIBLE and profile_id:
        for index, payload in _combo_payloads(combo):
            if (
                payload.get("provider_kind") == PROVIDER_KIND_OPENAI_COMPATIBLE
                and payload.get("profile_id") == profile_id
            ):
                return index

    # 4. The stored name on any provider.
    if name:
        for index, payload in _combo_payloads(combo):
            if payload.get("name") == name:
                return index

    # 5. The first model that is not a command-line agent; with only agents
    # listed, nothing is chosen.
    rows = list(_combo_payloads(combo))
    for index, payload in rows:
        if payload.get("provider_kind") != PROVIDER_KIND_CLI:
            return index
    if rows:
        return -1
    # Only the "no models" placeholder row, or nothing at all.
    return 0 if combo.count() > 0 else -1


def select_model(combo, name="", provider_kind="", profile_id="", previous=None):
    """Select the best matching row (see ``find_model_index``); return it."""
    index = find_model_index(
        combo,
        name=name,
        provider_kind=provider_kind,
        profile_id=profile_id,
        previous=previous,
    )
    # -1 with rows present clears the selection, so a combo that Qt filled
    # with an agent at row 0 does not keep it.
    if index >= 0 or combo.count() > 0:
        combo.setCurrentIndex(index)
    return index
