"""Read Agent Skills installed on this machine and build one prompt block.

A skill is a directory holding a ``SKILL.md`` file with YAML frontmatter, per
the Agent Skills specification (https://agentskills.io/specification). Claude
Code, Codex and OpenCode all store skills that way, in directories this module
scans directly, so one skill folder serves every tool instead of being copied
per client. That interchangeability is the whole point of reading the foreign
layout rather than inventing a plugin-specific one, and it is why unknown
frontmatter keys are preserved instead of rejected: a file another client
extends must still load here.

The module is deliberately Qt-free and does no I/O beyond reading the skill
files, so discovery and validation are unit-testable without a running Spyder.
Deciding *which* discovered skills the user actually wants is a separate
concern and lives in ``skill_enrolment``; turning an active skill into live
tool access lives with the tool services.
"""

from __future__ import annotations

import logging
import os
import re

logger = logging.getLogger(__name__)


# --- Spec constants --------------------------------------------------------

# The spec fixes these; they are not ours to tune. Named here so the
# validation messages and the tests quote one source.
SKILL_FILENAME = "SKILL.md"
MAX_SKILL_NAME_CHARS = 64
MAX_SKILL_DESCRIPTION_CHARS = 1024
MAX_SKILL_COMPATIBILITY_CHARS = 500

# Frontmatter keys the spec defines. Everything else a client invented is kept
# under "extra_keys" rather than dropped, so a file that another tool extends
# still loads here and round-trips through the Manage Skills dialog.
SPEC_FRONTMATTER_KEYS = (
    "name",
    "description",
    "license",
    "compatibility",
    "metadata",
    "allowed-tools",
)

# --- Our own limits -------------------------------------------------------

# The body of a sticky skill is paid for on every turn, so it is capped -- but
# the cap was set by measurement, not taste. At 8k, 11 of the 29 skills
# installed on the development machine were truncated, including both of the
# user's own hand-written ones (10.5k and 9.7k); the median is 6.6k. 20k keeps
# every ordinary skill intact, matches project_tools.MAX_READ_CHARS, and lines
# up with the spec's own "instructions under ~5000 tokens" guidance. The
# genuinely huge reference skills (85k, 33k) are meant to be read through
# progressive disclosure and are the cases truncation is for.
DEFAULT_MAX_SKILL_BODY_CHARS = 20_000
BODY_TRUNCATION_MARKER = "\n\n[skill body truncated]"

# A SKILL.md is prose. Anything this large is a mistake or a hostile file, and
# reading it whole would stall the scan.
MAX_SKILL_FILE_BYTES = 1_000_000

# The inventory exists so the model knows what it may ask to read; it is not a
# directory listing tool. Two levels and a bounded count keep it that way.
MAX_INVENTORY_ENTRIES = 40
INVENTORY_DEPTH = 2

# Directories that are never skill content: build artefacts and VCS metadata.
IGNORED_ENTRY_NAMES = frozenset(
    {"__pycache__", ".git", ".hg", ".svn", ".DS_Store", "node_modules"}
)

# The token a skill body may use to interpolate whatever the user typed after
# the skill name. Spelled as Claude Code spells it, for interchangeability.
ARGUMENTS_TOKEN = "$ARGUMENTS"

# The source label given to the directory this plugin installs into. Shared
# because enrolment treats those skills as already chosen: the user put them
# there through this plugin, so asking again would be asking twice.
INSTALL_SOURCE_LABEL = "Spyder AI"


# A valid name is lowercase alphanumerics in hyphen-separated groups: this one
# pattern covers "no leading hyphen", "no trailing hyphen" and "no doubled
# hyphen" at once, which is why the rules are not spelled out separately.
_NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")

# The file must *start* with the frontmatter fence, and the closing fence must
# be on its own line. A plain ``split("---")`` would mis-parse the first
# horizontal rule in the markdown body as the end of the frontmatter.
_FRONTMATTER_RE = re.compile(
    r"\A---[ \t]*\r?\n(?P<frontmatter>.*?)^---[ \t]*\r?\n(?P<body>.*)\Z",
    re.DOTALL | re.MULTILINE,
)


# --- Root discovery --------------------------------------------------------

