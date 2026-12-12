"""Background QThread worker for provider-aware chat API calls.

The chat pane uses one dedicated Qt worker thread so streaming model
responses never block Spyder's UI. The transport is provider-agnostic: the
worker delegates model listing and chat streaming to a small provider
registry built from the current plugin settings snapshot.
"""

from __future__ import annotations

import logging

from qtpy.QtCore import QObject, QMutex, QMutexLocker, Signal

from spyder_ai_assistant.backend.chat_providers import ChatProviderRegistry
from spyder_ai_assistant.utils.constants import DEFAULT_OLLAMA_HOST
from spyder_ai_assistant.utils.error_messages import describe_provider_failure

logger = logging.getLogger(__name__)


class ChatWorker(QObject):
    """Worker that executes chat-provider requests on a background thread.

    Its slots run on the worker thread; results go back to the UI thread
    through the signals below. Requests with an id (inline prompts) use the
    ``request_*`` signals so several requests can share the worker.
    """

    # Plain chat stream: text pieces, the final answer with usage counts.
    chunk_received = Signal(str)
    response_ready = Signal(str, dict)
    # The same results for requests with an id, the id first.
    request_chunk_received = Signal(str, str)
    request_response_ready = Signal(str, str, dict)
    request_error_occurred = Signal(str, str)
    # Model listing, provider diagnostics, errors and the worker state.
    models_listed = Signal(list)
    provider_diagnostics_ready = Signal(list)
    error_occurred = Signal(str)
    status_changed = Signal(str)

    def __init__(self, settings=None):
        """Store the settings; the provider registry is built on first use.

        Parameters
        ----------
        settings : dict, optional
            Snapshot of the plugin settings (hosts, profiles, keys).
        """
        super().__init__()
        self._settings = dict(settings or {})
        # Built lazily on the worker thread, where its clients will be used.
        self._registry = None
        # Cancellation state, shared with the UI thread under the mutex.
        self._abort = False
        self._cancelled_requests = set()
        self._mutex = QMutex()

    def update_settings(self, settings):
        """Replace the provider settings snapshot on the worker thread.

        Parameters
        ----------
        settings : dict
            The new settings snapshot.
        """
        self._settings = dict(settings or {})
        # The previous registry owns HTTP connection pools; release them
        # instead of leaving them to the garbage collector.
        if self._registry is not None:
            self._registry.close()
        # Build the registry for the new settings at once.
        self._registry = ChatProviderRegistry(self._settings)
        logger.info(
            "Chat worker provider settings updated: ollama=%s, profile_count=%d",
            self._settings.get("ollama_host", ""),
            len(self._settings.get("provider_profiles", []) or []),
        )

    def send_chat(self, provider_id, model, messages, options):
        """Send a streaming chat request through the selected provider.

        Parameters
        ----------
        provider_id : str
            Provider to send the request to.
        model : str
            Model name.
        messages : list of dict
            Chat history.
        options : dict
            Generation options; ``_spyder_request_id`` carries the request
            id and is removed before the options reach the provider.
        """
        # Take the request id out of the options; providers must not see it.
        options = dict(options or {})
        request_id = options.pop("_spyder_request_id", "")
        # A request cancelled while it waited in the queue is dropped; any
        # other request clears an earlier general abort.
        with QMutexLocker(self._mutex):
            if request_id and request_id in self._cancelled_requests:
                self._cancelled_requests.discard(request_id)
                return
            self._abort = False
        try:
            self._stream_chat(provider_id, model, messages, options, request_id)
        finally:
            # The request is over: forget its cancellation either way.
            with QMutexLocker(self._mutex):
                self._cancelled_requests.discard(request_id)

    def _emit_chat_result(self, name, request_id, *args):
        """Emit one result signal unless the request was stopped meanwhile.

        Parameters
        ----------
        name : str
            Base name of the signal: ``chunk_received``, ``response_ready``
            or ``error_occurred``.
        request_id : str
            Id of the request, or "" for the plain chat stream.
        *args
            The signal payload.
        """
        # A stopped request must leave no trace in the UI.
        with QMutexLocker(self._mutex):
            if self._abort or request_id in self._cancelled_requests:
                return
        # Requests with an id use the ``request_*`` signals, which carry the
        # id so the caller can route the result; the chat pane uses the rest.
        if request_id:
            getattr(self, "request_" + name).emit(request_id, *args)
        else:
            getattr(self, name).emit(*args)

    def _stream_chat(self, provider_id, model, messages, options, request_id):
        """Stream one chat answer and emit its chunks and final response.

        Parameters
        ----------
        provider_id : str
            Provider to send the request to.
        model : str
            Model name.
        messages : list of dict
            Chat history.
        options : dict
            Generation options, without the request id.
        request_id : str
            Id of the request, or "" for the plain chat stream.
        """
        self.status_changed.emit("generating")

        try:
            self._ensure_registry()
            chunks = []
            for chunk_data in self._registry.chat_stream(
                    provider_id,
                    model,
                    messages,
                    options):
                # Stop at once when the person aborted the answer.
                with QMutexLocker(self._mutex):
                    if self._abort:
                        logger.info(
                            "Chat worker aborted streaming response from %s/%s",
                            provider_id,
                            model,
                        )
                        return

                # Pass each piece of text on as it arrives.
                content = chunk_data.get("content", "") or ""
                if content:
                    chunks.append(content)
                    self._emit_chat_result("chunk_received", request_id, content)

                # The last chunk carries the usage counts: send the whole
                # answer with them and stop.
                if chunk_data.get("done"):
                    self._emit_final_response(
                        chunks, chunk_data, provider_id, model, request_id
                    )
                    return

            # The stream ended without a final chunk: send what arrived.
            self._emit_unmarked_end(chunks, provider_id, model, request_id)
        except Exception as error:  # pragma: no cover - threaded guard
            self._report_stream_failure(error, provider_id, model, request_id)

    def _emit_final_response(self, chunks, chunk_data, provider_id, model,
                             request_id):
        """Emit the full answer with the usage counts of its last chunk.

        Parameters
        ----------
        chunks : list of str
            The text pieces received so far.
        chunk_data : dict
            The final chunk, with ``eval_count``, ``eval_duration`` and
            ``prompt_eval_count`` when the provider reports them.
        provider_id, model, request_id : str
            Identify the request in the log and in the emitted signal.
        """
        full_response = "".join(chunks)
        # Missing or empty counts become 0 so the UI can always do arithmetic.
        metrics = {
            "eval_count": int(chunk_data.get("eval_count", 0) or 0),
            "eval_duration": int(
                chunk_data.get("eval_duration", 0) or 0
            ),
            "prompt_eval_count": int(
                chunk_data.get("prompt_eval_count", 0) or 0
            ),
        }
        logger.info(
            "Chat worker completed response from %s/%s (%d chars)",
            provider_id,
            model,
            len(full_response),
        )
        self._emit_chat_result("response_ready", request_id, full_response, metrics)

    def _emit_unmarked_end(self, chunks, provider_id, model, request_id):
        """Emit the answer of a stream that ended without a done marker.

        Parameters
        ----------
        chunks : list of str
            The text pieces received.
        provider_id, model, request_id : str
            Identify the request in the log and in the emitted signal.
        """
        full_response = "".join(chunks)
        logger.info(
            "Chat worker ended stream without explicit done marker from %s/%s",
            provider_id,
            model,
        )
        # No usage counts are known, so they are all reported as 0.
        self._emit_chat_result(
            "response_ready", request_id,
            full_response,
            {
                "eval_count": 0,
                "eval_duration": 0,
                "prompt_eval_count": 0,
            },
        )

    def _report_stream_failure(self, error, provider_id, model, request_id):
        """Log a failed chat request and emit an actionable error message.

        Parameters
        ----------
        error : Exception
            The exception raised while streaming.
        provider_id, model, request_id : str
            Identify the request in the log and in the emitted signal.
        """
        # A request that was stopped on purpose may fail as it is torn down;
        # that failure is not news to the person.
        with QMutexLocker(self._mutex):
            if self._abort or request_id in self._cancelled_requests:
                return
        logger.warning(
            "Chat worker request failed for %s/%s: %s",
            provider_id,
            model,
            error,
        )
        self._emit_chat_result(
            "error_occurred", request_id,
            self._format_error(error, provider_id, model=model)
        )

    def list_models(self):
        """Fetch models from every configured chat provider.

        Emits the per-provider diagnostics first, then the model list, so
        the status tooltip is ready when the selector fills.
        """
        self.status_changed.emit("loading_models")
        try:
            self._ensure_registry()
            models, diagnostics = self._registry.list_models_with_diagnostics()
            logger.info("Chat worker discovered %d chat model(s)", len(models))
            # One log line per provider, for support and debugging.
            for diagnostic in diagnostics:
                logger.info(
                    "Provider diagnostic: id=%s kind=%s label=%s status=%s models=%d endpoint=%s message=%s",
                    diagnostic.get("provider_id", ""),
                    diagnostic.get("provider_kind", ""),
                    diagnostic.get("provider_label", ""),
                    diagnostic.get("status", ""),
                    diagnostic.get("model_count", 0),
                    diagnostic.get("endpoint", ""),
                    diagnostic.get("message", ""),
                )
            self.provider_diagnostics_ready.emit(diagnostics)
            self.models_listed.emit(models)
        except Exception as error:  # pragma: no cover - threaded guard
            logger.warning("Chat worker failed to list models: %s", error)
            self.error_occurred.emit(self._format_error(error))

    def abort(self, request_id=""):
        """Request cancellation of the current streaming operation.

        Parameters
        ----------
        request_id : str
            Also cancel this request, so its queued run is dropped too.
        """
        with QMutexLocker(self._mutex):
            self._abort = True
            if request_id:
                self._cancelled_requests.add(request_id)

    def cancel_request(self, request_id):
        """Cancel one request by its id, leaving any other request running.

        Unlike ``abort``, the general flag stays down: an inline prompt
        cancelled while a chat answer streams must not stop the chat. The
        request's results are dropped whether it is running or still queued.

        Parameters
        ----------
        request_id : str
            Id of the request to cancel.
        """
        with QMutexLocker(self._mutex):
            self._cancelled_requests.add(request_id)

    def _ensure_registry(self):
        """Create the provider registry lazily on the worker thread.

        Built here rather than in ``__init__`` so its HTTP clients belong to
        the thread that uses them.
        """
        if self._registry is None:
            self._registry = ChatProviderRegistry(self._settings)

    def _format_error(self, error, provider_id="", model=""):
        """Convert provider errors to one actionable user-facing message.

        The classification and the wording live in utils.error_messages, so
        the transcript, the provider diagnostics tooltip and the profile
        connection test all describe the same outage the same way.

        Parameters
        ----------
        error : Exception
            The exception raised by the provider call.
        provider_id : str
            Provider the request went to.
        model : str
            Model that was requested.

        Returns
        -------
        str
            The user-facing message.
        """
        return describe_provider_failure(
            error,
            provider_label=self._provider_label(provider_id),
            endpoint=self._provider_endpoint(provider_id),
            provider_kind=self._provider_kind(provider_id),
            model=model,
        )

    def _provider_kind(self, provider_id):
        """Return the provider kind, which decides the suggested remedy.

        Parameters
        ----------
        provider_id : str
            Provider the request went to.

        Returns
        -------
        str
            The kind, or the provider id when the kind is not recorded.
        """
        record = self._provider_record(provider_id)
        return record.get("provider_kind", "") or record.get("provider_id", "")

    def _provider_label(self, provider_id):
        """Return one user-facing provider label for errors.

        Parameters
        ----------
        provider_id : str
            Provider the request went to.

        Returns
        -------
        str
            The registry's label, else a generic name for the provider id.
        """
        record = self._provider_record(provider_id)
        # Prefer the label of the configured provider; fall back to a name
        # derived from the id when the registry does not know it.
        if record.get("provider_label"):
            return record["provider_label"]
        if provider_id == "openai_compatible":
            return "OpenAI-compatible provider"
        return "Ollama"

    def _provider_endpoint(self, provider_id):
        """Return the configured endpoint for one provider.

        Parameters
        ----------
        provider_id : str
            Provider the request went to.

        Returns
        -------
        str
            The registry's endpoint, else the matching setting.
        """
        record = self._provider_record(provider_id)
        # Prefer the registry's record; fall back to the settings snapshot.
        if record.get("endpoint"):
            return record["endpoint"]
        if provider_id == "openai_compatible":
            return self._settings.get("openai_compatible_base_url", "<unset>")
        return self._settings.get("ollama_host", DEFAULT_OLLAMA_HOST)

    def _provider_record(self, provider_id):
        """Describe without constructing clients while handling a failure.

        Parameters
        ----------
        provider_id : str
            Provider the request went to.

        Returns
        -------
        dict
            The registry's description, or empty when no registry exists.
        """
        if self._registry is None:
            return {}
        return self._registry.describe_provider(provider_id)

