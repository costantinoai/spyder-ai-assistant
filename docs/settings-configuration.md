# Settings and configuration

This page lists every setting of the plugin: where to find it, its default and its range. The [README](../README.md#settings) has a short overview. How the chat features behave is described in [Chat workflows](chat-workflows.md).

## Contents

- [Where settings are](#where-settings-are)
- [Chat tab](#chat-tab)
- [Completions tab](#completions-tab)
- [Appearance tab](#appearance-tab)
- [Advanced tab](#advanced-tab)
- [Tab settings](#tab-settings)
- [Provider profiles](#provider-profiles)
- [When changes take effect](#when-changes-take-effect)
- [Where settings are stored](#where-settings-are-stored)

## Where settings are

All settings are in the chat pane. The **Settings** button opens a menu with three dialogs:

| Menu item | What it holds |
|---|---|
| **Assistant Settings...** | Settings shared by every tab, in four tabs: Chat, Completions, Appearance and Advanced |
| **Tab settings...** | The chat mode, temperature and max tokens of the current chat tab |
| **Provider Profiles...** | OpenAI-compatible endpoints, each with a name, URL and API key |

The same items are in the pane's options menu. The plugin's page in Spyder's **Preferences** has no settings; it only points to this menu.

In the tables below, "Key" is the option's name in the configuration file. You need it only if you edit that file by hand.

## Chat tab

**Chat model**

| Setting | Key | Default |
|---|---|---|
| Default chat model | `chat_model` | `qwen3-coder-next` |

The list holds the models found on Ollama, on your provider profiles and on local servers. The model you pick in the chat pane is saved here too.

**Chat defaults (all tabs)**

| Setting | Key | Default | Range |
|---|---|---|---|
| Temperature | `chat_temperature` | 0.5 | 0.0 to 2.0 |
| Max tokens | `max_tokens` | 1024 | 64 to 8192 |
| Thinking | `chat_thinking` | `low` | `low`, `medium`, `high`, `default` |

**Thinking** sets how long a thinking model reasons before it answers; `default` leaves it to the model. The reasoning counts toward Max tokens, so raise that too with a high level. It is used with Ollama only, and models that do not think ignore it.

A tab can override the temperature and the max tokens in **Tab settings...**. The configuration file stores the temperature multiplied by 10, so 0.5 is saved as `5`.

**System prompt** (`chat_system_prompt`)

The instruction sent at the start of every chat. The default is: "You are a helpful AI coding assistant working inside the Spyder IDE. Be concise and provide code examples when relevant." The tab's chat mode and the tool instructions are added after it.

**Editor action prompts**

The text sent when you use the editor's right-click actions. `{filename}` is replaced by the file name and `{code}` by the selected code.

| Setting | Key | Used by |
|---|---|---|
| Explain | `prompt_explain` | **AI: Explain** |
| Fix | `prompt_fix` | **AI: Fix** |
| Add docstring | `prompt_docstring` | **AI: Add Docstring** |
| Ask AI | `prompt_ask` | **Ask AI** |

## Completions tab

**Completion model**

| Setting | Key | Default |
|---|---|---|
| Default completion model | `completion_model` | `qwen3-coder-next` |

The list shows only models from the same provider as the default chat model. If that provider has none, it shows every model.

**Completion defaults**

| Setting | Key | Default | Range |
|---|---|---|---|
| Enable AI ghost-text completions | `completions_enabled` | on | |
| Temperature | `completion_temperature` | 0.15 | 0.0 to 2.0 |
| Max tokens | `completion_max_tokens` | 256 | 16 to 4096 |
| Debounce (ms) | `debounce_ms` | 300 | 0 to 5000 |

The debounce is the wait before answering a completion request that Spyder's editor sends by itself. A newer request in that time replaces the older one.

**Ghost text timing**

| Setting | Key | Default | Range |
|---|---|---|---|
| Only suggest when I ask (Ctrl+Shift+Space) | `completion_manual_only` | off | |
| Idle completion delay | `idle_completion_delay_ms` | 1000 ms | 100 to 5000 ms |
| Post-accept delay | `post_accept_completion_delay_ms` | 75 ms | 0 to 1000 ms |

- **Idle completion delay** is how long after you stop typing a suggestion is requested.
- **Post-accept delay** is the pause after you accept a suggestion before the next one is requested.
- **Only suggest when I ask** stops every automatic suggestion. The completion shortcut is then the only way to get one, and the two delays are greyed out.

**Spyder's automatic completion popup** (`native_popup_policy`)

This decides what happens when Spyder would open its own completion list by itself, for example after a `.`. Pressing `Ctrl+Space` always opens Spyder's list, whatever you choose.

| Choice | Key value | What happens |
|---|---|---|
| AI suggestions only (Spyder popup on Ctrl+Space) | `ai_first` (default) | While completions are on and the model is reachable, Spyder's automatic list stays hidden and ghost text is the only automatic suggestion. If the model is offline or completions are off, Spyder's list works as usual. |
| Show Spyder popup, replace it when the AI answers | `ai_replaces` | Spyder's list opens while the model is working and closes when the ghost text arrives. |
| Spyder popup first (AI waits until it closes) | `native_first` | Spyder's list keeps priority. A suggestion that arrives while it is open is dropped. |

**Keyboard shortcuts**

| Setting | Key | Default |
|---|---|---|
| Trigger completion | `completion_shortcut` | `Ctrl+Shift+Space` |
| Accept next word | `completion_accept_word_shortcut` | `Alt+Right` |
| Accept next line | `completion_accept_line_shortcut` | `Alt+Shift+Right` |
| Inline prompt | `inline_prompt_shortcut` | `Ctrl+K` |
| Send selection to chat | `send_selection_shortcut` | `Ctrl+Shift+M` |

Restart Spyder after changing a shortcut. The defaults avoid keys Spyder already uses: `Ctrl+I` inspects the current object, `Ctrl+L` goes to a line and `Ctrl+Shift+L` switches to the history log.

## Appearance tab

**Color theme**

| Setting | Key | Default | Choices |
|---|---|---|---|
| Theme preset | `theme_preset` | `default` | `default`, `solarized`, `nord`, `dracula`, `gruvbox`, `monokai` |
| Color overrides | `theme_color_overrides` | none | |

Every preset has a dark and a light variant; the plugin picks the one that matches Spyder's interface theme. Eight colors have a swatch you can click to change: User bubble, User text, AI bubble, AI text, Code block, Code text, Inline code and Links. **Reset all color overrides** returns to the preset. Ghost text in the editor uses the theme's accent color.

<details>
<summary>Overriding the other colors</summary>

The configuration file stores overrides as JSON that maps a color name to a hex value, for example `{"warning_bg": "#3a2f00"}`. Besides the eight with swatches, these names can be set there: `user_label`, `assistant_label`, `error_bg`, `error_text`, `error_label`, `inline_code_text`, `thinking_bg`, `thinking_text`, `thinking_border`, `scroll_btn_bg`, `scroll_btn_text`, `blockquote_bg`, `blockquote_border`, `blockquote_text`, `table_border`, `table_header_bg`, `hr_color`, `warning_bg`, `warning_text`, `warning_label`, `info_bg`, `info_text`, `info_label`, `lang_label`.

</details>

**Chat font, code blocks and message bubbles**

| Group | Setting | Key | Default | Range |
|---|---|---|---|---|
| Chat font | Font family | `chat_font_family` | `sans-serif` | installed fonts |
| | Font size | `chat_font_size` | 12 pt | 6 to 24 |
| | Line height | `chat_line_height` | 1.5 | 1.0 to 3.0 |
| Code blocks | Code font | `code_font_family` | `Courier New` | installed fonts |
| | Code font size | `code_font_size` | 11 pt | 6 to 24 |
| | Syntax theme (dark) | `pygments_style_dark` | `monokai` | Pygments styles |
| | Syntax theme (light) | `pygments_style_light` | `default` | Pygments styles |
| Message bubbles | Padding | `bubble_padding` | 12 px | 4 to 32 |
| | Border radius | `bubble_border_radius` | 8 px | 0 to 24 |
| | Spacing | `bubble_spacing` | 4 px | 0 to 16 |

## Advanced tab

**Local endpoint**

| Setting | Key | Default |
|---|---|---|
| Ollama host | `ollama_host` | `http://localhost:11434` |

The field warns you when the address is not a usable `http` or `https` URL.

**Providers**

| Setting | Key | Default |
|---|---|---|
| Find model servers running on this computer | `discover_local_servers` | on |
| More server URLs (one per line) | `discovery_extra_urls` | empty |
| Offer Claude Code and Codex in the model list | `cli_agents_enabled` | on |

With discovery on, **Refresh Models** tries `127.0.0.1` on the usual ports of llama.cpp (8080), LM Studio (1234), vLLM (8000), Jan (1337) and text-generation front ends (5000, 5001). Every server whose `/v1/models` answers is listed as "Local server (host:port)". A server that has stopped disappears on the next refresh. The group also has **Refresh Models** and **Provider Profiles...** buttons.

<details>
<summary>How Claude Code and Codex are run</summary>

When `claude` or `codex` is installed, it appears in the chat's model list and answers with your own login and plan. The tab's conversation goes to the program on its standard input, and the answer comes back into the tab.

- Claude Code runs as `claude -p --safe-mode --tools ""`, with no MCP servers and no saved session. Its answer streams in.
- Codex runs as `codex exec` in read-only mode, without approval prompts, your Codex config or a saved session. It runs inside a bubblewrap sandbox where your home folder is hidden, except for Codex's own folder. Without bubblewrap (Linux only), Codex is not offered. Its answer arrives in one piece.

Both read and change your files only through this plugin's tools and reviews, like the local models.

</details>

**Project access**

| Setting | Key | Default |
|---|---|---|
| Let the assistant read project files and git history on request | `project_tools_enabled` | on |
| Let the assistant propose edits to project files | `project_edits_enabled` | on |

The first lets the model list, read and search files of the project and read `git status`, diffs and the log. It only reads, and only inside the project. The same tools are offered to coding agents through the MCP server.

The second lets the model propose edits, which you review change by change (see [Proposed edits](chat-workflows.md#proposed-edits)). It needs the first: the box is greyed out while project access is off. With either off, the model is not told about edits, and a request for one is refused.

**Skills**

| Setting | Key | Default | Range |
|---|---|---|---|
| Offer installed skills in the chat input | `skills_enabled` | on | |
| Extra skill folders (one per line) | `skill_extra_dirs` | empty | |
| Instruction limit (characters) | `skill_max_body_chars` | 20,000 | 1,000 to 200,000 |
| Let a skill's bundled scripts be run, after confirmation | `skill_scripts_enabled` | on | |

An attached skill's instructions are sent with every message; text past the limit is cut, and the model is told so. With scripts on, every run still asks you first and shows the script. With scripts off, the model cannot even ask. The other options are greyed out while skills are off. Where skills are found is listed in the README under [Skills](../README.md#skills).

**Embedded MCP server**

| Setting | Key | Default | Range |
|---|---|---|---|
| Start the local Spyder MCP server automatically | `mcp_enabled` | on | |
| Listen host | `mcp_host` | `127.0.0.1` | |
| Listen port | `mcp_port` | 8769 | 1 to 65535 |

The group shows the endpoint URL (`http://127.0.0.1:8769/mcp` by default) and the server's current status. The host must be a bare host name or IP address, not a URL and without a port; the field warns you otherwise. Saving a new host or port restarts the server, and connected clients have to reconnect.

**Client setup**

Ready-made commands to connect Claude Code and Codex, and a configuration for OpenCode, all pointing at the server above. **Copy Claude**, **Copy Codex** and **Copy OpenCode** copy them to the clipboard. **Launch Claude**, **Launch Codex** and **Launch OpenCode** open the agent in a new terminal, already connected. The launch buttons work only when the server is running with the saved settings.

## Tab settings

**Tab settings...** applies to the current chat tab only.

| Setting | Default |
|---|---|
| Mode | Coding |
| Override temperature | off (uses the Chat tab's temperature) |
| Override max tokens | off (uses the Chat tab's max tokens) |

**Use Global Defaults** clears the overrides. The values are saved with the chat session, not in the configuration file. The chat modes are described in [Chat workflows](chat-workflows.md#chat-modes-and-tab-settings).

## Provider profiles

**Provider Profiles...** manages OpenAI-compatible endpoints, in the cloud or on your own server. **New**, **Duplicate** and **Delete** manage the list. Each profile has:

| Field | Notes |
|---|---|
| Enabled | Only enabled profiles add models to the dropdowns |
| Name | Shown next to the models of this profile |
| Base URL | The endpoint root or its `/v1` URL. The request path is added for you, so the form warns you if the URL already ends in `/models` or a chat path. |
| API Key | The form warns you when a remote endpoint has no key. Servers on your own computer usually need none. |
| Custom Headers | Extra HTTP headers sent with every request to this endpoint, one `Name: value` pair per line (for example `API-Version: 2024-11`). Values must be plain ASCII text. Lines that cannot be sent are ignored, and the form points out the first one. `Authorization`, `Content-Length` and `Transfer-Encoding` cannot be set here because the plugin sets them itself. A value may contain `{APIKEY}`, which is replaced with the profile's API Key at request time — use `x-api-key: {APIKEY}` for endpoints that want the key in their own header, keeping it in the masked field instead of plain text here. The key is then sent only in that header, not as a bearer token as well. |

**Test connection** checks the endpoint you are editing — with its custom headers — and reports how many models it returned, or why it failed. The dialog stays usable while the test runs.

If one profile fails, the others stay usable. The chat's status line then reads, for example, `Ready (1 provider issue)`.

## When changes take effect

| Change | Takes effect |
|---|---|
| Keyboard shortcuts | After restarting Spyder |
| Appearance | At once, in every open chat |
| Ghost text timing and popup choice | At once, in every open editor |
| Models, providers and the Ollama host | At once; the model lists are refreshed |
| MCP server host, port or on/off | At once; the server restarts |
| Everything else | From the next request |

## Where settings are stored

Spyder keeps the plugin's settings in the `[ai_chat]` section of `plugins/ai_chat/spyder.ini`, inside Spyder's configuration folder (on Linux, `~/.config/spyder-py3/`). Edit it only while Spyder is closed.

**API keys and custom headers of provider profiles are stored there in plain text**, inside the `provider_profiles` value. Anyone who can read your configuration folder can read them.

Other files the plugin writes:

| File | Folder | Contents |
|---|---|---|
| `spyder-ai-assistant-chat-sessions.json` | Spyder's configuration folder | Chat sessions when no project is open |
| `.spyproject/ai-assistant/chat-sessions.json` | The open project | Chat sessions of that project |
| `spyder-ai-assistant.log` | Spyder's configuration folder | The plugin's log |

<details>
<summary>Options that have no control in the dialogs</summary>

| Key | Default | What it does |
|---|---|---|
| `chat_provider`, `chat_provider_profile_id` | `ollama`, empty | The provider of the selected chat model; set when you pick a model |
| `provider_profiles` | `[]` | The provider profiles, as JSON; edited in **Provider Profiles...** |
| `skill_script_timeout_s` | 30 | Seconds a skill script may run (1 to 300) |
| `skill_script_max_bytes` | 65,536 | Bytes of a skill script's output kept (1,024 to 1,048,576) |
| `openai_compatible_base_url`, `openai_compatible_api_key` | empty | Single endpoint of older versions; moved into a provider profile when you save the profiles dialog |

</details>