# One row per place a skill can live. Scanned in this order, and the first
# skill found under a given name wins, so a project can override a personal
# skill of the same name. The list is an explicit allowlist and never a
# filesystem sweep: searching a home directory for "skills" also turns up
# unrelated trees (a VS Code extension's own data, other products' runtime
# caches) that are not the user's skills.
#
# Each row is (relative path under the base, scope, source label).
_PROJECT_ROOT_SPECS = (
    (os.path.join(".claude", "skills"), "project", "Claude (project)"),
    (os.path.join(".codex", "skills"), "project", "Codex (project)"),
    (os.path.join(".opencode", "skills"), "project", "OpenCode (project)"),
)

_USER_ROOT_SPECS = (
    (os.path.join(".claude", "skills"), "user", "Claude"),
    (os.path.join(".codex", "skills"), "user", "Codex"),
    (os.path.join(".config", "opencode", "skills"), "user", "OpenCode"),
)

# Claude Code plugins ship their own skills inside each installed marketplace.
# They are the user's installed plugins, so they are offered too, but they are
# labelled by marketplace because a plugin's skills are not hand-written by
# the user and there can be a lot of them.
_PLUGIN_MARKETPLACE_BASE = os.path.join(".claude", "plugins", "marketplaces")


def default_install_dir():
    """Return the directory the plugin installs skills into.

    Installs go to a directory this plugin owns rather than into another
    tool's configuration: the plugin reads Claude's, Codex's and OpenCode's
    skill directories but never writes to them.

    Mirrors the fallback in ``utils.logging``: Spyder's own config path when
    Spyder is importable, and the conventional location otherwise, so the
    function still answers outside a running Spyder (tests, tooling).
    """
    try:
        from spyder.config.base import get_conf_path

        return os.path.join(get_conf_path(), "ai-assistant-skills")
    except Exception:  # pragma: no cover - only without a Spyder install
        return os.path.expanduser(
            os.path.join("~", ".config", "spyder-py3", "ai-assistant-skills")
        )


def discover_skill_roots(
    project_path=None,
    extra_dirs=(),
    install_dir=None,
    home=None,
    include_plugin_marketplaces=True,
):
    """Return the ordered roots to scan for skills.

    Order is precedence: project roots first so a repository can override a
    personal skill of the same name, then the plugin's own install directory,
    then the other tools' personal directories, then anything the user added
    in settings.

    Args:
        project_path: Active Spyder project root, or None when none is open.
        extra_dirs: Additional absolute directories from settings.
        install_dir: Override for the plugin-owned install directory.
        home: Override for the user's home directory (tests).
        include_plugin_marketplaces: Whether to offer Claude plugin skills.

    Returns:
        A list of dicts with "path", "scope" and "source_label". Paths are
        absolute and normalized; directories that do not exist are included
        anyway, because the install directory legitimately does not exist
        until the first install and callers report roots they scanned.
    """
    base_home = os.path.expanduser("~") if home is None else home
    roots = []

    # Project scope: only meaningful while a project is open.
    if project_path:
        project_base = os.path.abspath(os.path.expanduser(str(project_path)))
        for relative, scope, label in _PROJECT_ROOT_SPECS:
            roots.append(
                {
                    "path": os.path.join(project_base, relative),
                    "scope": scope,
                    "source_label": label,
                }
            )

    # The plugin's own directory ranks above the other tools' directories:
    # a skill the user installed here was chosen deliberately.
    roots.append(
        {
            "path": install_dir or default_install_dir(),
            "scope": "user",
            "source_label": INSTALL_SOURCE_LABEL,
        }
    )

    for relative, scope, label in _USER_ROOT_SPECS:
        roots.append(
            {
                "path": os.path.join(base_home, relative),
                "scope": scope,
                "source_label": label,
            }
        )

    if include_plugin_marketplaces:
        roots.extend(_discover_plugin_marketplace_roots(base_home))

    for extra in extra_dirs or ():
        cleaned = str(extra or "").strip()
        if not cleaned:
            continue
        roots.append(
            {
                "path": os.path.abspath(os.path.expanduser(cleaned)),
                "scope": "user",
                "source_label": "Custom",
            }
        )

    return roots


