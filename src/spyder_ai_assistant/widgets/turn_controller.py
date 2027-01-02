"""Turn lifecycle of the chat pane: dispatch, tool calls and their continuation.

One turn is one prompt and everything the model does to answer it. When
the model asks for a tool, the request is intercepted, run (possibly on a
worker thread), and its result is sent back as a hidden observation, until
the model answers in plain text or reaches the tool-call limit.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from functools import partial

from spyder_ai_assistant.utils.runtime_bridge import (
    MAX_RUNTIME_TOOL_CALLS_PER_TURN,
    REQUEST_FORM_NOTE,
    format_runtime_observation,
    parse_runtime_request,
)
from spyder_ai_assistant.utils.mentions import format_attachments_for_model
from spyder_ai_assistant.utils.project_edits import describe_edit_notice
from spyder_ai_assistant.utils.tool_protocol import (
    describe_tool_activity,
    is_project_edit_tool,
)
from spyder_ai_assistant.utils.transcript import split_thinking

logger = logging.getLogger(__name__)


# Returned by handle_runtime_request when the tool call was handed to the
# executor and may finish on a worker thread. The turn stays open and
# resumes from the executor's callback instead of from that return value.
PENDING_RUNTIME_REQUEST = object()


@dataclass
class ChatTurnState:
    """Internal per-turn state used for runtime inspection loops."""

    session: object
    request_messages: list
    tool_calls: int = 0
    # True while a tool call is in flight. The turn must keep reporting
    # itself as generating throughout, or the UI would re-enable Send and
    # let a second turn interleave with this one.
    awaiting_tool: bool = False
    # What this turn showed in the transcript about proposed edits, kept so
    # the reply it ends with can be saved with them and restored.
    notices: list = field(default_factory=list)


def request_content(message):
    """A message's content as the model receives it, attachments included.

    Parameters
    ----------
    message : dict
        One chat message with ``content`` and optional ``attachments``.

    Returns
    -------
    str
        The content, followed by the formatted attachments when present.
    """
    # Attachments go after the text, separated by a blank line.
    if message.get("attachments"):
        return f"{message['content']}\n\n{format_attachments_for_model(message['attachments'])}"
    return message["content"]


class TurnController:
    """Own request dispatch and runtime continuation state."""

    def __init__(self, *, send_chat_emitter, worker_abort):
        """Store the two ways out to the worker; no turn is active yet.

        Parameters
        ----------
        send_chat_emitter : callable
            ``emit(provider, model, messages, options)`` that sends a request
            to the chat worker.
        worker_abort : callable
            Aborts the request the worker is running.
        """
        self._send_chat_emitter = send_chat_emitter
        self._worker_abort = worker_abort
        self.context_provider = None
        # Called as executor(request, on_result). The executor may deliver
        # its result later, from the GUI thread, once a worker finishes.
        self.runtime_request_executor = None
        # Called with a short text describing the tool being run.
        self.runtime_status_notifier = None
        # Called as continuation(session, request_messages, tool_calls) to
        # resume a turn whose tool call has reported back.
        self.runtime_continuation = None
        # The active turn, whether a response is in flight, and for which tab.
        self._pending_turn = None
        self._generating = False
        self._generating_session = None

    @property
    def generating(self):
        """Return whether a response is currently in flight."""
        return self._generating

    @property
    def generating_session(self):
        """Return the session currently receiving streamed output."""
        return self._generating_session

    @property
    def pending_turn(self):
        """Return the current hidden turn state, if any."""
        return self._pending_turn

    @property
    def pending_tool_calls(self):
        """Return the current runtime-tool call count for the active turn."""
        # No active turn has made no calls.
        if self._pending_turn is None:
            return 0
        return self._pending_turn.tool_calls

    def turn_notices(self):
        """Return the notices the active turn has shown, oldest first."""
        # A copy, so the caller cannot change the turn's own list.
        if self._pending_turn is None:
            return []
        return list(self._pending_turn.notices)

    @property
    def awaiting_tool(self):
        """Return whether the active turn is waiting on a tool call."""
        # No active turn waits on nothing.
        if self._pending_turn is None:
            return False
        return self._pending_turn.awaiting_tool

    def dispatch_messages(
        self,
        session,
        request_messages,
        provider,
        model,
        options,
        *,
        tool_calls=0,
    ):
        """Start one assistant turn using already prepared messages.

        ``tool_calls`` above zero means the same turn resumes after a tool
        call: its notices carry over, so the reply it ends with is saved with
        everything the turn showed. A new prompt starts with none.
        """
        # A resumed turn keeps the notices of the turn it continues.
        previous = self._pending_turn
        resumed = (
            bool(tool_calls) and previous is not None and previous.session is session
        )
        # Mark the session as generating and start the turn's state.
        self._generating = True
        self._generating_session = session
        self._pending_turn = ChatTurnState(
            session=session,
            request_messages=list(request_messages),
            tool_calls=tool_calls,
            notices=list(previous.notices) if resumed else [],
        )
        # Send copies, so later changes to the turn do not reach the worker.
        self._send_chat_emitter(
            provider,
            model,
            list(request_messages),
            dict(options or {}),
        )
        return True

    @staticmethod
    def build_request_messages(session, system_prompt):
        """Build the full request payload for one chat session.

        Each message goes out as role and content only: the notices a reply
        carries are for the person, and some providers refuse unknown keys.
        A user message's attachments (the files its @ mentions named) are
        added to its content here, for the model only.
        """
        # The system prompt first, then every message in order.
        return [{"role": "system", "content": system_prompt}] + [
            {"role": message["role"], "content": request_content(message)}
            for message in session.messages or []
        ]

    def regenerate_last_turn(self, session, system_prompt):
        """Prepare one regeneration request for the active chat tab.

        Parameters
        ----------
        session : ChatSession or None
            The active tab's session.
        system_prompt : str
            The system prompt for the new request.

        Returns
        -------
        list or None
            The request messages ending with the last prompt, or None when
            there is nothing to regenerate (the error is shown in the tab).
        """
        # Nothing to regenerate in an empty or missing session.
        if session is None or not session.messages:
            if session:
                session.display.append_error(
                    "No conversation is available to regenerate."
                )
            return None

        # Drop the last answer, so the prompt before it is asked again.
        if session.messages[-1].get("role") == "assistant":
            session.messages.pop()

        if not session.messages or session.messages[-1].get("role") != "user":
            session.display.append_error(
                "Regenerate needs a previous user message on this tab."
            )
            return None

        # Redraw the tab without the dropped answer, then build the request.
        session.display.rebuild_from_messages(session.messages)
        session.touch()
        return self.build_request_messages(session, system_prompt)

    def process_response(self, full_text, session):
        """Reduce one completed response into the next UI action.

        Parameters
        ----------
        full_text : str
            The whole streamed answer.
        session : ChatSession or None
            The session that generated it.

        Returns
        -------
        tuple
            ``(action, payload)``: ``("limit", message)``,
            ``("runtime_pending", None)``, ``("runtime_continue", messages)``,
            ``("empty", None)`` or ``("complete", text)``.
        """
        # The model's thinking is never part of the answer or a tool request.
        clean_text = self.strip_thinking(full_text)
        runtime_request = parse_runtime_request(clean_text)

        # A tool request: stop at the limit, else run it or refuse it.
        if session and runtime_request is not None:
            if self.pending_tool_calls > MAX_RUNTIME_TOOL_CALLS_PER_TURN:
                session.display.discard_assistant_message()
                # Its own action, so the caller closes the exchange with
                # close_turn_at_limit instead of leaving the prompt dangling.
                return (
                    "limit",
                    "The model kept requesting tools after "
                    "reaching the turn limit. Try another prompt or model.",
                )
            request_messages = self.handle_runtime_request(runtime_request, session)
            if request_messages is PENDING_RUNTIME_REQUEST:
                return ("runtime_pending", None)
            if request_messages is not None:
                return ("runtime_continue", request_messages)

        # Plain text: empty, or the final answer.
        if not clean_text.strip():
            return ("empty", None)

        return ("complete", clean_text)

    def handle_runtime_request(self, runtime_request, session):
        """Execute an internal runtime request and prepare the continuation.

        Parameters
        ----------
        runtime_request : dict
            The parsed tool request (``tool``, ``valid``, ``error``,
            ``raw_text``).
        session : ChatSession
            The session whose turn asked for the tool.

        Returns
        -------
        list, None or PENDING_RUNTIME_REQUEST
            The next request messages when the request was refused at once,
            ``PENDING_RUNTIME_REQUEST`` when the executor took it, and None
            when this session has no turn to continue.
        """
        # The tool request is not part of the visible answer.
        session.display.discard_assistant_message()

        # A request without its turn cannot be answered: drop it.
        if self._pending_turn is None or self._pending_turn.session is not session:
            logger.warning("Missing pending turn state for runtime request")
            return None

        logger.info(
            "Intercepted runtime request from model: %s",
            runtime_request.get("tool", "runtime.unknown"),
        )

        # A request that cannot run is answered at once with the reason,
        # so the model can go on without it.
        rejection = self._rejection_result(runtime_request)
        if rejection is not None:
            return self.continue_after_runtime_observation(
                session, runtime_request, rejection
            )

        # Say in the status line what the tool is doing, then run it.
        if callable(self.runtime_status_notifier):
            self.runtime_status_notifier(
                describe_tool_activity(runtime_request["tool"])
            )
        return self._hand_to_executor(session, runtime_request)

    def _rejection_result(self, runtime_request):
        """Return the observation refusing a request, or None when it can run.

        A request is refused when the turn reached its tool-call limit, when
        it is malformed, or when no executor is wired.

        Parameters
        ----------
        runtime_request : dict
            The parsed tool request.

        Returns
        -------
        dict or None
            The failed-result envelope explaining the refusal, or None.
        """
        # Too many tool calls in this turn: the model must answer now.
        if self._pending_turn.tool_calls >= MAX_RUNTIME_TOOL_CALLS_PER_TURN:
            return {
                "ok": False,
                "payload": {},
                "error": (
                    "Runtime inspection limit reached for this turn. "
                    "Answer with the available information."
                ),
            }

        # A request the parser could not read is refused with its error and
        # the right form. The shell fields are left out: reporting them as
        # unavailable reads as if the tools themselves did not work.
        if not runtime_request.get("valid"):
            logger.warning(
                "Rejected malformed runtime request: %s",
                runtime_request["error"],
            )
            return {
                "ok": False,
                "tool": "runtime.invalid_request",
                "payload": {},
                "query_note": REQUEST_FORM_NOTE,
                "error": runtime_request["error"],
            }

        # Without an executor no tool can run.
        if self.runtime_request_executor is None:
            logger.warning(
                "Runtime request executor is unavailable for tool %s",
                runtime_request["tool"],
            )
            return self._unavailable_result(
                runtime_request["tool"],
                "Runtime inspection is not currently available.",
            )
        return None

    def _hand_to_executor(self, session, runtime_request):
        """Give one tool request to the executor and keep the turn open.

        Parameters
        ----------
        session : ChatSession
            The session whose turn asked for the tool.
        runtime_request : dict
            The validated tool request.

        Returns
        -------
        list, None or PENDING_RUNTIME_REQUEST
            ``PENDING_RUNTIME_REQUEST`` normally; when the executor raises
            before reporting, the next request messages carrying the error.
        """
        # The executor decides which thread does the work: project and git
        # tools go to a worker, runtime inspection stays inline. Either way
        # the turn resumes from the callback below, so this returns a
        # sentinel rather than the next request payload. The turn stays
        # marked as generating until then.
        turn = self._pending_turn
        turn.awaiting_tool = True
        try:
            self.runtime_request_executor(
                runtime_request,
                partial(self._continue_after_tool_result, turn, runtime_request),
            )
        except Exception as error:
            logger.exception(
                "Runtime request executor crashed for tool %s",
                runtime_request["tool"],
            )
            # The callback already ran (or the turn ended): the turn has
            # moved on, so the error must not continue it a second time.
            if self._pending_turn is not turn or not turn.awaiting_tool:
                return PENDING_RUNTIME_REQUEST
            # Otherwise the crash is the tool's answer.
            turn.awaiting_tool = False
            return self.continue_after_runtime_observation(
                session,
                runtime_request,
                self._unavailable_result(
                    runtime_request["tool"],
                    f"Runtime inspection failed: {error}",
                ),
            )
        return PENDING_RUNTIME_REQUEST

    @staticmethod
    def _unavailable_result(tool, message):
        """Return the observation envelope for a tool call that never ran.

        The observation formatter expects every runtime metadata field, so
        the "could not run" shape is built in one place rather than being
        spelled out at each rejection site.
        """
        # Every field present and empty, with the reason as the error.
        return {
            "ok": False,
            "tool": tool,
            "source": "unavailable",
            "shell_status": "unavailable",
            "shell_detail": "",
            "working_directory": "",
            "last_refreshed_at": "",
            "payload": {},
            "query_note": "",
            "error": message,
        }

    def _continue_after_tool_result(self, turn, runtime_request, result):
        """Feed one tool result back into the turn that asked for it.

        Runs on the GUI thread. The turn may already be over by now -- the
        user pressed Stop, or the tabs were cleared by a history restore --
        in which case the observation is dropped instead of resurrecting a
        finished turn.
        """
        if self._pending_turn is not turn or not turn.awaiting_tool:
            logger.info(
                "Dropping the %s observation: its chat turn is no longer active",
                runtime_request.get("tool", "runtime.unknown"),
            )
            return

        # The turn is no longer waiting; record the result in the log.
        session = turn.session
        turn.awaiting_tool = False
        logger.info(
            "Runtime request %s completed (ok=%s, source=%s)",
            runtime_request.get("tool", "runtime.unknown"),
            result.get("ok"),
            result.get("source", ""),
        )
        # Add the observation to the turn, then hand the next request to
        # the pane, which sends it as the same turn.
        request_messages = self.continue_after_runtime_observation(
            session,
            runtime_request,
            result,
        )
        if request_messages is None:
            return
        if not callable(self.runtime_continuation):
            logger.error(
                "No turn continuation is wired, so the chat turn cannot resume"
            )
            return
        self.runtime_continuation(
            session,
            request_messages,
            self._pending_turn.tool_calls,
        )

    def continue_after_runtime_observation(self, session, runtime_request, result):
        """Append one hidden runtime observation and continue the same turn.

        Parameters
        ----------
        session : ChatSession
            The session whose turn made the request.
        runtime_request : dict
            The tool request the observation answers.
        result : dict
            The tool's result envelope.

        Returns
        -------
        list or None
            All request messages of the turn so far, or None when the
            session has no active turn.
        """
        # Only the session's own active turn can be continued.
        if self._pending_turn is None or self._pending_turn.session is not session:
            return None

        # Count every continuation, including malformed/unavailable requests,
        # so a model cannot create an unbounded hidden request loop.
        self._pending_turn.tool_calls += 1
        observation = format_runtime_observation(runtime_request, result)
        if is_project_edit_tool(runtime_request.get("tool", "")):
            # A proposed edit is the person's business as well as the
            # model's: what happened to it is shown, and kept for the reply.
            notice = describe_edit_notice(runtime_request, result)
            self._pending_turn.notices.append(notice)
            # Warnings and plain information are shown differently.
            if notice["level"] == "warning":
                session.display.append_warning(notice["text"])
            else:
                session.display.append_info(notice["text"])
        logger.info(
            "Continuing chat turn after runtime observation for %s (tool call %d/%d)",
            runtime_request.get("tool", "runtime.unknown"),
            self._pending_turn.tool_calls,
            MAX_RUNTIME_TOOL_CALLS_PER_TURN,
        )
        # The model's request and the observation join the hidden history
        # as an assistant and a user message.
        self._pending_turn.request_messages.extend(
            [
                {
                    "role": "assistant",
                    "content": runtime_request.get("raw_text", ""),
                },
                {
                    "role": "user",
                    "content": observation,
                },
            ]
        )
        return list(self._pending_turn.request_messages)

    @staticmethod
    def strip_thinking(text):
        """Remove ``<think>`` blocks from one model response."""
        # Keep only the answer, without the newlines left after the block.
        _thinking, response, _closed = split_thinking(text)
        return response.lstrip("\n")

    def close_turn_at_limit(self, session, message):
        """End a turn stopped at the tool-call limit, and say so.

        The prompt is answered by an assistant entry with no text that
        carries the turn's notices and the error, so the conversation stays
        a sequence of exchanges: a restore shows what happened, the next
        request does not start with two prompts in a row, and Regenerate
        (which drops a trailing reply) still retries the prompt.
        """
        # The turn's notices plus the error, shown now and saved with the entry.
        notices = self.turn_notices() + [{"level": "error", "text": message}]
        session.display.append_error(message)
        session.messages.append(
            {"role": "assistant", "content": "", "notices": notices}
        )
        session.touch()

    def finish_turn(self):
        """Clear the active generation state."""
        # No response in flight, no generating tab, no turn.
        self._generating = False
        self._generating_session = None
        self._pending_turn = None

    def abort_generation(self):
        """Abort the current worker request and clear turn state."""
        # Stop the worker's request, then clear the turn.
        self._worker_abort()
        self.finish_turn()
