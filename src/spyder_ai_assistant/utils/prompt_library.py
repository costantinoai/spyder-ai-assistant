"""Built-in chat prompt presets for per-session working modes.

Each chat tab runs in one mode (coding, debugging, review, and so on). A mode
adds a short instruction block to the system prompt that steers what the
model prioritizes.
"""

from __future__ import annotations


# Mode used for new chats and for any unknown or invalid stored mode.
DEFAULT_CHAT_PROMPT_PRESET = "coding"


# Every preset keyed by its id. "label" and "description" are shown in the
# UI; "instructions" is the text added to the system prompt.
_PROMPT_PRESETS = {
    # General implementation work: writing and changing code.
    "coding": {
        "id": "coding",
        "label": "Coding",
        "description": (
            "Implementation-focused help for writing, refactoring, and "
            "modifying code."
        ),
        "instructions": (
            "Active chat mode: Coding.\n"
            "Prioritize implementation, refactoring, and concrete code "
            "changes. Prefer concise explanations and runnable code when "
            "useful."
        ),
    },
    # Finding why code fails, using live runtime data when it helps.
    "debugging": {
        "id": "debugging",
        "label": "Debugging",
        "description": (
            "Root-cause analysis and practical fixes for broken or confusing "
            "runtime behavior."
        ),
        "instructions": (
            "Active chat mode: Debugging.\n"
            "Prioritize root-cause analysis, failure isolation, and concrete "
            "fixes. When runtime state matters, inspect the most relevant "
            "live data before answering."
        ),
    },
    # Teaching: why the code works, step by step.
    "explanation": {
        "id": "explanation",
        "label": "Explanation",
        "description": (
            "Teaching-oriented help for understanding code, APIs, and design "
            "choices."
        ),
        "instructions": (
            "Active chat mode: Explanation.\n"
            "Prioritize clarity, step-by-step reasoning, and concise examples. "
            "Explain why the code works, not only what it does."
        ),
    },
    # Writing docstrings and usage notes.
    "documentation": {
        "id": "documentation",
        "label": "Documentation",
        "description": (
            "Documentation-oriented help for docstrings, usage notes, and "
            "maintainable written guidance."
        ),
        "instructions": (
            "Active chat mode: Documentation.\n"
            "Prioritize docstrings, API descriptions, usage notes, and clear "
            "maintainable documentation. Prefer polished prose with compact "
            "examples when helpful."
        ),
    },
    # Code review: concrete risks and fixes rather than praise.
    "review": {
        "id": "review",
        "label": "Review",
        "description": (
            "Code-review help focused on risks, regressions, missing tests, "
            "and maintainability issues."
        ),
        "instructions": (
            "Active chat mode: Review.\n"
            "Prioritize bugs, regressions, edge cases, missing validation, "
            "and maintainability risks. Favor concrete findings and proposed "
            "fixes over general praise."
        ),
    },
    # Scientific data work: shapes, units, sanity checks and plots.
    "analysis": {
        "id": "analysis",
        "label": "Data Analysis",
        "description": (
            "Scientific and data-oriented help for arrays, tables, plots, "
            "and exploratory workflows."
        ),
        "instructions": (
            "Active chat mode: Data Analysis.\n"
            "Prioritize data shape, units, transformations, statistical "
            "sanity checks, plotting clarity, and reproducible analysis steps. "
            "When runtime state matters, inspect the smallest useful live "
            "subset before answering."
        ),
    },
}


def list_chat_prompt_presets():
    """Return the built-in chat prompt presets in UI order.

    Returns
    -------
    list of dict
        The preset payloads, most used modes first.
    """
    # The order is fixed here rather than taken from the dict, so the menu
    # lists the everyday modes before the teaching and writing ones.
    return [
        _PROMPT_PRESETS["coding"],
        _PROMPT_PRESETS["debugging"],
        _PROMPT_PRESETS["review"],
        _PROMPT_PRESETS["analysis"],
        _PROMPT_PRESETS["explanation"],
        _PROMPT_PRESETS["documentation"],
    ]


def normalize_chat_prompt_preset(preset_id):
    """Return a valid built-in preset id.

    Parameters
    ----------
    preset_id : object
        A stored or requested preset id.

    Returns
    -------
    str
        The id in lower case when it names a built-in preset, otherwise the
        default preset id.
    """
    # Accept ids regardless of case and surrounding spaces.
    if isinstance(preset_id, str):
        cleaned = preset_id.strip().lower()
        if cleaned in _PROMPT_PRESETS:
            return cleaned
    # Anything else falls back to the default mode.
    return DEFAULT_CHAT_PROMPT_PRESET


def get_chat_prompt_preset(preset_id):
    """Return one normalized prompt preset payload.

    Parameters
    ----------
    preset_id : object
        A stored or requested preset id.

    Returns
    -------
    dict
        The preset with ``id``, ``label``, ``description`` and
        ``instructions``; the default preset for an unknown id.
    """
    # Normalize first so the lookup never raises a KeyError.
    return _PROMPT_PRESETS[normalize_chat_prompt_preset(preset_id)]


def build_chat_prompt_preset_block(preset_id):
    """Return the system-prompt block for one preset.

    Parameters
    ----------
    preset_id : object
        A stored or requested preset id.

    Returns
    -------
    str
        The instruction text to add to the system prompt.
    """
    # Only the instructions reach the model; label and description are UI.
    preset = get_chat_prompt_preset(preset_id)
    return preset["instructions"]
