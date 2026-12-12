# spyder-ai-assistant: agent contract

The only agent instruction file of this repo (there is no CLAUDE.md). It holds what most tasks need;
everything fits here, so there are no topic files. Longer references are in `docs/api-reference/` and
`tasks/` (listed below). The global rules apply and are not repeated here.

## Project: spyder-ai-assistant

A Spyder IDE plugin that integrates local Ollama LLM models for AI-powered code completions and an interactive chat panel.

## Key References

- **Spyder plugin API**: `docs/api-reference/spyder-plugin-api.md`
- **Ollama API**: `docs/api-reference/ollama-api.md`
- **PyQt5 patterns**: `docs/api-reference/pyqt5-patterns.md`
- **Current state and architecture**: `tasks/001-architecture-spec.md`
- **Roadmap and phases**: `tasks/002-shipping-plan.md`
- **Existing plugin code** (reference): `/home/eik-tb/miniforge3/envs/ml/lib/python3.11/site-packages/langchain_provider/`

## Working files (`tasks/`)
- Use `tasks/scratchpad.md` as a working file for temporary plans, progress notes, rationales, and investigation output. Keep durable conclusions out of the scratchpad: fold them back into `tasks/001-architecture-spec.md`, `tasks/002-shipping-plan.md`, `tasks/todo.md`, or `tasks/lessons.md`.
- After ANY correction from the user: update `tasks/lessons.md` with the pattern
- **Plan First**: Write plan to `tasks/todo.md` with checkable items
- **Document Results**: Fold finished work back into `tasks/001-architecture-spec.md`, `tasks/002-shipping-plan.md`, and `tasks/todo.md`
- **Capture Lessons**: Update `tasks/lessons.md` after corrections

## Code rules
- Maintain a DRY codebase. Do Not Repeat Yourself: every time you write a logic, you should check whether this logic was already implemented somewhere else in the codebase. Functions should be re-used and nicely organized in logical modules.
- Functions should have a clear and unique scope. Avoid God classes or functions. Write functions with clear names, thorough docstrings.
- Functions should not hide scopes: avoid functions that hide the steps of a process. The steps of a process should be clear by looking at the main code.
- All code should be thoroughly commented. For all logics and steps, we need to explain what the step does and why. Intent and rationales.

## Technical Context

### Hardware (target system)
- GPU: NVIDIA RTX 3080 Laptop, 16 GB VRAM
- RAM: 62.55 GB
- OS: Ubuntu 24.04 LTS
- Ollama 0.17.7 running at `http://localhost:11434`

### Installed Ollama Models
| Model | Ollama Name | Active Params | Use Case |
|-------|-------------|---------------|----------|
| Qwen3-Coder-Next 80B | `qwen3-coder-next` | 3B (MoE) | Chat + code completion |

### Spyder Version
- Spyder >= 6.0.0 (installed via miniforge conda envs)
- Qt backend: PyQt5
- Python: 3.11+

### Key Dependencies
- `ollama` Python package (v0.6.1) - primary Ollama client
- `qtpy` - Qt abstraction layer used by Spyder (wraps PyQt5/PySide2)
- Spyder API: `spyder.api.plugins`, `spyder.api.widgets`, `spyder.plugins.completion.api`

### Existing Plugin (reference implementation)
The `langchain-provider-ollama` plugin at the path above provides a working but limited completion-only integration. Study it for patterns but improve significantly:
- It uses LangChain (heavy dependency) - we use the `ollama` package directly
- It only does completions - we add a full chat panel
- It uses a single QThread worker - we need proper async/streaming
- It has no editor context awareness - we integrate with editor selections and files
