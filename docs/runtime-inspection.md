# Runtime inspection

The chat can look at your IPython console: the latest traceback, the recent output and the variables in memory. It does this only when your question needs it. This page explains what it can read, how it chooses a console, and what to do when it does not work. The [README](../README.md#debugging-with-your-console) has the short version.

## How it works

Your console is not attached to ordinary messages. A question about your code costs no extra context, and the model never sees stale variable values by accident.

Instead, the model is told that it can ask for console data. When your question is about the current error, the console output or a variable, it first replies with a request for that data. The plugin reads the console, gives the result back to the model, and the model goes on with its answer in the same turn. You see only your message and the final answer. The requests and their results are not shown, saved or exported.

A turn may use up to 4 tool calls in total, console and project tools together. After that, the model is told to answer with what it has.

## What the model can read

| Tool | What it returns | Limits |
|---|---|---|
| `runtime.status` | Whether the console is ready, busy or starting, its working directory and when it was last refreshed | |
| `runtime.list_shells` | The open consoles, which one is active and which one is pinned | 12 consoles |
| `runtime.get_latest_error` | The latest traceback or error, with its exception type and frames | 2,500 characters |
| `runtime.get_console_tail` | The recent console output | 60 lines, 3,000 characters |
| `runtime.list_variables` | The variables in the namespace, with a summary of each | 12 by default, 20 at most |
| `runtime.inspect_variable` | A closer summary of one named variable | |
| `runtime.inspect_variables` | The same for several named variables | 5 names |

A variable summary comes from the same data as Spyder's Variable Explorer: the type, the size or shape, and a short preview of at most 160 characters. Small numeric arrays are also read in full to report their data type, a preview and their value range, within 64 KB and 3 seconds per request. DataFrames, images, containers and larger arrays keep the Variable Explorer summary.

## What it cannot do

- The chat model cannot run code, change variables or run shell commands in your console. Every tool above only reads.
- It does not see your console unless it asks.

Coding agents connected to Spyder's MCP server are different: the MCP tool `execute_console_code` runs code in a console. It refuses when the console is busy, waiting in the debugger or still starting, and accepts at most 12,000 characters. See [Using Spyder from Claude Code, Codex or OpenCode](../README.md#using-spyder-from-claude-code-codex-or-opencode).

## Choosing the console

With one console open, the chat reads that one. When you open more, a selector appears in the context row of the chat pane:

- **Follow Active Console** reads whichever console tab is active in Spyder.
- Picking a console pins the chat to it, whatever tab is active.

The **Debug** menu and the model's own requests both follow this choice. The model can also ask for a specific console after listing them with `runtime.list_shells`. The tooltip of the console state shows both the console being read and the active console when they differ.

## When the console is busy

Reading variables means asking the kernel, and each call gives up after 2 seconds. If the kernel is busy running your code or still starting, the plugin does not ask it; it uses the state it saw last and tells the model so. If a live call fails, it falls back to that saved state in the same way.

## Getting good answers

- Ask about the live state directly: "why is `df` empty?", "explain the last error", "what is the shape of `X`?". The **Debug** menu sends such requests for you.
- The model has to follow the request format to read the console. Models that follow instructions well do this reliably; in testing, Qwen models did. If a model answers from guesswork, or returns `Empty response`, try another model.
- If the answer ignores your variables, check the console state in the context row. `Kernel: none` means no console is open; `Kernel: error` means the plugin could not read it.

## Checking what happened

The plugin writes `spyder-ai-assistant.log` in Spyder's configuration folder (on Linux, `~/.config/spyder-py3/`). Each console request appears there with the tool name, the console read, and whether the result came live from the kernel or from the last saved state. If the log shows no request at all for a question about live state, the model did not ask for one: that is a model problem, not a console problem.
