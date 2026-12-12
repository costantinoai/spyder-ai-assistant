"""Child-process entry point for bounded regex searches; imports no Qt.

The project search tool runs the regex scan in a separate Python process so
that a slow or pathological pattern can be stopped without blocking Spyder.
The parent writes one JSON request to this process's standard input; this
module streams one JSON record per line back on standard output: each match
as it is found, then either the final payload or an error.
"""

import json
import sys

from spyder_ai_assistant.utils.project_tools import ProjectToolsService


def serve_search_request():
    """Run one bounded search request read from standard input.

    Returns
    -------
    int
        The process exit status, always 0; errors are reported as records.
    """
    # The request holds the project root, the tool arguments and the limits.
    request = json.load(sys.stdin)

    def emit(record):
        """Write one JSON record as a line and flush it at once.

        Parameters
        ----------
        record : dict
            The match, payload or error record to send to the parent.
        """
        # Flush per line so the parent sees each match while the scan runs.
        print(json.dumps(record), flush=True)

    # Run the same search the in-process tool uses, streaming every match.
    try:
        service = ProjectToolsService(lambda: request["root"])
        payload, note = service._search_files(
            request["root"],
            request["args"],
            **request["limits"],
            on_match=lambda match: emit({"match": match}),
        )
    except ValueError as error:
        # A bad pattern or argument is reported to the parent as a record.
        emit({"error": str(error)})
    else:
        # On success send the final payload and the truncation note.
        emit({"payload": payload, "note": note})
    return 0


# Run as ``python -m spyder_ai_assistant.utils.project_search``.
if __name__ == "__main__":
    raise SystemExit(serve_search_request())