def _discover_plugin_marketplace_roots(home):
    """Return one root per installed Claude plugin marketplace.

    The marketplace layer is a directory of checkouts, each of which may or
    may not carry a ``skills/`` directory, so the list is built by looking
    rather than assumed.
    """
    base = os.path.join(home, _PLUGIN_MARKETPLACE_BASE)
    try:
        entries = sorted(os.scandir(base), key=lambda entry: entry.name)
    except OSError:
        # No Claude plugins installed, or the directory is unreadable. Not a
        # problem worth reporting: these roots are a bonus, not a requirement.
        return []

    roots = []
    for entry in entries:
        if entry.name.startswith(".") or not entry.is_dir():
            continue
        candidate = os.path.join(entry.path, "skills")
        if os.path.isdir(candidate):
            roots.append(
                {
                    "path": candidate,
                    "scope": "user",
                    "source_label": f"Claude plugin: {entry.name}",
                }
            )
    return roots


# --- Parsing ---------------------------------------------------------------


def normalize_skill_name(value):
    """Return a skill name in canonical form, or "" when unusable.

    Names are the identity used by ``/name`` invocation, session state and
    the enrolment file, so they are folded to lowercase once, here.
    """
    cleaned = str(value or "").strip().lower()
    return cleaned if cleaned else ""


def split_frontmatter(text):
    """Split a SKILL.md into (frontmatter text, body text).

    Returns (None, text) when the file does not open with a frontmatter
    fence, which is the one shape that is not a skill at all.
    """
    match = _FRONTMATTER_RE.match(text or "")
    if match is None:
        return None, text or ""
    return match.group("frontmatter"), match.group("body")


def parse_skill_file(path):
    """Parse one SKILL.md into its frontmatter mapping and body.

    Returns a dict with "frontmatter" (mapping, possibly empty), "body"
    (string) and "errors" (list of human-readable strings). Parsing never
    raises: a malformed or hostile skill file must degrade to a reported
    problem, because this runs while building the list of every skill on the
    machine and one bad file cannot be allowed to hide the rest.

    Parameters
    ----------
    path : str
        Path of the SKILL.md file.

    Returns
    -------
    dict
        ``frontmatter``, ``body`` and ``errors``.
    """
    # Read the file within the size limit; a failure is already the result.
    text, problem = _read_skill_text(path)
    if problem is not None:
        return problem

    # Separate the frontmatter from the markdown body.
    frontmatter_text, body = split_frontmatter(text)
    if frontmatter_text is None:
        return {
            "frontmatter": {},
            "body": body,
            "errors": [
                f"{SKILL_FILENAME} does not start with a '---' frontmatter block"
            ],
        }

    # Parse the frontmatter as YAML into a key/value mapping.
    return _parse_frontmatter_yaml(frontmatter_text, body)


def _read_skill_text(path):
    """Read one SKILL.md as text, refusing oversized or unreadable files.

    Parameters
    ----------
    path : str
        Path of the SKILL.md file.

    Returns
    -------
    tuple of (str or None, dict or None)
        The text and None on success; None and the parse result that
        reports the problem otherwise.
    """
    # The size is checked first, so a huge file is never read.
    try:
        size = os.path.getsize(path)
    except OSError as error:
        return None, {"frontmatter": {}, "body": "", "errors": [f"unreadable: {error}"]}

    if size > MAX_SKILL_FILE_BYTES:
        return None, {
            "frontmatter": {},
            "body": "",
            "errors": [
                f"{SKILL_FILENAME} is {size} bytes, over the "
                f"{MAX_SKILL_FILE_BYTES} byte limit"
            ],
        }

    # Undecodable bytes are replaced, so an odd encoding still loads.
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            return handle.read(), None
    except OSError as error:
        return None, {"frontmatter": {}, "body": "", "errors": [f"unreadable: {error}"]}


