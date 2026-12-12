"""Install a skill into the directory this plugin owns.

Installing means copying a skill folder, or extracting one from a ``.zip``,
into the plugin's own skills directory. The plugin reads Claude's, Codex's and
OpenCode's skill directories but never writes to them, so an install can never
disturb another tool's configuration.

Everything here is filesystem work with no Qt, so the checks that matter --
that an archive cannot write outside the destination, that a name is usable,
that an existing skill is not silently overwritten -- are unit-testable
without a dialog on screen.

The threat model is worth stating plainly: a ``.zip`` is untrusted input that
may come from anywhere, and archive entries carry their own paths. An entry
named ``../../.bashrc`` or an absolute ``/etc/cron.d/x`` would otherwise be
written wherever it asks, which is the classic zip-slip. Every entry is
resolved against the destination and refused if it lands outside, and symlink
entries are refused outright rather than followed.
"""

from __future__ import annotations

import logging
import os
import shutil
import tempfile
import zipfile

from spyder_ai_assistant.utils.skill_library import (
    SKILL_FILENAME,
    normalize_skill_name,
    validate_skill_frontmatter,
    parse_skill_file,
)

logger = logging.getLogger(__name__)


# A skill is instructions and its resources. An archive far larger than this,
# or with far more entries, is not a skill, and expanding it would be the
# install equivalent of a zip bomb.
MAX_ARCHIVE_ENTRIES = 2_000
MAX_ARCHIVE_UNCOMPRESSED_BYTES = 50 * 1024 * 1024


class SkillInstallError(Exception):
    """One install could not be completed, with a reason fit to show a user."""


def _ensure_install_dir(install_dir):
    """Create the destination directory, or explain why it cannot be used.

    Parameters
    ----------
    install_dir : str
        The plugin's skills folder.

    Raises
    ------
    SkillInstallError
        When the folder cannot be created.
    """
    try:
        os.makedirs(install_dir, exist_ok=True)
    except OSError as error:
        raise SkillInstallError(
            f"The skills directory {install_dir} could not be created: {error}"
        ) from error


def _validate_destination_name(name, install_dir, overwrite):
    """Return the destination path for a skill name, refusing bad ones.

    Parameters
    ----------
    name : str
        The skill's name.
    install_dir : str
        The plugin's skills folder.
    overwrite : bool
        Whether an installed skill of the same name may be replaced.

    Returns
    -------
    str
        The folder the skill will be installed to.

    Raises
    ------
    SkillInstallError
        When the name is unusable or taken and ``overwrite`` is False.
    """
    normalized = normalize_skill_name(name)
    if not normalized:
        raise SkillInstallError("The skill has no usable name.")

    # One path segment, and not a relative-path trick: the name comes from a
    # directory or archive supplied by someone else.
    if os.sep in normalized or (os.altsep and os.altsep in normalized):
        raise SkillInstallError(f"'{name}' is not a valid skill name.")
    if normalized in (os.curdir, os.pardir) or normalized.startswith("."):
        raise SkillInstallError(f"'{name}' is not a valid skill name.")

    # An existing skill is replaced only when the person chose to.
    destination = os.path.join(install_dir, normalized)
    if os.path.exists(destination) and not overwrite:
        raise SkillInstallError(
            f"A skill called '{normalized}' is already installed. "
            "Remove it first, or choose to replace it."
        )
    return destination


def describe_skill_source(directory):
    """Return (name, warnings) for a candidate skill directory.

    Used by the install dialog to show what is about to be installed, and to
    refuse a directory that is not a skill at all before anything is copied.

    Parameters
    ----------
    directory : str
        The candidate skill folder.

    Returns
    -------
    tuple of (str, list of str)
        The skill's name and the problems found in its SKILL.md.

    Raises
    ------
    SkillInstallError
        When the folder has no SKILL.md.
    """
    skill_path = os.path.join(directory, SKILL_FILENAME)
    if not os.path.isfile(skill_path):
        raise SkillInstallError(
            f"{directory} has no {SKILL_FILENAME}, so it is not a skill."
        )

    # Name from the frontmatter, else from the folder; collect parse and
    # specification warnings for the dialog.
    parsed = parse_skill_file(skill_path)
    name = normalize_skill_name(
        parsed["frontmatter"].get("name")
    ) or normalize_skill_name(os.path.basename(directory.rstrip(os.sep)))
    warnings = list(parsed["errors"])
    warnings.extend(validate_skill_frontmatter(parsed["frontmatter"], name))
    return name, warnings


def install_skill_from_directory(source, install_dir, overwrite=False):
    """Copy one skill directory into ``install_dir``. Returns its new path.

    The skill keeps its own name rather than the source folder's, when the two
    differ, because the name is what ``/name`` invokes.

    Parameters
    ----------
    source : str
        The skill folder to copy.
    install_dir : str
        The plugin's skills folder.
    overwrite : bool
        Whether an installed skill of the same name may be replaced.

    Returns
    -------
    dict
        ``name``, ``path`` of the installed copy and ``warnings``.

    Raises
    ------
    SkillInstallError
        When the source is not a skill or cannot be installed.
    """
    # Check the source, then where it would go.
    source = os.path.abspath(os.path.expanduser(source))
    if not os.path.isdir(source):
        raise SkillInstallError(f"{source} is not a directory.")

    name, warnings = describe_skill_source(source)
    _ensure_install_dir(install_dir)
    destination = _validate_destination_name(name, install_dir, overwrite)

    # Refuse to copy a directory into itself or into its own subtree, which
    # would either recurse or quietly delete the source on an overwrite.
    real_source = os.path.realpath(source)
    real_destination = os.path.realpath(destination)
    if real_destination == real_source or real_destination.startswith(
        real_source + os.sep
    ):
        raise SkillInstallError("That skill is already in the skills directory.")

    # Replace an existing copy (allowed by the name check above).
    if os.path.exists(destination):
        shutil.rmtree(destination)
    # symlinks=False: the copy must be self-contained, or an "installed"
    # skill would still depend on the folder it came from.
    shutil.copytree(source, destination, symlinks=False)

    logger.info("Installed skill '%s' from %s", name, source)
    return {"name": name, "path": destination, "warnings": warnings}


