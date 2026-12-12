"""Claude Code and Codex as answer-only chat providers.

The pane can send a tab's conversation to the person's local ``claude`` or
``codex`` command, with their own logins, and show the answer like any other
model's. Andrea's choice (2026-12-12, "In-pane, answer-only"): the agents'
own file and shell tools are off, so they read and edit only through this
plugin's tools and reviews, like the local models.

- Claude Code: ``claude -p --safe-mode --tools ""`` with no MCP servers and no
  saved session; its stream is read event by event, so the answer streams in.
- Codex has no switch that removes its shell tool, and its read-only sandbox
  still reads every file the person can (security review of 3efad4e). So
  ``codex exec`` runs inside a bubblewrap sandbox built from an allowlist:
  the system folders, Codex's own folder (its login) and install, and an
  empty working folder; home is otherwise an empty tmpfs. Inside it Codex
  runs read-only, without approval prompts, user config or saved session.
  Without bubblewrap Codex is not offered. It sends its answer whole.

The conversation goes in on stdin (a long chat would exceed the argument
limit). Written for the chat worker's thread; closing the stream (Stop)
ends the process.
"""

from __future__ import annotations

import glob
import json
import logging
import os
import shutil
import subprocess
import tempfile

from spyder_ai_assistant.backend.provider_base import (
    BaseChatProvider,
    ChatProviderModel,
)
from spyder_ai_assistant.utils.provider_profiles import PROVIDER_KIND_CLI

logger = logging.getLogger(__name__)

# How much of a failing command's error output is shown.
STDERR_TAIL_CHARS = 600


def find_cli(name):
    """The path of the ``name`` command, or "" when it is not installed.

    The PATH first, then the folders the installers use. Spyder started from
    the desktop does not get an interactive shell's PATH, so a command
    installed with nvm or npm's user prefix is looked for there too.
    """
    found = shutil.which(name)
    if found:
        return found
    home = os.path.expanduser("~")
    folders = [
        os.path.join(home, ".local", "bin"),
        os.path.join(home, ".npm-global", "bin"),
        os.path.join(home, ".bun", "bin"),
        "/usr/local/bin",
        # Newest node version first.
        *sorted(
            glob.glob(os.path.join(home, ".nvm", "versions", "node", "*", "bin")),
            reverse=True,
        ),
    ]
    for folder in folders:
        candidate = os.path.join(folder, name)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return ""


def conversation_prompt(messages):
    """``(system, transcript)`` of a chat, for a command that takes one prompt.

    The system messages are joined into the system text; the rest becomes a
    transcript of "User:" and "Assistant:" turns that ends with the message
    to answer.
    """
    system = "\n\n".join(m["content"] for m in messages if m.get("role") == "system")
    turns = [
        f"{'User' if m['role'] == 'user' else 'Assistant'}: {m['content']}"
        for m in messages
        if m.get("role") in ("user", "assistant")
    ]
    transcript = (
        "This is a conversation. Answer the last user message.\n\n"
        + "\n\n".join(turns)
        + "\n"
    )
    return system, transcript


class CliChatProvider(BaseChatProvider):
    """One local agent command used as an answer-only chat model."""

    provider_kind = PROVIDER_KIND_CLI
    model_name = ""

    def __init__(self, path, bwrap=""):
        self._path = path or ""
        # Only Codex uses it: the sandbox its command runs in.
        self._bwrap = bwrap or ""
        self.endpoint = self._path

    def is_configured(self):
        """The command is installed."""
        return bool(self._path)

    def list_models(self):
        """One entry: the agent with its own default model."""
        if not self.is_configured():
            return []
        return [
            ChatProviderModel(
                provider_id=self.provider_id,
                provider_label=self.provider_label,
                name=self.model_name,
                provider_kind=self.provider_kind,
                endpoint=self.endpoint,
            )
        ]

    def _command(self, system, folder):
        """The argument list; each agent's own."""
        raise NotImplementedError

    def _stdin(self, system, transcript):
        """What the command reads on stdin."""
        return transcript

    def _parse(self, line):
        """``(text, usage, error)`` of one output line; any may be empty."""
        raise NotImplementedError

    def chat_stream(self, model, messages, options=None):
        """Run the command on the conversation and yield the answer's chunks."""
        del model, options
        system, transcript = conversation_prompt(messages)
        env = dict(os.environ)
        # A command installed with nvm needs its own node on the PATH.
        env["PATH"] = os.path.dirname(self._path) + os.pathsep + env.get("PATH", "")
        with tempfile.TemporaryDirectory(prefix="spyder-ai-agent-") as folder:
            process = subprocess.Popen(
                self._command(system, folder),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=folder,
                env=env,
                text=True,
                start_new_session=True,
            )
            logger.info(
                "Started %s (pid %d) for one chat turn",
                self.provider_label,
                process.pid,
            )
            usage = {}
            try:
                process.stdin.write(self._stdin(system, transcript))
                process.stdin.close()
                for line in process.stdout:
                    text, line_usage, error = self._parse(line)
                    if error:
                        raise RuntimeError(f"{self.provider_label}: {error}")
                    usage = line_usage or usage
                    if text:
                        yield {"content": text, "done": False}
                code = process.wait()
                if code != 0:
                    tail = process.stderr.read()[-STDERR_TAIL_CHARS:].strip()
                    raise RuntimeError(
                        f"{self.provider_label} exited with code {code}"
                        + (f": {tail}" if tail else "")
                    )
            finally:
                # Stop pressed, an error, or the end: never leave it running.
                if process.poll() is None:
                    process.kill()
                    process.wait()
        yield {
            "content": "",
            "done": True,
            "eval_count": int(usage.get("output_tokens", 0) or 0),
            "eval_duration": 0,
            "prompt_eval_count": int(usage.get("input_tokens", 0) or 0),
        }