def _parse_frontmatter_yaml(frontmatter_text, body):
    """Parse the frontmatter text as YAML and check it is a mapping.

    Parameters
    ----------
    frontmatter_text : str
        The text between the two ``---`` fences.
    body : str
        The markdown body, passed through to the result.

    Returns
    -------
    dict
        ``frontmatter``, ``body`` and ``errors``, as for
        :func:`parse_skill_file`.
    """
    # Imported here, not at module scope: PyYAML is a declared runtime
    # dependency, but this module is imported by the chat pane, and a broken
    # or missing install must degrade to "no skills found" rather than take
    # the whole panel down on import.
    try:
        import yaml
    except ImportError:  # pragma: no cover - depends on the environment
        return {
            "frontmatter": {},
            "body": body,
            "errors": ["PyYAML is not installed, so skill frontmatter cannot be read"],
        }

    try:
        # safe_load, never load: frontmatter is untrusted content, and the
        # spec needs nothing beyond plain scalars, maps and lists.
        loaded = yaml.safe_load(frontmatter_text)
    except yaml.YAMLError as error:
        return {
            "frontmatter": {},
            "body": body,
            "errors": [f"frontmatter is not valid YAML: {error}"],
        }

    # Empty frontmatter and non-mapping YAML are both reported, not raised.
    if loaded is None:
        return {"frontmatter": {}, "body": body, "errors": ["frontmatter is empty"]}
    if not isinstance(loaded, dict):
        # A bare string or list parses fine as YAML but is not frontmatter.
        return {
            "frontmatter": {},
            "body": body,
            "errors": ["frontmatter is not a key/value mapping"],
        }

    return {"frontmatter": loaded, "body": body, "errors": []}


def validate_skill_frontmatter(frontmatter, directory_name):
    """Return the spec violations in one frontmatter mapping.

    Violations are returned as warnings, and the caller still lists the
    skill: a skill another client accepts must not silently disappear here,
    or the directories stop being interchangeable. The Manage Skills dialog
    shows these so the user can see what is off without the skill vanishing.
    """
    warnings = []

    # Checked against the raw value, not the normalized one: normalization
    # folds case, so validating the folded name would silently accept the
    # uppercase spelling the spec calls out as invalid.
    raw_name = str(frontmatter.get("name") or "").strip()
    name = normalize_skill_name(raw_name)
    if not name:
        warnings.append("'name' is missing")
    else:
        if raw_name != name:
            warnings.append(
                "'name' must be lowercase letters, digits and single hyphens"
            )
        if len(name) > MAX_SKILL_NAME_CHARS:
            warnings.append(
                f"'name' is {len(name)} characters, over the "
                f"{MAX_SKILL_NAME_CHARS} character limit"
            )
        if not _NAME_RE.match(name):
            warnings.append(
                "'name' must be lowercase letters, digits and single hyphens"
            )
        if name != directory_name:
            warnings.append(
                f"'name' is '{name}' but the directory is '{directory_name}'"
            )

    description = str(frontmatter.get("description") or "").strip()
    if not description:
        warnings.append("'description' is missing")
    elif len(description) > MAX_SKILL_DESCRIPTION_CHARS:
        warnings.append(
            f"'description' is {len(description)} characters, over the "
            f"{MAX_SKILL_DESCRIPTION_CHARS} character limit"
        )

    compatibility = str(frontmatter.get("compatibility") or "").strip()
    if len(compatibility) > MAX_SKILL_COMPATIBILITY_CHARS:
        warnings.append(
            f"'compatibility' is {len(compatibility)} characters, over the "
            f"{MAX_SKILL_COMPATIBILITY_CHARS} character limit"
        )

    metadata = frontmatter.get("metadata")
    if metadata is not None and not isinstance(metadata, dict):
        warnings.append("'metadata' is not a key/value mapping")

    return warnings


def _coerce_metadata(value):
    """Return the metadata mapping as plain strings.

    The spec defines metadata as string to string. Values that arrive as
    numbers or booleans (a bare ``version: 1.0``) are stringified rather than
    dropped, because they are still information for the user.
    """
    if not isinstance(value, dict):
        return {}
    return {str(key): str(item) for key, item in value.items()}


