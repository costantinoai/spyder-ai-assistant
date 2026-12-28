"""Thin wrappers around the Ollama and OpenAI-compatible model servers.

This module provides blocking client helpers for inline completions, and
the Ollama client that the chat provider streams through.
They have no Qt dependencies and must only be called from a worker thread.

All methods are synchronous (blocking).
"""

import logging
import time

import httpx

from spyder_ai_assistant.utils.constants import DEFAULT_OLLAMA_HOST
from spyder_ai_assistant.utils.provider_profiles import (
    CHAT_COMPLETIONS_PATH,
    build_request_headers,
    compatible_api_url,
)
from ollama import Client, ResponseError

logger = logging.getLogger(__name__)

# The ollama package waits forever by default, so a server that stops
# answering would leave a chat request hanging until Stop. Connecting must be quick;
# between two pieces of an answer a large model may first have to load, so
# that wait is long but finite.
OLLAMA_CONNECT_TIMEOUT_S = 5.0
OLLAMA_READ_TIMEOUT_S = 300.0

# How long Ollama keeps the model resident after a request. Ollama's default
# is five minutes, after which the next completion pays a full model load
# (several seconds for a 9 GB model). Inline completions are bursty with
# long idle gaps, so keep the model warm for a full working session.
MODEL_KEEP_ALIVE = "30m"


def _blank_line_after_complete_statement(prefix):
    """Return True when the cursor is on a fresh line after a complete line.

    Parameters
    ----------
    prefix : str
        The document text before the cursor.

    Returns
    -------
    bool
        True when the current line is blank and the last non-blank line
        does not leave a statement open.
    """
    # Text on the current line means the person is mid-statement.
    text = str(prefix or "")
    current_line = text.rsplit("\n", 1)[-1]
    if current_line.strip():
        return False

    # Look at the last non-blank line: an open bracket, a trailing operator,
    # a continuation or a block opener means the statement goes on.
    lines = text.splitlines()
    for line in reversed(lines):
        stripped = line.rstrip()
        if not stripped.strip():
            continue
        if stripped.endswith(
            ("(", "[", "{", "\\", "+", "-", "*", "/", "%", "&", "|", "^", ",")
        ):
            return False
        if stripped.endswith((" and", " or", " in", " is", " not")):
            return False
        if stripped.endswith(":"):
            return False
        return True
    return False


def _has_meaningful_suffix_context(suffix):
    """Return True when the suffix contains more than whitespace.

    Parameters
    ----------
    suffix : str
        The document text after the cursor.

    Returns
    -------
    bool
        Whether a fill-in-the-middle request has right-side context to use.
    """
    return bool(str(suffix or "").strip())


def build_completion_system_prompt(system=None, *, blank_line_mode=False):
    """Return the shared system prompt for completion backends.

    Parameters
    ----------
    system : str, optional
        A custom prompt that replaces the default rules.
    blank_line_mode : bool
        Add a rule against continuing the previous line, for a cursor on a
        fresh line after a complete statement.

    Returns
    -------
    str
        The system prompt.
    """
    base = system or (
        "You are a code completion engine inside an IDE. "
        "Fill in the code between the prefix (before cursor) and "
        "suffix (after cursor). "
        "RULES: "
        "1) Output ONLY the new code to insert at the cursor position. "
        "2) NEVER repeat code from the prefix (before cursor). "
        "3) NEVER repeat code from the suffix (after cursor). "
        "4) The inserted code must integrate seamlessly — it will be "
        "placed between the prefix and suffix. "
        "5) NEVER use markdown formatting — no ```, no fences. "
        "6) Output raw code only, no explanations. "
        "7) Write complete, well-structured code. Include docstrings, "
        "comments, and full function bodies when appropriate."
    )
    if blank_line_mode:
        base += (
            " 8) If the cursor is on a fresh blank line after a complete "
            "statement, start the next statement or block on the current line. "
            "Do NOT continue the previous line with a leading operator or comma."
        )
    return base


def build_completion_stop_sequences(single_line=False):
    """Return default stop sequences for inline completions.

    Parameters
    ----------
    single_line : bool
        Whether only the current line should be completed.

    Returns
    -------
    list of str
        A newline for one line; otherwise three blank lines, the start of a
        new class or function, or a new Spyder cell.
    """
    if single_line:
        return ["\n"]
    return [
        "\n\n\n",
        "\nclass ",
        "\ndef ",
        "\n# %%",
    ]


