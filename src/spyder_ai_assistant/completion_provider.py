"""Spyder completion provider for AI-powered inline code completions.

Implements VS Code Copilot / Cursor-style ghost text completions using
Ollama's FIM (Fill-in-Middle) API. Completions appear as semi-transparent
gray text in the editor that the user accepts with Tab.

Architecture:
- CompletionWorker: QObject on a background QThread that calls OllamaClient
- AIChatCompletionProvider: SpyderCompletionProvider that handles Spyder's
  completion protocol for file tracking, plus emits ghost text via a
  custom signal (sig_ghost_text_ready) that the plugin wires to editors

Signal flow:
  Editor types → Spyder → send_request(DOCUMENT_COMPLETION) → debounce(100ms)
  → CompletionWorker.perform_completion() [QThread]
  → OllamaClient.generate_completion() → sig_completion_ready
  → sig_ghost_text_ready → plugin → GhostTextManager → inline overlay
"""

import logging
import os
import re
from collections import OrderedDict
from dataclasses import dataclass

from qtpy.QtCore import QObject, QThread, QTimer, Signal, Slot

from spyder.api.config.decorators import on_conf_change
from spyder.plugins.completion.api import (
    CompletionRequestTypes,
    SpyderCompletionProvider,
)

from spyder_ai_assistant.backend.client import (
    OllamaClient,
    OpenAICompatibleCompletionClient,
)
from spyder_ai_assistant.utils.assistant_settings import (
    COMPLETION_PROVIDER_CONF_DEFAULTS,
    AssistantSettings,
)
from spyder_ai_assistant.utils.constants import DEFAULT_OLLAMA_HOST
from spyder_ai_assistant.utils.logging import configure_package_logging
from spyder_ai_assistant.utils.text_positions import python_index, utf16_length
from spyder_ai_assistant.utils.provider_profiles import (
    PROVIDER_KIND_OLLAMA,
    PROVIDER_KIND_OPENAI_COMPATIBLE,
    normalize_provider_profiles,
    resolve_preferred_profile,
)
from spyder_ai_assistant.utils.completion_context import (
    build_related_completion_snippets,
    extract_completion_terms,
    score_completion_candidate,
)
from spyder_ai_assistant.widgets.status import AIChatCompletionStatus

logger = logging.getLogger(__name__)

# ── Completion provider identity ──
# Used in completion items and signal routing
COMPLETION_PROVIDER_NAME = "ai_chat"

# ── Context window limits for prefix/suffix ──
# For inline completions, we send a focused window around the cursor:
# - Prefix: ~750 tokens (3000 chars) — the current function/block, imports,
#   and surrounding context. Enough for the model to understand the code style.
# - Suffix: ~750 tokens (3000 chars) — critical for FIM models to see what
#   code already exists below the cursor. Without enough suffix, the model
#   generates code that duplicates what's already there.
MAX_PREFIX_CHARS = 3000
MAX_SUFFIX_CHARS = 3000
MIN_PROMPT_CHARS = 10
DEFAULT_DEBOUNCE_MS = 100
DEFAULT_CACHE_SIZE = 64

MIDDLE_OF_LINE_ALLOWED_SUFFIX_RE = re.compile(r"^\s*[\)\}\]\"'`]*\s*[:{;,]?\s*$")
PYTHON_BLOCK_START_RE = re.compile(
    r"^\s*(?:async\s+def|def|class|if|elif|else|for|while|with|try|except|finally|match|case)\b.*:\s*$"
)
PYTHON_CONTINUATION_LINE_RE = re.compile(
    r".*(?:"
    r"[\+\-\*/%&\|\^=,\\\(\[\{]\s*$|"
    r"(?:==|!=|<=|>=|<|>|//|\*\*|<<|>>)\s*$|"
    r"\b(?:and|or|in|is|not)\s*$"
    r")"
)
_LEADING_OPERATOR_CONTINUATION_RE = re.compile(
    r"^(?:"
    r"[\+\*/%&\|\^]|"
    r"//|"
    r"\*\*|"
    r"<<|>>|"
    r"\b(?:and|or|in|is)\b|"
    r","
    r")"
)

_COMMENT_MARKERS_BY_EXTENSION = {
    ".py": "#",
    ".pyw": "#",
    ".sh": "#",
    ".bash": "#",
    ".zsh": "#",
    ".yml": "#",
    ".yaml": "#",
    ".toml": "#",
    ".ini": "#",
    ".cfg": "#",
    ".r": "#",
    ".rb": "#",
    ".js": "//",
    ".jsx": "//",
    ".ts": "//",
    ".tsx": "//",
    ".java": "//",
    ".c": "//",
    ".cc": "//",
    ".cpp": "//",
    ".cxx": "//",
    ".h": "//",
    ".hpp": "//",
    ".go": "//",
    ".rs": "//",
    ".php": "//",
    ".swift": "//",
    ".kt": "//",
    ".kts": "//",
    ".scala": "//",
    ".sql": "--",
    ".html": "<!--",
    ".htm": "<!--",
    ".xml": "<!--",
    ".css": "/*",
    ".scss": "/*",
    ".sass": "/*",
}


@dataclass
class _TrackedDocumentState:
    """Latest known text plus a local monotonic version for one file."""

    text: str
    version: int = 1


@dataclass
class _QueuedCompletionRequest:
    """One completion request tracked by the provider.

    The provider only keeps three request slots alive at a time:
    - one debounced request waiting for the timer
    - one active request running on the worker thread
    - one queued "latest" request waiting behind the active one

    This prevents backlog growth when the user types quickly.
    """

    req: dict
    req_id: int
    target: "_CompletionTarget"
    alternative: bool = False
    manual: bool = False


@dataclass(frozen=True)
class _CompletionCacheKey:
    """One normalized key for the LRU completion cache."""

    host: str
    model: str
    temperature: float
    num_predict: int
    single_line: bool
    prompt_prefix: str
    suffix: str


@dataclass(frozen=True)
class _CompletionCycleKey:
    """One normalized key used to group alternative candidates."""

    host: str
    model: str
    temperature: float
    num_predict: int
    single_line: bool
    prompt_prefix: str
    suffix: str


@dataclass(frozen=True)
class _CompletionTarget:
    """Exact editor state a completion request was created for."""

    filename: str
    version: int
    line: int
    column: int
    offset: int
    current_word: str = ""
    insert_line: int | None = None
    insert_column: int | None = None
    insert_offset: int | None = None

    @property
    def anchor(self):
        """Identity of the spot a suggestion is inserted at.

        While ghost text is visible the editor cursor sits after the ghost,
        so a follow-up request reports a different ``offset`` for the same
        logical place. Comparing anchors (file, document version, effective
        insert position) instead of whole targets keeps "ask for another
        candidate" and "user dismissed this spot" stable across that shift.
        """
        insert_offset = (
            self.insert_offset if self.insert_offset is not None else self.offset
        )
        return (self.filename, self.version, insert_offset)

    def to_payload(self):
        """Serialize a target for ghost-text routing."""
        payload = {
            "filename": self.filename,
            "version": self.version,
            "line": self.line,
            "column": self.column,
            "offset": self.offset,
            "current_word": self.current_word,
        }
        if self.insert_line is not None:
            payload["insert_line"] = self.insert_line
        if self.insert_column is not None:
            payload["insert_column"] = self.insert_column
        if self.insert_offset is not None:
            payload["insert_offset"] = self.insert_offset
        return payload


class _CompletionCandidateStore:
    """Remember alternative candidates for one completion target."""

    def __init__(self):
        """Start with no remembered candidates."""
        # Cycle key to its best candidates, as ``{"text", "score"}`` dicts.
        self._entries = {}

    def remember(self, key, text, score):
        """Store one unique candidate text for a cycle key."""
        # Nothing to remember without a key or a text.
        if key is None or not text:
            return

        # Each text is kept once.
        candidates = list(self._entries.get(key, []))
        if any(candidate["text"] == text for candidate in candidates):
            return

        # Keep the four best, highest score first and shorter on ties.
        candidates.append({"text": text, "score": int(score)})
        candidates.sort(key=lambda item: (-item["score"], len(item["text"])))
        self._entries[key] = candidates[:4]

    def texts(self, key):
        """Return the currently known candidate texts for one key."""
        return [item["text"] for item in self._entries.get(key, [])]

    def next_after(self, key, current_text):
        """Return the next remembered candidate after the current one."""
        # Cycling needs at least two candidates.
        candidates = self.texts(key)
        if len(candidates) < 2:
            return ""

        # Wrap around after the last; an unknown current text starts over.
        try:
            index = candidates.index(current_text)
        except ValueError:
            return candidates[0]
        return candidates[(index + 1) % len(candidates)]

    def clear(self):
        """Drop every remembered candidate."""
        self._entries.clear()


class _LatestOnlyCompletionQueue:
    """Keep only the latest relevant completion requests.

    The completion experience must prioritize freshness. Older requests are
    discarded aggressively so that a slow model cannot trap the user behind
    a backlog of obsolete completions.
    """

    def __init__(self):
        """Start with all three slots empty."""
        self._debounced = None
        self._queued = None
        self._active_req_id = None

    @property
    def active_req_id(self):
        """Return the currently active request id, if any."""
        return self._active_req_id

    def replace_debounced(self, request):
        """Store a debounced request, dropping any previous debounced one."""
        dropped = self._debounced
        self._debounced = request
        return dropped

    def pop_debounced(self):
        """Return and clear the current debounced request."""
        request = self._debounced
        self._debounced = None
        return request

    def replace_queued(self, request):
        """Store the newest queued request behind the active one."""
        dropped = self._queued
        self._queued = request
        return dropped

    def pop_queued(self):
        """Return and clear the queued request waiting behind the active one."""
        request = self._queued
        self._queued = None
        return request

    def start_active(self, req_id):
        """Mark a request id as active on the worker thread."""
        self._active_req_id = req_id

    def finish_active(self, req_id):
        """Clear the active slot when the matching request finishes."""
        if self._active_req_id == req_id:
            self._active_req_id = None

    def clear_pending(self, *, automatic_only=False):
        """Drop debounced and queued requests.

        Returns:
            List of request ids that should be answered immediately.
        """
        dropped_ids = []
        # Empty both waiting slots; with ``automatic_only`` a manual request
        # keeps its slot.
        for attribute in ("_debounced", "_queued"):
            request = getattr(self, attribute)
            if request is not None and not (automatic_only and request.manual):
                dropped_ids.append(request.req_id)
                setattr(self, attribute, None)
        return dropped_ids


class _CompletionCache:
    """Small LRU cache for recently-used completion results."""

    _MISSING = object()

    def __init__(self, max_entries=DEFAULT_CACHE_SIZE):
        """Create an empty cache.

        Parameters
        ----------
        max_entries : int
            How many results to keep; at least one.
        """
        # Insertion order is the use order: the oldest entry comes first.
        self._max_entries = max(1, int(max_entries))
        self._entries = OrderedDict()

    def get(self, key):
        """Return one cached completion or ``_MISSING``."""
        if key not in self._entries:
            return self._MISSING

        # Move the entry to the end: it is now the most recently used.
        value = self._entries.pop(key)
        self._entries[key] = value
        return value

    def put(self, key, value):
        """Store one completion result and refresh LRU order."""
        if key in self._entries:
            self._entries.pop(key)

        # Store as the newest entry and evict the oldest beyond the limit.
        self._entries[key] = value
        while len(self._entries) > self._max_entries:
            self._entries.popitem(last=False)

    def clear(self):
        """Drop every cached completion."""
        self._entries.clear()

    def __len__(self):
        """Return the number of cached results.

        Returns
        -------
        int
            The number of entries.
        """
        return len(self._entries)


def _build_completion_backend_cache_id(provider_kind, endpoint, profile_id=""):
    """Return one stable backend identifier for caching and cycling."""
    normalized_kind = str(provider_kind or PROVIDER_KIND_OLLAMA).strip()
    normalized_endpoint = str(endpoint or "").strip()
    normalized_profile_id = str(profile_id or "").strip()
    # A compatible profile is known by its id (its URL may change); without
    # an id, and for Ollama, the endpoint identifies the backend.
    if normalized_kind == PROVIDER_KIND_OPENAI_COMPATIBLE:
        return (
            f"{normalized_kind}:{normalized_profile_id}"
            if normalized_profile_id
            else f"{normalized_kind}:{normalized_endpoint}"
        )
    return f"{normalized_kind}:{normalized_endpoint or DEFAULT_OLLAMA_HOST}"


def _summarize_text_for_log(text, max_chars=80):
    """Return one compact single-line text summary for logs."""
    value = str(text or "").replace("\n", "\\n").replace("\r", "")
    if len(value) <= max_chars:
        return value
    return value[: max_chars - 3] + "..."


def _summarize_target_for_log(target):
    """Return one compact target string for logs."""
    if target is None:
        return "<none>"
    summary = (
        f"{os.path.basename(target.filename)}"
        f":v{target.version}"
        f":L{target.line + 1}:C{target.column + 1}"
        f":offset={target.offset}"
        f":word={target.current_word!r}"
    )
    if target.insert_offset is not None and target.insert_offset != target.offset:
        summary += (
            f":insert=L{(target.insert_line or 0) + 1}"
            f":C{(target.insert_column or 0) + 1}"
            f":offset={target.insert_offset}"
        )
    return summary


def ghost_free_position(offset, ghost_start, ghost_end):
    """Map a cursor offset taken while a ghost is visible to ghost-free space.

    The editor document temporarily contains the ghost text, so Spyder's
    own completion requests report cursor offsets that include it, while
    the provider's tracked document (and every cache/anchor) does not.
    Offsets after the ghost shift back by its length; offsets inside it
    collapse to the ghost start. Returns ``(offset, adjusted)``.
    """
    if (
        ghost_start is None
        or ghost_end is None
        or ghost_start < 0
        or ghost_end <= ghost_start
    ):
        return offset, False
    if offset >= ghost_end:
        return offset - (ghost_end - ghost_start), True
    if offset > ghost_start:
        return ghost_start, True
    return offset, False


