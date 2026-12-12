"""A bounded daemon worker pool for blocking, Qt-free tool calls.

Resolve editor/project state on the GUI thread before submitting work.
Results are queued back to that thread. Shutdown drops callbacks and queued
jobs immediately; it never waits for a blocking callable to return.
"""

from __future__ import annotations

import queue
import threading

from qtpy.QtCore import QObject, Qt, Signal, Slot

# At most two tool calls run at once and eight wait in the queue, so a burst
# of slow calls cannot start an unbounded number of threads.
MAX_BACKGROUND_TOOL_THREADS = 2
MAX_QUEUED_TOOL_CALLS = 8


class BackgroundToolExecutor(QObject):
    """Run at most two tool calls concurrently, delivering results on Qt.

    Worker threads take jobs from a bounded queue and emit a queued Qt signal
    with each result, so the callback always runs on the GUI thread.
    """

    # Emitted by a worker thread with (token, output, error).
    _sig_finished = Signal(object, object, object)

    def __init__(self, parent=None):
        """Create the job queue and start the worker threads.

        Parameters
        ----------
        parent : QObject or None
            Qt parent that owns this executor.
        """
        super().__init__(parent)
        # Callbacks are keyed by a per-job token and only touched on Qt.
        self._callbacks = {}
        self._jobs = queue.Queue(maxsize=MAX_QUEUED_TOOL_CALLS)
        self._stopping = threading.Event()
        # A queued connection moves each result back to the GUI thread.
        self._sig_finished.connect(self._deliver, Qt.QueuedConnection)
        # Daemon workers get the queue and flags as arguments, not ``self``,
        # so they never touch the QObject after it is deleted.
        for index in range(MAX_BACKGROUND_TOOL_THREADS):
            threading.Thread(
                target=self._run_jobs,
                args=(self._jobs, self._stopping, self._sig_finished),
                name=f"SpyderAITool-{index + 1}",
                daemon=True,
            ).start()

    def submit(self, work, on_done):
        """Run work() and call on_done(output, error) once on Qt.

        Parameters
        ----------
        work : callable
            A blocking, Qt-free callable with no arguments.
        on_done : callable
            Called on the GUI thread with ``(output, error)``.

        Returns
        -------
        object
            The opaque token that identifies this job.

        Raises
        ------
        RuntimeError
            When the executor is shut down or the queue is full.
        """
        # Refuse new work once shutdown has started.
        if self._stopping.is_set():
            raise RuntimeError("Background tool executor is shut down.")
        # Register the callback before queuing so a fast worker finds it.
        token = object()
        self._callbacks[token] = on_done
        try:
            self._jobs.put_nowait((token, work))
        except queue.Full:
            # Queue full: forget the callback and tell the caller to retry.
            self._callbacks.pop(token)
            raise RuntimeError(
                "Background tools are busy. Try again shortly."
            ) from None
        return token

    @staticmethod
    def _run_jobs(jobs, stopping, finished):
        """Worker loop: run queued jobs until the executor stops.

        Parameters
        ----------
        jobs : queue.Queue
            The shared queue of ``(token, work)`` pairs.
        stopping : threading.Event
            Set when the executor shuts down.
        finished : Signal
            Emitted with ``(token, output, error)`` for each finished job.
        """
        # Poll with a short timeout so the loop notices shutdown quickly.
        while not stopping.is_set():
            try:
                token, work = jobs.get(timeout=0.1)
            except queue.Empty:
                continue
            try:
                # A job taken after shutdown is dropped without running.
                if stopping.is_set():
                    continue
                # Capture the result or the exception, never both.
                output, error = None, None
                try:
                    output = work()
                except Exception as exception:
                    error = exception
                # Report the result only while the executor is still alive.
                if not stopping.is_set():
                    try:
                        finished.emit(token, output, error)
                    except RuntimeError:
                        pass  # Qt parent was deleted during teardown.
            finally:
                # Mark the job done whatever happened, to keep counts right.
                jobs.task_done()

    @Slot(object, object, object)
    def _deliver(self, token, output, error):
        """Call the job's callback on the GUI thread, at most once.

        Parameters
        ----------
        token : object
            The job token returned by :meth:`submit`.
        output : object
            The job's return value, or None on error.
        error : Exception or None
            The exception the job raised, if any.
        """
        # After shutdown the callbacks are cleared, so late results vanish.
        on_done = self._callbacks.pop(token, None)
        if on_done is not None:
            on_done(output, error)

    def shutdown(self):
        """Discard waiting work without blocking the IDE on running I/O."""
        # Stop the workers and forget every pending callback.
        self._stopping.set()
        self._callbacks.clear()
        # Empty the queue so no waiting job starts later.
        while True:
            try:
                self._jobs.get_nowait()
                self._jobs.task_done()
            except queue.Empty:
                break
