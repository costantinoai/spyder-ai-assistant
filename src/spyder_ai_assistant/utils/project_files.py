"""Qt-free project path rules and bounded filesystem traversal.

The project tools let a model read files of the person's project. This module
keeps every path inside the project root and bounds how many entries, how
deep and how long a directory walk may go, so a huge tree or a symlink loop
cannot stall the IDE.
"""

from dataclasses import dataclass, field
import os
import time

# Folders that hold version control, environments, caches, build output and
# editor settings: never listed, searched or edited.
SKIP_DIRS = {
    ".git",
    ".hg",
    ".svn",
    "__pycache__",
    ".mypy_cache",
    ".pytest_cache",
    "node_modules",
    ".tox",
    ".venv",
    "venv",
    "env",
    ".env",
    ".eggs",
    "dist",
    "build",
    ".spyproject",
    ".idea",
    ".vscode",
}
# Limits of one directory walk: entries visited, folder depth and seconds.
MAX_WALK_ENTRIES = 20_000
MAX_WALK_DEPTH = 100
WALK_TIMEOUT_S = 3.0


def resolve_project_path(root, relative):
    """Resolve a path inside root, including roots that are drive anchors.

    Parameters
    ----------
    root : str
        The project root, already resolved.
    relative : str
        A path relative to ``root``, or an absolute path.

    Returns
    -------
    str
        The real path, with every symlink resolved.

    Raises
    ------
    ValueError
        When the resolved path lies outside ``root``.
    """
    # Join relative paths to the root, then resolve ``..`` and symlinks so
    # neither can lead out of the project.
    candidate = str(relative or "").strip()
    joined = candidate if os.path.isabs(candidate) else os.path.join(root, candidate)
    resolved = os.path.realpath(joined)
    # Contained when the common prefix of root and path is the root itself;
    # compared case-normalized for Windows. Paths on different drives have no
    # common path and raise, which also means "outside".
    try:
        contained = os.path.normcase(
            os.path.commonpath((root, resolved))
        ) == os.path.normcase(root)
    except ValueError:
        contained = False
    if not contained:
        raise ValueError(
            f"Path {candidate!r} is outside the project root; only files "
            "under the project can be accessed."
        )
    return resolved


def enclosing_git_repo(folder):
    """Return the nearest folder at or above ``folder`` that holds ``.git``.

    "" when there is none, or when it is the home folder, a folder above
    home, or the filesystem root: a repository there would let edits reach
    everything under home.

    Found by walking up the tree, not by asking git: a repository's own
    config (``core.worktree``) can make git name any folder as its top, and
    the repository may be someone else's. ``.git`` may be a folder or, for a
    worktree or submodule, a file.

    Parameters
    ----------
    folder : str
        The folder to start from, usually the current file's folder.

    Returns
    -------
    str
        The repository's top folder, or "" when there is none that is safe.
    """
    # No starting folder means no repository.
    if not folder:
        return ""
    current = os.path.realpath(folder)
    home = os.path.realpath(os.path.expanduser("~"))
    # Walk up one folder at a time until a ``.git`` entry or the root.
    while True:
        if os.path.exists(os.path.join(current, ".git")):
            # Home, or any folder that contains home (including "/"), is
            # too wide to be an edit root.
            try:
                too_wide = os.path.commonpath((current, home)) == current
            except ValueError:
                too_wide = False
            return "" if too_wide else current
        # The filesystem root is its own parent: stop there with no answer.
        parent = os.path.dirname(current)
        if parent == current:
            return ""
        current = parent


@dataclass
class WalkBudget:
    """Limits of one directory walk, and the reason it stopped early.

    Parameters
    ----------
    max_entries : int
        Most directory entries the walk may visit.
    timeout_s : float
        Seconds the walk may run, counted from creation.
    visited : int
        Entries visited so far; the walk increments it.
    reason : str
        Empty while within budget, else which budget ran out.
    """

    max_entries: int = MAX_WALK_ENTRIES
    timeout_s: float = WALK_TIMEOUT_S
    visited: int = 0
    reason: str = ""
    deadline: float = field(init=False)

    def __post_init__(self):
        """Fix the absolute deadline when the budget is created."""
        self.deadline = time.monotonic() + self.timeout_s

    def exhausted(self):
        """Return whether any budget ran out, recording which one.

        Returns
        -------
        bool
            True once time or entries are used up, or the walk set a reason.
        """
        # Time is checked first, so a slow walk reports the time budget.
        if time.monotonic() >= self.deadline:
            self.reason = "time budget"
        elif self.visited >= self.max_entries:
            self.reason = "traversal budget"
        return bool(self.reason)


def walk_project_files(root, start, budget):
    """Visit bounded directory entries, never following directory symlinks.

    Parameters
    ----------
    root : str
        The project root every file must stay inside.
    start : str
        The folder to walk from.
    budget : WalkBudget
        Limits of the walk; updated as it goes.

    Yields
    ------
    tuple of (str, str)
        Each file's path relative to ``root`` and its resolved path.
    """
    # Depth-first walk with an explicit stack of (folder, depth) pairs.
    pending = [(start, 0)]
    while pending and not budget.exhausted():
        directory, depth = pending.pop()
        directories = []
        # Read one folder; files are yielded now, subfolders queued.
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    if budget.exhausted():
                        return
                    budget.visited += 1
                    try:
                        # Skip tool and hidden folders, stop at the depth
                        # limit, and queue the rest; links are not followed.
                        if entry.is_dir(follow_symlinks=False):
                            if entry.name in SKIP_DIRS or entry.name.startswith("."):
                                continue
                            if depth >= MAX_WALK_DEPTH:
                                budget.reason = "depth budget"
                                return
                            directories.append((entry.path, depth + 1))
                        # A file is yielded only when it resolves inside
                        # the root, so a symlink cannot lead out.
                        elif entry.is_file():
                            resolved = resolve_project_path(root, entry.path)
                            yield os.path.relpath(entry.path, root), resolved
                    except (OSError, ValueError):
                        # Unreadable or outside entries are skipped.
                        continue
        except OSError:
            # An unreadable folder is skipped, not fatal.
            continue
        # Push subfolders in reverse so they are visited in name order.
        pending.extend(sorted(directories, reverse=True))