def update_visible_ghosts(visible_ghosts, payload):
    """Keep ``{filename: (start, end)}`` in sync from one lifecycle event.

    Every ghost event carries ``ghost_visible`` plus the bounds after the
    event. Without a filename in the payload the state is reset, since at
    most one ghost is ever visible.
    """
    payload = payload or {}
    target = payload.get("target") or {}
    filename = str(target.get("filename", "") or "")
    if "ghost_visible" not in payload:
        return
    if payload.get("ghost_visible") and filename:
        visible_ghosts[filename] = (
            int(payload.get("ghost_start", -1)),
            int(payload.get("ghost_end", -1)),
        )
    elif filename:
        visible_ghosts.pop(filename, None)
    else:
        visible_ghosts.clear()


def line_column_at(text, offset):
    """Return 0-based ``(line, column)`` of a Qt offset in ``text``."""
    index = python_index(text, offset)
    line_start = text.rfind("\n", 0, index) + 1
    return text.count("\n", 0, index), utf16_length(text[line_start:index])


def _resolve_completion_anchor(text, line, column, offset):
    """Return the preferred insertion anchor for one completion request."""
    text = str(text or "")
    offset = max(0, min(int(offset or 0), len(text)))
    line = max(0, int(line or 0))
    column = max(0, int(column or 0))

    line_start = text.rfind("\n", 0, offset) + 1
    current_line_prefix = text[line_start:offset]
    if current_line_prefix.strip():
        return line, column, offset

    if line_start <= 0:
        return line, column, offset

    previous_line_end = line_start - 1
    previous_line_start = text.rfind("\n", 0, previous_line_end) + 1
    previous_line = text[previous_line_start:previous_line_end]
    stripped_previous = previous_line.rstrip()
    if not stripped_previous:
        return line, column, offset

    if PYTHON_BLOCK_START_RE.match(stripped_previous):
        return line, column, offset

    if not PYTHON_CONTINUATION_LINE_RE.match(stripped_previous):
        return line, column, offset

    return (
        max(0, line - 1),
        len(previous_line),
        previous_line_end,
    )


def resolve_completion_backend_settings(
    *,
    chat_provider=PROVIDER_KIND_OLLAMA,
    chat_provider_profile_id="",
    provider_profiles="[]",
    ollama_host=DEFAULT_OLLAMA_HOST,
    openai_compatible_base_url="",
    openai_compatible_api_key="",
):
    """Resolve the active completion backend from plugin config values.

    Completions follow the chat provider: an OpenAI-compatible chat provider
    with a usable profile completes through that endpoint; anything else
    (or a compatible provider without a usable profile) uses Ollama.

    Parameters
    ----------
    chat_provider : str
        The chosen chat provider kind.
    chat_provider_profile_id : str
        The chosen compatible profile, if any.
    provider_profiles : str or list
        The stored profiles (JSON text or a list).
    ollama_host : str
        Ollama URL.
    openai_compatible_base_url, openai_compatible_api_key : str
        The single-endpoint settings, folded into the profiles.

    Returns
    -------
    dict
        ``provider_kind``, ``provider_label``, ``profile_id``, ``endpoint``,
        ``api_key`` and the ``cache_id`` that keys cached completions.
    """
    # Normalize the inputs: empty values mean the Ollama defaults.
    normalized_ollama_host = str(ollama_host or "").strip() or DEFAULT_OLLAMA_HOST
    normalized_provider = (
        str(chat_provider or PROVIDER_KIND_OLLAMA).strip() or PROVIDER_KIND_OLLAMA
    )
    normalized_profile_id = str(chat_provider_profile_id or "").strip()
    profiles = normalize_provider_profiles(
        provider_profiles,
        legacy_base_url=openai_compatible_base_url,
        legacy_api_key=openai_compatible_api_key,
    )

    # A compatible chat provider completes through its profile when one is
    # usable.
    if normalized_provider == PROVIDER_KIND_OPENAI_COMPATIBLE:
        settings = _compatible_backend_settings(profiles, normalized_profile_id)
        if settings is not None:
            return settings

        logger.info(
            "AI completions falling back to Ollama because no enabled "
            "OpenAI-compatible profile is configured"
        )

    # Otherwise Ollama.
    return _ollama_backend_settings(normalized_ollama_host)


def _compatible_backend_settings(profiles, profile_id):
    """Return the backend settings of the preferred compatible profile.

    Parameters
    ----------
    profiles : list of dict
        Normalized provider profiles.
    profile_id : str
        The chosen profile id, possibly empty.

    Returns
    -------
    dict or None
        The settings, or None when no enabled profile has an endpoint.
    """
    preferred = resolve_preferred_profile(profiles, profile_id)
    endpoint = str(preferred.get("base_url", "") or "").strip()
    if not endpoint:
        return None
    profile_id = str(preferred.get("profile_id", "") or "").strip()
    settings = {
        "provider_kind": PROVIDER_KIND_OPENAI_COMPATIBLE,
        "provider_label": str(preferred.get("label", "") or "OpenAI-compatible"),
        "profile_id": profile_id,
        "endpoint": endpoint,
        "api_key": str(preferred.get("api_key", "") or ""),
        # Passed through to the completion client as ``Name: value`` lines.
        "custom_headers": str(preferred.get("custom_headers", "") or ""),
        "cache_id": _build_completion_backend_cache_id(
            PROVIDER_KIND_OPENAI_COMPATIBLE,
            endpoint,
            profile_id=profile_id,
        ),
    }
    logger.info(
        "Resolved AI completion backend: provider=%s profile_id=%s endpoint=%s",
        settings["provider_kind"],
        profile_id or "-",
        settings["endpoint"],
    )
    return settings


def _ollama_backend_settings(ollama_host):
    """Return the backend settings for completions through Ollama.

    Parameters
    ----------
    ollama_host : str
        Normalized Ollama URL.

    Returns
    -------
    dict
        The settings, with no profile and no API key.
    """
    settings = {
        "provider_kind": PROVIDER_KIND_OLLAMA,
        "provider_label": "Ollama",
        "profile_id": "",
        "endpoint": ollama_host,
        "api_key": "",
        "cache_id": _build_completion_backend_cache_id(
            PROVIDER_KIND_OLLAMA,
            ollama_host,
        ),
    }
    logger.info(
        "Resolved AI completion backend: provider=%s endpoint=%s",
        settings["provider_kind"],
        settings["endpoint"],
    )
    return settings


def _clean_completion(raw_text, prefix, suffix=""):
    """Clean a model's raw completion output for inline display.

    Handles four problems that occur with FIM and non-FIM models:
    1. Markdown code fences (```python ... ```) wrapped around the output
    2. Prefix echo (model repeats the prompt before continuing)
    3. Suffix echo (model generates code that already exists below cursor)
    4. Prefix content repetition (model repeats from beginning of file)

    The function aggressively strips artifacts to produce clean code
    that can be inserted directly at the cursor position.

    Args:
        raw_text: The model's raw output.
        prefix: The code before the cursor that was sent as prompt.
        suffix: The code after the cursor. Used to detect when the model
            generates text that already exists below the cursor.

    Returns:
        Clean completion text ready for ghost text display, or "".
    """
    # Nothing to clean.
    if not raw_text:
        return ""

    text = str(raw_text or "")

    # The cleaning steps, in order; each works on the previous one's output.
    text = _strip_leaked_chat_markers(text)
    text = _strip_code_fences(text)
    text = _strip_prefix_echo(text, prefix)
    text = _truncate_at_suffix_echo(text, suffix)
    text = _truncate_at_prefix_repeat(text, prefix)
    cleaned = _trim_blank_lines_and_trailing_spaces(text)

    # A completion that is only the start of the code below the cursor
    # adds nothing.
    if suffix and cleaned and suffix.startswith(cleaned):
        return ""
    return cleaned


def _strip_leaked_chat_markers(text):
    """Cut the completion at the first leaked chat-template marker.

    Parameters
    ----------
    text : str
        Raw completion.

    Returns
    -------
    str
        The text before the first marker found after position 0.
    """
    # --- Step 0: Strip leaked chat-template echoes early ---
    # Some local chat-style fallback outputs append the prompt/template
    # markers after valid code, e.g.:
    #   "b<|endoftext|>Human: Complete the code ..."
    # Keep only the code before those leaked protocol tokens.
    leak_markers = (
        "<|endoftext|>",
        "<|eot_id|>",
        "<|start_header_id|>",
        "Human:",
        "User:",
        "Assistant:",
        "\nHuman:",
        "\nUser:",
        "\nAssistant:",
    )
    leak_positions = [
        position
        for marker in leak_markers
        for position in [text.find(marker)]
        if position > 0
    ]
    if leak_positions:
        text = text[: min(leak_positions)]
    return text


def _strip_code_fences(text):
    """Remove markdown code fences around or inside the completion.

    Parameters
    ----------
    text : str
        Completion text.

    Returns
    -------
    str
        The text without any triple-backtick fence.
    """
    # --- Step 1: Strip markdown code fences ---
    # Pattern A: Full wrapping (```python\n...\n```)
    fence_match = re.match(r"^```\w*\n(.*?)```\s*$", text, re.DOTALL)
    if fence_match:
        text = fence_match.group(1)
    else:
        # Pattern B: Opening fence without closing (```python\n... cut by stop)
        fence_start = re.match(r"^```\w*\n(.*)", text, re.DOTALL)
        if fence_start:
            text = fence_start.group(1)

    # Remove any remaining ``` markers anywhere in the text.
    # These can appear when the model inserts fences mid-output.
    text = re.sub(r"```\w*\n?", "", text)
    return text


def _strip_prefix_echo(text, prefix):
    """Remove the code before the cursor when the model repeats it.

    Parameters
    ----------
    text : str
        Completion text.
    prefix : str
        The code before the cursor.

    Returns
    -------
    str
        The text without a leading copy of the prefix or of its last lines.
    """
    # --- Step 2: Strip prefix echo ---
    # Many models repeat the entire prompt or a suffix of it.

    # Case A: Full prefix echo (most common with non-FIM models)
    if text.startswith(prefix):
        text = text[len(prefix) :]
    else:
        # Case B: Partial echo — model repeats the last N lines of prefix.
        # Try progressively shorter suffixes of the prefix to find the overlap.
        prefix_lines = prefix.split("\n")
        for start_idx in range(len(prefix_lines)):
            partial_prefix = "\n".join(prefix_lines[start_idx:])
            if partial_prefix and text.startswith(partial_prefix):
                text = text[len(partial_prefix) :]
                break
    return text


def _truncate_at_suffix_echo(text, suffix):
    """Cut the completion where it starts repeating the code below the cursor.

    Parameters
    ----------
    text : str
        Completion text.
    suffix : str
        The code after the cursor.

    Returns
    -------
    str
        The lines before the first copy of the suffix's first line.
    """
    # --- Step 3: Detect and remove suffix repetition ---
    # A very common problem: the model generates text that matches code
    # already present below the cursor (the suffix). For example, if the
    # suffix starts with "\nplt.xlabel('Index')", and the model outputs
    # "plt.xlabel('Index')\nplt.ylabel(...)", the entire output is just
    # echoing existing code and should be discarded or truncated.
    if suffix:
        suffix_lines = suffix.strip().split("\n")
        text_lines = text.split("\n")

        if suffix_lines and text_lines:
            # Check if the first non-empty suffix line appears in the
            # completion. If so, truncate the completion at that point.
            # This catches the model generating "continuation" that is
            # actually the existing code below the cursor.
            first_suffix_line = ""
            for sl in suffix_lines:
                if sl.strip():
                    first_suffix_line = sl.strip()
                    break

            # Very short lines (a bracket, "else:") match too easily.
            if first_suffix_line and len(first_suffix_line) > 3:
                for i, line in enumerate(text_lines):
                    if line.strip() == first_suffix_line:
                        # Found suffix echo — keep only lines before it.
                        # If it's the very first line, the entire completion
                        # is suffix echo — return empty.
                        text = "\n".join(text_lines[:i])
                        break
    return text


def _truncate_at_prefix_repeat(text, prefix):
    """Cut the completion where it starts repeating the file from the top.

    Parameters
    ----------
    text : str
        Completion text.
    prefix : str
        The code before the cursor.

    Returns
    -------
    str
        The lines before the first later copy of the prefix's first line.
    """
    # --- Step 4: Detect and remove prefix content repetition ---
    # Some models output the continuation AND then repeat the whole file.
    # Detect this by checking if the text contains content that already
    # exists in the prefix. If so, truncate at the repetition point.
    prefix_lines = prefix.strip().split("\n") if prefix.strip() else []
    if len(prefix_lines) >= 2:
        # Look for the first line of the prefix appearing in the completion.
        # This signals the model started repeating the file from the top.
        first_prefix_line = prefix_lines[0].strip()
        if first_prefix_line:
            text_lines = text.split("\n")
            for i, line in enumerate(text_lines):
                if i > 0 and line.strip() == first_prefix_line:
                    # Found the start of a repetition — truncate here
                    text = "\n".join(text_lines[:i])
                    break
    return text


def _trim_blank_lines_and_trailing_spaces(text):
    """Drop blank lines at both ends and spaces at the end of every line.

    Parameters
    ----------
    text : str
        Completion text.

    Returns
    -------
    str
        The trimmed text; the first line keeps its indentation.
    """
    # --- Step 5: Clean up whitespace ---
    # Remove leading blank lines but preserve indentation on the first
    # non-blank line (important for code blocks inside functions)
    lines = text.split("\n")
    while lines and not lines[0].strip():
        lines.pop(0)
    # Remove trailing blank lines
    while lines and not lines[-1].strip():
        lines.pop()

    # Remove trailing whitespace from each line. This almost never helps
    # a ghost suggestion and often creates ugly visual padding.
    lines = [line.rstrip() for line in lines]

    return "\n".join(lines).rstrip()


_GENERIC_COMPLETION_MODEL_NAMES = {
    "",
    "completion-model",
    "fake/completion-model",
    "fake",
}


def _short_completion_model_label(model_name):
    """Return a readable short label for the active completion model."""
    normalized = str(model_name or "").strip()
    if not normalized:
        return "unconfigured"
    tail = normalized.split("/")[-1]
    return tail.split(":")[0] or normalized


def _build_completion_path_marker(filename):
    """Return a small path marker that improves completion prompt quality."""
    basename = os.path.basename(filename or "") or "untitled"
    extension = os.path.splitext(basename)[1].lower()
    marker = _COMMENT_MARKERS_BY_EXTENSION.get(extension, "#")

    if marker == "<!--":
        return f"<!-- Path: {basename} -->"
    if marker == "/*":
        return f"/* Path: {basename} */"
    return f"{marker} Path: {basename}"