def _is_blank_line_completion_context(prefix):
    """Return True when the cursor sits on an otherwise blank line.

    Parameters
    ----------
    prefix : str
        The document text before the cursor.

    Returns
    -------
    bool
        Whether the text after the last newline is only whitespace.
    """
    current_line = (prefix or "").rsplit("\n", 1)[-1]
    return not current_line.strip()


def build_completion_user_prompt(
    prefix,
    suffix="",
    single_line=False,
    *,
    blank_line_mode=False,
):
    """Render one provider-agnostic prefix/suffix completion prompt.

    Parameters
    ----------
    prefix, suffix : str
        Code before and after the cursor.
    single_line : bool
        Ask for a short continuation of the current line.
    blank_line_mode : bool
        Ask for a new statement on the blank current line; this wins over
        ``single_line``.

    Returns
    -------
    str
        The user message for a chat-style completion request.
    """
    # How much code to ask for.
    completion_scope = (
        "Return a concise continuation for the current line."
        if single_line
        else "Return the next complete code block or lines to insert."
    )
    if blank_line_mode:
        completion_scope = (
            "Return the next statement or block that should start on the "
            "current blank line."
        )
    return (
        "Complete the code at the cursor and return only the inserted text.\n\n"
        "Prefix (before cursor):\n"
        f"{prefix or ''}\n\n"
        "Suffix (after cursor):\n"
        f"{suffix or ''}\n\n"
        f"{completion_scope} "
        "Return only the code to insert at the cursor. "
        "Do not repeat the prefix. Do not repeat the suffix. "
        "Do not start with a bare operator or comma when the current line is blank. "
        "Do not use markdown fences or explanations."
    )


def _looks_like_empty_completion_meta(text):
    """Return True when one completion response is only formatting/meta.

    Parameters
    ----------
    text : str
        The raw completion.

    Returns
    -------
    bool
        True for an empty answer or a bare code fence or language tag.
    """
    stripped = str(text or "").strip().lower()
    if not stripped:
        return True
    fence_only = {
        "```",
        "```python",
        "```py",
        "python",
    }
    return stripped in fence_only


def _refuses_thinking(error):
    """Whether Ollama rejected a chat because of its thinking level.

    A model without thinking answers 400, "<model> does not support thinking";
    one that only knows on and off names the level it does not support.

    Parameters
    ----------
    error : ollama.ResponseError
        The error of the chat request.

    Returns
    -------
    bool
        True when the same request without a level can work.
    """
    return error.status_code == 400 and "think" in str(error).lower()


