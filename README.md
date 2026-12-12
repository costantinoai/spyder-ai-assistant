# spyder-ai-assistant

[![PyPI](https://img.shields.io/pypi/v/spyder-ai-assistant)](https://pypi.org/project/spyder-ai-assistant/)
![Status: alpha](https://img.shields.io/badge/status-alpha-orange)
[![License: CC BY-NC 4.0](https://img.shields.io/badge/license-CC%20BY--NC%204.0-lightgrey.svg)](https://creativecommons.org/licenses/by-nc/4.0/)
[![Spyder 6+](https://img.shields.io/badge/spyder-%E2%89%A5%206.0-red)](https://www.spyder-ide.org/)
[![Python 3.11+](https://img.shields.io/badge/python-%E2%89%A5%203.11-blue)](https://www.python.org/)

An AI assistant for [Spyder](https://www.spyder-ide.org/) that runs on your own computer. It suggests code as you type, answers questions about your code in a chat pane, and can look at your console variables and errors. Models run locally through [Ollama](https://ollama.com/); other endpoints are optional.

<p align="center">
  <img src="https://raw.githubusercontent.com/costantinoai/spyder-ai-assistant/main/docs/screenshots/chat-panel.png" width="290" align="top" alt="Chat pane: a question about load_config and an answer with a code block and Copy and Apply links">
  <img src="https://raw.githubusercontent.com/costantinoai/spyder-ai-assistant/main/docs/screenshots/ghost-completions.png" width="520" align="top" alt="An inline suggestion shown as ghost text in the Spyder editor">
</p>

## Contents

- [Install](#install)
- [Completions as you type](#completions-as-you-type)
- [Chat](#chat)
- [Changing your code](#changing-your-code)
- [Debugging with your console](#debugging-with-your-console)
- [Project files, mentions and sessions](#project-files-mentions-and-sessions)
- [Skills](#skills)
- [Models and providers](#models-and-providers)
- [Using Spyder from Claude Code, Codex or OpenCode](#using-spyder-from-claude-code-codex-or-opencode)
- [Settings](#settings)
- [Troubleshooting](#troubleshooting)

## Install

You need Spyder 6 or later, Python 3.11 or later, and [Ollama](https://ollama.com/download). A GPU helps but is not required.

```bash
curl -fsSL https://ollama.com/install.sh | sh   # Linux; other systems: ollama.com/download
ollama pull qwen2.5:7b                          # a chat model, 4.7 GB
pip install spyder-ai-assistant                 # in the same environment as Spyder
```

Restart Spyder and open **View > Panes > AI Chat**. Pick your model from the dropdown at the top of the pane. Suggestions then appear in the editor as you type.

Which model fits depends on your GPU memory:

| GPU memory | Chat model | Download |
|---|---|---|
| 8 GB | `qwen2.5:7b` | 4.7 GB |
| 12 GB | `qwen2.5:14b` | 9 GB |
| 16 GB | `gpt-oss:20b` | 14 GB |
| 16 GB and 64 GB RAM | `qwen3-coder-next` (80B MoE, 3B active; the plugin default) | 52 GB |

Every model you pull appears in the dropdowns. Completions use the chat model unless you install and select a separate one; a small coder model is faster, for example `ollama pull qwen2.5-coder:3b` (1.9 GB). Without a GPU, Ollama runs on the CPU, more slowly.

## Completions as you type

Suggestions appear as ghost text after the cursor.

<p align="center">
  <img src="https://raw.githubusercontent.com/costantinoai/spyder-ai-assistant/main/docs/screenshots/ghost-completion.gif" width="640" alt="A new line under a docstring: the ghost suggestion appears, two words are accepted with Alt+Right and the rest with Tab">
</p>

| Key | Action |
|---|---|
| `Tab` | Accept the suggestion |
| `Alt+Right` | Accept the next word |
| `Alt+Shift+Right` | Accept the next line |
| `Esc` or `Backspace` | Dismiss it |
| `Ctrl+Shift+Space` | Ask for a suggestion now |
| `Ctrl+Space` | Spyder's own completion popup |

<details>
<summary>More about completions</summary>

- Typing the characters of a suggestion accepts them as you go. Asking again at the same place cycles through other suggestions.
- To get suggestions only when you ask, turn on **Only suggest when I ask** in **Assistant Settings > Completions**. `Ctrl+Shift+Space` then becomes the only way to get one.
- By default, ghost text replaces Spyder's automatic popup. In **Assistant Settings > Completions** you can show Spyder's popup first instead, or show it and replace it when the AI answers.
- The keys for asking, accepting a word and accepting a line can be changed in **Assistant Settings > Completions**. Restart Spyder after changing them.
- The completion model loads when Spyder starts and stays loaded until it has been idle for 30 minutes. The status bar shows its state: `AI: <model>`, `loading`, `generating`, `offline` or `disabled`.

</details>

## Chat

Each tab in the chat pane is one conversation. The chat sees your current file, the cursor position, your selection and your open tabs. Answers stream in; **Stop** cancels an answer and **Regenerate** asks again.

<details>
<summary>More about the chat</summary>

- `Enter` sends, `Shift+Enter` starts a new line.
- You can switch models in the middle of a conversation.
- Models that write out their reasoning in `<think>` blocks show it in a dimmed section.
- Each tab has its own chat mode (Coding, Debugging, Review, Data Analysis, Explanation, Documentation), temperature and max tokens: **Settings > Tab settings...**.
- From the **Sessions** menu you can delete single exchanges or export a chat to Markdown.

</details>

## Changing your code

Nothing reaches your editor until you have reviewed it.

<p align="center">
  <img src="https://raw.githubusercontent.com/costantinoai/spyder-ai-assistant/main/docs/screenshots/chat-to-editor.gif" width="760" alt="A question about load_config is sent to a local model, the answer streams in, Apply opens the review of the change, and the editor shows the new function">
</p>

There are four ways to start a change:

- **Apply** on a code block in an answer. You see the change first, split into its separate edits, and accept or reject each one. Depending on what is selected, the code is inserted at the cursor, replaces the selection, or replaces the function or class of the same name.
- **Ctrl+K** in the editor (or right-click, **AI: Edit with Prompt...**) opens a small box where you type what to change. It works on the selection, otherwise on the function around the cursor, otherwise on the current line. The result opens in the same review, and the chat is left as it was. `Esc` closes the box or cancels the request.
- **Right-click a selection** for **Ask AI**, **AI: Explain**, **AI: Fix** and **AI: Add Docstring**.
- **Proposed edits.** When you ask for a change in the chat, the model can propose an edit to a file in your project. You review it the same way and accept all of it, some of it, or none.

Accepted changes go into the editor as one undo step, and the file is left unsaved, so you can check the change (or look at it with git) before saving. A new file is created only when you accept it. Edits reach only the open Spyder project, or the git repository of the current file, and never `.git`, environments or editor settings. Each proposal, and what you decided, stays in the conversation.

<p align="center">
  <img src="https://raw.githubusercontent.com/costantinoai/spyder-ai-assistant/main/docs/screenshots/proposed-edit.png" width="560" alt="Review of an edit the model proposes to weather_stats.py: two changes, an added import and a check for a missing file, each with a checkbox">
</p>

<details>
<summary>More screenshots: the Apply review, the Ctrl+K box and the editor menu</summary>

<p align="center">
  <img src="https://raw.githubusercontent.com/costantinoai/spyder-ai-assistant/main/docs/screenshots/apply-preview.png" width="560" alt="Apply dialog listing the changes of a proposed edit, each with a checkbox, above the removed and added lines">
</p>
<p align="center">
  <img src="https://raw.githubusercontent.com/costantinoai/spyder-ai-assistant/main/docs/screenshots/inline-prompt.png" width="560" alt="The inline prompt box open in the editor under load_config, with an instruction typed">
</p>
<p align="center">
  <img src="https://raw.githubusercontent.com/costantinoai/spyder-ai-assistant/main/docs/screenshots/editor-context-menu.png" width="480" alt="Editor context menu with Ask AI, AI: Explain, AI: Fix and AI: Add Docstring">
</p>

</details>

## Debugging with your console

When you ask about an error or a variable, the model can read the latest traceback, the recent console output and the variables in your IPython console, including arrays and DataFrames. It reads them only when the question needs them, and it never runs code. The **Debug** menu has ready-made questions: Explain Error, Fix Traceback, Use Variables, Use Console and Review Changes. With several consoles open, the selector under the model dropdown chooses which one is read.

<p align="center">
  <img src="https://raw.githubusercontent.com/costantinoai/spyder-ai-assistant/main/docs/screenshots/debug-menu.png" width="300" alt="Debug menu open under an answer explaining a ZeroDivisionError">
</p>

## Project files, mentions and sessions

**Project files and git.** When a question needs it, the model can list, read and search the files of your project, and look at `git status`, diffs and recent commits. It stays inside the project folder and skips `.git`, virtual environments and build output. You can turn this off in **Assistant Settings > Advanced > Project access**, where proposed edits have their own switch.

**Mentions.** Type `@` in the chat box to attach a project file (open files are listed first). Its text goes to the model with your message. `Ctrl+Shift+M` in the editor attaches the selected lines, written as `@file.py:12-30`.

<p align="center">
  <img src="https://raw.githubusercontent.com/costantinoai/spyder-ai-assistant/main/docs/screenshots/mention-list.png" width="420" alt="The chat box with an @ mention being typed and the list of project files above it">
</p>

**Sessions.** Chats are saved automatically: in `.spyproject/ai-assistant/chat-sessions.json` when a project is open, otherwise in Spyder's configuration folder. **Sessions** opens a list of past chats to search, reopen, duplicate or delete.

<p align="center">
  <img src="https://raw.githubusercontent.com/costantinoai/spyder-ai-assistant/main/docs/screenshots/history-browser.png" width="560" alt="Chat history browser listing saved sessions">
</p>

## Skills

A skill is a set of instructions for the model, kept in a folder with a `SKILL.md` file. Type `/` in the chat box to see your skills and the chat commands. Picking a skill attaches its instructions to that tab until you detach it with `/skill-off`.

The plugin reads the skill folders that Claude Code, Codex and OpenCode already use, so a skill you write once works in all of them. A skill found on your computer is only offered, never switched on by itself: use **Review** in the Skills dialog to add the ones you want.

<details>
<summary>Where skills are found, and what a skill may do</summary>

Folders are read in this order; when two skills have the same name, the first one wins.

| Scope | Folders |
|---|---|
| Project | `.claude/skills/`, `.codex/skills/`, `.opencode/skills/` in the open project |
| You | `~/.config/spyder-py3/ai-assistant-skills/`, `~/.claude/skills/`, `~/.codex/skills/`, `~/.config/opencode/skills/`, installed Claude plugins, and any folder you add in **Assistant Settings > Advanced > Skills** |

`SKILL.md` starts with YAML frontmatter (`name` and `description` are required), followed by the instructions in Markdown, as in the [Agent Skills specification](https://agentskills.io/specification). The model may also read other files in the skill folder, such as `references/`, `scripts/` or `assets/`, when the instructions point to them.

`/skills` opens the Skills dialog. There you can add or ignore a skill, open its folder, or install one from a folder or a `.zip` file. Installs go to the plugin's own folder, never into another tool's. Ignoring a skill does not change its files in the other tool's folder.

If a skill comes with a script, the model can ask to run it. You see the command and the full text of the script first. Your approval is remembered for that exact script, so if the script changes you are asked again. You can turn scripts off in **Assistant Settings > Advanced > Skills**.

</details>

## Models and providers

**Ollama** is the default. Every model you pull appears in the chat and completion dropdowns.

**Other servers on your computer.** **Refresh Models** also finds llama.cpp, LM Studio, vLLM, Jan and text-generation front ends running on their usual ports. You can add other addresses in **Assistant Settings > Advanced > Providers**.

**OpenAI-compatible endpoints**, in the cloud or self-hosted, are added in **Settings > Provider Profiles...**, each with a name, URL and API key. **Test connection** checks an endpoint before you rely on it. Their models join the same dropdowns.

**Claude Code and Codex**, if installed, appear in the chat's model list and answer with your own login and plan. They only answer: Claude Code runs with all of its tools turned off, and Codex runs in a sandbox that hides your home folder (Linux, with bubblewrap installed). They read and change your files only through this plugin's tools and reviews. You can remove them from the list in **Assistant Settings > Advanced > Providers**.

## Using Spyder from Claude Code, Codex or OpenCode

While Spyder runs, it is also an MCP server at `http://127.0.0.1:8769/mcp`. Coding agents connected to it can read your editor and consoles, and edit files after previewing the change.

```bash
claude mcp add --transport http spyder http://127.0.0.1:8769/mcp
codex mcp add spyder --url http://127.0.0.1:8769/mcp
```

In **Assistant Settings > Advanced** you can switch the server on or off, set its host and port, see its status, copy the setup for each agent (OpenCode included) and start an agent in your project folder.

<p align="center">
  <img src="https://raw.githubusercontent.com/costantinoai/spyder-ai-assistant/main/docs/screenshots/settings-advanced.png" width="560" alt="Advanced tab of Assistant Settings with providers, project access, skills and the embedded MCP server">
</p>

<details>
<summary>MCP tools, and how edits stay safe</summary>

| Area | Tools |
|---|---|
| Editor | `get_current_file`, `get_open_files`, `preview_file_edit`, `apply_file_edit` |
| Project | `get_project_tree`, `list_project_files`, `read_project_file`, `search_project` |
| Git | `git_status`, `git_diff`, `git_log` |
| Consoles | `get_consoles`, `get_variables`, `inspect_variable`, `get_traceback`, `get_console_output`, `execute_console_code` |

An edit must be previewed first. It is then applied with `confirm=true` and the document hash that the preview returned, so a file that changed in the meantime is never overwritten. Saving goes through Spyder's editor. `execute_console_code` takes an optional `shell_id` to choose the console.

</details>

## Settings

The **Settings** button in the chat pane opens a menu with **Assistant Settings...**, **Tab settings...** and **Provider Profiles...**.

| Assistant Settings tab | What it holds |
|---|---|
| **Chat** | Default chat model, temperature and max tokens, system prompt, the prompts behind the editor actions |
| **Completions** | Completion model and its defaults, ghost-text timing, Spyder's popup, keyboard shortcuts |
| **Appearance** | Color theme, chat and code fonts, message bubbles |
| **Advanced** | Ollama host, providers, project access, skills, the MCP server and agent setup |

**Tab settings...** holds the chat mode, temperature and max tokens of the current tab. While a tab differs from the defaults, the button reads `Settings*`.

<details>
<summary>Screenshot of the Chat tab</summary>

<img src="https://raw.githubusercontent.com/costantinoai/spyder-ai-assistant/main/docs/screenshots/settings-chat.png" width="560" alt="Chat tab of Assistant Settings">

</details>

## Troubleshooting

| Problem | What to do |
|---|---|
| No models in the dropdown | Check that Ollama is running: `curl http://localhost:11434/api/tags`. If the list is empty, pull a model. For a provider profile, check that the endpoint answers on `/v1/models`. |
| No suggestions in the editor | Look at the status bar. `AI: offline` means the model or provider cannot be reached. `AI: disabled` means completions are off (**Assistant Settings > Completions**). |
| AI Chat is missing from **View > Panes** | The plugin is installed in a different environment from Spyder. Run `python -c "import spyder_ai_assistant"` with Spyder's Python. |
| Slow answers or high memory use | Use a smaller model. The first request waits for the model to load. `ollama ps` lists the loaded models, `ollama stop <model>` unloads one. |
| Vague answers about variables or errors | Reading the console needs a model that follows instructions well. Qwen models work reliably. |

## Roadmap

Planned next: pinning and labelling sessions, more provider types, guided Ollama setup and model downloads, completions that suggest edits in several places, and agent workflows with approval steps.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for the development setup, architecture, validation and releases.

## License

[CC BY-NC 4.0](https://creativecommons.org/licenses/by-nc/4.0/): free for non-commercial use, with attribution. See [LICENSE](LICENSE).
