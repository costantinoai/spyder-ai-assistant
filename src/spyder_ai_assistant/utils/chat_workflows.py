"""Prompt and export helpers for Phase 4 chat workflows."""

from __future__ import annotations

from datetime import datetime

from spyder_ai_assistant.utils.chat_inference import (
    describe_chat_inference_source,
    format_chat_temperature,
)


# Button labels for the one-click debug actions, keyed by action id.
DEBUG_ACTION_LABELS = {
    "explain_error": "Explain Error",
    "fix_traceback": "Fix Traceback",
    "use_variables": "Use Variables",
    "use_console": "Use Console",
    "review_changes": "Review Changes",
}


def build_debug_prompt(action, user_text="", context_label=""):
    """Build a debug-oriented prompt for one-click chat actions.

    The generated prompts are explicit about using live Spyder runtime data,
    but they still rely on the runtime bridge instead of injecting large
    snapshots directly into the prompt.

    Parameters
    ----------
    action : str
        One of the keys of ``DEBUG_ACTION_LABELS``; unknown actions get a
        generic "inspect the runtime" instruction.
    user_text : str, optional
        Extra text the user typed, appended as the user's request.
    context_label : str, optional
        Short label of the current editor context, shown as a hint.

    Returns
    -------
    str
        The prompt text to send as the user message.
    """
    # Drop surrounding whitespace so an empty request adds nothing.
    cleaned_user_text = (user_text or "").strip()
    # Mention the editor context only when one is known.
    context_hint = (
        f"Current editor context: {context_label}.\n\n"
        if context_label else ""
    )

    # One fixed instruction per action; each names the runtime data the
    # model should inspect through its tools before answering.
    base_prompts = {
        "explain_error": (
            "Inspect the latest traceback or error from the active Spyder "
            "IPython console, use the most relevant frame context, explain "
            "the root cause clearly, and point to the most likely fix."
        ),
        "fix_traceback": (
            "Inspect the latest traceback or error from the active Spyder "
            "IPython console, use the most relevant frame context, identify "
            "the root cause, and propose a concrete code fix. If the traceback "
            "alone is not enough, inspect the most relevant live variables "
            "before answering."
        ),
        "use_variables": (
            "Inspect the current live variables in the active Spyder IPython "
            "session and summarize the state that matters for debugging the "
            "current problem."
        ),
        "use_console": (
            "Inspect the recent console output from the active Spyder IPython "
            "console and summarize the execution history or messages that "
            "matter for the current problem."
        ),
        "review_changes": (
            "Use git.status and git.diff to inspect the uncommitted changes in "
            "the current project, then review them: summarize what changed, "
            "point out bugs, missing tests, and risky edits, and suggest "
            "concrete improvements. Read related project files with "
            "project.read_file when the diff alone is not enough."
        ),
    }
    # Unknown actions fall back to a generic runtime-inspection instruction.
    base_prompt = base_prompts.get(
        action,
        "Inspect the relevant live Spyder runtime state before answering.",
    )

    # With a user request, append it after the instruction and context hint.
    if cleaned_user_text:
        return (
            f"{base_prompt}\n\n"
            f"{context_hint}"
            "User request:\n"
            f"{cleaned_user_text}"
        )

    # Without one, the instruction (plus any hint) is the whole prompt.
    return f"{base_prompt}\n\n{context_hint}".rstrip()