class OllamaClient:
    """Stateless client for communicating with the Ollama API.

    Wraps the official ollama Python package to provide a clean interface
    for the plugin's backend worker. All methods are blocking — they must
    be called from a background thread to avoid freezing the UI.

    Parameters
    ----------
    host : str
        Ollama server URL (e.g., "http://localhost:11434").
    """

    def __init__(self, host=DEFAULT_OLLAMA_HOST):
        """Build the ollama client with bounded connect and read timeouts.

        Parameters
        ----------
        host : str
            Ollama server URL.
        """
        self._host = host
        self._client = Client(
            host=host,
            timeout=httpx.Timeout(
                OLLAMA_READ_TIMEOUT_S, connect=OLLAMA_CONNECT_TIMEOUT_S
            ),
        )
        # Track models that don't support FIM (suffix) to avoid retrying
        self._fim_unsupported_models = set()
        # And models that refuse a thinking level, for the same reason
        self._think_unsupported_models = set()

    @property
    def host(self):
        """The configured Ollama server URL."""
        return self._host

    def is_available(self, timeout=2.0):
        """Check if the Ollama server is reachable.

        Performs a lightweight HTTP GET to the model listing endpoint
        as a health check. Returns False on connection failure or timeout.

        Args:
            timeout: Connection timeout in seconds.

        Returns:
            True if the server responds with HTTP 200.
        """
        import httpx

        try:
            response = httpx.get(f"{self._host}/api/tags", timeout=timeout)
            return response.status_code == 200
        except (httpx.ConnectError, httpx.TimeoutException):
            return False

    def list_models(self):
        """List all locally available models with metadata.

        Queries the Ollama server for installed models and returns
        a sorted list of model info dictionaries.

        Returns:
            List of dicts with keys: name, family, parameter_size,
            quantization, size_gb. Sorted alphabetically by name.
            Empty list if the server is unreachable. Models that cannot
            generate text (embedding models) are left out: every caller
            offers these for chat or completion.
        """
        try:
            response = self._client.list()
            models = []
            # Keep text models only, with the metadata the selector shows.
            for m in response.models:
                if not self._generates_text(m.model):
                    logger.info("Leaving out %s: it cannot generate text", m.model)
                    continue
                models.append(
                    {
                        "name": m.model,
                        "family": m.details.family,
                        "parameter_size": m.details.parameter_size,
                        "quantization": m.details.quantization_level,
                        "size_gb": round(m.size / 1e9, 1),
                    }
                )
            # Sort alphabetically for consistent ordering in the UI
            models.sort(key=lambda x: x["name"])
            return models
        except Exception as e:
            logger.warning("Failed to list models: %s", e)
            return []

    def _generates_text(self, name):
        """Whether Ollama reports that ``name`` can generate text.

        Asked per model through ``show``, whose ``capabilities`` lists
        "completion" for a text model and only "embedding" for an embedding
        model. When the answer is unknown (an Ollama too old to report
        capabilities, or a failed call) the model is kept, as it was before
        this check existed.

        Parameters
        ----------
        name : str
            Model name.

        Returns
        -------
        bool
            False only when Ollama lists capabilities without "completion".
        """
        try:
            capabilities = self._client.show(name).capabilities
        except Exception as error:
            logger.debug("Could not read the capabilities of %s: %s", name, error)
            return True
        if not capabilities:
            return True
        return "completion" in capabilities

    def chat_stream(self, model, messages, options=None):
        """Send a chat request and yield streaming response chunks.

        Opens a streaming connection to Ollama's /api/chat endpoint
        and yields each token as it arrives. The final chunk includes
        performance metrics (token count, generation speed).

        Args:
            model: Ollama model name (e.g., "gpt-oss-20b-abliterated").
            messages: Conversation history as list of role/content dicts.
            options: Model parameters dict (temperature, num_predict, etc.).
                ``think`` is the thinking level ("low", "medium", "high"), or
                None to leave it to the model; a model that refuses it is
                asked again without it.

        Yields:
            Dict with keys:
                - content (str): The text token for this chunk.
                - done (bool): Whether this is the final chunk.
            Final chunk additionally includes:
                - eval_count (int): Number of tokens generated.
                - eval_duration (int): Generation time in nanoseconds.
                - prompt_eval_count (int): Number of prompt tokens.

        Raises:
            ollama.ResponseError: Model not found or server error.
            ConnectionError: Ollama server is unreachable.
        """
        # The thinking level is a field of the request, not a model parameter.
        options = dict(options or {})
        think = options.pop("think", None)
        if model in self._think_unsupported_models:
            think = None
        try:
            yield from self._stream_answer(model, messages, options, think)
        except ResponseError as error:
            # Ollama refuses the level before it writes anything, so nothing
            # has been shown yet and the same question can be asked again.
            if think is None or not _refuses_thinking(error):
                raise
            logger.info("Model %s refuses a thinking level, sending none", model)
            self._think_unsupported_models.add(model)
            yield from self._stream_answer(model, messages, options, None)

    def _stream_answer(self, model, messages, options, think):
        """Stream one chat answer from Ollama, as :meth:`chat_stream` yields it.

        Parameters
        ----------
        model : str
            Ollama model name.
        messages : list of dict
            Conversation history.
        options : dict
            Model parameters, without the thinking level.
        think : str or None
            Thinking level, None to send none.

        Yields
        ------
        dict
            ``content`` and ``done``; the last one also the token counts.
        """
        # Ask for a streamed answer and keep the model loaded afterwards.
        stream = self._client.chat(
            model=model,
            messages=messages,
            stream=True,
            think=think,
            options=options,
            keep_alive=MODEL_KEEP_ALIVE,
        )
        for chunk in stream:
            result = {
                "content": chunk.message.content,
                "done": getattr(chunk, "done", False),
            }
            # The final chunk carries performance metrics for display.
            # Use getattr for safety since intermediate chunks may not
            # have these attributes populated.
            if result["done"]:
                result["eval_count"] = getattr(chunk, "eval_count", 0) or 0
                result["eval_duration"] = getattr(chunk, "eval_duration", 0) or 0
                result["prompt_eval_count"] = (
                    getattr(chunk, "prompt_eval_count", 0) or 0
                )
            yield result

    def close(self):
        """Release the underlying HTTP connection pool."""
        # The ollama client keeps its httpx client in ``_client``; close that
        # when present, else the ollama client itself if it can be closed.
        inner = getattr(self._client, "_client", None)
        closer = getattr(inner, "close", None) or getattr(self._client, "close", None)
        if callable(closer):
            try:
                closer()
            except Exception as error:  # pragma: no cover - best effort
                logger.debug("Ignoring Ollama client close error: %s", error)

    def warm_up(self, model):
        """Load ``model`` into memory so the first real request is fast.

        Ollama treats a generate call with an empty prompt as "load the
        model and return"; nothing is generated. Returns the elapsed
        seconds. Raises on connection or model errors so the caller can
        surface them.

        Parameters
        ----------
        model : str
            Model name.

        Returns
        -------
        float
            Seconds the load took.
        """
        started = time.monotonic()
        self._client.generate(
            model=model,
            prompt="",
            stream=False,
            keep_alive=MODEL_KEEP_ALIVE,
        )
        elapsed = time.monotonic() - started
        logger.info(
            "Ollama model warm-up complete: host=%s model=%s elapsed=%.2fs",
            self._host,
            model,
            elapsed,
        )
        return elapsed

    def generate_completion(
        self, model, prefix, suffix="", system=None, options=None, single_line=False
    ):
        """Generate a FIM (Fill-in-Middle) code completion.

        Calls Ollama's /api/generate endpoint with prefix and suffix
        to produce an inline completion at the cursor position. This is
        a synchronous, non-streaming call because completions need the
        full result before presenting it in the editor dropdown.

        If the model doesn't support FIM (suffix), automatically falls
        back to prefix-only completion. This is tracked per-model to
        avoid retrying on every request.

        Typical latency: 0.5–2s for small MoE models (e.g., Qwen3-Coder-3B).

        Args:
            model: Ollama model name (e.g., "qooba/qwen3-coder-30b...").
            prefix: Code text before the cursor (the model completes after this).
            suffix: Code text after the cursor (provides right-side context).
            system: System prompt override. Defaults to a minimal code-only prompt.
            options: Model parameters dict (temperature, num_predict, etc.).
            single_line: If True, stop at the first newline. Used for the
                common "finish this line" case so completions stay concise.

        Returns:
            The generated completion text (str).

        Raises:
            ollama.ResponseError: Model not found or server error.
            ConnectionError: Ollama server is unreachable.
        """
        # Decide once whether the cursor starts a fresh statement: it changes
        # both the prompt and the chat fallback below.
        blank_line_mode = _blank_line_after_complete_statement(prefix)
        default_system = build_completion_system_prompt(
            system=system,
            blank_line_mode=blank_line_mode,
        )
        # Stop sequences keep the model from writing past the block.
        merged_options = self._completion_options(options, single_line)
        logger.info(
            "Ollama completion request: host=%s model=%s single_line=%s prefix_chars=%d suffix_chars=%d stop=%s",
            self._host,
            model,
            single_line,
            len(prefix or ""),
            len(suffix or ""),
            merged_options.get("stop"),
        )

        # Try FIM (with suffix) first, unless we already know this model
        # doesn't support it. Fall back to prefix-only on "does not support
        # insert" errors.
        use_suffix = (
            _has_meaningful_suffix_context(suffix)
            and model not in self._fim_unsupported_models
        )

        if use_suffix:
            answered, fim_text = self._generate_with_suffix(
                model, prefix, suffix, default_system, merged_options
            )
            if answered:
                return fim_text

        # Prefix-only fallback works poorly on several local models because it
        # tends to emit markdown fences or other meta tokens. Use the chat API
        # instead, which behaves much more reliably for these models.
        chat_text = self._complete_via_chat_fallback(
            model,
            prefix,
            suffix,
            default_system,
            merged_options,
            single_line,
            blank_line_mode,
        )
        if chat_text is not None:
            return chat_text

        # Last resort: a plain prefix-only generate call.
        return self._generate_prefix_only(model, prefix, default_system, merged_options)

    @staticmethod
    def _completion_options(options, single_line):
        """Return the generation options with stop sequences filled in.

        Parameters
        ----------
        options : dict or None
            Options from the caller; a ``stop`` entry there is kept.
        single_line : bool
            Whether to stop at the first newline.

        Returns
        -------
        dict
            A copy of the options with ``stop`` set.
        """
        merged_options = dict(options or {})

        # Add stop sequences to prevent the model from generating too much.
        # Stop on patterns that indicate a new top-level definition or
        # excessive blank lines (signals the function/block is complete).
        if "stop" not in merged_options:
            merged_options["stop"] = build_completion_stop_sequences(
                single_line=single_line
            )
        return merged_options

    def _generate_with_suffix(self, model, prefix, suffix, system, options):
        """Ask for a fill-in-the-middle completion with prefix and suffix.

        Parameters
        ----------
        model : str
            Ollama model name.
        prefix, suffix : str
            Code before and after the cursor.
        system : str
            System prompt.
        options : dict
            Generation options with stop sequences.

        Returns
        -------
        tuple of (bool, str)
            ``(True, text)`` when the model answered; ``(False, "")`` when
            it does not support FIM, so the caller falls back.

        Raises
        ------
        ollama.ResponseError
            Any other server error.
        """
        try:
            response = self._client.generate(
                model=model,
                prompt=prefix,
                suffix=suffix,
                system=system,
                options=options,
                stream=False,
                keep_alive=MODEL_KEEP_ALIVE,
            )
            logger.info(
                "Ollama completion response received via FIM: model=%s chars=%d",
                model,
                len(getattr(response, "response", "") or ""),
            )
            return True, response.response
        except ResponseError as e:
            if "does not support insert" in str(e):
                # Model doesn't support FIM — remember this and fall back
                self._fim_unsupported_models.add(model)
                logger.info(
                    "Model %s doesn't support FIM, falling back to "
                    "prefix-only completion",
                    model,
                )
            else:
                raise
        return False, ""

    def _complete_via_chat_fallback(
        self, model, prefix, suffix, system, options, single_line, blank_line_mode
    ):
        """Ask for the completion through the chat API instead of FIM.

        Parameters
        ----------
        model : str
            Ollama model name.
        prefix, suffix : str
            Code before and after the cursor.
        system : str
            System prompt.
        options : dict
            Generation options with stop sequences.
        single_line : bool
            Whether a one-line completion was asked for.
        blank_line_mode : bool
            Whether the cursor starts a fresh statement.

        Returns
        -------
        str or None
            The completion, or None when the chat call failed or gave only
            fences or other meta text, so the caller tries prefix-only.
        """
        try:
            response_text = self._generate_completion_via_chat(
                model=model,
                prefix=prefix,
                suffix=suffix,
                system=system,
                options=options,
                single_line=single_line,
                blank_line_mode=blank_line_mode,
            )
            # Meta-only output on a blank line: the one-line stop cut the
            # answer at its first newline, so try once more with block stops.
            if _looks_like_empty_completion_meta(response_text):
                logger.info(
                    "Ollama completion chat fallback returned meta-only output: model=%s raw=%r",
                    model,
                    response_text,
                )
                if single_line and _is_blank_line_completion_context(prefix):
                    retry_text = self._retry_blank_line_via_chat(
                        model, prefix, suffix, system, options, blank_line_mode
                    )
                    if not _looks_like_empty_completion_meta(retry_text):
                        return retry_text
            logger.info(
                "Ollama completion response received via chat fallback: model=%s chars=%d",
                model,
                len(response_text or ""),
            )
            # Only real code counts as an answer.
            if not _looks_like_empty_completion_meta(response_text):
                return response_text
        except Exception as chat_error:
            logger.info(
                "Ollama completion chat fallback failed for model=%s; retrying prefix-only generate: %s",
                model,
                chat_error,
            )
        return None

    def _retry_blank_line_via_chat(
        self, model, prefix, suffix, system, options, blank_line_mode
    ):
        """Repeat the chat completion with multi-line stop sequences.

        Parameters
        ----------
        model : str
            Ollama model name.
        prefix, suffix : str
            Code before and after the cursor.
        system : str
            System prompt.
        options : dict
            The first request's options; copied, not changed.
        blank_line_mode : bool
            Whether the cursor starts a fresh statement.

        Returns
        -------
        str
            The retried completion text.
        """
        retry_options = dict(options)
        retry_options["stop"] = build_completion_stop_sequences(single_line=False)
        retry_text = self._generate_completion_via_chat(
            model=model,
            prefix=prefix,
            suffix=suffix,
            system=system,
            options=retry_options,
            single_line=False,
            blank_line_mode=blank_line_mode,
        )
        logger.info(
            "Ollama completion blank-line retry response received via chat fallback: model=%s chars=%d raw=%r",
            model,
            len(retry_text or ""),
            retry_text,
        )
        return retry_text

    def _generate_prefix_only(self, model, prefix, system, options):
        """Ask for a completion from the prefix alone, without the suffix.

        Parameters
        ----------
        model : str
            Ollama model name.
        prefix : str
            Code before the cursor.
        system : str
            System prompt.
        options : dict
            Generation options with stop sequences.

        Returns
        -------
        str
            The completion text, possibly meta-only (logged, not filtered).
        """
        response = self._client.generate(
            model=model,
            prompt=prefix,
            system=system,
            options=options,
            stream=False,
            keep_alive=MODEL_KEEP_ALIVE,
        )
        response_text = getattr(response, "response", "") or ""
        logger.info(
            "Ollama completion response received via prefix-only mode: model=%s chars=%d",
            model,
            len(response_text),
        )
        # Nothing better is left to try, so meta-only output is returned
        # as it is and only noted in the log.
        if _looks_like_empty_completion_meta(response_text):
            logger.info(
                "Ollama prefix-only completion looks like empty meta output: model=%s raw=%r",
                model,
                response_text,
            )
        return response_text

    def _generate_completion_via_chat(
        self,
        model,
        prefix,
        suffix,
        system,
        options,
        single_line,
        blank_line_mode=False,
    ):
        """Generate one completion through Ollama's chat endpoint.

        Parameters
        ----------
        model : str
            Ollama model name.
        prefix, suffix : str
            Code before and after the cursor.
        system : str
            System prompt.
        options : dict
            Generation options with stop sequences.
        single_line : bool
            Whether a one-line completion was asked for.
        blank_line_mode : bool
            Whether the cursor starts a fresh statement.

        Returns
        -------
        str
            The answer text, empty when there is none.
        """
        # The code goes into a user message that states the completion task.
        messages = [
            {"role": "system", "content": system},
            {
                "role": "user",
                "content": build_completion_user_prompt(
                    prefix,
                    suffix,
                    single_line=single_line,
                    blank_line_mode=blank_line_mode,
                ),
            },
        ]
        logger.info(
            "Ollama completion chat fallback request: host=%s model=%s single_line=%s prefix_chars=%d suffix_chars=%d stop=%s",
            self._host,
            model,
            single_line,
            len(prefix or ""),
            len(suffix or ""),
            options.get("stop"),
        )
        response = self._client.chat(
            model=model,
            messages=messages,
            options=options,
            stream=False,
            keep_alive=MODEL_KEEP_ALIVE,
        )
        # Read the content from a response object or a plain dict.
        message = getattr(response, "message", None)
        if message is None and isinstance(response, dict):
            message = response.get("message") or {}
        content = getattr(message, "content", None)
        if content is None and isinstance(message, dict):
            content = message.get("content")
        return str(content or "")


