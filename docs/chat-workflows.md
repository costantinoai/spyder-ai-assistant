# Chat workflows

This page explains the chat pane in more detail than the [README](../README.md): what each control does, what the model can see, and how code gets from an answer into your editor. For the settings behind these features, see [Settings and configuration](settings-configuration.md). For console variables and tracebacks, see [Runtime inspection](runtime-inspection.md).

## Contents

- [The chat pane](#the-chat-pane)
- [What the model sees](#what-the-model-sees)
- [Chat modes and tab settings](#chat-modes-and-tab-settings)
- [Slash commands](#slash-commands)
- [The Debug menu](#the-debug-menu)
- [Mentions and sending the selection](#mentions-and-sending-the-selection)
- [Applying code from an answer](#applying-code-from-an-answer)
- [The inline prompt](#the-inline-prompt)
- [Proposed edits](#proposed-edits)
- [Sessions, history and export](#sessions-history-and-export)
- [When an answer goes wrong](#when-an-answer-goes-wrong)

## The chat pane

Open the pane from **View > Panes > AI Chat**. From top to bottom it holds:

| Part | What it shows or does |
|---|---|
| Model dropdown | The model that answers in this pane. Its tooltip says which provider the next request goes to. |
| Context row | The current file and line (`file.py:42`), and the console state: `Kernel: none`, `unavailable`, `starting`, `busy`, `ready` or `error`. |
| Console selector | Appears only when more than one IPython console is open. `Follow Active Console` reads whichever console is active; picking a console pins the chat to it. |
| Provider message | Shown under the controls when a provider cannot be reached, with the step to take (for example, start Ollama or pull a model). |
| Tabs | One conversation per tab. `+` opens a new one. Tabs can be moved and closed. |
| Input box | `Enter` sends, `Shift+Enter` starts a new line, `/` lists commands, `@` attaches a file. |
| Button row | **Debug**, **Regenerate**, **Sessions**, **Settings**, and **Send** (it becomes **Stop** while an answer streams). |

Hover over the console state to see which console is read, the working directory, when it was last refreshed, how many variables are tracked, and whether an error is waiting.

An empty tab offers three starter prompts: **Explain this file**, **Find a bug** and **Write a docstring**. Clicking one puts its text in the input box. It is not sent until you press `Enter`, so you can edit it first.

While the model waits for a project or git tool, the status line names the tool (for example `git.status...`), or shows `Inspecting runtime...` for a console tool. The tools run in the background, so Spyder stays responsive, but **Send** stays disabled until the answer is complete.

<details>
<summary>What is in each menu</summary>

| Menu | Items |
|---|---|
| **Settings** button | Assistant Settings..., Tab settings..., Provider Profiles..., Refresh Models |
| **Sessions** button | A click opens the chat history. The arrow opens: Chat History..., New Chat Tab, Delete Exchange..., Export Chat... |
| Pane options menu (top-right corner) | Refresh Models, New Chat Tab, Assistant Settings..., Provider Profiles..., Tab settings..., Copy last code block, Apply last code block..., Delete Exchange..., Chat History..., Export Chat... |

**Copy last code block** and **Apply last code block...** let you use the code in the last answer without the mouse.

</details>

## What the model sees

With every message, the model receives:

| Context | Limit |
|---|---|
| Your system prompt, the tab's chat mode and any attached skill | None |
| The current file, with the cursor position and selection | 50,000 characters |
| Other open files, as the start of each | 2,000 characters each, 8 files, 10,000 characters in total |
| An overview of the project folder | 3 levels deep, 50 entries |
| Files you attached with `@` | See [Mentions](#mentions-and-sending-the-selection) |

Anything else the model has to ask for. It can request a project file, a search, `git status`, a diff, the git log, or data from your console. Each request is one tool call. A turn may use up to 4 tool calls, and then the model has to answer with what it has. The requests and their results are not shown in the conversation and are not saved.

Project and git tools can be turned off in **Assistant Settings > Advanced > Project access**. The console tools are described in [Runtime inspection](runtime-inspection.md).

## Chat modes and tab settings

Each tab has a chat mode. The mode adds a short block of instructions after your system prompt. The default is Coding.

| Mode | Focus |
|---|---|
| Coding | Writing, refactoring and changing code |
| Debugging | Finding the root cause and a concrete fix; reads live data when it matters |
| Review | Bugs, regressions, edge cases, missing tests and maintainability |
| Data Analysis | Data shapes, units, transformations, sanity checks and plots |
| Explanation | Why the code works, step by step |
| Documentation | Docstrings, API descriptions and usage notes |

To change the mode, open **Settings > Tab settings...** or type `/mode` followed by `coding`, `debugging`, `review`, `analysis`, `explanation` or `documentation`.

The same dialog can override the temperature and max tokens for this tab only. Tick **Override temperature** or **Override max tokens** to set a value; otherwise the tab uses the defaults from **Assistant Settings > Chat**. **Use Global Defaults** clears the overrides. While a tab differs from the defaults, the button reads `Settings*` and its tooltip lists the values in use.

The mode and the overrides are saved with the session, so they come back when you reopen or duplicate it.

## Slash commands

Type `/` at the start of the input box to see the commands and your skills.

| Command | What it does |
|---|---|
| `/new` | Start a new chat tab |
| `/sessions` | Browse and reopen saved chats |
| `/mode <mode>` | Switch the chat mode for this tab |
| `/skills` | Open the Skills dialog |
| `/skill-off` | Detach the active skill from this tab |
| `/regenerate` | Run the last turn again |
| `/export` | Export this chat as Markdown |
| `/settings` | Open the settings for this tab |

Skills are described in the README under [Skills](../README.md#skills).

## The Debug menu

The **Debug** button sends a ready-made request. If you have typed text in the input box, it is added to the request as your own question.

| Item | What the model is asked to do |
|---|---|
| Explain Error | Read the latest traceback in the console, explain the cause and point to the likely fix |
| Fix Traceback | Read the latest traceback and propose a code fix, reading variables if the traceback is not enough |
| Use Variables | Read the live variables and summarise the state that matters |
| Use Console | Read the recent console output and summarise what matters |
| Review Changes | Read `git status` and the diff of uncommitted changes, then review them |

The first four read the console selected in the context row. Review Changes needs project access to be on.

## Mentions and sending the selection

Type `@` at the start of the input box or after a space to attach a file. A list opens with your open files first, then the files of the project. Typing filters the list; `Enter` or `Tab` inserts `@path`. To attach only some lines, write a range: `@path:12-30`. An address such as `user@host` does not open the list.

When you send the message, each mentioned file is read. A mention is attached only if the file:

- is inside the project folder, and not in `.git`, a virtual environment or a build folder,
- is a text file of at most 2 MB,
- fits in 20,000 characters (longer text is cut).

At most 8 files are attached to one message. A notice under your message lists what was attached and what was not, and why. The attached text is saved with the session.

`Ctrl+Shift+M` in the editor writes `@file.py:start-end` for the selected lines (or the current line) into the chat box and shows the pane. A file outside the project cannot be mentioned.

## Applying code from an answer

Each code block in an answer has two links: **Copy** and **Apply**. **Apply** opens a review of the change before anything reaches the editor.

The review opens on one of these targets, in this order of preference:

| Target | When it is offered |
|---|---|
| Replace selection | You have text selected in the editor |
| Replace def `name` or Replace class `name`, with its line numbers | The code block defines a function or class that already exists in the file |
| Insert at cursor | Always |

You can switch the target in the **Mode** dropdown. The change is split into separate edits. Each one shows a few unchanged lines, the removed lines and the added lines, with a checkbox. All edits start accepted, so confirming at once applies the whole change. A rejected edit stays visible, dimmed.

| Key | Action |
|---|---|
| `Up` / `Down` in the list | Move between edits |
| `Space` | Accept or reject the edit in focus |
| `Alt+Up` / `Alt+Down` | Move between edits from anywhere in the dialog |
| `Ctrl+Shift+A` | Accept all |
| `Ctrl+Shift+R` | Reject all |

The accepted edits go into the editor as one undo step. If the file changed between opening the review and confirming it, nothing is applied and the chat says so. Click **Apply** again to review against the current text.

## The inline prompt

Press `Ctrl+K` in the editor, or right-click and choose **AI: Edit with Prompt...**. A one-line box opens under the code it will change:

1. the selection, if there is one;
2. otherwise the innermost function or class around the cursor, with its decorators;
3. otherwise the current line.

The box names its target. Ghost-text suggestions pause while it is open.

Type what to change and press `Enter`. The instruction, the target and the file (up to 50,000 characters) go to the chat model of the active tab. This request is separate from the chat: nothing is added to the conversation. If an answer is streaming in the chat, the request waits until it is done.

The model must answer with one code block. That block opens in the same review as **Apply**, set to replace the target. If the answer has no single code block, the request fails, or the code changed while you waited, the box says so and keeps your instruction. `Esc` cancels a running request, or closes the box.

## Proposed edits

When you ask for a change in the chat, the model can propose an edit to a file of your project. A proposal names a file, the exact text to replace and the new text. To create a file, it names a new path with empty text to replace. The text to replace must occur exactly once in the file; otherwise the model is told why, and nothing is shown to you.

The turn pauses and a review opens, with the same edit list and keys as **Apply**.

- The edit is made against the open editor tab when the file is open, including unsaved changes. Otherwise the file is opened from disk.
- Accepted edits go into the editor as one undo step. The file is not saved.
- A new file is written only when you accept it, and never over a file that appeared while the review was open.
- If the text changed while the review was open, nothing is applied.
- Only one review is open at a time.

The model is told the outcome (applied, applied in part, rejected, or not applied and why), and the turn continues. Each proposal and its outcome appear as a notice in the conversation and are saved with the reply. Notices are never sent to the model.

Edits can reach only the open Spyder project, or, without one, the git repository of the current file. Paths inside `.git`, virtual environments, caches, build folders and editor settings are refused. The path is checked again just before writing.

Proposed edits need both switches in **Assistant Settings > Advanced > Project access**. Each proposal counts as one of the turn's 4 tool calls.

## Sessions, history and export

Chats are saved automatically:

| Situation | File |
|---|---|
| A Spyder project is open | `.spyproject/ai-assistant/chat-sessions.json` in the project |
| No project is open | `spyder-ai-assistant-chat-sessions.json` in Spyder's configuration folder (on Linux, `~/.config/spyder-py3/`) |

The file keeps the open tabs and their order, the active tab, and for each session its title, messages, attached files, notices, chat mode and tab overrides. It also keeps the sessions you closed, for the history browser. An attached skill is not saved with the session.

**Chat History...** (or a click on **Sessions**) lists the saved sessions of the current scope (the project, or the global file). The table shows the title, mode, last update, number of messages and whether the session is open in a tab. You can search the title, preview and mode, show `All sessions`, `Open tabs` or `Saved only`, and sort by date, title or message count.

| Button | What it does |
|---|---|
| **Open** | Switch to the session, or restore it into a new tab (double-click does the same) |
| **Duplicate** | Copy the session into a new tab with its own identity |
| **Delete** | Remove the session from the history and close its tab if it is open |

**Delete Exchange...** lists the exchanges of the active tab: each of your messages with the answer to it. Deleting one removes it from the session, the saved file and later exports.

**Regenerate** removes the last answer of the active tab and asks again with the same message.

**Export Chat...** writes the active tab to a Markdown file. The file starts with the export time, the model, the chat mode, the skill if one is attached, the temperature and max tokens with where they came from, the editor context and a summary of the console state. Then come your messages and the answers. Tool requests and their results are not included.

## When an answer goes wrong

| What you see | What it means |
|---|---|
| `Empty response`, and "The selected chat model returned an empty response" | The model sent nothing back. This often means it did not follow the tool instructions. Try another model. |
| "The model kept requesting tools after reaching the turn limit" | The model asked for more than 4 tools in one turn. The exchange is saved with this error, and **Regenerate** retries it. |
| `Provider issue`, or `Ready (1 provider issue)` | A provider could not be reached. The message under the controls says which one; the status tooltip lists every provider. Models from working providers stay usable. |
| `Stopped` | You pressed **Stop**. |

The plugin writes a log to `spyder-ai-assistant.log` in Spyder's configuration folder. It records each request, tool call and result, which helps when reporting a problem.