def build_export_markdown(messages, model_name="", context_label="",
                          runtime_context=None, prompt_preset_label="",
                          inference_metadata=None, skill_name=""):
    """Render one conversation plus metadata as Markdown.

    Parameters
    ----------
    messages : list of dict
        The conversation messages, each with ``role`` and ``content``.
    model_name : str, optional
        Name of the model that answered.
    context_label : str, optional
        Label of the editor context attached to the chat.
    runtime_context : dict, optional
        Snapshot of the IPython runtime state (status, working directory,
        variables, latest error).
    prompt_preset_label : str, optional
        Label of the chat mode (prompt preset) in use.
    inference_metadata : dict, optional
        Resolved temperature and token-limit options with their sources.
    skill_name : str, optional
        Name of the skill attached to the chat, if any.

    Returns
    -------
    str
        The Markdown document: a title with the export time, a metadata
        block, then one section per user or assistant message.
    """
    # Title the export with the time it was made.
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    lines = [f"# AI Chat Export — {timestamp}\n"]

    # Metadata block: each fact is listed only when it is known.
    if model_name:
        lines.append(f"**Model:** {model_name}")
    if prompt_preset_label:
        lines.append(f"**Chat mode:** {prompt_preset_label}")
    # Recorded next to the chat mode because it is the same kind of fact: it
    # changes what the model was told, so an exported answer is only
    # reproducible if the export says which skill was attached.
    if skill_name:
        lines.append(f"**Skill:** {skill_name}")
    # Sampling settings, so the reader knows how the answers were generated.
    inference_lines = _build_inference_metadata_lines(inference_metadata or {})
    lines.extend(inference_lines)
    if context_label:
        lines.append(f"**Editor context:** {context_label}")

    # Runtime summary, then a blank line closing the metadata block when the
    # block holds anything beyond the title.
    runtime_lines = _build_runtime_metadata_lines(runtime_context or {})
    lines.extend(runtime_lines)
    if len(lines) > 1:
        lines.append("")

    # One section per visible message; system and tool messages are skipped.
    for msg in messages:
        role = msg.get("role", "").capitalize()
        content = msg.get("content", "")
        if role == "User":
            lines.append(f"## You\n\n{content}\n")
        elif role == "Assistant":
            lines.append(f"## AI\n\n{content}\n")

    return "\n".join(lines)


def _build_inference_metadata_lines(inference_metadata):
    """Return exportable per-tab inference metadata lines when available.

    Parameters
    ----------
    inference_metadata : dict
        Resolved options from ``resolve_chat_inference_options``.

    Returns
    -------
    list of str
        Markdown lines for temperature and maximum tokens with their
        sources, or an empty list when either value is missing.
    """
    # Nothing to report for chats without resolved options.
    if not inference_metadata:
        return []

    # Read each value with a readable label of where it came from.
    temperature = inference_metadata.get("temperature")
    temperature_source = describe_chat_inference_source(
        inference_metadata.get("temperature_source")
    )
    num_predict = inference_metadata.get("num_predict")
    num_predict_source = describe_chat_inference_source(
        inference_metadata.get("num_predict_source")
    )

    # Report both settings or neither, so the export is never half-filled.
    if temperature is None or num_predict is None:
        return []

    return [
        (
            "**Temperature:** "
            f"{format_chat_temperature(temperature)} ({temperature_source})"
        ),
        f"**Max tokens:** {int(num_predict)} ({num_predict_source})",
    ]


def _build_runtime_metadata_lines(runtime_context):
    """Return exportable runtime metadata lines when available.

    Parameters
    ----------
    runtime_context : dict
        Snapshot of the IPython runtime state.

    Returns
    -------
    list of str
        Markdown lines for each runtime fact present in the snapshot; the
        variable list and the error are summarized, not copied.
    """
    # Nothing to report when no runtime snapshot exists.
    if not runtime_context:
        return []

    # Read every field with an empty default so missing keys are skipped.
    status = runtime_context.get("status", "")
    detail = runtime_context.get("status_detail", "")
    cwd = runtime_context.get("working_directory", "")
    refreshed = runtime_context.get("last_refreshed_at", "")
    variables = runtime_context.get("variables") or []
    latest_error = runtime_context.get("latest_error", "")

    # One line per known fact; variables are counted and the error is only
    # flagged, to keep the export short.
    lines = []
    if status:
        lines.append(f"**Runtime status:** {status}")
    if detail:
        lines.append(f"**Runtime detail:** {detail}")
    if cwd:
        lines.append(f"**Runtime cwd:** {cwd}")
    if refreshed:
        lines.append(f"**Runtime last refreshed:** {refreshed}")
    if variables:
        lines.append(f"**Runtime variables tracked:** {len(variables)}")
    if latest_error:
        lines.append("**Runtime latest error:** available")

    return lines
