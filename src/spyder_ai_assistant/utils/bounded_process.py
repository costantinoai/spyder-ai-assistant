"""Read a subprocess's output under byte and wall-clock limits.

Tools that run external commands (git, skill scripts) must not let one
command flood memory or hang the IDE. This module runs a command, keeps at
most a fixed number of output bytes and kills the whole process group when the
limit or the deadline is reached.
"""

import contextlib
import os
import signal
import subprocess
import threading
import time


def run_bounded_command(command, *, max_bytes, timeout, env=None, cwd=None):
    """Return (exit code, bytes, truncated), stopping excessive producers.

    ``cwd`` defaults to inheriting the caller's directory, which is what the
    git calls need. A skill script sets it: it runs in its own skill
    directory, which is where its relative paths point.

    Parameters
    ----------
    command : list of str
        The program and its arguments.
    max_bytes : int
        Most bytes of combined stdout and stderr kept; more stops the command.
    timeout : float
        Wall-clock limit in seconds for the command and its output.
    env : dict or None
        Environment of the child; None inherits the caller's.
    cwd : str or None
        Working directory of the child; None inherits the caller's.

    Returns
    -------
    tuple of (int, bytes, bool)
        Exit code, the kept output, and whether the output was cut.

    Raises
    ------
    subprocess.TimeoutExpired
        When the command or its output stream outlives ``timeout``.
    """
    # Shared state between this thread and the reader thread: the bytes kept
    # so far, a flag set when output was cut, and one absolute deadline.
    output = bytearray()
    truncated = threading.Event()
    deadline = time.monotonic() + timeout
    # Start the child in its own session on POSIX, so the whole process group
    # (including grandchildren) can be killed at once; on Windows hide its
    # console window. stderr is merged into stdout so one limit covers both.
    process = subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        bufsize=0,
        env=env,
        cwd=cwd,
        start_new_session=os.name == "posix",
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )

    # Drain the output on a separate thread so the wait below can time out.
    reader = threading.Thread(
        target=_read_bounded_output,
        args=(process, output, max_bytes, truncated),
        daemon=True,
    )
    reader.start()
    # Wait for the child, then for the reader, both against the one deadline.
    try:
        process.wait(timeout=max(0.0, deadline - time.monotonic()))
        # Descendants retaining stdout must not keep the reader alive forever.
        reader.join(timeout=max(0.0, deadline - time.monotonic()))
        if reader.is_alive():
            _stop_process_tree(process)
            raise subprocess.TimeoutExpired(command, timeout)
    except BaseException:
        # On a timeout or any interruption kill the child, reap it briefly so
        # no zombie stays behind, and let the error reach the caller.
        _stop_process_tree(process)
        with contextlib.suppress(subprocess.TimeoutExpired):
            process.wait(timeout=0.2)
        reader.join(timeout=0.2)
        raise
    return process.returncode, bytes(output), truncated.is_set()


def _stop_process_tree(process):
    """Kill the child, and on POSIX its whole process group.

    Parameters
    ----------
    process : subprocess.Popen
        The child started by :func:`run_bounded_command`.
    """
    # The process may already have exited; that is not an error.
    with contextlib.suppress(ProcessLookupError):
        if os.name == "posix":
            os.killpg(process.pid, signal.SIGKILL)
        else:
            process.kill()


def _read_bounded_output(process, output, max_bytes, truncated):
    """Copy the child's output into ``output`` up to ``max_bytes``.

    Runs on a daemon thread so a child that writes without end cannot
    block the caller; it kills the child as soon as the limit is passed.

    Parameters
    ----------
    process : subprocess.Popen
        The child, with its output on a pipe.
    output : bytearray
        Receives the kept bytes.
    max_bytes : int
        Most bytes kept.
    truncated : threading.Event
        Set when the output was cut at the limit.
    """
    # Read in chunks until end of file, keeping only what fits.
    try:
        while chunk := process.stdout.read(4096):
            remaining = max_bytes - len(output)
            output.extend(chunk[:remaining])
            # Past the limit: mark the output as cut and stop the child.
            if len(chunk) > remaining:
                truncated.set()
                _stop_process_tree(process)
                break
    except OSError:
        # The pipe closed under us when the child was killed.
        pass
    finally:
        process.stdout.close()