def load_skill_record(directory, root=None):
    """Return one skill record for a directory, or None when it holds no skill.

    Args:
        directory: The candidate skill directory.
        root: The root row it was found under, for scope and source labelling.

    Returns:
        A record dict, or None when the directory has no ``SKILL.md`` at all.
        A directory whose ``SKILL.md`` is unparseable still yields a record,
        carrying the problem in "warnings" so the user can be told about a
        broken skill instead of it silently not existing.
    """
    skill_path = os.path.join(directory, SKILL_FILENAME)
    if not os.path.isfile(skill_path):
        return None

    directory_name = normalize_skill_name(os.path.basename(directory.rstrip(os.sep)))
    parsed = parse_skill_file(skill_path)
    frontmatter = parsed["frontmatter"]

    warnings = list(parsed["errors"])
    warnings.extend(validate_skill_frontmatter(frontmatter, directory_name))

    # Identity is the directory name, not the frontmatter name. The spec says
    # the two must match; when they do not, the directory is what the user
    # sees and what another client resolves a path against, so it wins and the
    # mismatch is reported as a warning above.
    name = directory_name or normalize_skill_name(frontmatter.get("name"))

    extra_keys = sorted(
        str(key) for key in frontmatter if str(key) not in SPEC_FRONTMATTER_KEYS
    )

    return {
        "name": name,
        "description": str(frontmatter.get("description") or "").strip(),
        "body": parsed["body"],
        # Two paths, deliberately: a skill directory can be a symlink into
        # another tree, and the sandbox for reading a skill's own files
        # compares realpaths, so it must be given the resolved location while
        # the user is shown where they actually put it.
        "directory": os.path.abspath(directory),
        "resolved_directory": os.path.realpath(directory),
        "scope": (root or {}).get("scope", "user"),
        "source_label": (root or {}).get("source_label", "Custom"),
        "root": (root or {}).get("path", os.path.dirname(directory)),
        "license": str(frontmatter.get("license") or "").strip(),
        "compatibility": str(frontmatter.get("compatibility") or "").strip(),
        # Stored and displayed, never enforced. See the module docstring of
        # the skill tools: this field is experimental in the spec and is
        # attacker-controlled text living in the same file as the body, so it
        # is treated as the author's declaration and nothing more.
        "allowed_tools": str(frontmatter.get("allowed-tools") or "").strip(),
        "metadata": _coerce_metadata(frontmatter.get("metadata")),
        "extra_keys": extra_keys,
        "warnings": warnings,
    }


def list_skills_in_root(root):
    """Return the skill records found directly under one root.

    Skills are one directory deep by the spec, so this does not recurse.
    Symlinked entries are followed: a real skill directory on this machine is
    a symlink into a notes repository, and ``is_dir(follow_symlinks=False)``
    would silently drop it.
    """
    path = (root or {}).get("path", "")
    try:
        entries = sorted(os.scandir(path), key=lambda entry: entry.name)
    except OSError:
        # A root that does not exist is the normal case, not a problem: most
        # users have only one or two of these tools installed.
        return []

    records = []
    for entry in entries:
        # Dot-directories are product internals rather than user skills
        # (Codex keeps its own bundled skills in ".system"), and a leading dot
        # is not a legal skill name in any case.
        if entry.name.startswith(".") or entry.name in IGNORED_ENTRY_NAMES:
            continue
        if not entry.is_dir():
            continue
        record = load_skill_record(entry.path, root)
        if record is not None:
            records.append(record)
    return records


def list_installed_skills(roots):
    """Return every skill found across roots, resolving name collisions.

    Args:
        roots: Rows from ``discover_skill_roots``, in precedence order.

    Returns:
        A dict with "skills" (records, one per name, in discovery order) and
        "shadowed" (records that lost a name collision). Shadowing is
        reported rather than dropped so the Manage Skills dialog can explain
        why a skill the user can see on disk is not the one being used.
    """
    skills = []
    shadowed = []
    seen = {}

    for root in roots or ():
        for record in list_skills_in_root(root):
            name = record["name"]
            if not name:
                # Nothing to invoke it by. Keep it visible as a problem.
                shadowed.append(record)
                continue
            if name in seen:
                record = dict(record)
                record["shadowed_by"] = seen[name]["directory"]
                shadowed.append(record)
                continue
            seen[name] = record
            skills.append(record)

    logger.debug(
        "Discovered %d skills across %d roots (%d shadowed)",
        len(skills),
        len(roots or ()),
        len(shadowed),
    )
    return {"skills": skills, "shadowed": shadowed}