def _safe_archive_members(archive, destination):
    """Return the archive's members, refusing anything that escapes.

    This is the zip-slip check, and it is done by resolving each entry against
    the destination rather than by inspecting the name for ``..``: string
    checks miss absolute paths, drive letters, and encodings that normalize
    into a traversal, while a resolved path either lands inside the
    destination or does not.

    Parameters
    ----------
    archive : zipfile.ZipFile
        The opened archive.
    destination : str
        The folder it will be extracted into.

    Returns
    -------
    list of zipfile.ZipInfo
        Every member, once all were checked.

    Raises
    ------
    SkillInstallError
        When the archive is too large, holds a link or escapes.
    """
    # Bound the entry count and the expanded size before anything else.
    members = archive.infolist()
    if len(members) > MAX_ARCHIVE_ENTRIES:
        raise SkillInstallError(
            f"That archive has {len(members)} entries, more than a skill "
            "should contain."
        )

    total = sum(member.file_size for member in members)
    if total > MAX_ARCHIVE_UNCOMPRESSED_BYTES:
        raise SkillInstallError(
            "That archive expands to more than 50 MB, which is too large "
            "for a skill."
        )

    root = os.path.realpath(destination)
    safe = []
    for member in members:
        # A symlink entry would be followed on extraction, so it is refused
        # rather than resolved: the mode's high bits carry the file type.
        if (member.external_attr >> 16) & 0o170000 == 0o120000:
            raise SkillInstallError(
                f"That archive contains a symbolic link ({member.filename}), "
                "which will not be installed."
            )

        # The resolved target must be the destination or lie inside it.
        target = os.path.realpath(os.path.join(root, member.filename))
        if target != root and not target.startswith(root + os.sep):
            raise SkillInstallError(
                f"That archive tries to write outside the skills directory "
                f"({member.filename})."
            )
        safe.append(member)

    return safe


def _find_archive_skill_root(archive):
    """Return the path inside the archive that holds the SKILL.md.

    Archives are packed both ways -- the SKILL.md at the top level, or inside
    a single wrapping folder, which is what a download from a repository
    produces -- so the root is found rather than assumed.

    Parameters
    ----------
    archive : zipfile.ZipFile
        The opened archive.

    Returns
    -------
    str
        The folder inside the archive that holds SKILL.md ("" for the top).

    Raises
    ------
    SkillInstallError
        When the archive holds no SKILL.md.
    """
    candidates = [
        name for name in archive.namelist() if os.path.basename(name) == SKILL_FILENAME
    ]
    if not candidates:
        raise SkillInstallError(
            f"That archive has no {SKILL_FILENAME}, so it is not a skill."
        )

    # The shallowest one: a skill may bundle reference material that itself
    # contains an example SKILL.md, and the outermost is the real one.
    shallowest = min(candidates, key=lambda name: name.count("/"))
    return os.path.dirname(shallowest)


def install_skill_from_archive(archive_path, install_dir, overwrite=False):
    """Extract one skill from a ``.zip`` into ``install_dir``.

    Extraction goes to a temporary directory beside the destination first, so
    a refused or broken archive cannot leave a half-installed skill behind.

    Parameters
    ----------
    archive_path : str
        The ``.zip`` file.
    install_dir : str
        The plugin's skills folder.
    overwrite : bool
        Whether an installed skill of the same name may be replaced.

    Returns
    -------
    dict
        As for :func:`install_skill_from_directory`.

    Raises
    ------
    SkillInstallError
        When the file is not a readable zip or holds no safe skill.
    """
    # Only real zip files are opened.
    archive_path = os.path.abspath(os.path.expanduser(archive_path))
    if not zipfile.is_zipfile(archive_path):
        raise SkillInstallError(f"{archive_path} is not a zip archive.")

    _ensure_install_dir(install_dir)
    # A hidden staging folder of this install's own, inside the skills
    # folder: a unique name, so two installs at once never share or clear
    # each other's staging (skill listings skip hidden folders).
    staging = tempfile.mkdtemp(prefix=".install-staging-", dir=install_dir)

    # Check every member, find the skill root, extract, then install the
    # staged skill through the same route as a folder install.
    try:
        with zipfile.ZipFile(archive_path) as archive:
            members = _safe_archive_members(archive, staging)
            skill_root = _find_archive_skill_root(archive)
            archive.extractall(staging, members=members)

        staged_skill = os.path.join(staging, skill_root) if skill_root else staging
        return install_skill_from_directory(
            staged_skill, install_dir, overwrite=overwrite
        )
    except zipfile.BadZipFile as error:
        raise SkillInstallError(f"That archive could not be read: {error}") from error
    finally:
        # Always, including on the success path: the staged copy has already
        # been copied to its real home.
        if os.path.exists(staging):
            shutil.rmtree(staging, ignore_errors=True)
