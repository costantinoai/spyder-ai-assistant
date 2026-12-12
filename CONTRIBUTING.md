# Contributing

The plugin is in alpha. Reports of what works, what breaks and what is missing all help.

Open an issue at [github.com/costantinoai/spyder-ai-assistant/issues](https://github.com/costantinoai/spyder-ai-assistant/issues) for bugs, feature requests or feedback. Pull requests are welcome.

## Contents

- [Development setup](#development-setup)
- [Architecture](#architecture)
- [Source layout](#source-layout)
- [Tests and validation](#tests-and-validation)
- [Releases](#releases)
- [Further documentation](#further-documentation)

## Development setup

Install the plugin in editable mode into the same Python environment as Spyder (for example a conda environment):

```bash
git clone https://github.com/costantinoai/spyder-ai-assistant.git
cd spyder-ai-assistant
pip install -e ".[dev]"
spyder
```

Then open **View > Panes > AI Chat**.

| Requirement | Version |
|---|---|
| Python | 3.11 or later |
| Spyder | 6.0.0 or later (developed on 6.1.3, PyQt5) |
| `ollama` | 0.4.0 or later |
| `mcp` | 1.26.0 or later, below 2 |
| `starlette`, `uvicorn`, `PyYAML` | see `pyproject.toml` |

The `dev` extra adds `pytest`, `pytest-qt`, `build`, `twine` and `PyYAML`. You also need [Ollama](https://ollama.com/download) with at least one model pulled to try the chat and completions.

Import Qt classes from `qtpy`, as Spyder does, not from `PyQt5` directly.

## Architecture

The package registers two independent Spyder components through separate entry points in `pyproject.toml`:

| Entry point | Class | What it does |
|---|---|---|
| `spyder.plugins` | `AIChatPlugin` (`plugin.py`, a `SpyderDockablePlugin`) | The chat pane, menus, editor context actions, the inline prompt (`Ctrl+K`) and the embedded MCP server |
| `spyder.completions` | `AIChatCompletionProvider` (`completion_provider.py`, a `SpyderCompletionProvider`) | Inline ghost-text completions and the status bar widget |

Both use one provider registry: Ollama, OpenAI-compatible endpoints and local model servers. Chat requests run on a `ChatWorker` in its own Qt thread, so streaming never blocks Spyder. Completions use a separate request path tuned for latency, with debouncing, caching and candidate cycling.

The model reads the editor, the project and the IPython consoles through a set of tools. The same tools serve the chat (`utils/runtime_bridge.py`, `utils/project_tools.py`) and external agents through the MCP server (`mcp/`). Their names and result fields are defined once in `utils/tool_protocol.py`.

Settings have one default each in `utils/assistant_settings.py`. Colours, fonts and spacing of the interface come from `utils/ui_tokens.py`.

## Source layout

All paths are under `src/spyder_ai_assistant/`.

| Folder | Holds |
|---|---|
| top level | `plugin.py` (chat plugin), `completion_provider.py` (completion provider) |
| `backend/` | Model access: the Ollama and OpenAI-compatible clients, the provider registry, local server discovery, Claude Code and Codex as providers, the chat worker thread |
| `mcp/` | The embedded MCP server: HTTP transport, the main-thread bridge into Spyder, settings, and launch helpers for Claude Code, Codex and OpenCode |
| `utils/` | Qt-free logic: settings, context and prompt assembly, chat sessions and persistence, project files and git, runtime inspection, code apply, mentions, skills, Markdown rendering, logging, design tokens |
| `widgets/` | Qt widgets and controllers: the chat pane, transcript, input, dialogs (settings, provider profiles, history, review of edits, skills), ghost text, the inline prompt, the status bar |

<details>
<summary>Main modules</summary>

| Module | Role |
|---|---|
| `backend/client.py` | Blocking clients for Ollama and OpenAI-compatible servers, used by completions |
| `backend/chat_providers.py` | Provider registry and the HTTP chat providers |
| `backend/provider_base.py` | The provider interface shared by HTTP and command-line providers |
| `backend/cli_providers.py` | Claude Code and Codex as answer-only chat providers |
| `backend/discovery.py` | Finds llama.cpp, LM Studio, vLLM, Jan and similar servers on this machine |
| `backend/worker.py` | `ChatWorker`, the Qt worker thread for chat requests |
| `mcp/server.py` | Embedded HTTP MCP server (FastMCP and Uvicorn) |
| `mcp/bridge.py` | Runs MCP requests on Spyder's main thread |
| `utils/assistant_settings.py` | Every setting's default and range |
| `utils/context.py`, `utils/context_service.py` | Editor and project context, with caching |
| `utils/runtime_context.py`, `utils/runtime_bridge.py` | Console snapshots and on-demand runtime inspection |
| `utils/project_tools.py`, `utils/project_files.py` | Bounded, read-only project file and git access |
| `utils/project_edits.py` | Rules for edits the model proposes to project files |
| `utils/code_apply.py` | Diffs and previews for applying chat code |
| `utils/chat_persistence.py` | Project and global chat session storage |
| `utils/skill_library.py` | Reads Agent Skills from disk |
| `widgets/chat_widget.py` | The chat pane |
| `widgets/session_controller.py`, `widgets/turn_controller.py`, `widgets/skill_controller.py` | Sessions, the life of one turn, and the active skill, split out of the pane |
| `widgets/message_bubble.py` | The transcript |
| `widgets/ghost_text.py` | Ghost text in the editor |
| `widgets/code_apply_dialog.py`, `widgets/project_edit_dialog.py` | Review of a change before it reaches the editor |
| `widgets/assistant_settings_dialog.py` | Assistant Settings (Chat, Completions, Appearance, Advanced) |

</details>

## Tests and validation

The unit tests (`tests/`) and the live Spyder harnesses (`tools/spyder_validation/`) are kept in the maintainer's local checkout and are not part of the public repository. For a pull request, describe how you checked the change in a running Spyder.

The maintainer runs both before every release. Unit tests run headless:

```bash
QT_QPA_PLATFORM=offscreen PYTHONPATH=src python -m pytest tests -q -p no:cacheprovider
```

Each harness starts a real Spyder on a private virtual display with an isolated configuration.

## Releases

A pushed tag `vX.Y.Z` builds the package, publishes it to PyPI and creates a GitHub Release ([.github/workflows/publish.yml](.github/workflows/publish.yml)). The version comes from the git tag through [setuptools-scm](https://github.com/pypa/setuptools-scm); there is no version string to edit. Between tags, a development install reports a version such as `0.9.1.dev2`.

## Further documentation

| Document | Topic |
|---|---|
| [docs/chat-workflows.md](docs/chat-workflows.md) | Chat features in detail |
| [docs/runtime-inspection.md](docs/runtime-inspection.md) | How the model reads consoles |
| [docs/settings-configuration.md](docs/settings-configuration.md) | Every setting |
| [CHANGELOG.md](CHANGELOG.md) | Changes per release |