def _render_related_snippet_block(filename, excerpt, matched_terms=()):
    """Render one small related-file snippet as prompt-safe comments."""
    marker = _build_completion_path_marker(filename)
    extension = os.path.splitext(filename or "")[1].lower()
    comment = _COMMENT_MARKERS_BY_EXTENSION.get(extension, "#")
    lines = [f"{marker} related context"]
    if matched_terms:
        lines.append(f"{comment} matched terms: {', '.join(matched_terms)}")
    for line in str(excerpt or "").splitlines():
        if comment == "<!--":
            lines.append(f"<!-- {line} -->")
        elif comment == "/*":
            lines.append(f"/* {line} */")
        else:
            lines.append(f"{comment} {line}")
    return "\n".join(lines)


def _render_avoid_texts_block(filename, avoid_texts):
    """Render a short commented list of candidates to avoid repeating."""
    if not avoid_texts:
        return ""

    marker = _build_completion_path_marker(filename)
    extension = os.path.splitext(filename or "")[1].lower()
    comment = _COMMENT_MARKERS_BY_EXTENSION.get(extension, "#")
    lines = [f"{marker} avoid repeating these exact completions"]
    for item in avoid_texts[:3]:
        for line in str(item or "").splitlines():
            if comment == "<!--":
                lines.append(f"<!-- avoid: {line} -->")
            elif comment == "/*":
                lines.append(f"/* avoid: {line} */")
            else:
                lines.append(f"{comment} avoid: {line}")
    return "\n".join(lines)


def _build_prompt_prefix(filename, prefix, related_snippets=None, avoid_texts=None):
    """Prepend lightweight path and neighbor-context markers to the prompt."""
    marker = _build_completion_path_marker(filename)
    blocks = [marker]
    for snippet in related_snippets or ():
        blocks.append(
            _render_related_snippet_block(
                snippet.filename,
                snippet.excerpt,
                matched_terms=snippet.matched_terms,
            )
        )
    avoid_block = _render_avoid_texts_block(filename, avoid_texts or ())
    if avoid_block:
        blocks.append(avoid_block)
    blocks.append(prefix or "")
    return "\n".join(blocks).rstrip("\n") + "\n" * (0 if prefix else 1)


def _looks_like_valid_middle_of_line_suffix(suffix):
    """Return True when the rest of the current line is light punctuation."""
    current_line_suffix = (suffix or "").split("\n", 1)[0]
    if not current_line_suffix.strip():
        return True
    return bool(MIDDLE_OF_LINE_ALLOWED_SUFFIX_RE.fullmatch(current_line_suffix))


def _should_allow_multiline_completion(prefix):
    """Allow multiline completions only in block-like contexts."""
    current_line = prefix.rsplit("\n", 1)[-1]
    if not current_line.strip():
        lines = prefix.splitlines()
        for line in reversed(lines):
            stripped = line.rstrip()
            if stripped.strip():
                return True

    lines = prefix.splitlines()
    for line in reversed(lines):
        stripped = line.rstrip()
        if stripped.strip():
            if PYTHON_BLOCK_START_RE.match(stripped):
                return True
            if stripped.endswith(("(", "[", "{", "\\")):
                return True
            return False
    return False


def _completion_already_in_document(completion_text, suffix):
    """Return True when the generated text already exists after the cursor."""
    if not completion_text:
        return False

    normalized_completion = completion_text.rstrip()
    if not normalized_completion:
        return False

    return (suffix or "").startswith(normalized_completion)


def _trim_suffix_overlap(completion_text, suffix):
    """Trim one trailing overlap between the completion and document suffix."""
    if not completion_text or not suffix:
        return completion_text

    max_overlap = min(len(completion_text), len(suffix))
    for overlap_size in range(max_overlap, 0, -1):
        if completion_text[-overlap_size:] == suffix[:overlap_size]:
            trimmed = completion_text[:-overlap_size]
            return trimmed.rstrip()

    return completion_text


def _looks_repetitive_completion(completion_text):
    """Return True when a completion is mostly repetition noise."""
    if not completion_text:
        return False

    stripped = completion_text.strip()
    if not stripped:
        return False

    lines = [line.strip() for line in stripped.splitlines() if line.strip()]
    if len(lines) >= 3 and len(set(lines)) == 1:
        return True

    tokens = re.findall(r"\S+", stripped)
    if len(tokens) >= 4 and len(set(tokens)) == 1:
        return True

    return False


def _strip_current_line_prefix_replay(completion_text, prefix):
    """Strip one echoed current-line prefix from the start of a completion."""
    text = str(completion_text or "")
    prefix_text = str(prefix or "")
    if not text or not prefix_text:
        return text

    current_line = prefix_text.rsplit("\n", 1)[-1]
    if not current_line.strip():
        return text

    overlap = current_line
    if text.startswith(overlap):
        return text[len(overlap) :].lstrip()

    stripped_overlap = current_line.lstrip()
    if (
        stripped_overlap
        and stripped_overlap != overlap
        and text.startswith(stripped_overlap)
    ):
        return text[len(stripped_overlap) :].lstrip()

    return text


def _strip_recent_prefix_replay(completion_text, prefix):
    """Strip a leading block that simply replays recent prefix lines.

    This catches completions like:
        result = a + b + c + d
        result = result * 2
        ...

    when the same contiguous block already appears immediately above the
    cursor and the suggestion should continue from there instead.
    """
    text = _strip_current_line_prefix_replay(completion_text, prefix)
    prefix_text = str(prefix or "")
    if not text or not prefix_text:
        return text

    completion_lines = text.splitlines(True)
    prefix_lines = prefix_text.splitlines(True)
    if not completion_lines or not prefix_lines:
        return text

    def _normalize_line(line):
        """Return the line without its line ending and trailing spaces."""
        return str(line or "").rstrip()

    normalized_completion = [_normalize_line(line) for line in completion_lines]
    normalized_prefix = [_normalize_line(line) for line in prefix_lines]
    max_shared = min(len(normalized_completion), len(normalized_prefix), 32)

    def _significant_count(lines):
        """Return how many of ``lines`` are not blank."""
        return sum(1 for line in lines if line.strip())

    # Find the longest block (up to 32 lines) that the completion starts
    # with and the prefix ends with.
    best_shared = 0
    for shared in range(max_shared, 0, -1):
        completion_head = normalized_completion[:shared]
        prefix_tail = normalized_prefix[-shared:]
        if completion_head != prefix_tail:
            continue

        significant_head = [line for line in completion_head if line.strip()]
        if not significant_head:
            continue

        # Two or more repeated non-blank lines are a replay.
        if len(significant_head) >= 2:
            best_shared = shared
            break

        # A single repeated line counts only when it is long and the
        # completion goes on after it.
        repeated_line = significant_head[0].strip()
        remainder_significant = _significant_count(normalized_completion[shared:])
        if len(repeated_line) >= 20 and remainder_significant >= 1:
            best_shared = shared
            break

    if not best_shared:
        return text

    stripped = "".join(completion_lines[best_shared:])
    stripped = stripped.lstrip("\n")
    return stripped.rstrip()


def _looks_like_invalid_blank_line_operator_continuation(
    text,
    target,
    completion_text,
):
    """Reject bare operator continuations on a fresh blank line.

    Example to reject:
        result = a + b + c + d
        + e + f

    That only makes sense when the insertion anchor was already moved back to
    the unfinished previous line, or when the previous line is a real Python
    continuation. On a new blank line after a complete statement, it is noise.
    """
    if not text or not completion_text or target is None:
        return False

    if target.insert_offset is not None and target.insert_offset != target.offset:
        return False

    offset = max(0, min(int(target.offset or 0), len(text)))
    line_start = text.rfind("\n", 0, offset) + 1
    current_line_prefix = text[line_start:offset]
    if current_line_prefix.strip():
        return False

    if line_start <= 0:
        return False

    previous_line_end = line_start - 1
    previous_line_start = text.rfind("\n", 0, previous_line_end) + 1
    previous_line = text[previous_line_start:previous_line_end].rstrip()
    if not previous_line.strip():
        return False

    if PYTHON_BLOCK_START_RE.match(previous_line):
        return False

    if PYTHON_CONTINUATION_LINE_RE.match(previous_line):
        return False

    normalized = str(completion_text or "").lstrip()
    if not normalized:
        return False

    return bool(_LEADING_OPERATOR_CONTINUATION_RE.match(normalized))


def _finalize_completion_text(completion_text, suffix, prefix=""):
    """Apply final overlap and repetition filters before ghost display."""
    normalized = _strip_recent_prefix_replay(completion_text, prefix)

    if _completion_already_in_document(normalized, suffix):
        return "", "duplicate"

    trimmed = _trim_suffix_overlap(normalized, suffix)
    if not trimmed:
        return "", "overlap"

    if _looks_repetitive_completion(trimmed):
        return "", "repetition"

    return trimmed, None


# ---------------------------------------------------------------------------
# CompletionWorker — runs on a background QThread
# ---------------------------------------------------------------------------


class CompletionWorker(QObject):
    """Background worker that calls OllamaClient.generate_completion().

    Lives on a dedicated QThread to avoid blocking the Qt main thread.
    Receives completion requests via sig_perform_completion and emits
    results via sig_completion_ready.

    Signals:
        sig_completion_ready(int, list): (req_id, completion_items)
            Emitted when a completion finishes successfully.
        sig_error(int, str): Emitted on connection or model errors.
    """

    # Input signal: dispatched from the main thread via QTimer debounce
    # Args: (req_id, model, prefix, suffix, options)
    sig_perform_completion = Signal(int, str, str, str, dict)
    sig_update_backend_settings = Signal(dict)
    # sig_warm_up(backend settings incl. "model") — load the model off the
    # main thread; sig_warm_up_done(settings, ok, detail) reports the outcome.
    sig_warm_up = Signal(dict)
    sig_warm_up_done = Signal(dict, bool, str)
    # Output signals: consumed by the provider on the main thread
    # sig_completion_ready(req_id, completion_text, suffix) — text for ghost display
    sig_completion_ready = Signal(int, str, str)
    sig_error = Signal(int, str)

    def __init__(self, backend_settings=None):
        """Create the worker and move it to its own thread.

        Parameters
        ----------
        backend_settings : dict, optional
            ``provider_kind``, ``endpoint`` and ``api_key`` of the backend;
            local Ollama when not given.
        """
        super().__init__()
        self._backend_settings = dict(
            backend_settings
            or {
                "provider_kind": PROVIDER_KIND_OLLAMA,
                "endpoint": DEFAULT_OLLAMA_HOST,
                "api_key": "",
            }
        )
        self._client = None  # Created lazily on the worker thread
        self._client_signature = None

        # QThread setup: moveToThread so slots run on the worker thread
        self._thread = QThread()
        self.moveToThread(self._thread)
        self._thread.started.connect(self._on_thread_started)

        # Connect input signal to the processing slot
        self.sig_perform_completion.connect(self._handle_completion)
        self.sig_update_backend_settings.connect(self._handle_update_backend_settings)
        self.sig_warm_up.connect(self._handle_warm_up)

    # --- Thread lifecycle ---

    def start(self):
        """Start the background thread."""
        if not self._thread.isRunning():
            logger.info("Starting AI completion worker thread")
            self._thread.start()

    def stop(self):
        """Stop the background thread and wait for it to finish."""
        if self._thread.isRunning():
            logger.info("Stopping AI completion worker thread")
            self._thread.quit()
            self._thread.wait(5000)  # 5s timeout to avoid hanging on exit

    @Slot()
    def _on_thread_started(self):
        """Initialize the OllamaClient on the worker thread.

        The client is created here (not in __init__) because httpx
        connection pools are thread-local and must be created on the
        thread that will use them.
        """
        self._client = None
        self._client_signature = None
        logger.info("AI completion worker thread started")

    # --- Completion handling ---

    @Slot(int, str, str, str, dict)
    def _handle_completion(self, req_id, model, prefix, suffix, options):
        """Process a completion request on the worker thread.

        Calls the Ollama FIM API and converts the result to Spyder
        completion items. Emits sig_completion_ready on success or
        sig_error on failure.

        Args:
            req_id: Request ID for correlating with the response.
            model: Ollama model name.
            prefix: Code before the cursor.
            suffix: Code after the cursor.
            options: Model parameters (temperature, num_predict, etc.).
        """
        try:
            # Separate the routing entries the provider packed into the
            # options from the generation options the model gets.
            (
                client_options,
                single_line,
                provider_kind,
                endpoint,
                api_key,
                custom_headers,
            ) = self._split_request_options(options)
            logger.info(
                "Completion worker starting req_id=%d provider=%s endpoint=%s "
                "model=%s single_line=%s prefix_chars=%d suffix_chars=%d "
                "temperature=%s num_predict=%s",
                req_id,
                provider_kind,
                endpoint or self._backend_settings.get("endpoint", ""),
                model,
                single_line,
                len(prefix or ""),
                len(suffix or ""),
                client_options.get("temperature"),
                client_options.get("num_predict"),
            )
            client = self._get_client(
                provider_kind, endpoint, api_key, custom_headers
            )

            # Call the Ollama FIM API (blocking, but we're on a worker thread)
            raw_text = client.generate_completion(
                model=model,
                prefix=prefix,
                suffix=suffix,
                options=client_options,
                single_line=single_line,
            )

            # Clean the answer and send it to the provider.
            self._emit_cleaned_completion(req_id, raw_text, prefix, suffix)

        except Exception as e:
            # Any failure is reported for this request; the worker goes on.
            logger.warning("Completion request %d failed: %s", req_id, e)
            self.sig_error.emit(req_id, str(e))

    def _split_request_options(self, options):
        """Take the routing entries out of one request's options.

        The provider sends the backend and the line mode as private
        ``_``-prefixed entries; they must not reach the model.

        Parameters
        ----------
        options : dict or None
            Options as sent by the provider.

        Returns
        -------
        tuple
            ``(client_options, single_line, provider_kind, endpoint,
            api_key, custom_headers)``; endpoint, key and headers default
            to the worker's settings.
        """
        client_options = dict(options or {})
        single_line = bool(client_options.pop("_single_line", False))
        provider_kind = str(client_options.pop("_provider_kind", PROVIDER_KIND_OLLAMA))
        endpoint = str(
            client_options.pop(
                "_provider_endpoint",
                self._backend_settings.get("endpoint", ""),
            )
            or ""
        )
        api_key = str(
            client_options.pop(
                "_provider_api_key",
                self._backend_settings.get("api_key", ""),
            )
            or ""
        )
        custom_headers = str(
            client_options.pop(
                "_provider_custom_headers",
                self._backend_settings.get("custom_headers", ""),
            )
            or ""
        )
        return (
            client_options,
            single_line,
            provider_kind,
            endpoint,
            api_key,
            custom_headers,
        )

    def _emit_cleaned_completion(self, req_id, raw_text, prefix, suffix):
        """Clean a raw model answer and emit it for ghost display.

        Parameters
        ----------
        req_id : int
            Request id.
        raw_text : str or None
            The model's answer.
        prefix, suffix : str
            Code before and after the cursor.
        """
        # Clean the response: strip prefix echo, suffix echo, markdown
        # fences, and repeated content. Pass the suffix so we can detect
        # when the model just echoes the code below the cursor.
        completion_text = _clean_completion(raw_text or "", prefix, suffix)
        logger.info(
            "Completion worker finished req_id=%d raw_chars=%d cleaned_chars=%d raw_preview=%r cleaned_preview=%r",
            req_id,
            len(raw_text or ""),
            len(completion_text or ""),
            _summarize_text_for_log(raw_text, max_chars=120),
            _summarize_text_for_log(completion_text, max_chars=120),
        )

        if not completion_text:
            # Empty completion — emit empty string so provider doesn't hang
            logger.info(
                "Completion worker produced an empty completion for req_id=%d",
                req_id,
            )
            self.sig_completion_ready.emit(req_id, "", suffix)
            return

        # Emit the completion text + suffix for ghost text display.
        # The suffix is passed through so the provider can do final
        # validation if needed.
        self.sig_completion_ready.emit(req_id, completion_text, suffix)

    def update_backend_settings(self, settings):
        """Update the completion backend settings from the main thread."""
        logger.info(
            "Queueing AI completion backend refresh on worker thread: provider=%s endpoint=%s",
            (settings or {}).get("provider_kind", "-"),
            (settings or {}).get("endpoint", ""),
        )
        self.sig_update_backend_settings.emit(dict(settings or {}))

    @Slot(dict)
    def _handle_warm_up(self, settings):
        """Load the completion model on the worker thread.

        Runs through the same queued-signal path as completions, so a
        completion requested during the load simply waits behind it (the
        model has to load either way). Only Ollama needs this; hosted
        OpenAI-compatible endpoints have no local model to load.
        """
        settings = dict(settings or {})
        model = str(settings.get("model", "") or "")
        provider_kind = str(settings.get("provider_kind", PROVIDER_KIND_OLLAMA))
        if not model or provider_kind != PROVIDER_KIND_OLLAMA:
            self.sig_warm_up_done.emit(settings, True, "warm-up not needed")
            return
        try:
            client = self._get_client(
                provider_kind,
                settings.get("endpoint", ""),
                settings.get("api_key", ""),
                settings.get("custom_headers", ""),
            )
            elapsed = client.warm_up(model)
        except Exception as error:
            logger.warning(
                "AI completion model warm-up failed for %s: %s", model, error
            )
            self.sig_warm_up_done.emit(settings, False, str(error))
            return
        self.sig_warm_up_done.emit(settings, True, f"loaded in {elapsed:.1f}s")

    @Slot(dict)
    def _handle_update_backend_settings(self, settings):
        """Update the worker-owned backend settings on the worker thread."""
        self._backend_settings = dict(settings or {})
        self._close_client()
        logger.info(
            "AI completion worker backend refreshed: provider=%s endpoint=%s",
            self._backend_settings.get("provider_kind", "-"),
            self._backend_settings.get("endpoint", ""),
        )

    def _close_client(self):
        """Release the current client's connection pool, if any."""
        closer = getattr(self._client, "close", None)
        if callable(closer):
            closer()
        self._client = None
        self._client_signature = None

    def _get_client(self, provider_kind, endpoint, api_key, custom_headers=""):
        """Return a backend client matching the requested endpoint."""
        # The headers are part of the signature so an edited header field
        # rebuilds the client instead of reusing the old one.
        signature = (
            str(provider_kind or PROVIDER_KIND_OLLAMA),
            str(endpoint or ""),
            str(api_key or ""),
            str(custom_headers or ""),
        )
        if self._client is not None and self._client_signature == signature:
            logger.debug(
                "Reusing AI completion client for provider=%s endpoint=%s",
                provider_kind,
                endpoint,
            )
            return self._client

        self._close_client()
        if provider_kind == PROVIDER_KIND_OPENAI_COMPATIBLE:
            self._client = OpenAICompatibleCompletionClient(
                base_url=endpoint,
                api_key=api_key,
                custom_headers=custom_headers,
            )
        else:
            self._client = OllamaClient(host=endpoint or DEFAULT_OLLAMA_HOST)
        self._client_signature = signature
        logger.info(
            "Created AI completion client for provider=%s endpoint=%s",
            provider_kind,
            endpoint or DEFAULT_OLLAMA_HOST,
        )
        return self._client


