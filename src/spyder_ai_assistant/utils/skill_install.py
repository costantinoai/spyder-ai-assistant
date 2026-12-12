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
    """Create the destination directory, or explain why it cannot be used."""
    try:
        os.makedirs(install_dir, exist_ok=True)
    except OSError as error:
        raise SkillInstallError(
            f"The skills directory {install_dir} could not be created: {error}"
        ) from error


def _validate_destination_name(name, install_dir, overwrite):
    """Return the destination path for a skill name, refusing bad ones."""
    normalized = normalize_skill_name(name)
    if not normalized:
        raise SkillInstallError("The skill has no usable name.")

    # One path segment, and not a relative-path trick: the name comes from a
    # directory or archive supplied by someone else.
    if os.sep in normalized or (os.altsep and os.altsep in normalized):
        raise SkillInstallError(f"'{name}' is not a valid skill name.")
    if normalized in (os.curdir, os.pardir) or normalized.startswith("."):
        raise SkillInstallError(f"'{name}' is not a valid skill name.")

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
    """
    skill_path = os.path.join(directory, SKILL_FILENAME)
    if not os.path.isfile(skill_path):
        raise SkillInstallError(
            f"{directory} has no {SKILL_FILENAME}, so it is not a skill."
        )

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
    """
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
        raise SkillInstallError(
            "That skill is already in the skills directory."
        )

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
    """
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
    """
    candidates = [
        name
        for name in archive.namelist()
        if os.path.basename(name) == SKILL_FILENAME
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
    """
    archive_path = os.path.abspath(os.path.expanduser(archive_path))
    if not zipfile.is_zipfile(archive_path):
        raise SkillInstallError(f"{archive_path} is not a zip archive.")

    _ensure_install_dir(install_dir)
    staging = os.path.join(install_dir, ".install-staging")
    if os.path.exists(staging):
        shutil.rmtree(staging)

    try:
        with zipfile.ZipFile(archive_path) as archive:
            members = _safe_archive_members(archive, staging)
            skill_root = _find_archive_skill_root(archive)
            os.makedirs(staging, exist_ok=True)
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


def uninstall_skill(directory, install_dir):
    """Delete one installed skill. Only ever inside the plugin's own directory.

    A skill discovered in Claude's or Codex's directory belongs to that tool;
    removing it is not this plugin's business, and the enrolment file already
    offers "ignore" for skills the user does not want to see.
    """
    real_directory = os.path.realpath(directory)
    real_install_dir = os.path.realpath(install_dir)

    if not real_directory.startswith(real_install_dir + os.sep):
        raise SkillInstallError(
            "That skill was not installed by this plugin, so it is not "
            "removed from here. Ignore it instead."
        )

    shutil.rmtree(real_directory)
    logger.info("Uninstalled skill at %s", real_directory)
    return True
