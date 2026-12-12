# Changelog

## Unreleased

### Fixed

- Settings changed together in one dialog save are applied in the order
  they changed, instead of an arbitrary order.
- When the model asks to inspect variables, it is now told when a live
  value was left out because the shared transfer limit was reached, not
  only when time ran out. An inspect request without a variable name keeps
  the console note.
- Launching Claude Code, Codex or OpenCode with the Spyder MCP server no
  longer leaves a temporary folder behind after the client exits.
- Two skill installs from zip archives at the same time no longer share,
  and clear, one staging folder.
- Saving the chat session no longer fails on a malformed active tab index.

## 0.9.0 - 2026-12-12

### Added

- **Skills.** Type `/` in the chat box for your installed skills and the
  chat commands (`/new`, `/sessions`, `/mode`, `/export`, `/settings`,
  `/regenerate`, `/skills`, `/skill-off`), filter as you type, and pick with
  Enter or Tab. Picking a skill attaches its `SKILL.md` instructions to that
  tab for the rest of the conversation; the footer hint and the `Settings*`
  marker say which one is active, and `/skill-off` detaches it. A skill stays
  with its tab and is not inherited by a new tab or a session reopened from
  history
- skills are read from the folders Claude Code, Codex and OpenCode already
  use -- `.claude/skills/`, `.codex/skills/` and `.opencode/skills/` in the
  open project, the same three under your home directory, installed Claude
  plugin marketplaces, and folders you add yourself -- so one skill folder
  serves every tool instead of being copied per client. Project scope wins a
  name collision, and the Skills dialog says which skill shadowed which
- a skill found on your machine is offered, never enabled. A scan that turns
  up something new shows one notice row in the pane; **Review** opens the
  Skills dialog, where New, Available and Ignored each carry their count.
  Ignoring a skill leaves its files alone, because they belong to the tool
  that installed them
- **Install folder...** and **Install .zip...** in the Skills dialog copy a
  skill into the plugin's own folder, never into another tool's. An archive
  is treated as untrusted input: entries that would write outside the
  destination are refused, symlink entries are refused, and entry-count and
  expanded-size limits apply
- the model can read the files a skill bundles (`references/`, `scripts/`,
  anything beside `SKILL.md`) by relative path, scoped to that skill's own
  folder. Offered only while a skill is attached and only when it ships
  files worth reading, so a session that uses no skills pays nothing for it
- a skill may ship scripts. The model can ask to run one, and you are shown
  the skill's scope, the resolved interpreter and command, the working
  directory, the limits and the script's full text before anything runs,
  with Cancel as the default button. An approval is remembered against the
  script's contents, so an edited script asks again, and approvals are
  stored globally so a repository cannot ship its own. Runs are bounded in
  output and wall-clock time
- **Skills** under Assistant Settings > Advanced: the switch, extra skill
  folders, the instruction limit, and whether bundled scripts may run at all

- **Review a change edit by edit.** `Apply...` splits the proposed change into
  its separate edits and lists them; accept or reject each one, or all at
  once, and only the accepted ones reach the editor, as a single undo step.
  Everything starts accepted, so confirming straight away applies the whole
  change as before. Arrows and Space work in the list; Alt+Up and Alt+Down
  move between changes from anywhere in the dialog
- if the document changed between the review and the confirmation, nothing
  is applied and the transcript says so
- **Local model servers are found.** Refresh Models tries the usual local
  ports of llama.cpp, LM Studio, vLLM, Jan and text-generation front ends,
  plus URLs you add, and lists each server that answers
- **Claude Code and Codex in the chat.** When installed they appear in the
  model list and answer with your own login. Answer-only: Claude Code runs
  with every tool off; Codex in a bubblewrap sandbox that hides the home
  folder, and is not offered without bubblewrap. They are chosen only by
  name: when the stored chat model is gone, a local model is picked, never
  an agent