def find_skill(skills, name):
    """Return the record named ``name``, or None."""
    wanted = normalize_skill_name(name)
    if not wanted:
        return None
    for record in skills or ():
        if record.get("name") == wanted:
            return record
    return None


# --- Prompt block ----------------------------------------------------------


def build_skill_inventory(record):
    """Return the skill's own files as relative paths, for the prompt block.

    The model needs to know what a skill ships before it can ask to read any
    of it. Listing it once here costs a few dozen characters and saves a
    directory-listing tool and the round trip that goes with it.

    Scripts are *not* assumed to live under ``scripts/``: real skills on this
    machine keep them flat in the skill root, so every path inside the skill
    is listed to the configured depth.
    """
    base = record.get("resolved_directory") or record.get("directory") or ""
    entries = []

    def walk(directory, prefix, depth):
        """Append the files under ``directory`` to ``entries``, recursively.

        Parameters
        ----------
        directory : str
            The folder to list.
        prefix : str
            Its path relative to the skill root, ending in "/" (or empty).
        depth : int
            Its depth below the skill root, starting at 1.
        """
        # Stop below the depth limit or once the list is full.
        if depth > INVENTORY_DEPTH or len(entries) >= MAX_INVENTORY_ENTRIES:
            return
        try:
            children = sorted(os.scandir(directory), key=lambda child: child.name)
        except OSError:
            return
        # Hidden and ignored entries are skipped; folders are entered.
        for child in children:
            if len(entries) >= MAX_INVENTORY_ENTRIES:
                return
            if child.name.startswith(".") or child.name in IGNORED_ENTRY_NAMES:
                continue
            relative = f"{prefix}{child.name}"
            if child.is_dir():
                walk(child.path, f"{relative}/", depth + 1)
            elif relative != SKILL_FILENAME:
                # SKILL.md itself is already in the prompt; listing it would
                # invite the model to read what it has just been given.
                entries.append(relative)

    walk(base, "", 1)
    return entries


def build_skill_prompt_block(
    record,
    arguments="",
    max_body_chars=DEFAULT_MAX_SKILL_BODY_CHARS,
    include_inventory=True,
):
    """Return the system-prompt block for one active skill.

    The block carries the skill's instructions, the directory they came from
    and what else that directory holds. ``$ARGUMENTS`` in the body is replaced
    with whatever the user typed after the skill name, matching how Claude
    Code expands its own prompt files, so a skill written for either tool
    behaves the same here.

    Args:
        record: A record from ``load_skill_record``.
        arguments: The text the user typed after ``/name``.
        max_body_chars: Cap for the instruction body.
        include_inventory: Whether to list the skill's other files.

    Returns:
        The block as a string, or "" when there is nothing to inject.
    """
    if not record:
        return ""

    body = record.get("body") or ""
    argument_text = str(arguments or "").strip()

    # Substituted before truncation so a token near the end of a long body is
    # not silently dropped along with it.
    if ARGUMENTS_TOKEN in body:
        body = body.replace(ARGUMENTS_TOKEN, argument_text)

    body = body.strip()
    if len(body) > max_body_chars:
        logger.info(
            "Truncating skill '%s' body from %d to %d characters",
            record.get("name"),
            len(body),
            max_body_chars,
        )
        body = body[:max_body_chars].rstrip() + BODY_TRUNCATION_MARKER

    if not body:
        return ""

    lines = [
        f"Active skill: {record.get('name', '')}.",
        "The user invoked this skill explicitly. Follow its instructions for "
        "this conversation unless the user says otherwise.",
        f"Skill directory: {record.get('resolved_directory') or record.get('directory', '')}",
    ]

    if include_inventory:
        inventory = build_skill_inventory(record)
        if inventory:
            lines.append(
                "Files bundled with this skill (ask for one by relative path "
                "when its instructions point at it): " + ", ".join(inventory)
            )

    if argument_text and ARGUMENTS_TOKEN not in (record.get("body") or ""):
        # The skill did not interpolate the arguments itself, so they are
        # stated once here as well: the user's own message carries them, but a
        # skill that dispatches on its argument reads better with them named.
        lines.append(f"Skill arguments: {argument_text}")

    lines.append("")
    lines.append("--- skill instructions ---")
    lines.append(body)

    return "\n".join(lines)
