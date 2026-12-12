# spyder-ai-assistant: agent contract

This is the only agent instruction file of this repo; there is no CLAUDE.md. It holds what most tasks need. The global rules apply and are not repeated here.

## Project

A Spyder plugin that adds a local AI assistant: a chat pane, inline ghost-text completions, live console inspection, and an embedded MCP server for external coding agents. Models run through Ollama by default; OpenAI-compatible endpoints, local model servers, Claude Code and Codex are optional providers. The user-facing description is in [README.md](README.md).

The package registers two Spyder entry points (see `pyproject.toml`):

| Entry point group | Class | Role |
|---|---|---|
| `spyder.plugins` | `spyder_ai_assistant.plugin:AIChatPlugin` | The dockable chat pane, menus and editor actions |
| `spyder.completions` | `spyder_ai_assistant.completion_provider:AIChatCompletionProvider` | Inline completions and the status bar widget |

## What to read first

| Need | Read |
|---|---|
| What the plugin does for a user | [README.md](README.md) |
| Architecture, source layout, setup | [CONTRIBUTING.md](CONTRIBUTING.md) |
| Live validation harnesses | `docs/validation-workflow.md` (local) |
| Releasing | `docs/release-workflow.md` (local) |
| Spyder plugin API | `docs/api-reference/spyder-plugin-api.md` (local) |
| Ollama API | `docs/api-reference/ollama-api.md` (local) |
| Qt patterns used here | `docs/api-reference/pyqt5-patterns.md` (local) |

Files marked "local" are gitignored maintainer notes: they exist only in the maintainer's checkout. The three API references were checked against Spyder 6.1.3, ollama 0.6.1 and PyQt5 5.15.11. Check a detail against the installed package before relying on it.

## Local working files

`tasks/` is gitignored. It exists only in the maintainer's checkout and is never pushed. Agents working locally use these files:

| File | Use |
|---|---|
| `tasks/001-architecture-spec.md` | Current state and architecture |
| `tasks/002-shipping-plan.md` | Roadmap and phases |
| `tasks/todo.md` | Plans with checkable items |
| `tasks/lessons.md` | Patterns learned from the user's corrections |
| `tasks/scratchpad.md` | Temporary notes |

Rules for these files:

- **Plan first.** Write the plan to `tasks/todo.md` as checkable items before starting.
- **Scratchpad for temporary work.** Use `tasks/scratchpad.md` for temporary plans, progress notes, rationales and investigation output. Keep durable conclusions out of it.
- **Document results.** Fold finished work and durable conclusions back into `tasks/001-architecture-spec.md`, `tasks/002-shipping-plan.md` and `tasks/todo.md` (lessons go to `tasks/lessons.md`).
- **Capture lessons.** After any correction from the user, add the pattern to `tasks/lessons.md`.

## Code rules

- **DRY.** Do not repeat yourself. Before writing any logic, check whether it already exists somewhere in the codebase. Reuse functions and keep them organized in logical modules.
- **One scope per function.** Each function has a clear and unique scope. No god classes or god functions. Give functions clear names and thorough docstrings.
- **Do not hide the steps.** Avoid functions that hide the steps of a process. A reader of the main code must see the steps of the process.
- **Comment everything.** Comment all code thoroughly. For every logic and step, explain what it does and why: intent and rationale.

## Environment

| Item | Value | Source |
|---|---|---|
| Conda environment | `spyder-ai`, Python at `/home/eik-tb/miniforge3/envs/spyder-ai/bin/python` | |
| Python | 3.11 (package requires `>=3.11`) | `pyproject.toml` |
| Spyder | 6.1.3 (package requires `>=6.0.0`) | installed in `spyder-ai` |
| Qt | PyQt5 5.15.11 through `qtpy` 2.4.3; import from `qtpy`, never from `PyQt5` | installed in `spyder-ai` |
| `ollama` Python package | 0.6.1 (package requires `>=0.4.0`) | installed in `spyder-ai` |
| `mcp` | 1.27.0 (package requires `>=1.26.0,<2`) | installed in `spyder-ai` |
| Default Ollama host | `http://localhost:11434` | `utils/constants.py` |
| Default chat and completion model | `qwen3-coder-next` | `utils/assistant_settings.py` |
| Default MCP port | `8769` | `mcp/settings.py` |

Paths in the last column are under `src/spyder_ai_assistant/`.

## Testing

Unit tests run headless with Qt's offscreen platform:

```bash
QT_QPA_PLATFORM=offscreen PYTHONPATH=src /home/eik-tb/miniforge3/envs/spyder-ai/bin/python -m pytest tests -q -p no:cacheprovider
```

Live harnesses start a real Spyder. Run them only on a private virtual display, never on the user's desktop:

```bash
xvfb-run -a -s "-screen 0 2560x1440x24" env PYTHONPATH=src QT_QPA_PLATFORM=xcb /home/eik-tb/miniforge3/envs/spyder-ai/bin/python -m tools.spyder_validation.<name>
```

A harness refuses to start unless `spyder_ai_assistant` is imported from this checkout's `src/`, and it never writes to the real Spyder configuration. Results and logs go to `/tmp/spyder-ai-assistant-validation/`. The harness list and how to read a run are in `docs/validation-workflow.md` (local).

## Where things are

| Path | Holds | Tracked |
|---|---|---|
| `src/spyder_ai_assistant/` | The package (layout in [CONTRIBUTING.md](CONTRIBUTING.md#source-layout)) | yes |
| `docs/` | User and maintainer docs, API references, README screenshots | yes |
| `.github/workflows/publish.yml` | Tag-driven PyPI and GitHub release | yes |
| `CHANGELOG.md` | User-visible changes per release | yes |
| `tests/` | Unit tests (pytest, pytest-qt) | no, local only |
| `tools/spyder_validation/` | Live Spyder harnesses | no, local only |
| `tools/release/build_dist.py` | Clean local sdist and wheel build | no, local only |
| `tasks/` | Working files listed above | no, local only |
| `archive/` | Retired code | no, local only |