- **@ file mentions** (issue #4). Type @ in the chat box to pick a project
  file (open files first); its text goes to the model with the message, and
  a notice under the message says what was attached or why not. Ctrl+Shift+M
  in the editor mentions the selected lines (`@file.py:12-30`)
- **Inline prompt** (issue #4). Ctrl+K in the editor, or **AI: Edit with
  Prompt...** in its context menu, opens a box under the code: type what you
  want changed to the selection, the function around the cursor, or the
  line. The answer opens in the Apply review, and the chat is untouched. Esc
  closes the box or cancels a running request without stopping a chat
  answer. The key is a setting (Completions tab)
- **The model proposes edits to your files** (issue #1). Asked for a change,
  the chat model can name a file, the exact text to replace and the new
  text; you review it change by change in the same dialog as `Apply...` and
  accept all, part or none. Accepted changes go into the editor as one undo
  step and are not saved; a new file is created only when accepted. Edits
  reach the open Spyder project, or else the git repository of the current
  file, never `.git`, environments or editor settings. Each proposal and its
  outcome is a notice in the transcript and is restored with the session.
  On by default; **Assistant Settings > Advanced > Project access** turns it
  off, and it needs project access to be on

### Changed

- `Apply...` opens on replacing the function or class of the same name when
  the reply rewrites one that is in your file and nothing is selected. It
  used to open on "Insert at cursor" every time; that is still one choice
  away in the Mode list.
- Chat messages now use rounded widget bubbles with gradients and shadows.
  The default chat font is 12 points; saved font preferences are preserved.
- A reply that contains a code block uses the whole width of the pane, so
  code wraps less in a narrow dock. Replies without code and your own
  messages keep the bubble width.
- Appearance changes update existing messages, reasoning, notices and empty-tab
  guidance. Font family, font size, line height, padding, radius and spacing
  apply to the bubble transcript, including direct appearance updates.
- The empty-tab starter prompts read the same in both transcript views:
  "Explain this file", "Find a bug" and "Write a docstring".
- The default code font is 11 points (was 9), one below the chat font; a
  saved code font size is kept.
- Links and inline code are drawn in a shade of the accent that reads as text
  on the bubble they sit in, the user's bubble included, in every preset.
- A message taller than about one screen is drawn without its drop shadow.
  The shadow's cost grows with the bubble's height, and it made long replies
  slow to stream and to scroll.

### Fixed

- Deleting a saved chat that is not open was refused ("Stop the active
  response") whenever nothing was generating.
- A notice that arrived while a reply was streaming appeared below the
  reply still being written; it now appears above it.
- Clearing a tab kept the highlighted code of the old conversation in
  memory.
- A chat request to an Ollama server that stopped answering hung until Stop;
  the client now gives up after 5 s without a connection and 300 s without a
  piece of the answer.
- A turn that kept requesting tools past the per-turn limit left the prompt
  without an answer in the saved history. The exchange is now closed with
  the error, so a restore shows what happened and Regenerate still retries.
- When a skill script was declined, the model was not told why and could
  ask again; the refusal now reaches it.
- Embedding models (such as `bge-m3`) were offered as chat and completion
  models, and with the default chat model missing the pane picked one. Only
  models Ollama reports as able to generate text are listed now.
- Streaming updates are batched, at most about 30 a second, and preserve
  the reader's scroll position. Following the reply uses the final layout
  height, and the scroll-to-bottom button resumes following.
- A long reply no longer stalls the pane while it streams: the pause between
  redraws follows what the last redraw cost. Measured in a live Spyder, a
  540-line reply fed at model pace took 85 s to show instead of 338 s.
- Error and warning notices are marked on their label and edge in the
  preset's own colours again; in the bubble transcript they looked like
  ordinary messages.
- A bulleted or numbered list is no longer followed by an extra empty line.
- Reasoning tags are displayed separately and code inside reasoning never
  receives Copy or Apply actions. Restyling preserves active streams and
  code-action indices.
- Transcript actions share their URL parsing and support keyboard activation
  with Return, Enter and Space. Explicit content-color overrides are preserved.
- Copy and Apply act on the right code block in conversations with more than
  256 code blocks; from the 257th on they used to reach an earlier block.
- Markdown links (`[text](url)`) are rendered as links, and a web address
  no longer swallows the bracket or full stop that follows it. Web links open
  in the browser; message text cannot create links to anything else.
- Bubbles no longer end with an empty line under their text or under a closing
  code block.
- The language label and unhighlighted code are readable on the code card in
  light presets.

## 0.8.0 - 2026-09-12

### Added

- **Only suggest when I ask**, a new option under Completions. With it on,
  nothing is suggested as you type: no idle suggestion, no follow-up after
  accepting one, and no answer to the editor's own automatic completion
  requests. `Ctrl+Shift+Space` still asks for a suggestion, and is then the
  only thing that does. The two ghost-text delays are greyed out while the
  mode is on, since neither timer runs (GitHub issue #4)
- an empty chat tab now says what the assistant can see and offers three
  starter prompts. Clicking one fills the input instead of sending it, so
  it can be edited first
- the first provider problem is shown in the chat pane itself rather than
  only in the status label's tooltip, which stayed invisible until hovered,
  so a misconfigured endpoint looked like silence
- "Test connection" in Provider Profiles: probe the endpoint you are
  editing and see how many models it returns, or the transport error if it
  cannot be reached. The probe runs on a worker thread, so the dialog stays
  usable while the request is in flight, and every profile keeps its own
  last result
- inline notes in Provider Profiles for a Base URL with no scheme or no
  host, an out of range port, unbalanced IPv6 brackets, a stray query or
  fragment, one that already includes the request path (the client appends
  `/v1` and asks for `/models` itself, so it would be requested twice), and
  a remote endpoint left without an API key. A mistyped endpoint used to
  fail silently: its models were simply missing from the dropdown. The
  Ollama host field is checked by the same rules rather than its own
- a warning before saving an MCP host or port that would restart the
  embedded server and drop any connected clients
- inline notes for two more inputs that used to fail silently: an Ollama
  host written without a scheme, and an MCP listen host written as a URL
  or carrying a port

### Changed

- Assistant Settings is now four tabs grouped by task (Chat, Completions,
  Appearance and Advanced) instead of seven. Completion options were
  spread across three of them, and Temperature and Max tokens appeared in
  two tabs with no stated relationship
- the per-tab settings are called "Tab settings" in the menu, the dialog
  title and the tooltip, which now also explains what the "*" on the
  button means. One concept had three names, and the Settings button
  opened a different dialog on click than its arrow did, so the per-tab
  settings hid behind the arrow (GitHub issue #4)
- a long conversation no longer gets slower with every message. Each new
  message used to re-lay out the whole transcript, so cost grew with
  length; measured over 150 exchanges, the last messages took 101 ms each
  against 6.5 ms for the first, 7.9 s in total. Finished messages are now
  appended to the document instead, which takes 0.18 s for the same 150
  and stays flat as the chat grows
- syntax highlighting is reused instead of recomputed. While a response
  streams, every code block already closed inside it was re-highlighted
  about 30 times a second even though it could no longer change; a
  response with a dozen closed blocks now costs 2.5 ms per render instead
  of 6.2 ms, and its markdown re-render dropped from 3.5 ms to 0.17 ms
- project and git tools (`project.search`, `git.diff`, and the rest) now run
  on a worker thread instead of inside the chat turn's Qt slot, so a
  project-wide search or a slow git command no longer freezes the editor,
  the consoles and the transcript while it runs. Measured over a 1900-file
  project: the worst event-loop stall for one search dropped from about
  700 ms to about 70 ms
- while the model is waiting on a project or git tool, the chat status line
  names the tool that is running instead of showing an unexplained spinner,
  and the turn stays open so `Send` re-enables only once the answer arrives
- the embedded MCP server now starts on the first idle pass of the event
  loop rather than during plugin initialization, keeping its startup
  handshake off Spyder's startup path
- MCP project and git requests no longer move their file and git work onto
  the GUI thread; only the project-root resolution runs there
- inspecting several variables at once now opens one kernel client for the
  batch and stops fetching live values after a 3 second budget, instead of
  one blocking kernel round trip per variable
- `project.search` runs in a separate short lived process under a 3 second
  budget instead of inside the tool worker. A pathological pattern such as
  `(a+)+$` against a long line used to spin a worker thread that nothing
  could interrupt, because a running regular expression does not return to
  Python often enough to be cancelled. Matches found before the deadline
  are kept and the result is marked truncated
- project listing and search are bounded by a traversal budget (20,000
  directory entries, 3 seconds, 100 levels deep) and no longer follow
  directory symlinks, so a deep or self referencing tree cannot walk on
  indefinitely
- git tools run with their output capped and their environment pinned: no
  pager, no external diff or textconv driver, no terminal credential
  prompt, and the whole process group is killed at the timeout so a
  command whose child still holds the output cannot outlive it.
  `git status` and `git log` now report truncation the way `git diff` did
- the pool that runs project and git tools is two worker threads with a
  queue of eight. Shutting down drops queued work and pending callbacks at
  once instead of waiting for a blocking search or git command to return
- MCP tool calls run on worker threads, four at a time, rather than on the
  transport event loop, so one slow project or git tool no longer stalls
  every other request on the connection
- the embedded MCP server reports a startup that never completes. Starting
  it no longer waits for the handshake, and a startup still unfinished
  after 5 seconds stops the server and records why, instead of leaving it
  silently not listening
- saving Assistant Settings applies the whole burst once. Each changed key
  used to fire its own reaction, so one save could rebuild the provider
  settings several times and restart the MCP server once per changed MCP
  key, dropping connected clients more than once
- inspecting a variable transfers a value only when the namespace metadata
  proves it small: numeric arrays up to 64 KB, under one shared byte and
  time budget. Containers, frames, images and object arrays keep the
  kernel's own summary, so an inspection cannot pull an arbitrarily large
  object across the comm

### Fixed

- the Copy and Apply actions under a code block are no longer mouse-only.
  The chat menu gained "Copy last code block" and "Apply last code
  block...", and placing the text cursor on either link in the transcript
  and pressing Return, Enter or Space now activates it
- the chat pane now has an explicit tab order (model, console, transcript,
  input, then the action row) instead of following the order its widgets
  happened to be built in
- focus returns to the input after sending, rather than staying on the Send
  button
- the colour swatches in Appearance were labelled "User message background"
  and "User message text", which wrapped in their narrow columns so both
  showed "User message" and looked like the same swatch. All eight labels
  now fit on one line
- the kernel indicator says "Kernel: none" when no console has been opened,
  instead of "unavailable", which read like a fault before anything had
  started
- a long file path in the context label is shortened with an ellipsis in the
  middle and keeps the full path in its tooltip; in a narrow dock it was
  simply cut off
- dimmed reasoning text, error text and one message label were hard to read
  in several colour presets. Measuring every preset in both interface modes
  found six colour pairs below a 3:1 contrast ratio, the worst being nord's
  reasoning text at 1.69:1 against its own background. Those six were
  re-derived by keeping each palette's hue and saturation and adjusting only
  lightness, so the themes still look like themselves; ordinary message text
  was never affected and stays above 8:1
- the chat history browser drew the storage path in a fixed grey that
  ignored the interface theme and was close to unreadable on a dark one
- a provider failure now says what to do about it instead of showing an
  exception. An unreachable local Ollama says to start it with
  `ollama serve`, a missing model gives the `ollama pull` command for that
  model, and a rejected API key, a rate limit and a server error each get
  their own message. Two paths used to put raw exception text in front of
  the user: the chat transcript's last-resort fallback, and the provider
  diagnostics behind the status label, which rendered the exception
  directly. Failures are also classified by exception type and HTTP status
  rather than by searching the message for words like "refused", which
  only ever matched one library's wording
- the status label no longer reads "1 provider issue" for one issue and
  "2 provider issue" for two
- restored the MCP editor tools: `preview_file_edit` and `apply_file_edit`
  raised `NameError` because the shared plugin lookup was not imported when
  it was centralised
- the message shown when project file access is switched off pointed at the
  old Behavior tab instead of Advanced
- the embedded MCP server no longer logs a reconfiguration line for
  configuration changes that leave it unchanged
- ghost text managers are released when a file closes. Every closed editor
  used to keep its manager, two timers, three shortcuts and three event
  filters alive for the rest of the session, and because CPython reuses
  id() values a later editor could inherit a stale manager and show
  another file's ghost text
- the Advanced settings page no longer draws the OpenCode buttons over the
  JSON box or cuts a line from the MCP status note. It needed 950px and
  was given 883; every page now sits in a scroll area, and the dialog
  opens at 820x900 and can shrink on small screens
- a setting stored outside its range is corrected consistently now that
  the bounds have one owner. A stored chat font size of 999 shows as 24, a
  bubble spacing of -5 shows as 0, and an idle delay of 1 shows as 100;
  they used to be written twice and could disagree
- three unguarded plugin lookups would raise on Spyder builds whose
  `get_plugin` does not take an `error` keyword
- a reply from a stopped or superseded request no longer lands in the
  chat. Every request carries an id, and tokens, answers and errors that
  arrive after Stop, or after the next message was sent, are dropped
  instead of being appended to the new turn or re-enabling Send. A request
  stopped while still queued never reaches the provider at all
- a failure while listing models no longer interrupts a running answer. It
  updates the status label instead of ending the turn and writing the
  error into the transcript
- one misconfigured provider profile no longer hides every working
  provider's models. The HTTP client is built when it is first used rather
  than when the profile is loaded, so a Base URL such as
  `http://localhost:notaport` reports an invalid endpoint for that profile
  while the others still list their models
- a suggestion computed for the previous model or endpoint can no longer
  appear after switching. Completion requests and model warm-ups are
  tagged with the backend they started on, and results from a superseded
  backend are discarded; a warm-up for the old endpoint used to be able to
  mark the new one as loaded
- **Only suggest when I ask** is honoured on the editor's own completion
  path, which reaches ghost text without passing through the ghost
  manager's timers
- an empty or whitespace-only response no longer leaves an empty message
  bubble in the transcript
- a long streaming answer no longer evicts syntax highlighting that was
  already computed. The cache was cleared whole when it filled, and every
  partial code block during streaming took a slot; it now drops the oldest
  entry and does not store blocks that are still streaming
- a tool result belonging to an abandoned turn can no longer resume a new
  turn in the same tab: the callback is bound to the turn that asked for
  it, not to the tab
- the two ghost-text delays are clamped to the same bounds as the settings
  that write them. The manager applied its own floor of 250 ms, so a
  stored value could behave differently from the one shown in Settings
- the project file tools refuse a file that grew past the size limit after
  it was measured, and search stops at a total byte budget instead of
  trusting each file's reported size
- a fresh variable namespace is kept when the follow-up properties query
  times out, with a note, instead of falling back to the whole cached
  namespace
- array variables are reported with their real type, shape and dtype.
  Spyder reports them as `NDArray` with a `numpy_type` of "Array" and a
  JSON list shape, which the summary did not decode, and the comm's
  conversion to plain lists dropped the original dtype, so `float32` read
  back as `float64`
- the Assistant Settings, tab settings and Provider Profiles dialogs are
  released when they close instead of staying alive for the rest of the
  session

## 0.7.2 - 2026-09-12

### Fixed

- removed the large empty gap between a paragraph and a following code
  block in chat answers; lists, tables, blockquotes, headings and rules
  no longer keep blank lines above them either

### Documentation

- rewrote the README around a short quick start and feature tour, with
  reference material in collapsible sections and descriptions that match the
  current menus, settings tabs and MCP tool list
- regenerated the README screenshots from a live Spyder with a new
  `run_readme_screenshots` harness; images now use absolute URLs so they also
  render on PyPI
- updated the package description to mention OpenAI-compatible providers and
  the MCP server

## 0.7.1 - 2026-09-10

### Fixed

- restored editor context-menu integration on Spyder 6.1.4 and newer while
  retaining compatibility with the per-editor menus in older Spyder releases
- prevented FastMCP from installing a global Rich stderr logger that Spyder
  reported as an internal error, and coalesced redundant MCP startup events
- preserved provider profiles and credentials when saving the parent
  Assistant Settings dialog

## 0.7.0 - 2026-09-06

### Inline completions

- ghost text now owns the editor by default: while the AI model is available,
  Spyder's automatic completion popup (pylsp) stays hidden and ghost text is
  the only automatic suggestion; `Ctrl+Space` still opens the native popup.
  New `native_popup_policy` setting (Settings > Behavior) with
  `ai_first` (default), `ai_replaces`, and `native_first`
- when the configured completion model is not installed, completions fall
  back to the chat model at runtime; the status bar shows the model in use
  and explains the fallback in its tooltip
- the completion model is warmed up at startup and kept resident
  (`keep_alive`), so the first suggestion no longer waits for a cold load
- fixed ghost text being paused by the native popup taking focus, stale
  anchors while a ghost was visible, lost targets on dismissal, and duplicate
  manual requests from the two shortcut filters
- manual AI requests sync the document without the visible ghost text
- live validation against a real language server (`run_completion_lsp_validation`)

### Chat

- streaming renders into a document frame with coalesced 33 ms updates
  (no per-token re-layout, no horizontal scrollbar from `adjustSize()`)
- code blocks pick the Pygments style from the code-card luminance so light
  themes stay readable
- **Apply** gained a "replace the existing function/class of the same name"
  mode (AST-based, decorators included) next to insert / replace selection,
  with a unified-diff preview that handles newline-only changes
- the chat mode (Coding, Debugging, Review, Data Analysis, Explanation,
  Documentation) moved from the toolbar into the per-tab Chat Settings dialog;
  the `Settings` button reads `Settings*` while a tab deviates from defaults
- responsive action row with icons; new tabs are titled "Chat 1", "Chat 2", ...
  and session timestamps are refreshed on activity
- model selection shares one labelling/priority helper between the toolbar
  and the settings dialog; the provider prefix only appears with several
  providers

### Project files and git

- the model can, on request, list/read/search project files and read
  `git status` / `git diff` / `git log`, bounded to the project root with
  size caps (`project_tools_enabled` in Settings > Behavior)
- a **Review Changes** action in the Debug menu asks the model to review the
  uncommitted changes
- the same tools are exposed over the embedded MCP server (17 tools total);
  `uvicorn` runs with `log_config=None` so Spyder's logging setup cannot
  break it

### Reliability

- provider clients are closed on settings changes and shutdown
- plugin logging is initialised in real sessions
  (`~/.config/spyder-py3/spyder-ai-assistant.log`)
- unit tests and live harnesses never touch the real Spyder config
  (`SPYDER_PYTEST`, audit hook); harnesses run on a private Xvfb display

## 0.6.0 - 2026-03-13

- appearance, behavior, and theme settings in the assistant dialog
- refreshed README screenshots for chat, completions, and settings
- prefix-replay stripping for ghost text completions

## 0.5.0 - 2026-03-13

- multi-provider completion backend (Ollama and OpenAI-compatible profiles)
  with a settings dialog and ghost text enhancements
- robust manual completion shortcut handling
- smart scroll and markdown rendering improvements in the chat display
- CI build fixed to use `python -m build`

## 0.4.0 - 2026-03-12

### Integration fixes

- fixed Spyder startup against legacy `chat_temperature = 0.5` configs by
  resetting invalid stored values to the current integer-backed preference
  format automatically
- guarded provider/model sync callbacks during early startup so config-change
  notifications do not touch the dock widget before it exists

### Phase 13: UX polish and discovery

- reduced chat-pane control clutter again by replacing separate `History` and
  `More` buttons with one `Sessions` button that opens history on click and
  exposes lower-frequency actions from its menu
- expanded the built-in prompt-mode library with `Review` and `Data Analysis`
  presets aimed at real code-review and scientific/debugging workflows
- upgraded the history browser with prompt-mode metadata, free-text search,
  open-vs-saved filtering, and multiple sort modes
- added tracked unit coverage for prompt/library and history filtering plus a
  live Spyder validation harness for searchable session discovery

### Phase 12: Provider ergonomics

- replaced the single OpenAI-compatible endpoint flow with named compatible
  provider profiles managed from the chat pane
- added a profile manager dialog for create, duplicate, edit, enable/disable,
  and delete actions without leaving the main chat workflow
- expanded provider diagnostics so the status label and model tooltip report
  per-profile readiness, endpoint identity, and failure details
- preserved working providers when one profile fails, including clean fallback
  when a selected profile is removed
- migrated legacy single-endpoint settings into the profile store the first
  time the new dialog is used
- added tracked unit coverage and a live Spyder validation harness for
  multi-profile selection, auth-header routing, diagnostics, and stale-profile
  fallback behavior

### Phase 10: Deeper terminal and kernel integration

- added explicit multi-console runtime targeting in the chat toolbar with
  `Follow Active Console` and pinned-shell inspection
- added `runtime.list_shells` to the runtime bridge so chat can reason about
  available consoles and their active/target/error state
- expanded runtime inspection summaries for list-backed arrays, images,
  pandas objects, and bounded nested containers
- normalized traceback summaries for both file-backed Python frames and
  IPython `Cell In[...]` frames
- tightened runtime request metadata so results carry shell, active-shell, and
  target-shell identity consistently
- added a tracked live Spyder validation harness for multi-console runtime
  targeting, richer variable inspection, and frame-aware traceback inspection

### Phase 11: Edit UX and diff/apply refinement

- reduced the visible chat control clutter by collapsing runtime quick actions
  into a compact `Debug` menu and moving lower-frequency session actions into
  `More`
- replaced code-block `Insert at cursor` / `Replace selection` links with a
  safer `Apply...` preview dialog
- added unified-diff previews, explicit accept/cancel, and mode selection for
  insert-vs-replace before mutating the editor
- grouped previewed editor mutations into single-step undo operations
- added a tracked live Spyder validation harness for cancel/apply/undo coverage
  on both insert and replace workflows

### Phase 7: Completion polish

- added partial ghost acceptance for the next word-like segment and next line
- added a small local LRU completion cache for repeated prompt states
- trimmed completion suffix overlap before display to avoid duplicated trailing text
- filtered obviously repetitive low-value completions before they reach the editor
- added local completion lifecycle counters and exposed them through the status tooltip
- blocked Spyder's native completion popup when an AI ghost suggestion is already active
- expanded tracked live completion validation to cover cache, overlap, repetition,
  partial accept, popup suppression, and recovery behavior

### Phase 8: Multi-provider chat foundation

- added a provider-aware chat backend registry for the dockable chat pane
- added an OpenAI-compatible chat transport with `/v1/models` discovery and
  streaming `/v1/chat/completions` support
- updated the chat model selector to show provider-aware entries and tooltips
- added provider settings to the preferences page, including an optional
  compatible API key and default chat-provider selection
- expanded live Spyder validation with a fake OpenAI-compatible endpoint and
  same-session switching back to a real Ollama model

### Phase 9: Advanced completion intelligence

- added relevant neighbor-file snippet selection for completion prompts
- added alternative-candidate generation and local cycling for repeated
  requests on the same visible completion target
- added deterministic candidate scoring to keep remembered alternatives ordered
- expanded completion validation and unit coverage for neighbor context,
  alternative generation, and local cycling behavior