class OpenAICompatibleCompletionClient:
    """Blocking OpenAI-compatible client for inline completions."""

    def __init__(self, base_url, api_key="", custom_headers=""):
        """Build the HTTP client for one endpoint.

        Parameters
        ----------
        base_url : str
            Endpoint root or ``/v1`` URL.
        api_key : str
            Bearer token; empty for servers without authentication.
        custom_headers : str or dict
            Extra request headers: ``Name: value`` lines as edited in the
            profiles dialog, or an already parsed mapping. See
            ``build_request_headers`` for how they combine with the key.
        """
        self._base_url = str(base_url or "").rstrip("/")
        self._client = httpx.Client(
            base_url=compatible_api_url(self._base_url),
            headers=build_request_headers(custom_headers, api_key),
            timeout=30.0,
        )

    def close(self):
        """Release the underlying HTTP connection pool."""
        # Best effort at shutdown: a failure is logged, not raised.
        try:
            self._client.close()
        except Exception as error:  # pragma: no cover - best effort
            logger.debug("Ignoring compatible client close error: %s", error)

    def generate_completion(
        self,
        model,
        prefix,
        suffix="",
        system=None,
        options=None,
        single_line=False,
    ):
        """Generate one completion through `/v1/chat/completions`.

        Parameters
        ----------
        model : str
            Model id on the endpoint.
        prefix, suffix : str
            Code before and after the cursor.
        system : str, optional
            System prompt override.
        options : dict, optional
            ``temperature``, ``num_predict`` and ``stop`` are used.
        single_line : bool
            Whether to stop at the first newline.

        Returns
        -------
        str
            The completion text, empty when the server sent none.
        """
        # The request body: same prompts as the Ollama chat fallback.
        payload = self._completion_payload(
            model, prefix, suffix, system, options, single_line
        )
        logger.info(
            "OpenAI-compatible completion request: base_url=%s model=%s single_line=%s prefix_chars=%d suffix_chars=%d stop=%s",
            self._base_url,
            model,
            single_line,
            len(prefix or ""),
            len(suffix or ""),
            payload.get("stop"),
        )

        # Send it; an HTTP error status raises for the caller to describe.
        response = self._client.post(CHAT_COMPLETIONS_PATH, json=payload)
        response.raise_for_status()
        content = self._response_text(response.json())
        logger.info(
            "OpenAI-compatible completion response received: model=%s chars=%d",
            model,
            len(str(content or "")),
        )
        return str(content or "")

    @staticmethod
    def _completion_payload(model, prefix, suffix, system, options, single_line):
        """Build the JSON body of one non-streaming completion request.

        Parameters
        ----------
        model : str
            Model id on the endpoint.
        prefix, suffix : str
            Code before and after the cursor.
        system : str or None
            System prompt override.
        options : dict or None
            Ollama-style options; ``num_predict`` maps to ``max_tokens``.
        single_line : bool
            Whether to stop at the first newline.

        Returns
        -------
        dict
            The request body.
        """
        merged_options = dict(options or {})
        # System and user messages, both aware of a fresh blank line.
        payload = {
            "model": model,
            "messages": [
                {
                    "role": "system",
                    "content": build_completion_system_prompt(
                        system=system,
                        blank_line_mode=_blank_line_after_complete_statement(prefix),
                    ),
                },
                {
                    "role": "user",
                    "content": build_completion_user_prompt(
                        prefix,
                        suffix,
                        single_line=single_line,
                        blank_line_mode=_blank_line_after_complete_statement(prefix),
                    ),
                },
            ],
            "stream": False,
        }
        # Only the options the OpenAI format knows are sent.
        if "temperature" in merged_options:
            payload["temperature"] = merged_options["temperature"]
        if "num_predict" in merged_options:
            payload["max_tokens"] = merged_options["num_predict"]

        # The caller's stop sequences, else the defaults.
        stop = merged_options.get("stop")
        if not stop:
            stop = build_completion_stop_sequences(single_line=single_line)
        if stop:
            payload["stop"] = list(stop)
        return payload

    @staticmethod
    def _response_text(data):
        """Return the completion text of one chat-completions response.

        Parameters
        ----------
        data : dict
            The decoded JSON response.

        Returns
        -------
        str or None
            The message content; servers that send content as a list of
            parts have their text parts joined, and servers that answer in
            the older ``text`` field are read too.
        """
        choice = (data.get("choices") or [{}])[0]
        message = choice.get("message") or {}
        content = message.get("content")
        # Content given as a list of parts: join their text.
        if isinstance(content, list):
            parts = []
            for item in content:
                if isinstance(item, dict):
                    text = item.get("text") or item.get("content") or ""
                    if text:
                        parts.append(str(text))
            content = "".join(parts)
        # No message content: use the completion-style ``text`` field.
        if not content:
            content = choice.get("text", "") or data.get("text", "") or ""
        return content
