# Changelog

All notable changes to spyder-ai-assistant. Newest release first. Each
release lists what was added, changed, fixed or removed, as a user sees it.

## Unreleased

### Fixed

- Tool requests that a model mixes with other text now run. Small models often
  write a sentence before the request, and some lose its opening tag on the
  way through Ollama: the first was refused, the second was shown as the
  answer. The text around the request is left out of the chat (#21).
  A skill script you always allow still asks first when its request comes
  with other text, because the model may only be quoting it.
- When a request cannot be read, the model is told what is wrong and shown the
  right form, instead of a message that read as if the tools were unavailable.

## 0.10.0 - 2026-12-28

### Added

- **Thinking** in the chat defaults: how long a thinking model reasons before
  it answers (low, medium, high, or the model's own default). It is used with
  Ollama; models that do not think ignore it.

### Changed

- Thinking models on Ollama now answer at the low level unless you choose
  another. At their own level the reasoning could use up Max tokens and cut
  the answer short.
- The `ollama` Python package must be 0.5.3 or newer (was 0.4.0).

## 0.9.2 - 2026-12-23

### Added

- Provider profiles have a **Custom Headers** field: extra HTTP headers, one
  `Name: value` pair per line, sent with every chat, completion and
  connection-test request. `{APIKEY}` in a value is replaced with the
  profile's API key, for endpoints that want the key in their own header.

### Fixed

- Saving a provider profile no longer writes its API key to the plugin log
  (`spyder-ai-assistant.log` in Spyder's configuration folder). Earlier
  releases did: delete that file and its numbered copies, and replace the key
  if you have shared the log.
- An API key pasted with a space or line break around it now works. Before,
  every request failed and the error wrote the key to the plugin log.

## 0.9.1 - 2026-12-12

### Changed

- The README and the user docs are rewritten and checked against the
  plugin, with current screenshots and two short demo GIFs.

### Fixed

- Settings changed together in one dialog save are applied in the order
  they changed, instead of an arbitrary order.
- When the model inspects variables, it is now told when a live value was
  left out because the shared transfer limit was reached, not only when time
  ran out. An inspect request without a variable name keeps the console
  note.
- Launching Claude Code, Codex or OpenCode with the Spyder MCP server no
  longer leaves a temporary folder behind after the client exits.
- Two skill installs from zip archives at the same time no longer share, and
  clear, one staging folder.
- Saving the chat session no longer fails on a malformed active tab index.

## 0.9.0 - 2026-12-12

### Added

- Skills. Type `/` in the chat box to list your installed skills and the
  chat commands (`/new`, `/sessions`, `/mode`, `/export`, `/settings`,
  `/regenerate`, `/skills`, `/skill-off`). The list filters as you type; pick
  with Enter or Tab.
  - Picking a skill attaches its `SKILL.md` instructions to that tab for the
    rest of the conversation. The footer hint and the `Settings*` marker show
    which skill is active, and `/skill-off` detaches it. A new tab or a
    session reopened from history does not inherit it.
  - Skills are read from the folders Claude Code, Codex and OpenCode already
    use: `.claude/skills/`, `.codex/skills/` and `.opencode/skills/` in the
    open project and in your home folder, installed Claude plugin
    marketplaces, and folders you add. One skill folder serves every tool.
    On a name clash the project copy wins, and the Skills dialog says which
    skill hid which.
  - A skill found on your machine is offered, never enabled. A scan that
    finds something new shows one notice in the pane; **Review** opens the
    Skills dialog with New, Available and Ignored lists and their counts.
    Ignoring a skill leaves its files alone.
  - **Install folder...** and **Install .zip...** copy a skill into the
    plugin's own folder, never into another tool's. Archives are treated as
    untrusted: entries that would write outside the destination and symlink
    entries are refused, and entry-count and size limits apply.
  - The model can read the files a skill bundles (`references/`, `scripts/`,
    anything beside `SKILL.md`), limited to that skill's folder. This is
    offered only while a skill with such files is attached, so it costs
    nothing otherwise.
  - The model can ask to run a script a skill ships. Before anything runs you
    see the skill, the interpreter and command, the working folder, the
    limits and the full script, with Cancel as the default. An approval is
    tied to the script's contents, so an edited script asks again, and
    approvals are stored globally, so a repository cannot ship its own. Runs
    are limited in output and time. When you decline, the model is told so
    and does not ask again blindly.
  - Settings under **Assistant Settings > Advanced > Skills**: on/off, extra
    skill folders, the instruction size limit, and whether bundled scripts
    may run at all.
- Edit-by-edit review. `Apply...` lists the separate edits of a proposed
  change; accept or reject each one, or all at once. Only accepted edits
  reach the editor, as one undo step. All start accepted, so confirming at
  once applies the whole change as before. Arrows and Space work in the
  list; Alt+Up and Alt+Down move between edits from anywhere in the dialog.
  If the document changed before you confirm, nothing is applied and the
  transcript says so.
- The model can propose edits to your files (issue #1). It names a file, the
  exact text to replace and the new text; you review it edit by edit in the
  `Apply...` dialog. Accepted edits go into the editor as one undo step and
  are not saved; a new file is created only when accepted. Edits are limited
  to the open Spyder project, or else the git repository of the current
  file, and never touch `.git`, environments or editor settings. Each
  proposal and its outcome is a notice in the transcript and is restored
  with the session. On by default; it needs project access, and turning
  project access off under **Assistant Settings > Advanced** turns it off.
- `@` file mentions (issue #4). Type `@` in the chat box to pick a project
  file (open files first); its text goes to the model with the message, and
  a notice says what was attached or why not. Ctrl+Shift+M in the editor
  mentions the selected lines (`@file.py:12-30`).
- Inline prompt (issue #4). Ctrl+K in the editor, or **AI: Edit with
  Prompt...** in its context menu, opens a box under the code. Describe the
  change to the selection, the function around the cursor, or the line. The
  answer opens in the `Apply...` review and the chat is untouched. Esc
  closes the box or cancels its request without stopping a chat answer. The
  shortcut is a setting (Completions tab).
- Local model servers are found. Refresh Models tries the usual local ports
  of llama.cpp, LM Studio, vLLM, Jan and text-generation front ends, plus
  URLs you add, and lists each server that answers.
- Claude Code and Codex in the chat. When installed, they appear in the
  model list and answer with your own login. They only answer: Claude Code
  runs with every tool off, and Codex runs in a bubblewrap sandbox that hides
  your home folder (it is not offered without bubblewrap). They are used
  only when picked by name: if the stored chat model is gone, a local model
  is chosen, never an agent.

### Changed

- With nothing selected, `Apply...` now opens on "replace the function or
  class of the same name" when the reply rewrites one that is in your file.
  It used to open on "Insert at cursor" every time; that is still in the
  Mode list.
- Chat messages are drawn as rounded bubbles with gradients and shadows. The
  default chat font is 12 points and the default code font 11 points (was
  9); saved font sizes are kept.
- A reply with a code block uses the full pane width, so code wraps less in
  a narrow dock. Other replies and your own messages keep the bubble width.
- Appearance changes (font family and size, line height, padding, radius,
  spacing) now update messages, reasoning, notices and empty-tab text that
  are already shown. Colours you set yourself are kept.
- Links and inline code use a shade of the accent colour that stays readable
  on every bubble, your own included, in every preset.
- The empty-tab starter prompts are the same in both transcript views:
  "Explain this file", "Find a bug" and "Write a docstring".
- A message taller than about one screen is drawn without its shadow, which
  made long replies slow to stream and scroll.

### Fixed

- Long replies no longer stall the pane while they stream: redraws are paced
  by their own cost, at most about 30 a second, and keep your scroll
  position. Measured in Spyder, a 540-line reply took 85 s to show instead of
  338 s. Following the reply uses the final layout height, and the
  scroll-to-bottom button resumes following.
- A chat request to an Ollama server that stopped answering hung until Stop.
  It now gives up after 5 s without a connection and 300 s without new
  output.
- Embedding models (such as `bge-m3`) are no longer offered as chat or
  completion models, and no longer picked when the default chat model is
  missing. Only models Ollama reports as able to generate text are listed.
- A turn that kept asking for tools past the per-turn limit left the prompt
  without an answer in the saved history. The exchange now ends with the
  error, so a restored session shows it and Regenerate still works.
- Deleting a saved chat that is not open was refused ("Stop the active
  response") even when nothing was generating.
- A notice that arrived while a reply was streaming appeared below it; it
  now appears above.
- Copy and Apply reached the wrong code block from the 257th block of a
  conversation on.
- Copy and Apply links in the transcript also work from the keyboard
  (Return, Enter, Space). Code inside reasoning gets no Copy or Apply link,
  and reasoning is shown apart from the answer. Restyling no longer breaks a
  reply that is streaming or its code links.
- Markdown links (`[text](url)`) are shown as links, and a web address no
  longer swallows the bracket or full stop after it. Web links open in the
  browser; message text cannot create links to anything else.
- Error and warning notices are marked in the preset's colours again; in the
  bubble view they looked like ordinary messages.
- No more extra empty line after a list or at the end of a bubble.
- The language label and plain code are readable on the code card in light
  presets.
- Clearing a tab no longer keeps the old conversation's highlighted code in
  memory.

## 0.8.0 - 2026-09-12

### Added

- **Only suggest when I ask** (Completions, GitHub issue #4). Nothing is
  suggested as you type: no idle suggestion, no follow-up after accepting
  one, no answer to the editor's own automatic requests. `Ctrl+Shift+Space`
  is then the only way to ask. The two ghost-text delays are greyed out
  while it is on.
- An empty chat tab says what the assistant can see and offers three starter
  prompts. Clicking one fills the input so you can edit it before sending.
- The first provider problem is shown in the chat pane, not only in the
  status label's tooltip, so a broken endpoint no longer looks like silence.
- **Test connection** in Provider Profiles checks the endpoint you are
  editing and shows how many models it returned, or the error. The dialog
  stays usable meanwhile, and each profile keeps its last result.
- Inline warnings for inputs that used to fail silently: a Base URL with no
  scheme or host, a bad port, unbalanced IPv6 brackets, a query or fragment,
  a URL that already contains the request path (`/v1` and `/models` are
  added for you), a remote endpoint without an API key, an Ollama host
  without a scheme (same rules as Base URL), and an MCP listen host written
  as a URL or with a port.
- A warning before saving an MCP host or port change that restarts the MCP
  server and drops connected clients.

### Changed

- Assistant Settings has four tabs grouped by task (Chat, Completions,
  Appearance, Advanced) instead of seven. Completion options were spread
  over three tabs, and Temperature and Max tokens appeared twice. Messages
  that pointed at the old Behavior tab now point at Advanced.
- The per-tab settings are called "Tab settings" everywhere (menu, dialog
  title, tooltip), and the tooltip explains the `*` on the Settings button.
  Before, the Settings button and its arrow opened different dialogs (GitHub
  issue #4).
- Long conversations no longer slow down with every message. Measured over
  150 exchanges, the total went from 7.9 s to 0.18 s and stays flat.
- Syntax highlighting is reused while a reply streams instead of redone
  about 30 times a second for finished code blocks (6.2 ms to 2.5 ms per
  render with a dozen blocks).
- Project and git tools run on a worker thread, so a project-wide search or
  a slow git command no longer freezes the editor, consoles and chat. In a
  1900-file project the worst freeze for one search dropped from about
  700 ms to about 70 ms. While a tool runs, the status line names it, and
  `Send` comes back only when the answer arrives.
- Project tools are bounded: search runs in a separate process with a 3 s
  limit, so a pattern such as `(a+)+$` can no longer hang (matches found in
  time are kept and the result is marked truncated); listing and search stop
  at 20,000 entries, 3 s or 100 levels and no longer follow folder symlinks;
  search stops at a total byte limit; a file that grew past the size limit
  after it was measured is refused.
- Git tools run with capped output and a fixed environment (no pager,
  external diff, textconv or credential prompt), and the whole process group
  is killed at the timeout. `git status` and `git log` now report truncation
  like `git diff`. At shutdown, queued tool work is dropped at once.
- The MCP server starts after Spyder has finished starting, runs tool calls
  four at a time on worker threads so one slow call no longer blocks the
  others, and stops with a recorded reason if it has not started after 5 s
  instead of silently not listening.
- Saving Assistant Settings applies all changes at once. One save used to
  rebuild providers several times and restart the MCP server once per
  changed MCP setting, dropping clients each time.
- Variable inspection opens one kernel connection for a batch and stops
  fetching live values after 3 s. A value is transferred only when it is
  known to be small (numeric arrays up to 64 KB, within a shared size and
  time limit); containers, data frames, images and object arrays keep the
  kernel's own summary.

### Fixed

- Provider errors say what to do instead of showing an exception: start
  Ollama with `ollama serve`, run `ollama pull <model>` for a missing model,
  and separate messages for a rejected API key, a rate limit and a server
  error. Errors are classified by type and HTTP status, not by words in the
  message.
- One broken provider profile (for example a Base URL such as
  `http://localhost:notaport`) no longer hides the models of every other
  provider.
- A failure while listing models no longer ends a running answer; it only
  updates the status label.
- A reply from a stopped or replaced request no longer lands in the chat or
  re-enables Send. A request stopped while still queued is never sent.
- A tool result from an abandoned turn can no longer resume a new turn in the
  same tab.
- A suggestion or model warm-up for the previous model or endpoint is
  discarded after you switch, instead of showing up or marking the new one
  as loaded.
- **Only suggest when I ask** is also honoured on the editor's own
  completion path.
- Ghost text is cleaned up when a file closes. Closed editors kept timers,
  shortcuts and event filters alive, and a later editor could show another
  file's ghost text.
- The two ghost-text delays use the same bounds as Settings (the old 250 ms
  floor is gone), and a stored setting outside its range is corrected the
  same way everywhere: a chat font size of 999 shows as 24, a bubble spacing
  of -5 as 0, an idle delay of 1 as 100.
- An empty or whitespace-only reply no longer leaves an empty bubble.
- A long streaming reply no longer evicts highlighting already computed.
- Copy and Apply under a code block work from the keyboard: the chat menu has
  "Copy last code block" and "Apply last code block...", and Return, Enter
  or Space on either link activates it.
- The chat pane has a fixed tab order (model, console, transcript, input,
  action row), and focus returns to the input after sending.
- Six colour pairs below 3:1 contrast (worst: nord's reasoning text at
  1.69:1) were made readable by changing only their lightness. Ordinary
  message text was not affected and stays above 8:1.
- The history browser's storage path follows the interface theme instead of
  a fixed grey that was unreadable on dark themes.
- The eight colour swatch labels in Appearance fit on one line; two of them
  both showed "User message".
- The kernel indicator says "Kernel: none" before any console is open,
  instead of "unavailable".
- A long file path in the context label is shortened in the middle, with the
  full path in its tooltip.
- The status label says "2 provider issues", not "2 provider issue".
- The Advanced settings page no longer draws buttons over the JSON box or
  cuts off the MCP status note. Every page scrolls, and the dialog opens at
  820x900 and can shrink on small screens.
- Array variables report their real type, shape and dtype; `float32` used to
  read back as `float64`.
- When the follow-up properties query times out, the fresh variable list is
  kept with a note, instead of falling back to the old cached one.
- The plugin no longer fails on Spyder builds with an older plugin lookup
  API.
- The MCP server no longer logs a reconfiguration line when nothing changed.
- Settings and Provider Profiles dialogs are freed when closed.

## 0.7.2 - 2026-09-12

### Fixed

- Removed the large empty gap between a paragraph and a following code block
  in chat answers; lists, tables, block quotes, headings and rules no longer
  have blank lines above them either.

### Changed

- The README was rewritten around a quick start and feature tour, with
  screenshots taken from a live Spyder. Images use absolute URLs so they
  also show on PyPI.
- The package description mentions OpenAI-compatible providers and the MCP
  server.

## 0.7.1 - 2026-09-10

### Fixed

- The editor context menu works again on Spyder 6.1.4 and newer, and still
  works on older releases.
- Spyder no longer reports an internal error caused by the MCP library's
  logging setup, and duplicate MCP startup events are merged.
- Saving Assistant Settings no longer loses provider profiles or API keys.

## 0.7.0 - 2026-09-06

### Added

- The model can, when asked, list, read and search project files and read
  `git status`, `git diff` and `git log`, limited to the project root and
  size-capped (setting `project_tools_enabled`).
- **Review Changes** in the Debug menu asks the model to review uncommitted
  changes.
- The same project and git tools are available over the MCP server (17
  tools in all).
- **Apply** can replace the existing function or class of the same name
  (decorators included), besides inserting or replacing the selection, with a
  diff preview that also shows newline-only changes.
- The plugin writes a log file to
  `~/.config/spyder-py3/spyder-ai-assistant.log`.

### Changed

- Ghost text is the only automatic suggestion while the AI model is
  available: Spyder's own completion popup stays hidden, and `Ctrl+Space`
  still opens it. The setting `native_popup_policy` chooses `ai_first`
  (default), `ai_replaces` or `native_first`.
- If the completion model is not installed, completions use the chat model;
  the status bar shows which model is used and why.
- The completion model is loaded at startup and kept in memory, so the first
  suggestion no longer waits for a cold load.
- The chat mode (Coding, Debugging, Review, Data Analysis, Explanation,
  Documentation) moved from the toolbar into the per-tab Chat Settings
  dialog; the button reads `Settings*` when a tab differs from the defaults.
- Streaming replies update about 30 times a second without re-laying out
  every token and without a horizontal scroll bar.
- Code block colours follow the code card's brightness, so light themes stay
  readable.
- The action row adapts to the pane width and has icons. New tabs are named
  "Chat 1", "Chat 2" and so on, and session times update with activity.
- The toolbar and settings dialog list models the same way; the provider
  name is shown only when there are several providers.

### Fixed

- Ghost text no longer pauses when Spyder's popup takes focus, keeps a stale
  position, loses its target on dismissal, or sends a manual request twice.
- Manual requests no longer send the visible ghost text to the model.
- The MCP server can no longer be broken by Spyder's logging setup.
- Provider connections are closed when settings change and at shutdown.

## 0.6.0 - 2026-03-13

### Added

- Appearance, behaviour and theme settings in the assistant dialog.

### Changed

- New README screenshots for chat, completions and settings.

### Fixed

- Ghost text no longer repeats text you already typed.

## 0.5.0 - 2026-03-13

### Added

- Completions from several providers: Ollama and OpenAI-compatible profiles,
  with a settings dialog and ghost text improvements.

### Fixed

- The manual completion shortcut is handled reliably.
- Chat scrolling and Markdown rendering improved.
- The release build uses `python -m build`.

## 0.4.0 - 2026-03-12

### Added

- Named OpenAI-compatible provider profiles replace the single endpoint. A
  profile manager in the chat pane creates, duplicates, edits, enables,
  disables and deletes them. Old single-endpoint settings move into a
  profile the first time the dialog is used.
- Chat through OpenAI-compatible servers (model list from `/v1/models`,
  streamed answers), with provider-aware model entries, an optional API key
  and a default chat provider in preferences.
- Console targeting in the chat toolbar: follow the active console or pin
  one. The model can list the open consoles and see which one is targeted.
- Richer variable inspection for list-based arrays, images, pandas objects
  and nested containers, and readable tracebacks for both file and IPython
  `Cell In[...]` frames.
- `Apply...` opens a diff preview where you choose insert or replace and
  then accept or cancel; the change is one undo step. It replaces the old
  `Insert at cursor` and `Replace selection` links.
- `Review` and `Data Analysis` chat modes.
- History browser search, open or saved filter, sort options and chat mode
  details.
- Completions: accept only the next word or next line of a suggestion,
  suggestions informed by related project files, and alternative suggestions
  to cycle through on repeated requests.
- Completion counters in the status tooltip.

### Changed

- Fewer chat-pane buttons: runtime actions are in a `Debug` menu, and one
  `Sessions` button opens history on click and holds the other session
  actions in its menu.
- The status label and model tooltip show each provider's readiness,
  endpoint and errors. A failing profile no longer hides the others, and
  removing the selected profile falls back cleanly.
- Repeated completions are served from a small local cache. Text that
  duplicates what follows the cursor is trimmed, and repetitive suggestions
  are dropped.
- Spyder's completion popup is held back while an AI suggestion is shown.

### Fixed

- Spyder no longer fails to start with an old `chat_temperature = 0.5`
  setting; invalid stored values are reset to the current format.
- Early startup no longer crashes when provider or model settings change
  before the chat pane exists.