# ---------------------------------------------------------------------------
# AIChatCompletionProvider — Spyder completion provider
# ---------------------------------------------------------------------------


# The status tooltip's counter for each reason an answer was filtered out.
FILTER_REASON_METRICS = {
    "duplicate": "filtered_duplicate",
    "repetition": "filtered_repetition",
    "overlap": "filtered_overlap",
}


def _completions_off_for(get_conf, manual):
    """Return whether the settings now forbid answering a request.

    Parameters
    ----------
    get_conf : callable
        The provider's configuration reader.
    manual : bool
        Whether the user asked for this suggestion.

    Returns
    -------
    bool
        True when completions are off, or only manual ones are allowed and
        this request is automatic.
    """
    return (
        not get_conf("completions_enabled")
        or get_conf("completion_manual_only", False)
        and not manual
    )


class AIChatCompletionProvider(SpyderCompletionProvider):
    """SpyderCompletionProvider for AI inline ghost text completions.

    Integrates with Spyder's completion system for file tracking (DID_OPEN,
    DID_CHANGE) but renders completions as ghost text overlays instead of
    the standard dropdown. Uses Ollama's FIM (Fill-in-Middle) API with a
    dedicated background worker thread.

    Key features:
    - Ghost text display (Cursor/VS Code Copilot style, Tab to accept)
    - Debounced requests (100ms by default) to avoid overwhelming the model
    - Stale request detection (only latest request is delivered)
    - Separate from the chat plugin (independent worker, config, lifecycle)
    - Configurable model, temperature, and token limits

    Entry point: spyder.completions → ai_chat

    Signals:
        sig_ghost_text_ready(str, str, dict): (filename, completion_text, target)
            Emitted when a completion is ready for ghost text display.
            The plugin connects this to the active editor's GhostTextManager.
    """

    # Custom signal for ghost text — emitted instead of sending to dropdown.
    # (filename, completion_text, target_dict) — the plugin routes this to
    # the right editor and validates the cursor target before display.
    sig_ghost_text_ready = Signal(str, str, dict)

    # --- Provider identity ---
    COMPLETION_PROVIDER_NAME = COMPLETION_PROVIDER_NAME
    DEFAULT_ORDER = 2  # After LSP (order=1), so LSP completions take priority
    SLOW = True  # Hint to Spyder that this provider may have variable latency

    # --- Status bar ---
    # Shows "AI: model-name" / "AI: disabled" / "AI: offline" in Spyder's status bar
    STATUS_BAR_CLASSES = [AIChatCompletionStatus]

    # --- Configuration ---
    CONF_VERSION = "0.1.0"
    # FLAT format: list of (option_name, default_value) tuples.
    # This is the format required by SpyderCompletionProvider (NOT the dict
    # format used by SpyderDockablePlugin).
    CONF_DEFAULTS = list(COMPLETION_PROVIDER_CONF_DEFAULTS)

    def __init__(self, parent, config):
        """Set up tracking, timers, caches and the background worker.

        Parameters
        ----------
        parent : QObject
            Spyder's completion plugin.
        config : dict
            The provider's configuration, as Spyder passes it.
        """
        super().__init__(parent, config)

        # --- File content tracking ---
        # Mirrors the document text for each open file. Updated via
        # DID_OPEN / DID_CHANGE events so we always have the latest
        # content for prefix/suffix extraction.
        self._document_states = {}
        # Latest completion target requested for each filename.
        self._latest_target_by_filename = {}

        # --- Debouncing ---
        # QTimer single-shot to coalesce rapid keystrokes into one request.
        # Each new DOCUMENT_COMPLETION restarts the timer; only the last
        # one fires after the debounce interval.
        self._debounce_timer = QTimer()
        self._debounce_timer.setSingleShot(True)
        self._debounce_timer.timeout.connect(self._debounce_fire)

        # Per-request bookkeeping, caches and ghost state.
        self._init_request_tracking()
        # Counters shown in the status tooltip.
        self._metrics = self._new_metrics()
        self._current_status_text = "AI: idle"

        # --- Background worker ---
        self._init_worker()

        # --- State ---
        self._started = False

    def _init_request_tracking(self):
        """Create the queues, caches and per-request maps of the provider."""
        # Keep only the freshest requests instead of letting stale work
        # pile up behind the worker thread.
        self._request_queue = _LatestOnlyCompletionQueue()
        # Track exact request targets so responses can be matched against
        # the current editor state before ghost text is shown.
        self._req_targets = {}
        self._req_cache_keys = {}
        self._req_cycle_keys = {}
        self._req_related_terms = {}
        self._req_manual = {}
        self._req_revisions = {}
        # Bumped when the backend changes, so answers from the old backend
        # are recognized and dropped.
        self._backend_revision = 0
        # Finished completions by cursor context, and every candidate seen
        # at a spot (for cycling through alternatives).
        self._completion_cache = _CompletionCache()
        self._candidate_store = _CompletionCandidateStore()
        self._shown_candidates = {}
        # {filename: (ghost_start, ghost_end)} for ghosts currently in an
        # editor document, maintained from ghost lifecycle events.
        self._visible_ghosts = {}
        # Spots where the person dismissed a suggestion on purpose.
        self._dismissed_targets = {}

    @staticmethod
    def _new_metrics():
        """Return the completion counters, all at zero.

        Returns
        -------
        dict
            Counter name to count, for requests, cache use, acceptances,
            dismissals, filters and errors.
        """
        return {
            "requests_received": 0,
            "skipped": 0,
            "debounced_dropped": 0,
            "queued_dropped": 0,
            "dispatched": 0,
            "warm_ups": 0,
            "cache_hits": 0,
            "cache_misses": 0,
            "shown": 0,
            "accepted": 0,
            "accepted_full": 0,
            "accepted_word": 0,
            "accepted_line": 0,
            "typed_advances": 0,
            "cycled": 0,
            "alternatives_requested": 0,
            "dismissed_escape": 0,
            "dismissed_backspace": 0,
            "dismissed_typing": 0,
            "dismissed_cursor_move": 0,
            "dismissed_popup_visible": 0,
            "suppressed_popup_visible": 0,
            "neighbor_context_hits": 0,
            "stale_discarded": 0,
            "filtered_duplicate": 0,
            "filtered_repetition": 0,
            "filtered_overlap": 0,
            "errors": 0,
            "offline_errors": 0,
        }

    def _init_worker(self):
        """Create the background worker and the model warm-up state."""
        self._worker = CompletionWorker(
            backend_settings=self._resolve_completion_backend_settings()
        )

        # Connect worker output to our response handler
        self._worker.sig_completion_ready.connect(self._on_completion_ready)
        self._worker.sig_error.connect(self._on_completion_error)
        self._worker.sig_warm_up_done.connect(self._on_warm_up_done)
        # Model currently being loaded, or "" when idle. Late results for a
        # model the user already switched away from are ignored.
        self._warming_model = ""
        self._warming_request = None
        self._last_warm_up_detail = ""
        # Runtime-only replacement when the configured completion model is
        # not installed but the chat model is (never written to config).
        self._model_fallback = ""
        # (endpoint, model) that finished loading; unchanged settings do not
        # trigger another load.
        self._warmed_signature = None
        # Settings changes arrive in bursts (host, provider, model...); one
        # warm-up per burst is enough and keeps the worker queue short for
        # the completion that usually follows.
        self._warm_up_timer = QTimer(self)
        self._warm_up_timer.setSingleShot(True)
        self._warm_up_timer.setInterval(250)
        self._warm_up_timer.timeout.connect(self._dispatch_model_warm_up)

    # --- SpyderCompletionProvider required methods ---

    def get_name(self):
        """Human-readable provider name for UI and logs."""
        return "AI Chat"

    def start(self):
        """Initialize the provider and start the background worker.

        Called by Spyder's CompletionPlugin during startup. Must emit
        sig_provider_ready when the provider is ready to handle requests.
        """
        if self._started:
            return

        # The completion provider can start before the chat plugin; make
        # sure the package log file exists either way.
        configure_package_logging()
        enabled = self.get_conf("completions_enabled")
        if not enabled:
            logger.info("AI completions disabled in config, not starting worker")
            self._update_status("AI: disabled")
            # Still emit provider_ready so Spyder doesn't block on us
            self.sig_provider_ready.emit(self.COMPLETION_PROVIDER_NAME)
            self._started = True
            return

        # Start the background worker thread
        self._worker.start()
        self._started = True

        # Show the active model name in the status bar, then load the model
        # so the first completion does not pay the cold start.
        backend_settings = self._resolve_completion_backend_settings()
        self._update_status(self._ready_status_text(backend_settings))
        self._request_model_warm_up(backend_settings)

        logger.info(
            "AI completion provider started: model=%s provider=%s endpoint=%s "
            "temperature=%s max_tokens=%s debounce_ms=%s",
            self.get_conf("completion_model"),
            backend_settings["provider_kind"],
            backend_settings["endpoint"],
            self.get_conf("completion_temperature"),
            self.get_conf("completion_max_tokens"),
            self.get_conf("debounce_ms"),
        )
        self.sig_provider_ready.emit(self.COMPLETION_PROVIDER_NAME)

    def shutdown(self):
        """Stop the provider and clean up the background worker."""
        if not self._started:
            return

        self._debounce_timer.stop()
        self._worker.stop()
        self._started = False
        self._document_states.clear()
        self._latest_target_by_filename.clear()
        self._req_targets.clear()
        self._req_manual.clear()
        self._req_revisions.clear()
        self._req_cache_keys.clear()
        self._req_cycle_keys.clear()
        self._req_related_terms.clear()
        self._drop_cached_completions()
        self._visible_ghosts.clear()
        self._dismissed_targets.clear()
        logger.info("AI completion provider shut down")

    def send_request(self, language, req_type, req, req_id):
        """Handle completion requests from Spyder's editor.

        Routes different request types to appropriate handlers:
        - DID_OPEN: Store initial file content
        - DID_CHANGE: Update stored file content
        - DOCUMENT_COMPLETION: Debounce and dispatch to worker

        Args:
            language: Programming language (e.g., "Python").
            req_type: Request type from CompletionRequestTypes.
            req: Request dict with file, text, offset, etc.
            req_id: Unique request ID for response correlation.
        """
        if req_type == CompletionRequestTypes.DOCUMENT_DID_OPEN:
            # Store the initial file content for later prefix/suffix extraction
            self._track_opened_document(req)

        elif req_type == CompletionRequestTypes.DOCUMENT_DID_CHANGE:
            # Update the stored file content with the latest version
            self._track_changed_document(req)

        elif req_type == CompletionRequestTypes.DOCUMENT_DID_CLOSE:
            # Forget everything kept for a closed file.
            self._forget_closed_document(req)

        elif req_type == CompletionRequestTypes.DOCUMENT_COMPLETION:
            # Completion request — debounce to avoid spamming the model
            logger.info(
                "Received AI completion request req_id=%d file=%s line=%s column=%s offset=%s current_word=%r",
                req_id,
                req.get("file", ""),
                req.get("line", ""),
                req.get("column", ""),
                req.get("offset", ""),
                req.get("current_word", ""),
            )
            self._handle_completion_request(req, req_id)

    def _track_opened_document(self, req):
        """Start tracking the text of a newly opened file.

        Parameters
        ----------
        req : dict
            The DID_OPEN request with ``file`` and ``text``.
        """
        filename = req.get("file", "")
        text = req.get("text", "")
        if filename:
            self._document_states[filename] = _TrackedDocumentState(
                text=text,
                version=1,
            )
            # A new text makes earlier dismissals meaningless.
            self._dismissed_targets.pop(filename, None)
            logger.debug(
                "DID_OPEN: tracked %s (version=%d, %d chars)",
                filename,
                1,
                len(text),
            )

    def _track_changed_document(self, req):
        """Store the new text of a changed file and bump its version.

        Parameters
        ----------
        req : dict
            The DID_CHANGE request with ``file`` and ``text``.
        """
        filename = req.get("file", "")
        text = req.get("text", "")
        if filename:
            # The same text again keeps its version, so requests made for
            # it stay valid; a new text gets the next version.
            previous = self._document_states.get(filename)
            if previous is not None and previous.text == text:
                version = previous.version
                logger.info(
                    "DID_CHANGE received unchanged text for %s; preserving version=%d",
                    filename,
                    version,
                )
            else:
                version = 1 if previous is None else previous.version + 1
            self._document_states[filename] = _TrackedDocumentState(
                text=text,
                version=version,
            )
            self._dismissed_targets.pop(filename, None)
            logger.debug(
                "DID_CHANGE: tracked %s (version=%d, %d chars)",
                filename,
                version,
                len(text),
            )

    def _forget_closed_document(self, req):
        """Drop the text, targets and ghost state of a closed file.

        Parameters
        ----------
        req : dict
            The DID_CLOSE request with ``file``.
        """
        filename = req.get("file", "")
        if filename:
            self._document_states.pop(filename, None)
            self._latest_target_by_filename.pop(filename, None)
            self._shown_candidates.pop(filename, None)
            self._visible_ghosts.pop(filename, None)
            self._dismissed_targets.pop(filename, None)

    def start_completion_services_for_language(self, language):
        """Return True for all languages — AI completions are language-agnostic."""
        return True

    # --- Debouncing ---

    def _handle_completion_request(self, req, req_id):
        """Debounce a completion request.

        Stores the request and restarts the debounce timer. Only the
        last request within the debounce window will be dispatched
        to the worker.

        Args:
            req: DOCUMENT_COMPLETION request dict.
            req_id: Unique request ID.
        """
        self._increment_metric("requests_received")
        target = self._build_completion_target(req)
        if target is None:
            logger.info(
                "Dropping AI completion req_id=%d because no filename was provided",
                req_id,
            )
            self._emit_empty_response(req_id)
            return

        self._latest_target_by_filename[target.filename] = target
        logger.info(
            "Queueing debounced AI completion req_id=%d target=%s",
            req_id,
            _summarize_target_for_log(target),
        )

        # Requests the settings rule out are answered empty at once.
        if self._drop_unwanted_automatic_request(req_id):
            return

        # A repeated request at a visible suggestion shows the next
        # remembered candidate instead of asking the model.
        if self._try_cycle_visible_candidate(target, req_id):
            return

        # A request at the spot of a visible suggestion asks for a
        # different one.
        alternative = self._should_request_alternative(target)
        if alternative:
            self._increment_metric("alternatives_requested")

        # Wait for typing to pause before the request goes out.
        self._queue_debounced_request(req, req_id, target, alternative)

    def _drop_unwanted_automatic_request(self, req_id):
        """Answer an automatic request empty when the settings rule it out.

        Parameters
        ----------
        req_id : int
            Request id.

        Returns
        -------
        bool
            True when the request was dropped.
        """
        # Spyder asks for completions as the user types. In manual-only
        # mode that is not a request from the user, and it has to be
        # dropped here as well as in the ghost manager: this path reaches
        # ghost text through sig_ghost_text_ready without going near the
        # manager's timers. request_manual_completion is deliberately not
        # gated, because that one *is* the user asking.
        if self.get_conf("completion_manual_only", False):
            logger.info(
                "Dropping automatic AI completion req_id=%d because "
                "suggestions are set to manual only",
                req_id,
            )
            self._emit_empty_response(req_id)
            return True

        # Check if completions are enabled
        if not self.get_conf("completions_enabled"):
            logger.info(
                "Dropping AI completion req_id=%d because completions are disabled",
                req_id,
            )
            self._emit_empty_response(req_id)
            return True
        return False

    def _queue_debounced_request(self, req, req_id, target, alternative):
        """Hold a request until typing pauses, replacing any older one.

        Parameters
        ----------
        req : dict
            The DOCUMENT_COMPLETION request.
        req_id : int
            Request id.
        target : _CompletionTarget
            Where the completion is for.
        alternative : bool
            Whether a different suggestion than the visible one is wanted.
        """
        # Replace any previous debounced request and answer it immediately.
        dropped = self._request_queue.replace_debounced(
            _QueuedCompletionRequest(
                req=req,
                req_id=req_id,
                target=target,
                alternative=alternative,
            )
        )
        if dropped is not None:
            self._increment_metric("debounced_dropped")
            logger.info(
                "Dropped older debounced AI completion req_id=%d in favor of req_id=%d",
                dropped.req_id,
                req_id,
            )
            self._emit_empty_response(dropped.req_id)

        # Restart the debounce timer
        debounce_ms = self.get_conf("debounce_ms")
        self._debounce_timer.start(debounce_ms)
        logger.info(
            "Started AI completion debounce timer for req_id=%d (%d ms)",
            req_id,
            debounce_ms,
        )

    def request_manual_completion(self, req, req_id):
        """Dispatch one explicit user-triggered completion without debounce.

        Parameters
        ----------
        req : dict
            A DOCUMENT_COMPLETION-like request; ``_ai_request_origin`` says
            whether the person asked (``manual``) or a timer did.
        req_id : int
            Request id.
        """
        # A request without a file cannot be placed.
        self._increment_metric("requests_received")
        target = self._build_completion_target(req)
        if target is None:
            logger.info(
                "Manual AI completion req_id=%d dropped because no filename was provided",
                req_id,
            )
            self._emit_empty_response(req_id)
            return

        self._latest_target_by_filename[target.filename] = target
        logger.info(
            "Received manual AI completion req_id=%d target=%s",
            req_id,
            _summarize_target_for_log(target),
        )

        # Asking again where a suggestion was dismissed lifts the dismissal.
        self._lift_dismissal_for_manual(target, req_id)

        # Completions switched off: answer empty.
        if not self.get_conf("completions_enabled"):
            logger.info(
                "Manual AI completion req_id=%d dropped because completions are disabled",
                req_id,
            )
            self._emit_empty_response(req_id)
            return

        # Timer-driven requests from the ghost manager also come here; in
        # manual-only mode only the person's own requests go through.
        manual = req.get("_ai_request_origin", "manual") == "manual"
        if self.get_conf("completion_manual_only", False) and not manual:
            self._emit_empty_response(req_id)
            return

        # Cycle through remembered candidates at a visible suggestion.
        if self._try_cycle_visible_candidate(target, req_id):
            return

        alternative = self._should_request_alternative(target)
        if alternative:
            self._increment_metric("alternatives_requested")

        request = _QueuedCompletionRequest(
            req=req,
            req_id=req_id,
            target=target,
            alternative=alternative,
            manual=manual,
        )

        # The explicit request replaces anything still waiting.
        self._clear_pending_for_manual(req_id)

        # One request runs at a time: wait behind the active one, or go now.
        if self._queue_manual_behind_active(request, req_id):
            return

        self._dispatch_request(request)

    def _lift_dismissal_for_manual(self, target, req_id):
        """Forget an explicit dismissal at the target of a manual request.

        Parameters
        ----------
        target : _CompletionTarget
            Where the manual request is for.
        req_id : int
            Request id (for the log).
        """
        if self._is_target_dismissed(target):
            self._dismissed_targets.pop(target.filename, None)
            logger.info(
                "Manual AI completion req_id=%d cleared explicit dismissal for %s so the same target can be shown again",
                req_id,
                target.filename,
            )

    def _clear_pending_for_manual(self, req_id):
        """Drop debounced and queued requests in favour of a manual one.

        Parameters
        ----------
        req_id : int
            Id of the manual request, which is never dropped itself.
        """
        self._debounce_timer.stop()
        for dropped_req_id in self._request_queue.clear_pending():
            if dropped_req_id != req_id:
                self._increment_metric("debounced_dropped")
                logger.info(
                    "Manual AI completion req_id=%d cleared pending req_id=%d",
                    req_id,
                    dropped_req_id,
                )
                self._emit_empty_response(dropped_req_id)

    def _queue_manual_behind_active(self, request, req_id):
        """Queue a manual request when another request is still running.

        Parameters
        ----------
        request : _QueuedCompletionRequest
            The manual request.
        req_id : int
            Its id.

        Returns
        -------
        bool
            True when the request was queued (not dispatched now).
        """
        if self._request_queue.active_req_id is None:
            return False
        # Only one request waits: an older queued one is answered empty.
        dropped = self._request_queue.replace_queued(request)
        if dropped is not None and dropped.req_id != req_id:
            self._increment_metric("queued_dropped")
            logger.info(
                "Manual AI completion req_id=%d replaced queued req_id=%d while active req_id=%s was still running",
                req_id,
                dropped.req_id,
                self._request_queue.active_req_id,
            )
            self._emit_empty_response(dropped.req_id)
        logger.info(
            "Manual AI completion req_id=%d queued behind active req_id=%s",
            req_id,
            self._request_queue.active_req_id,
        )
        return True

    def _should_request_alternative(self, target):
        """Return True when the user is asking for another visible suggestion."""
        shown = self._shown_candidates.get(target.filename) or {}
        shown_target = shown.get("target")
        return shown_target is not None and shown_target.anchor == target.anchor

    def _try_cycle_visible_candidate(self, target, req_id):
        """Cycle to the next remembered candidate for the same visible target."""
        shown = self._shown_candidates.get(target.filename) or {}
        shown_target = shown.get("target")
        if shown_target is None or shown_target.anchor != target.anchor:
            return False

        next_text = self._candidate_store.next_after(
            shown.get("cycle_key"),
            shown.get("text", ""),
        )
        if not next_text:
            return False

        self._increment_metric("cycled")
        self._emit_empty_response(req_id)
        self.sig_ghost_text_ready.emit(
            target.filename,
            next_text,
            target.to_payload(),
        )
        self._shown_candidates[target.filename] = {
            "target": target,
            "text": next_text,
            "cycle_key": shown.get("cycle_key"),
        }
        logger.info(
            "Cycled cached AI completion candidate for %s",
            target.filename,
        )
        return True

    def _debounce_fire(self):
        """Called when the debounce timer expires.

        Extracts prefix/suffix from the stored file content at the
        cursor offset, then dispatches the request to the worker thread.
        """
        request = self._request_queue.pop_debounced()
        if request is None:
            logger.debug("AI completion debounce fired with no pending request")
            return
        logger.info(
            "AI completion debounce fired for req_id=%d target=%s",
            request.req_id,
            _summarize_target_for_log(request.target),
        )

        # Do not queue arbitrary backlog behind a running request. Keep
        # only one "latest" request waiting for the active one to finish.
        if self._request_queue.active_req_id is not None:
            dropped = self._request_queue.replace_queued(request)
            if dropped is not None:
                self._increment_metric("queued_dropped")
                logger.info(
                    "Queued latest AI completion req_id=%d behind active req_id=%s and dropped older queued req_id=%d",
                    request.req_id,
                    self._request_queue.active_req_id,
                    dropped.req_id,
                )
                self._emit_empty_response(dropped.req_id)
            else:
                logger.info(
                    "Queued AI completion req_id=%d behind active req_id=%s",
                    request.req_id,
                    self._request_queue.active_req_id,
                )
            return

        self._dispatch_request(request)

    def _dispatch_request(self, request):
        """Dispatch a request to the worker thread if it is still valid.

        Parameters
        ----------
        request : _QueuedCompletionRequest
            The request to send.
        """
        req = request.req
        req_id = request.req_id
        target = request.target
        # Settings may have changed while the request waited.
        if _completions_off_for(self.get_conf, request.manual):
            self._emit_empty_response(req_id)
            return

        # The code around the cursor, from the tracked text of the version
        # the request was made for.
        filename = target.filename
        window = self._prefix_suffix_for_target(req_id, target)
        if window is None:
            return
        prefix, suffix = window

        # Some cursor spots never get a suggestion.
        if self._skip_dispatch(req, req_id, filename, prefix, suffix):
            return

        # Short excerpts from other open files that use the same names.
        related_snippets, base_prompt_prefix = self._related_context(target, prefix)
        allow_multiline = _should_allow_multiline_completion(prefix)

        # Build model options from config
        model = self._resolved_completion_model()
        backend_settings = self._resolve_completion_backend_settings()
        options = self._request_options(backend_settings, allow_multiline)
        # Keys for cycling and caching, and the final prompt (which lists
        # earlier candidates to avoid when an alternative is wanted).
        cycle_key, avoid_texts, prompt_prefix, cache_key = self._request_keys(
            request,
            backend_settings,
            model,
            options,
            base_prompt_prefix,
            related_snippets,
            prefix,
            suffix,
        )

        # Track which request target this response belongs to.
        self._remember_request(request, prefix, cache_key, cycle_key)

        # A cached answer for the same prompt is shown without the model.
        if self._deliver_cached_completion(req_id, filename, suffix, cache_key):
            return

        # Otherwise the worker asks the model.
        self._send_to_worker(
            request,
            model,
            prompt_prefix,
            suffix,
            options,
            backend_settings,
            related_snippets,
            avoid_texts,
        )

    def _related_context(self, target, prefix):
        """Find related excerpts in other open files and build the prompt.

        Parameters
        ----------
        target : _CompletionTarget
            Where the completion is for.
        prefix : str
            Code before the cursor.

        Returns
        -------
        tuple
            ``(related_snippets, base_prompt_prefix)``: the excerpts and
            the prompt prefix that shows them before the code.
        """
        filename = target.filename
        related_snippets = build_related_completion_snippets(
            filename,
            prefix,
            target.current_word,
            self._document_states,
        )
        if related_snippets:
            self._increment_metric("neighbor_context_hits", len(related_snippets))
        base_prompt_prefix = _build_prompt_prefix(
            filename,
            prefix,
            related_snippets=related_snippets,
        )
        return related_snippets, base_prompt_prefix

    def _send_to_worker(
        self,
        request,
        model,
        prompt_prefix,
        suffix,
        options,
        backend_settings,
        related_snippets,
        avoid_texts,
    ):
        """Mark a request active and send it to the worker thread.

        Parameters
        ----------
        request : _QueuedCompletionRequest
            The request.
        model : str
            The completion model.
        prompt_prefix : str
            The full prompt prefix.
        suffix : str
            Code after the cursor.
        options : dict
            Options with the routing entries.
        backend_settings : dict
            The resolved completion backend (for the log).
        related_snippets : list
            Excerpts from other files (counted in the log).
        avoid_texts : tuple of str
            Earlier candidates the model is asked to avoid (counted).
        """
        req_id = request.req_id
        self._increment_metric("cache_misses")
        self._request_queue.start_active(req_id)
        self._increment_metric("dispatched")
        self._update_status("AI: generating")

        logger.info(
            "Dispatching AI completion req_id=%d target=%s provider=%s endpoint=%s model=%s single_line=%s prefix_chars=%d suffix_chars=%d related_snippets=%d alternative=%s avoid_texts=%d",
            req_id,
            _summarize_target_for_log(request.target),
            backend_settings["provider_kind"],
            backend_settings["endpoint"],
            model,
            options["_single_line"],
            len(prompt_prefix),
            len(suffix),
            len(related_snippets),
            request.alternative,
            len(avoid_texts),
        )

        # Dispatch to the worker thread via signal
        self._worker.sig_perform_completion.emit(
            req_id, model, prompt_prefix, suffix, options
        )

    def _prefix_suffix_for_target(self, req_id, target):
        """Return the code before and after the target, or answer empty.

        Parameters
        ----------
        req_id : int
            Request id, answered empty when no usable text exists.
        target : _CompletionTarget
            Where the completion is for.

        Returns
        -------
        tuple of (str, str) or None
            Prefix and suffix, trimmed to the context limits; None when
            the file is not tracked or has changed since the request.
        """
        # Extract file content and cursor position
        filename = target.filename
        state = self._document_states.get(filename)
        text = state.text if state is not None else ""

        if not text:
            logger.info(
                "Skipping AI completion req_id=%d for %s because no tracked file content is available",
                req_id,
                filename,
            )
            self._emit_empty_response(req_id)
            return None

        # A newer text means the cursor spot may no longer exist.
        if state is None or state.version != target.version:
            logger.info(
                "Skipping AI completion req_id=%d for %s because the document version changed (tracked=%s target=%s)",
                req_id,
                filename,
                getattr(state, "version", None),
                target.version,
            )
            self._emit_empty_response(req_id)
            return None

        # The insertion point, clamped to the text.
        anchor_offset = (
            target.insert_offset if target.insert_offset is not None else target.offset
        )
        offset = max(0, min(anchor_offset, len(text)))

        # Split file content at cursor position into prefix (before cursor)
        # and suffix (after cursor) for the FIM model
        prefix = text[:offset]
        suffix = text[offset:]

        # Trim to reasonable sizes to keep model latency low.
        # The model only needs nearby context, not the entire file.
        prefix = prefix[-MAX_PREFIX_CHARS:]
        suffix = suffix[:MAX_SUFFIX_CHARS]
        return prefix, suffix

    def _skip_dispatch(self, req, req_id, filename, prefix, suffix):
        """Answer empty when the cursor spot should get no suggestion.

        Parameters
        ----------
        req : dict
            The completion request.
        req_id : int
            Request id.
        filename : str
            File of the request (for the log).
        prefix, suffix : str
            Code before and after the cursor.

        Returns
        -------
        bool
            True when the request was skipped.
        """
        skip_reason = self._should_skip_completion(req, prefix, suffix)
        if not skip_reason:
            return False
        self._increment_metric("skipped")
        logger.info(
            "Skipping AI completion req_id=%d for %s: %s (prefix_chars=%d suffix_chars=%d current_line=%r)",
            req_id,
            filename,
            skip_reason,
            len(prefix),
            len(suffix),
            _summarize_text_for_log(prefix.rsplit("\n", 1)[-1]),
        )
        self._emit_empty_response(req_id)
        self._set_ready_status()
        return True

    def _request_options(self, backend_settings, allow_multiline):
        """Return the options sent to the worker with one request.

        Parameters
        ----------
        backend_settings : dict
            The resolved completion backend.
        allow_multiline : bool
            Whether a multi-line completion fits the cursor spot.

        Returns
        -------
        dict
            Generation options plus the ``_``-prefixed routing entries the
            worker takes out before calling the model.
        """
        return {
            "temperature": self.get_conf("completion_temperature"),
            "num_predict": self.get_conf("completion_max_tokens"),
            "_single_line": not allow_multiline,
            "_provider_kind": backend_settings["provider_kind"],
            "_provider_endpoint": backend_settings["endpoint"],
            "_provider_api_key": backend_settings["api_key"],
            # Extra request headers of the profile, as ``Name: value`` lines.
            "_provider_custom_headers": backend_settings.get("custom_headers", ""),
        }

    def _request_keys(
        self,
        request,
        backend_settings,
        model,
        options,
        base_prompt_prefix,
        related_snippets,
        prefix,
        suffix,
    ):
        """Return the cycle key, avoided texts, final prompt and cache key.

        The cycle key identifies the cursor context without the avoided
        texts, so every candidate seen there is remembered together; the
        cache key includes them, so an alternative request is not answered
        from the cache with the suggestion it wants to avoid.

        Parameters
        ----------
        request : _QueuedCompletionRequest
            The request; ``alternative`` asks to avoid earlier candidates.
        backend_settings : dict
            The resolved completion backend.
        model : str
            The completion model.
        options : dict
            Options from ``_request_options``.
        base_prompt_prefix : str
            The prompt prefix without avoided texts.
        related_snippets : list
            Excerpts from other open files.
        prefix, suffix : str
            Code before and after the cursor.

        Returns
        -------
        tuple
            ``(cycle_key, avoid_texts, prompt_prefix, cache_key)``.
        """
        filename = request.target.filename
        cycle_key = _CompletionCycleKey(
            host=backend_settings["cache_id"],
            model=model,
            temperature=float(options["temperature"]),
            num_predict=int(options["num_predict"]),
            single_line=bool(options["_single_line"]),
            prompt_prefix=base_prompt_prefix,
            suffix=suffix,
        )
        # Earlier candidates at this spot, to ask the model for another.
        avoid_texts = ()
        if request.alternative:
            avoid_texts = tuple(self._candidate_store.texts(cycle_key))
        prompt_prefix = _build_prompt_prefix(
            filename,
            prefix,
            related_snippets=related_snippets,
            avoid_texts=avoid_texts,
        )
        cache_key = _CompletionCacheKey(
            host=backend_settings["cache_id"],
            model=model,
            temperature=float(options["temperature"]),
            num_predict=int(options["num_predict"]),
            single_line=bool(options["_single_line"]),
            prompt_prefix=prompt_prefix,
            suffix=suffix,
        )
        return cycle_key, avoid_texts, prompt_prefix, cache_key

    def _remember_request(self, request, prefix, cache_key, cycle_key):
        """Record what the answer to a request must be checked against.

        Parameters
        ----------
        request : _QueuedCompletionRequest
            The request being dispatched.
        prefix : str
            Code before the cursor (for the terms used in scoring).
        cache_key : _CompletionCacheKey
            Where to cache the answer.
        cycle_key : _CompletionCycleKey
            Where to remember the answer as a candidate.
        """
        req_id = request.req_id
        target = request.target
        self._req_targets[req_id] = target
        self._req_cache_keys[req_id] = cache_key
        self._req_cycle_keys[req_id] = cycle_key
        self._req_related_terms[req_id] = tuple(
            extract_completion_terms(prefix, current_word=target.current_word)
        )
        self._req_manual[req_id] = request.manual
        # The backend revision lets answers from an older backend be dropped.
        self._req_revisions[req_id] = self._backend_revision

    def _deliver_cached_completion(self, req_id, filename, suffix, cache_key):
        """Deliver a cached answer for the same prompt, if there is one.

        Parameters
        ----------
        req_id : int
            Request id.
        filename : str
            File of the request (for the log).
        suffix : str
            Code after the cursor.
        cache_key : _CompletionCacheKey
            Key of the prompt.

        Returns
        -------
        bool
            True when a cached answer was delivered.
        """
        cached_completion = self._completion_cache.get(cache_key)
        if cached_completion is _CompletionCache._MISSING:
            return False
        self._increment_metric("cache_hits")
        logger.info(
            "AI completion cache hit for req_id=%d on %s",
            req_id,
            filename,
        )
        # A cached entry keeps the filter verdict of the first answer.
        self._deliver_completion_result(
            req_id,
            str((cached_completion or {}).get("text", "")),
            suffix,
            source="cache",
            cached_filter_reason=(cached_completion or {}).get("filter_reason"),
        )
        return True

    # --- Worker response handlers ---

    def _on_completion_ready(self, req_id, completion_text, suffix):
        """Handle a completion result from the worker thread.

        Checks for staleness (only delivers the latest request's result)
        and emits sig_ghost_text_ready for inline display.

        Also emits an empty sig_response_ready to Spyder's completion
        system so it doesn't hang waiting for our response.

        Args:
            req_id: The request ID this completion corresponds to.
            completion_text: The cleaned completion text (str).
            suffix: The code after the cursor (for reference).
        """
        self._deliver_completion_result(
            req_id, completion_text, suffix, source="worker"
        )

    def _on_completion_error(self, req_id, error_msg):
        """Handle an error from the worker thread.

        Logs the error and updates the status bar to show offline state.

        Args:
            req_id: The request that failed.
            error_msg: Human-readable error description.
        """
        logger.warning("AI completion error for req_id=%d: %s", req_id, error_msg)
        self._increment_metric("errors")
        self._emit_empty_response(req_id)
        target = self._req_targets.pop(req_id, None)
        self._req_cache_keys.pop(req_id, None)
        self._req_cycle_keys.pop(req_id, None)
        self._req_related_terms.pop(req_id, None)
        manual = self._req_manual.pop(req_id, False)
        revision = self._req_revisions.pop(req_id, None)
        if (
            revision != self._backend_revision
            or target is None
            or self.get_conf("completion_manual_only", False)
            and not manual
        ):
            self._finish_request(req_id)
            return
        restore_ready = True
        if self._looks_offline(error_msg):
            self._increment_metric("offline_errors")
            self._update_status("AI: offline")
            restore_ready = False
        else:
            self._set_ready_status()
        self._finish_request(req_id, restore_ready=restore_ready)

    # --- Status bar helper ---

    def _update_status(self, text):
        """Update the status bar widget with the given text.

        Uses Spyder's sig_call_statusbar signal to invoke set_value()
        on the AIChatCompletionStatus widget.

        Args:
            text: Short status string (e.g., "AI: model-name").
        """
        self._current_status_text = text
        logger.debug("Completion status updated: %s", text)
        self.sig_call_statusbar.emit(
            AIChatCompletionStatus.ID,
            "set_value",
            (self._build_status_payload(text),),
            {},
        )

    def _set_ready_status(self):
        """Restore the steady-state model status text."""
        if not self._started:
            return

        self._update_status(self._ready_status_text())

    def _request_model_warm_up(self, backend_settings=None):
        """Schedule a model load for the current settings (coalesced).

        Called on start and whenever the backend or model changes. Only
        the most recent request matters: the status returns to ready when
        the worker reports the model currently expected.
        """
        del backend_settings  # resolved fresh when the timer fires
        if not self._started:
            return
        self._warm_up_timer.start()

    def _dispatch_model_warm_up(self):
        """Send one warm-up for the current backend/model to the worker."""
        if not self._started or not self.get_conf("completions_enabled"):
            return
        backend_settings = self._resolve_completion_backend_settings()
        model = self._resolved_completion_model()
        if not model or backend_settings.get("provider_kind") != PROVIDER_KIND_OLLAMA:
            return
        signature = (backend_settings.get("endpoint", ""), model)
        if signature == self._warmed_signature:
            logger.info("AI completion model %s already loaded; warm-up skipped", model)
            return
        self._warming_model = model
        self._last_warm_up_detail = ""
        self._update_status(f"AI: loading {_short_completion_model_label(model)}…")
        logger.info("Requesting AI completion model warm-up for %s", model)
        self._warming_request = {
            **backend_settings,
            "model": model,
            "revision": self._backend_revision,
        }
        self._worker.sig_warm_up.emit(dict(self._warming_request))

    def _pick_fallback_model(self, failed_model, detail):
        """Fall back to the chat model when the configured one is missing.

        Only for "model not found" failures of an explicitly configured
        completion model, and only when the chat model is a different,
        concrete model. Returns True when a fallback warm-up was requested.
        """
        if "not found" not in str(detail).lower() or self._model_fallback:
            return False
        configured = str(self.get_conf("completion_model") or "").strip()
        chat_model = str(self.get_conf("chat_model", default="") or "").strip()
        if (
            failed_model != configured
            or not chat_model
            or chat_model in _GENERIC_COMPLETION_MODEL_NAMES
            or chat_model == failed_model
        ):
            return False
        self._model_fallback = chat_model
        logger.warning(
            "Configured completion model %r is not installed; using the chat "
            "model %r for completions until settings change",
            failed_model,
            chat_model,
        )
        self._request_model_warm_up()
        return True

    def _on_warm_up_done(self, request, ok, detail):
        """Return to the ready status once the expected model is loaded."""
        model = request.get("model", "")
        if request != self._warming_request:
            logger.info("Ignoring stale warm-up result for %s (%s)", model, detail)
            return
        self._warming_model = ""
        self._warming_request = None
        self._last_warm_up_detail = "" if ok else detail
        self._warmed_signature = None
        if not ok and self._pick_fallback_model(model, detail):
            return
        if ok:
            self._warmed_signature = (
                request.get("endpoint", ""),
                model,
            )
            self._increment_metric("warm_ups")
            logger.info("AI completion model %s ready (%s)", model, detail)
            self._set_ready_status()
        else:
            self._update_status(self._ready_status_text())

    def _emit_empty_response(self, req_id):
        """Emit an empty completion response for a request id."""
        logger.debug("Emitting empty AI completion response for req_id=%d", req_id)
        self.sig_response_ready.emit(
            self.COMPLETION_PROVIDER_NAME,
            req_id,
            {"params": []},
        )

    def _finish_request(self, req_id, restore_ready=True):
        """Finish an active request and dispatch the newest queued one."""
        self._request_queue.finish_active(req_id)
        next_request = self._request_queue.pop_queued()
        if next_request is not None and self.get_conf("completions_enabled"):
            logger.info(
                "Finishing AI completion req_id=%d and dispatching queued req_id=%d",
                req_id,
                next_request.req_id,
            )
            self._dispatch_request(next_request)
            return

        if restore_ready and self.get_conf("completions_enabled"):
            logger.info(
                "Finishing AI completion req_id=%d with no queued follow-up",
                req_id,
            )
            self._set_ready_status()

    @staticmethod
    def _looks_offline(error_msg):
        """Return True if an error looks like an Ollama connectivity issue."""
        lowered = error_msg.lower()
        offline_markers = (
            "connect",
            "connection refused",
            "failed to establish",
            "timed out",
            "timeout",
            "all connection attempts failed",
        )
        return any(marker in lowered for marker in offline_markers)

    # --- Config change handlers ---

    def _resolve_completion_backend_settings(self):
        """Return the provider-aware backend settings for completions."""
        settings = AssistantSettings.from_conf(self.get_conf)
        return resolve_completion_backend_settings(
            chat_provider=settings.chat_provider,
            chat_provider_profile_id=settings.chat_provider_profile_id,
            provider_profiles=settings.provider_profiles,
            ollama_host=settings.ollama_host,
            openai_compatible_base_url=settings.openai_compatible_base_url,
            openai_compatible_api_key=settings.openai_compatible_api_key,
        )

    def _on_completion_backend_changed(self):
        """Refresh worker-owned completion backend settings and caches."""
        backend_settings = self._resolve_completion_backend_settings()
        self._invalidate_backend_requests()
        self._model_fallback = ""
        self._last_warm_up_detail = ""
        self._warmed_signature = None
        logger.info(
            "Refreshing AI completion backend: provider=%s endpoint=%s profile_id=%s",
            backend_settings.get("provider_kind", "-"),
            backend_settings.get("endpoint", ""),
            backend_settings.get("profile_id", ""),
        )
        self._worker.update_backend_settings(backend_settings)
        self._drop_cached_completions()
        if self.get_conf("completions_enabled"):
            self._set_ready_status()
            self._request_model_warm_up(backend_settings)

    def _resolved_completion_model(self):
        """Return the live completion model.

        Resolution order: the configured completion model, then the chat
        model (a separate completion model is optional), then the packaged
        default. Generic placeholder names count as unset.
        """
        model = str(self.get_conf("completion_model") or "").strip()
        chat_model = str(self.get_conf("chat_model", default="") or "").strip()
        fallback = getattr(self, "_model_fallback", "")
        if fallback:
            # The configured completion model is not installed; keep using
            # the chat model until the configuration changes.
            return fallback
        if model not in _GENERIC_COMPLETION_MODEL_NAMES:
            return model
        if chat_model and chat_model not in _GENERIC_COMPLETION_MODEL_NAMES:
            logger.info(
                "No separate completion model configured; using chat model %r",
                chat_model,
            )
            return chat_model
        default_model = dict(self.CONF_DEFAULTS).get("completion_model", "")
        logger.warning(
            "Completion model config was generic/invalid (%r); falling back to %r",
            model,
            default_model,
        )
        return str(default_model or "").strip()

    def inline_suggestions_active(self):
        """True when ghost text can be expected from this provider.

        Used by the ghost text managers to decide whether hiding Spyder's
        automatic completion popup is safe: only while completions are on,
        the worker runs, and the last model load did not fail.
        """
        return bool(
            self._started
            and self.get_conf("completions_enabled")
            and not getattr(self, "_last_warm_up_detail", "")
        )

    def _ready_status_text(self, backend_settings=None):
        """Return the steady-state status label for the live completion model.

        A model whose last load failed stays flagged as unavailable until a
        later warm-up succeeds, so other status refreshes cannot hide it.
        """
        del backend_settings
        label = _short_completion_model_label(self._resolved_completion_model())
        if getattr(self, "_last_warm_up_detail", ""):
            return f"AI: {label} unavailable"
        # A fallback to the chat model is a working state: the label shows the
        # model actually in use; the tooltip explains why (see
        # ``_build_status_payload``).
        return f"AI: {label}"

    @on_conf_change(
        option=[
            "ollama_host",
            "chat_provider",
            "chat_provider_profile_id",
            "provider_profiles",
            "openai_compatible_base_url",
            "openai_compatible_api_key",
        ]
    )
    def on_completion_backend_option_changed(self, _option, _value):
        """Refresh the completion backend when a setting it is built from changes.

        The Ollama host, the active provider kind, the selected profile, the
        profile list and the OpenAI-compatible endpoint and key all decide
        which backend serves completions, so any of them rebuilds it.
        """
        self._on_completion_backend_changed()

    @on_conf_change(option="completion_model")
    def on_completion_model_changed(self, _value):
        """Refresh steady-state status and clear stale cached completions.

        The stored value is left as-is: an empty completion model means
        "use the chat model" and must keep following the chat model.
        """
        self._model_fallback = ""
        self._invalidate_backend_requests()
        self._last_warm_up_detail = ""
        self._drop_cached_completions()
        if self.get_conf("completions_enabled"):
            self._set_ready_status()
            self._request_model_warm_up()

    @on_conf_change(option="chat_model")
    def on_chat_model_changed(self, _value):
        """The chat model backs completions when no completion model is set."""
        following_chat = (
            bool(self._model_fallback)
            or str(self.get_conf("completion_model") or "").strip()
            in _GENERIC_COMPLETION_MODEL_NAMES
        )
        self._model_fallback = ""
        if following_chat:
            self._invalidate_backend_requests()
            self._last_warm_up_detail = ""
            self._drop_cached_completions()
            if self.get_conf("completions_enabled"):
                self._set_ready_status()
                self._request_model_warm_up()

    @on_conf_change(option=["completion_temperature", "completion_max_tokens"])
    def on_completion_generation_changed(self, _option, _value):
        """Drop cached completions when the temperature or token budget changes.

        A stored suggestion was made under the old values, so showing it again
        would not reflect the new setting.
        """
        self._drop_cached_completions()
        self._invalidate_backend_requests(warm_up=False)

    def _drop_cached_completions(self):
        """Forget every cached, stored and shown suggestion.

        Used whenever the backend, the model or a generation setting changes:
        a suggestion made under the old one must not come back.
        """
        self._completion_cache.clear()
        self._candidate_store.clear()
        self._shown_candidates.clear()

    def _invalidate_backend_requests(self, *, warm_up=True):
        """Keep late completion and warm-up results on their original backend."""
        self._backend_revision += 1
        if warm_up:
            self._warming_request = None
            self._warming_model = ""
        self._debounce_timer.stop()
        for req_id in self._request_queue.clear_pending():
            self._emit_empty_response(req_id)

    @on_conf_change(option="completion_manual_only")
    def on_manual_only_changed(self, value):
        """Drop automatic pending work while keeping explicit requests alive."""
        if not value:
            return
        self._debounce_timer.stop()
        for req_id in self._request_queue.clear_pending(automatic_only=True):
            self._emit_empty_response(req_id)
        for req_id, manual in list(self._req_manual.items()):
            if not manual:
                self._req_targets.pop(req_id, None)

    @on_conf_change(option="completions_enabled")
    def on_enabled_changed(self, value):
        """Start or stop the worker when completions are toggled."""
        if value and not self._worker._thread.isRunning():
            self._worker.start()
            self._set_ready_status()
            logger.info("AI completions enabled")
        elif value:
            self._set_ready_status()
        elif not value:
            self._debounce_timer.stop()
            for req_id in self._request_queue.clear_pending():
                self._emit_empty_response(req_id)
            self._candidate_store.clear()
            self._shown_candidates.clear()
            self._update_status("AI: disabled")
            logger.info("AI completions disabled")

    # --- Request metadata helpers ---

    def _build_completion_target(self, req):
        """Build a staleness target from a Spyder DOCUMENT_COMPLETION request."""
        filename = req.get("file", "")
        if not filename:
            return None

        state = self._document_states.get(filename)
        version = state.version if state is not None else 0
        line = int(req.get("line", 0))
        column = int(req.get("column", 0))
        offset = int(req.get("offset", 0))
        # Requests issued while a ghost is visible count the ghost text.
        ghost = self._visible_ghosts.get(filename)
        if ghost is not None:
            offset, adjusted = ghost_free_position(offset, ghost[0], ghost[1])
            if adjusted:
                line, column = line_column_at(
                    state.text if state is not None else "", offset
                )
                logger.info(
                    "Normalized AI completion request past visible ghost for %s to offset=%d",
                    filename,
                    offset,
                )
        insert_line, insert_column, insert_offset = _resolve_completion_anchor(
            state.text if state is not None else "",
            line,
            column,
            offset,
        )
        if insert_offset != offset:
            logger.info(
                "Adjusted AI completion anchor for %s from cursor L%d:C%d offset=%d to insert L%d:C%d offset=%d",
                filename,
                line + 1,
                column + 1,
                offset,
                insert_line + 1,
                insert_column + 1,
                insert_offset,
            )

        return _CompletionTarget(
            filename=filename,
            version=version,
            line=line,
            column=column,
            offset=offset,
            current_word=(
                ""
                if insert_offset != offset
                else str(req.get("current_word", "") or "")
            ),
            insert_line=(insert_line if insert_offset != offset else None),
            insert_column=(insert_column if insert_offset != offset else None),
            insert_offset=(insert_offset if insert_offset != offset else None),
        )

    def _is_target_current(self, target):
        """Return True when the target still matches the latest editor state."""
        state = self._document_states.get(target.filename)
        if state is None or state.version != target.version:
            return False

        latest_target = self._latest_target_by_filename.get(target.filename)
        return latest_target == target

    def _is_target_dismissed(self, target):
        """Return True when one target was explicitly dismissed by the user."""
        dismissed = self._dismissed_targets.get(target.filename)
        return dismissed is not None and dismissed.anchor == target.anchor

    @staticmethod
    def _should_skip_completion(req, prefix, suffix):
        """Return a human-readable skip reason for a low-value completion."""
        if req.get("selection_start") != req.get("selection_end"):
            return "selection is active"

        if len(prefix.strip()) < MIN_PROMPT_CHARS:
            return "not enough prefix context"

        if not _looks_like_valid_middle_of_line_suffix(suffix):
            return "substantial code already exists to the right of the cursor"

        return None

    def record_ghost_event(self, event_name, payload=None):
        """Record one ghost-text lifecycle event from the editor layer.

        Parameters
        ----------
        event_name : str
            ``shown``, ``accepted``, ``advanced``, ``dismissed`` or
            ``suppressed``.
        payload : dict, optional
            Event details: ``reason``, ``method``, the ``target`` and the
            ghost range.
        """
        # Keep the map of visible ghost ranges up to date first.
        payload = payload or {}
        update_visible_ghosts(self._visible_ghosts, payload)
        reason = str(payload.get("reason", "") or "")
        method = str(payload.get("method", "") or "")
        target = payload.get("target") or {}
        filename = str(target.get("filename", "") or "")

        # Count the event for the status tooltip.
        self._count_ghost_event(event_name, method, reason)

        # An explicit dismissal (Escape, Backspace) is remembered, so the
        # same suggestion is not shown again at that spot.
        if event_name == "dismissed" and reason in {"escape", "backspace"} and filename:
            self._remember_dismissed_target(filename, target)

        # Accepting a suggestion lifts any dismissal in the file.
        if event_name == "accepted" and filename:
            self._dismissed_targets.pop(filename, None)

        # A suggestion that is gone can no longer be cycled.
        if event_name in {"dismissed", "accepted"} and filename:
            self._shown_candidates.pop(filename, None)

        logger.info(
            "Ghost lifecycle event: event=%s method=%s reason=%s payload=%s",
            event_name,
            method or "-",
            reason or "-",
            payload,
        )
        self._refresh_status_tooltip()

    def _count_ghost_event(self, event_name, method, reason):
        """Increment the metrics that one ghost lifecycle event affects.

        Parameters
        ----------
        event_name : str
            The lifecycle event.
        method : str
            How a suggestion was accepted or advanced.
        reason : str
            Why a suggestion was dismissed or suppressed.
        """
        if event_name == "shown":
            self._increment_metric("shown")
        elif event_name == "accepted":
            # Every acceptance, and how much was taken.
            self._increment_metric("accepted")
            if method == "word":
                self._increment_metric("accepted_word")
            elif method == "line":
                self._increment_metric("accepted_line")
            else:
                self._increment_metric("accepted_full")
        elif event_name == "advanced" and method == "typed":
            self._increment_metric("typed_advances")
        elif event_name == "dismissed":
            # Only the dismissal reasons the tooltip lists are counted.
            metric_name = {
                "escape": "dismissed_escape",
                "backspace": "dismissed_backspace",
                "typing": "dismissed_typing",
                "cursor_move": "dismissed_cursor_move",
                "popup_visible": "dismissed_popup_visible",
            }.get(reason)
            if metric_name:
                self._increment_metric(metric_name)
        elif event_name == "suppressed" and reason in (
            "popup_visible",
            "native_popup",
        ):
            self._increment_metric("suppressed_popup_visible")

    def _remember_dismissed_target(self, filename, target):
        """Store the spot of an explicitly dismissed suggestion.

        Parameters
        ----------
        filename : str
            File of the suggestion.
        target : dict
            The target payload of the dismissed suggestion; a missing
            version is taken from the tracked document.
        """
        state = self._document_states.get(filename)
        self._dismissed_targets[filename] = _CompletionTarget(
            filename=filename,
            version=int(target.get("version", getattr(state, "version", 0)) or 0),
            line=int(target.get("line", 0)),
            column=int(target.get("column", 0)),
            offset=int(target.get("offset", 0)),
            current_word=str(target.get("current_word", "") or ""),
            insert_line=(
                int(target["insert_line"])
                if target.get("insert_line") is not None
                else None
            ),
            insert_column=(
                int(target["insert_column"])
                if target.get("insert_column") is not None
                else None
            ),
            insert_offset=(
                int(target["insert_offset"])
                if target.get("insert_offset") is not None
                else None
            ),
        )

    def get_metrics_snapshot(self):
        """Return one serializable snapshot of local completion metrics."""
        snapshot = dict(self._metrics)
        snapshot["cache_entries"] = len(self._completion_cache)
        snapshot["active_candidate_targets"] = len(self._shown_candidates)
        snapshot["current_status"] = self._current_status_text
        return snapshot

    def _deliver_completion_result(
        self,
        req_id,
        completion_text,
        suffix,
        source="worker",
        cached_filter_reason=None,
    ):
        """Deliver one completion result from the worker or local cache.

        Parameters
        ----------
        req_id : int
            Request id.
        completion_text : str
            The cleaned answer of the worker, or the cached text.
        suffix : str
            Code after the cursor when the request was made.
        source : str
            ``worker`` or ``cache`` (a cached text is already filtered).
        cached_filter_reason : str, optional
            The filter verdict stored with a cached text.
        """
        # Spyder's request is always answered empty: the suggestion goes to
        # the ghost text, not to Spyder's popup.
        self._emit_empty_response(req_id)

        # What was recorded when the request was dispatched.
        target, cache_key, cycle_key, related_terms, manual, revision = (
            self._pop_request_record(req_id)
        )
        # Drop answers the person no longer wants or that no longer fit.
        if not self._result_still_wanted(req_id, source, target, manual, revision):
            return

        filename = target.filename
        state = self._document_states.get(filename)

        # The code around the target as it is now.
        current_prefix, current_suffix = self._text_around_target(state, target)

        # Filter the answer against the current code.
        final_text, filter_reason = self._final_completion_text(
            req_id,
            source,
            completion_text,
            cached_filter_reason,
            state,
            target,
            current_prefix,
            current_suffix,
        )

        # Cache the verdict so the same prompt is not asked again.
        self._cache_completion_result(
            req_id, filename, cache_key, final_text, filter_reason
        )

        # Show the suggestion, or record why nothing is shown.
        if final_text and filename and self.get_conf("completions_enabled"):
            self._show_completion_candidate(
                target, final_text, source, cache_key, cycle_key, related_terms
            )
        elif filter_reason:
            # Count the filters the tooltip lists.
            metric_name = FILTER_REASON_METRICS.get(filter_reason)
            if metric_name:
                self._increment_metric(metric_name)
            logger.info(
                "Filtered AI completion req_id=%d for %s from %s: %s",
                req_id,
                filename,
                source,
                filter_reason,
            )
        else:
            logger.info(
                "AI completion req_id=%d for %s from %s produced no displayable text",
                req_id,
                filename,
                source,
            )

        self._finish_request(req_id)

    def _pop_request_record(self, req_id):
        """Take everything recorded for a request out of the maps.

        Parameters
        ----------
        req_id : int
            Request id.

        Returns
        -------
        tuple
            ``(target, cache_key, cycle_key, related_terms, manual,
            revision)``; missing entries are None, ``()`` or False.
        """
        target = self._req_targets.pop(req_id, None)
        cache_key = self._req_cache_keys.pop(req_id, None)
        cycle_key = self._req_cycle_keys.pop(req_id, None)
        related_terms = self._req_related_terms.pop(req_id, ())
        manual = self._req_manual.pop(req_id, False)
        revision = self._req_revisions.pop(req_id, None)
        return target, cache_key, cycle_key, related_terms, manual, revision

    def _result_still_wanted(self, req_id, source, target, manual, revision):
        """Check that a result may still be shown; finish the request if not.

        Parameters
        ----------
        req_id : int
            Request id.
        source : str
            ``worker`` or ``cache`` (for the log).
        target : _CompletionTarget or None
            Where the completion was for.
        manual : bool
            Whether the person asked for it.
        revision : int or None
            Backend revision when the request was dispatched.

        Returns
        -------
        bool
            False when the result was dropped.
        """
        # The backend changed, or only manual requests are wanted now.
        if (
            revision != self._backend_revision
            or self.get_conf("completion_manual_only", False)
            and not manual
        ):
            self._finish_request(req_id)
            return False
        if target is None:
            logger.info(
                "Dropping AI completion result req_id=%d from %s because request metadata is gone",
                req_id,
                source,
            )
            self._finish_request(req_id)
            return False

        filename = target.filename

        # The cursor moved on or the text changed since the request.
        if not self._is_target_current(target):
            self._increment_metric("stale_discarded")
            logger.info(
                "Discarded stale AI completion req_id=%d for %s from %s",
                req_id,
                filename,
                source,
            )
            self._finish_request(req_id)
            return False

        # The person dismissed a suggestion at this spot.
        if self._is_target_dismissed(target):
            logger.info(
                "Suppressed AI completion req_id=%d for %s because the target was explicitly dismissed",
                req_id,
                filename,
            )
            self._finish_request(req_id)
            return False
        return True

    @staticmethod
    def _text_around_target(state, target):
        """Return the tracked text before and after the target offset.

        Parameters
        ----------
        state : _TrackedDocumentState or None
            The tracked document.
        target : _CompletionTarget
            Where the completion is for.

        Returns
        -------
        tuple of (str, str)
            Prefix and suffix; both empty when the offset is outside the
            text.
        """
        current_suffix = ""
        current_offset = (
            target.insert_offset if target.insert_offset is not None else target.offset
        )
        if state is not None and 0 <= current_offset <= len(state.text):
            current_prefix = state.text[:current_offset]
            current_suffix = state.text[current_offset:]
        else:
            current_prefix = ""
        return current_prefix, current_suffix

    def _final_completion_text(
        self,
        req_id,
        source,
        completion_text,
        cached_filter_reason,
        state,
        target,
        current_prefix,
        current_suffix,
    ):
        """Return the text to show and why it was filtered, if it was.

        Parameters
        ----------
        req_id : int
            Request id (for the log).
        source : str
            ``worker`` or ``cache``.
        completion_text : str
            The answer.
        cached_filter_reason : str or None
            The stored verdict of a cached answer.
        state : _TrackedDocumentState or None
            The tracked document.
        target : _CompletionTarget
            Where the completion is for.
        current_prefix, current_suffix : str
            The code around the target now.

        Returns
        -------
        tuple of (str, str or None)
            The final text (empty when filtered) and the filter reason.
        """
        # A cached text was filtered when it was stored.
        if source == "cache":
            final_text = completion_text or ""
            filter_reason = cached_filter_reason
        else:
            # Trim overlap with the code below and drop duplicates and
            # repetitions.
            final_text, filter_reason = _finalize_completion_text(
                completion_text,
                current_suffix,
                current_prefix,
            )
            # On a fresh blank line, a suggestion that starts with an
            # operator would continue the previous statement by mistake.
            if (
                final_text
                and state is not None
                and _looks_like_invalid_blank_line_operator_continuation(
                    state.text,
                    target,
                    final_text,
                )
            ):
                logger.info(
                    "Rejecting AI completion req_id=%d for %s because it starts with a bare operator on a fresh blank line: preview=%r",
                    req_id,
                    target.filename,
                    _summarize_text_for_log(final_text, max_chars=100),
                )
                final_text = ""
                filter_reason = "invalid_operator_continuation"
        return final_text, filter_reason

    def _cache_completion_result(
        self, req_id, filename, cache_key, final_text, filter_reason
    ):
        """Cache a shown completion; leave filtered empty ones out.

        Parameters
        ----------
        req_id : int
            Request id (for the log).
        filename : str
            File of the request (for the log).
        cache_key : _CompletionCacheKey or None
            Key of the prompt.
        final_text : str
            The text to show, possibly empty.
        filter_reason : str or None
            Why the text was filtered, if it was.
        """
        if cache_key is not None and final_text:
            self._completion_cache.put(
                cache_key,
                {
                    "text": final_text,
                    "filter_reason": filter_reason,
                },
            )
        elif cache_key is not None and filter_reason:
            logger.info(
                "Not caching empty filtered AI completion req_id=%d for %s: reason=%s",
                req_id,
                filename,
                filter_reason,
            )

    def _show_completion_candidate(
        self, target, final_text, source, cache_key, cycle_key, related_terms
    ):
        """Score, remember and emit one suggestion for ghost display.

        Parameters
        ----------
        target : _CompletionTarget
            Where the suggestion goes.
        final_text : str
            The suggestion.
        source : str
            ``worker`` or ``cache`` (for the log).
        cache_key : _CompletionCacheKey or None
            Key of the prompt; tells whether one line was asked for.
        cycle_key : _CompletionCycleKey or None
            Where to remember the candidate for cycling.
        related_terms : tuple of str
            Terms near the cursor, used in the score.
        """
        filename = target.filename
        # Score the candidate so the best ones come first when cycling.
        candidate_score = score_completion_candidate(
            final_text,
            current_word=target.current_word,
            single_line=bool(getattr(cache_key, "single_line", False)),
            related_terms=related_terms,
        )
        self._candidate_store.remember(cycle_key, final_text, candidate_score)
        self._shown_candidates[filename] = {
            "target": target,
            "text": final_text,
            "cycle_key": cycle_key,
        }
        self.sig_ghost_text_ready.emit(
            filename,
            final_text,
            target.to_payload(),
        )
        logger.info(
            "Delivering ghost text for %s from %s: %d chars score=%d preview=%r",
            filename,
            source,
            len(final_text),
            candidate_score,
            _summarize_text_for_log(final_text, max_chars=100),
        )

    def _increment_metric(self, key, amount=1):
        """Increment one local completion metric counter."""
        self._metrics[key] = int(self._metrics.get(key, 0)) + int(amount)

    def _refresh_status_tooltip(self):
        """Re-emit the current status value so the tooltip stays current."""
        if not self._started:
            return
        self._update_status(self._current_status_text)

    def _build_status_payload(self, short_text):
        """Build the status-bar payload with a metrics-rich tooltip.

        Parameters
        ----------
        short_text : str
            The status-bar text.

        Returns
        -------
        dict
            ``short`` (the status text) and ``long`` (the tooltip).
        """
        metrics = self.get_metrics_snapshot()
        backend_settings = self._resolve_completion_backend_settings()
        provider_label = backend_settings.get("provider_label", "AI")
        model_name = self._resolved_completion_model()
        # The backend and model, any model problem, then the counters.
        tooltip_lines = [
            f"AI Code Completion status ({provider_label})",
            "",
            f"Model: {model_name or 'unconfigured'}",
            f"Endpoint: {backend_settings.get('endpoint', '') or 'unknown'}",
            *(
                [f"Last model load error: {self._last_warm_up_detail}"]
                if getattr(self, "_last_warm_up_detail", "")
                else []
            ),
            *(
                [
                    f"Configured completion model "
                    f"'{self.get_conf('completion_model')}' is not installed; "
                    "using the chat model instead (change it in Settings)"
                ]
                if getattr(self, "_model_fallback", "")
                else []
            ),
            "",
            *self._metrics_tooltip_lines(metrics),
        ]
        return {
            "short": short_text,
            "long": "\n".join(tooltip_lines),
        }

    @staticmethod
    def _metrics_tooltip_lines(metrics):
        """Return the tooltip lines that report the completion counters.

        Parameters
        ----------
        metrics : dict
            Snapshot from ``get_metrics_snapshot``.

        Returns
        -------
        list of str
            One line per group of counters.
        """
        return [
            f"Requests: {metrics['requests_received']}",
            ("Shown / accepted: " f"{metrics['shown']} / {metrics['accepted']}"),
            (
                "Accepted modes: "
                f"full={metrics['accepted_full']}, "
                f"word={metrics['accepted_word']}, "
                f"line={metrics['accepted_line']}"
            ),
            (
                "Cycling / neighbor context: "
                f"{metrics['cycled']} cycled, "
                f"{metrics['alternatives_requested']} alternative requests, "
                f"{metrics['neighbor_context_hits']} related snippets"
            ),
            (
                "Cache: "
                f"{metrics['cache_hits']} hits, "
                f"{metrics['cache_misses']} misses, "
                f"{metrics['cache_entries']} entries"
            ),
            (
                "Filtered: "
                f"duplicate={metrics['filtered_duplicate']}, "
                f"repetition={metrics['filtered_repetition']}, "
                f"overlap={metrics['filtered_overlap']}, "
                f"stale={metrics['stale_discarded']}"
            ),
            (
                "Dismissed: "
                f"escape={metrics['dismissed_escape']}, "
                f"typing={metrics['dismissed_typing']}, "
                f"cursor={metrics['dismissed_cursor_move']}, "
                f"popup={metrics['dismissed_popup_visible']}"
            ),
            (
                "Popup suppression / errors: "
                f"{metrics['suppressed_popup_visible']} / {metrics['errors']}"
            ),
        ]