class ClaudeCodeChatProvider(CliChatProvider):
    """``claude -p`` with every tool, MCP server and customisation off."""

    provider_id = "claude-code"
    provider_label = "Claude Code"
    model_name = "claude-code"

    def _command(self, system, folder):
        return [
            self._path,
            "-p",
            "--safe-mode",
            "--tools",
            "",
            "--strict-mcp-config",
            "--no-session-persistence",
            "--output-format",
            "stream-json",
            "--include-partial-messages",
            "--verbose",
            "--system-prompt",
            system,
        ]

    def _parse(self, line):
        try:
            event = json.loads(line)
        except ValueError:
            return "", {}, ""
        if event.get("type") == "stream_event":
            delta = (event.get("event") or {}).get("delta") or {}
            if delta.get("type") == "text_delta":
                return delta.get("text", ""), {}, ""
        if event.get("type") == "result":
            if event.get("is_error"):
                return "", {}, str(event.get("result") or "the request failed")
            return "", event.get("usage") or {}, ""
        return "", {}, ""


class CodexChatProvider(CliChatProvider):
    """``codex exec`` read-only, without approvals, user config or saved session."""

    provider_id = "codex"
    provider_label = "Codex"
    model_name = "codex"

    def _command(self, system, folder):
        return [
            *self._sandbox(folder),
            self._path,
            "exec",
            "--json",
            "--ephemeral",
            "--skip-git-repo-check",
            "--ignore-user-config",
            "-s",
            "read-only",
            "-c",
            'approval_policy="never"',
            "-C",
            folder,
            "-",
        ]

    def _sandbox(self, folder):
        """The bubblewrap prefix: system folders, Codex's own, the work folder.

        An allowlist rather than hiding things one by one: home (and every
        other home) is an empty tmpfs, /run/user (agent and keyring sockets)
        is not mounted, and only these are visible: /usr, /etc and DNS, Codex's
        folder (read-write: it refreshes its login there), the command's own
        folder and its package folder (read-only), and the empty working
        folder.
        """
        home = os.path.expanduser("~")
        codex_home = os.environ.get("CODEX_HOME") or os.path.join(home, ".codex")
        # The command's own folder (node sits beside it in an nvm install) and
        # the folder its real file is in: never a parent such as ~/.local,
        # which holds other data.
        command_dir = os.path.dirname(self._path)
        real = os.path.realpath(self._path)
        package_dir = (
            os.path.dirname(os.path.dirname(real))
            if real.endswith(".js")
            else os.path.dirname(real)
        )
        args = [
            self._bwrap,
            # Its own namespaces for everything but the network (Codex needs
            # its API): with the host's PIDs, /proc would list the person's
            # processes and /proc/<pid>/root reach their files (security
            # review of fa5e8ff). A new session also stops it typing into
            # the terminal Spyder was started from.
            "--unshare-all",
            "--share-net",
            "--new-session",
            "--die-with-parent",
            "--ro-bind",
            "/usr",
            "/usr",
            "--symlink",
            "usr/lib",
            "/lib",
            "--symlink",
            "usr/lib64",
            "/lib64",
            "--symlink",
            "usr/bin",
            "/bin",
            "--symlink",
            "usr/sbin",
            "/sbin",
            "--ro-bind",
            "/etc",
            "/etc",
            "--ro-bind-try",
            "/run/systemd/resolve",
            "/run/systemd/resolve",
            "--dev",
            "/dev",
            "--proc",
            "/proc",
            "--tmpfs",
            "/tmp",
            "--tmpfs",
            "/home",
        ]
        if os.path.isdir(codex_home):
            args += ["--bind", codex_home, codex_home]
        for path in dict.fromkeys((command_dir, package_dir)):
            if not path.startswith("/usr/"):
                args += ["--ro-bind", path, path]
        args += [
            "--bind",
            folder,
            folder,
            "--chdir",
            folder,
            "--setenv",
            "HOME",
            home,
            "--",
        ]
        return args

    def _stdin(self, system, transcript):
        # Codex takes no separate system prompt here: it leads the input.
        return f"{system}\n\n{transcript}" if system else transcript

    def _parse(self, line):
        try:
            event = json.loads(line)
        except ValueError:
            return "", {}, ""
        kind = event.get("type")
        item = event.get("item") or {}
        if kind == "item.completed" and item.get("type") == "agent_message":
            return item.get("text", ""), {}, ""
        if kind == "turn.completed":
            return "", event.get("usage") or {}, ""
        if kind in ("error", "turn.failed"):
            message = event.get("message") or (event.get("error") or {}).get("message")
            return "", {}, str(message or "the request failed")
        return "", {}, ""


def build_cli_providers():
    """The agent providers whose command is installed, by provider id.

    Codex also needs bubblewrap: without the sandbox that hides home it is
    not offered.
    """
    providers = {}
    claude = find_cli("claude")
    if claude:
        providers[ClaudeCodeChatProvider.provider_id] = ClaudeCodeChatProvider(claude)
    codex, bwrap = find_cli("codex"), find_cli("bwrap")
    if codex and bwrap:
        providers[CodexChatProvider.provider_id] = CodexChatProvider(codex, bwrap=bwrap)
    elif codex:
        logger.info("Codex is installed but bubblewrap is not; Codex is not offered")
    return providers
