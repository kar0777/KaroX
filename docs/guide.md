# KaroX 6 user guide

[По-русски](guide.ru.md)

KaroX is a coding agent for the terminal. It reads, searches and edits files and runs shell
commands in your project until the task is done and checked. One agent core serves three
front ends: an interactive chat, a headless runner for scripts and CI, and an MCP server for
other AI clients.

## Install

One line installs the newest release; nothing has to be installed first (the script gets
uv, and uv gets a Python 3.12+ when there is none):

```powershell
irm https://raw.githubusercontent.com/kar0777/KaroX/main/install.ps1 | iex      # Windows
```

```bash
curl -LsSf https://raw.githubusercontent.com/kar0777/KaroX/main/install.sh | sh  # macOS, Linux
```

The same line updates. `KAROX_VERSION=v6.0.0b2` before it installs that release instead.
By hand, with uv: `uv tool install "karox6 @ <the wheel URL of a release>"`.

### Uninstall

`karox uninstall` removes the program and its data folder (`~/.karox6`: settings, saved
keys, sessions, logs). It lists what it will remove, stops a running KaroX or `/bridge`, and
asks once; `--keep-data` keeps the folder, `--yes` does not ask. Without a working KaroX, the
same script runs from the repository:
`irm https://raw.githubusercontent.com/kar0777/KaroX/main/uninstall.ps1 | iex` (Windows) or
`curl -LsSf https://raw.githubusercontent.com/kar0777/KaroX/main/uninstall.sh | sh`. It also
removes older venv installs (`~/karox6-venv` and the launchers in `~/.local/bin`).

### Staying up to date

`karox update` installs the newest build of the `karox6/main` branch into the environment
KaroX runs from: it clones the branch into a temporary folder, says what changes
(`6.0.0.dev34 -> 6.0.0.dev40` and the commit titles in between), builds the wheel, checks
that it starts, and only then replaces the installed one. If anything fails, the installed
KaroX stays as it was. `karox update --check` only looks; `--force` reinstalls.
`/update` in the chat does the same (restart KaroX afterwards). On Windows the running
launcher is renamed out of the way, so the update works from inside the chat too.

The chat looks for a newer version at most once a day, in the background, and says so in
one line (`version X is available: /update`); it never installs anything by itself.
`update_check = false` in `config.toml` (or `KAROX_UPDATE_CHECK=0`) turns that off;
`update_repo` / `update_branch` point it elsewhere.

Without a working KaroX, `scripts/install_latest.ps1` (Windows) or `scripts/install_latest.sh`
creates the venv if needed and installs or updates KaroX in it; run again, it says
"up to date". `-Venv` / `--venv` chooses the folder (default `~/karox6-venv`).

## Connect a model

KaroX talks to any OpenAI-compatible endpoint (`openai-chat`, the default), the OpenAI
Responses API (`openai-responses`), Anthropic (`anthropic`) and Gemini (`gemini`). The API
key is read from an environment variable whose *name* you give; keys are never accepted as
command-line arguments, and KaroX removes the variable from its own environment after
reading it, so commands the agent runs cannot print it.

```bash
export DEEPSEEK_API_KEY=...        # once, in your shell profile or a secret store
karox chat -m deepseek-chat --base-url https://api.deepseek.com/v1 --api-key-env DEEPSEEK_API_KEY
```

Put the defaults in `~/.karox6/config.toml` (or `$KAROX_HOME/config.toml`) so the command
line stays short. Command-line flags beat `KAROX_MODEL` / `KAROX_PROVIDER` /
`KAROX_BASE_URL`, which beat the file; `--profile NAME` overlays a `[profiles.NAME]` table:

```toml
model = "deepseek-chat"
base_url = "https://api.deepseek.com/v1"
api_key_env = "DEEPSEEK_API_KEY"   # the variable's name, never the key itself

[profiles.local]
model = "qwen3-coder"
base_url = "http://127.0.0.1:11434/v1"
api_key_env = ""
efforts = ["low", "medium", "high"]   # the levels this profile's model accepts

# Or name the model (exact name or a * pattern); this still applies after /model switches:
[models."qwen3-coder*"]
efforts = ["low", "medium", "high"]
```

In the chat, `/setup` does the same without editing files: pick a provider, paste its key
(hidden, saved encrypted for your user, one file per provider) and pick the model from the
list the provider gives for that key. Every provider set up this way is kept as a
`[profiles.NAME]` table and becomes the default; `/provider` lists the saved ones and
`/provider NAME` switches back without typing the URL or key again. `/model` (and `/provider`, `/setup`) open a
picker: arrows move, typing filters, Enter chooses, Esc cancels; `/model NAME|NUMBER` switches
directly and `/models [TEXT]` prints the current provider's models.

Other useful settings: `reasoning_effort`, `efforts`, `temperature`, `context_window`,
`max_output_tokens`, prices (`price_input`, `price_output`, `price_cached`, USD per 1M
tokens; they enable cost display and `--max-cost`). `efforts` is the list of reasoning
levels the model accepts. `/effort` without an argument shows the current value. When you set none, KaroX asks
models that hardly think on their own (GLM 5.3, Claude 4.5-4.8, GPT-5.1-5.4) for a level
itself; `off` leaves it to the provider. Also, for a
model KaroX knows it also shows the native levels, the default and whether thinking can
be turned off. Users type one universal scale, `none`, `minimal`, `low`, `medium`,
`high`, `xhigh` or `max`: `/effort LEVEL` and `karox run --effort LEVEL` map it to the
nearest native level and say when they do. `none` turns thinking off where the model
supports that (DeepSeek uses its `thinking` toggle rather than a `none` effort string);
where it does not, `none` clamps to the lowest level. `off` always means the provider
default. Where KaroX does not know the levels it keeps accepting values as typed and
`/effort` says so; the configured list wins over the built-ins.

`context_window` is what the model accepts; `context_limit` (default 400000) is your
working budget. History is compacted near the smaller of the two, so a 1M-token model
still works in 400k unless you raise the limit.

### A model on this computer

```bash
karox local                        # finds the server and the model, opens the chat
karox local qwen3.5:9b             # this model (Ollama downloads it when it is missing)
karox local run "fix the failing test"
```

No key, no account, nothing leaves the computer. KaroX looks for Ollama, LM Studio (port
1234), llama.cpp (8080) and vLLM (8000). When Ollama runs but has no model, KaroX offers one
that fits: `qwen3.5:4b` (3.3 GB) for small computers, `qwen3.5:9b` (6.6 GB) from 8 GB of
graphics memory or 16 GB of main memory, `qwen4:35b-a3b` (37 GB) for large ones. The first
start of `karox` lists what it finds at the top as well.

**The window.** On most computers Ollama gives a model 4,096 tokens and silently cuts off
the beginning of a longer conversation: the agent forgets its task after a few steps.
KaroX asks for 32,768, for 16,384 when only then the whole model fits on the graphics card,
and for less when the memory holds no more. A larger `num_ctx` of your own model is kept, and
`--context-window 65536` asks for more. Nothing has to be set up in Ollama.

**No waiting while you type.** A model on this computer is loaded when the chat opens and reads
KaroX's instructions, and later the conversation so far, while you type. MCP servers start at
once then as well, not with the first message.

LM Studio is asked for the same window when the model is not loaded yet; on its own it gave
qwen3.5:4b 8,192. A model you have loaded yourself keeps your *Context Length*.

llama.cpp and vLLM set the window when they start (`-c 32768`, `--max-model-len 32768`).
KaroX reads it, and says so when it is too small to work in.

A model of 4 to 9 billion parameters does small, clear tasks: one bug, one function, one
file. Name the file and the test, and check the result.

### What KaroX knows about the model

`/status` and `/model` show whether the model takes pictures and how large its window is.
The answer comes from `models.json` in the KaroX home (yours first), then from what a
session learned, then from what the provider's model list said (read by `/model` and the
setup: Mistral, OpenRouter, Gemini and others give the window and image input; the picker
shows it as `1M · pictures`), then from the open model catalog
[models.dev](https://models.dev) (downloaded at most once a day in the background and kept
as `model-catalog.json`; this server's entry for the model, else "takes pictures" when
nearly all providers serving the name say so), then from built-in facts (Claude, GPT-4o and
later, Gemini, `-VL` models and DeepSeek V4.1 Flash see; gpt-oss and DeepSeek V3/R1 do
not). `model_catalog = false` in `config.toml` (or `KAROX_MODEL_CATALOG=0`) turns the
download off:

```json
{"models": {"zai-org/GLM-5.3-Flash": {"vision": false, "context_window": 200000},
            "my-local-*": {"vision": true}}}
```

A model that takes no pictures gets a short note in their place. When a provider refuses
pictures, KaroX writes `{"vision": false}` for that model and that server under
`"learned_by_server"` (another route serving the name may take them) and sends the
request again without them. Pictures from tools (a screenshot, an MCP browser, `read` of a
`.png`) go to every model not known to refuse them; a refusal is learned the same way.

## Chat

`karox chat` (or plain `karox` in a terminal) opens a full-screen chat: the conversation
scrolls above; below it a line says what the running turn does and for how long (`esc`
stops it); the input box shows the keys that matter right now in its lower edge; the
status bar shows the model, the project and branch, the context fill, the cost (when
prices are set), the last turn's time and the approval mode. The answer streams in as
formatted text (headings, lists, `code`, code blocks with colours, aligned tables), each
tool call is one line (an edit also shows the lines it changed, a command how many lines
it printed) and **Ctrl+O** unfolds or folds the full output of every call. A destructive
command asks before it runs (`y` / `N` / `a` = allow for the rest of the session).
`--inline` keeps the chat in the terminal's normal scrollback instead.

Colours follow the terminal: true colour in Windows Terminal, VS Code, iTerm2, kitty and
WezTerm, 256 or 16 colours elsewhere, none with `NO_COLOR` or `--no-color`. `theme` in
`config.toml` (or `--theme`, `KAROX_THEME`) picks `dark` or `light` (tuned, with tinted
diff lines), `mid` (readable on any background; the default when the terminal does not say
which it has) or `ansi` (the terminal's own 16 colours). In the classic Windows console
window the symbols are limited to what its fonts draw.

| Command | Does |
|---|---|
| `/diff` | workspace changes: `git diff` plus untracked files |
| `/undo`, `/redo` | take the last turn back (its messages and the files it changed), or put it back |
| `/fork` | continue in a copy of this conversation; the original stays as it is |
| `/init [FOCUS]` | have the model write `AGENTS.md` for this project |
| `/paste` (Alt+V) | attach the picture in the clipboard to the next message |
| `/mcp [SERVER]` | MCP servers: state, tools, how to add one |
| `/status`, `/cost` | session, model, tokens, context fill and cost |
| `/compact [KEEP]` | shrink the conversation to free context; KEEP says what it must hold on to |
| `/new`, `/clear` | start a fresh session; clear the screen |
| `/sessions`, `/resume [ID\|last]` | list and continue saved sessions |
| `/model [NAME\|NUMBER]`, `/models [TEXT]` | the model and the provider's list; switch |
| `/provider [NAME]`, `/setup`, `/key` | saved providers, set up a provider, the API key |
| `/approve ask\|allow\|deny` | how destructive commands are handled |
| `/reasoning` | show or hide the model's reasoning |
| `/export [FILE]` | save the conversation as Markdown (default `karox-<session>.md` in the project) |
| `/effort [LEVEL]` | how hard the model reasons: a level `/effort` lists, or off (from its next request) |
| `/fint [NAME\|MODEL\|off]` | a second, stronger model reads each finished change (see "fint") |
| `/update [check\|force]` | install the newest KaroX (see "Staying up to date") |
| `/help`, `/quit` | help; leave (Ctrl+D works too) |

Esc or Ctrl+C stops the running turn and keeps the session. Enter sends; Alt+Enter, Ctrl+J
or a trailing `\` start a new line. `@path` attaches a file, `@shot.png` (or a dragged
picture's path) attaches a picture. Tab completes commands and paths, Ctrl+R searches the
input history, PgUp/PgDn and the mouse wheel scroll. A message sent while the agent works
waits its turn. Commands that only show or set something (`/effort`, `/status`, `/cost`, `/diff`,
`/approve`, `/reasoning`, `/skills`, `/sessions`, `/mcp`, `/copy`, `/help`) answer at once; the
others wait too. The status bar shows the effort in use when there is room for it.

`/undo` records the project around each turn in a private git store under
`<home>/snapshots`; your own repository, index and stash are never touched, ignored files
are not recorded, and a file you changed after the turn is left alone. `--no-undo` switches
the recording off. `karox chat -c` continues the project's last session, `--fork ID|last`
starts a new one from a copy of it.

## Headless runs

```bash
karox run "fix the failing test in tests/test_api.py"
echo "add type hints to utils.py" | karox run -
karox run --json "..." > events.jsonl      # one JSON event per line
karox run --resume last "now update the changelog"
```

Exit codes: `0` completed, `1` error, `2` bad arguments, `3` a limit was hit, `4` the
agent was stopped for repeating itself, `130` cancelled.

With `--json` every line is an event with a `type`: `run_started`, `assistant_message`,
`tool_started`, `tool_finished`, `approval_requested`, `approval_resolved`, `usage`,
`retry`, `notice`, `compacted`, `error`, `run_finished` (`--stream` adds `text_delta` and
`reasoning_delta`). `run_finished` carries the final status and reason.

Limits:

- `--max-steps N`: model calls per turn (no limit by default).
- `--max-seconds`, `--max-cost` (needs prices).

## Safety

KaroX works on its own for ordinary engineering work: reading, editing, tests, builds and
local git commands run without prompts. A small set of destructive shell commands is held back: recursive
deletes of the root, home, the workspace itself or paths outside it, deleting `.git`,
writes to block devices, disk formatting and erasing, `git push --force` and its variants,
and `DROP DATABASE` through database clients. The check looks inside `bash -c`, `$(...)`,
pipes into shells and PowerShell equivalents.

`--approve-dangerous` chooses what happens to those commands: `ask` (default in a terminal),
`deny` (default without a terminal) or `allow`.

Sessions are saved as JSON lines under `~/.karox6/sessions/<id>/session.jsonl`; at the end of
a run the files it changed are also copied to `<session>/submissions` (`--no-snapshot` turns
this off).

## External MCP servers as tools

List servers in `~/.karox6/mcp.json` (or pass `--mcp-config FILE`; `--no-mcp` skips them):

```json
{
  "mcpServers": {
    "docs": {"command": "uvx", "args": ["some-mcp-server"], "env": {"LOG_LEVEL": "warn"}},
    "tracker": {"url": "https://example.com/mcp", "headers": {"X-Team": "core"},
                "bearer_token_env": "TRACKER_TOKEN", "timeout": 120}
  }
}
```

Tokens come from the environment variable named in `bearer_token_env`, never from the file;
`${VAR}` (or `${env:VAR}`) in `env`, `args`, `headers` and `url` is taken from the
environment too (`${VAR:-default}` with a default), so configs written for other MCP clients
work as they are. A remote server that wants you to sign in (OAuth): `/mcp login SERVER` in the
chat opens the browser; the token is kept like your API key and renewed by itself, `/mcp logout
SERVER` removes it. For a server that registers no programs by itself, put
`"oauth": {"clientId": "...", "callbackPort": 8123}` beside its `url`. Pictures a
server returns (a browser screenshot) are saved to a file named in the tool's output.
Their tools appear to the agent as `mcp__<server>__<tool>`. When their definitions are long
together (more than about 4,000 tokens), the agent gets the names only and looks a tool up
when it needs it, so connected servers cost little while they are not used. Tools marked read-only by the
server run in parallel with other reads; large outputs are cut and the rest saved to a file the
agent can read. `timeout` (seconds, default 600) limits each call; a call that runs over it,
or that you interrupt, is cancelled on the server too. A server that fails to start is skipped
with a warning that quotes the end of its stderr. A local server that crashes mid-run is
restarted on its next call (up to 3 times); when a remote server forgets the session (a
restart, an idle expiry), KaroX opens a new one and repeats the call once.

## Skills, slash commands and plugins

A **skill** is a folder with a `SKILL.md` (the Agent Skills format Claude Code, Codex and
OpenCode use): a name, a description of when to use it, and instructions; files beside it
(scripts, templates) may be named in the instructions.

```markdown
---
name: release-notes
description: Write release notes from the git log. Use when asked for a changelog.
---
Write RELEASE_NOTES.md with one bullet per commit since the last tag ...
```

KaroX looks in `.karox/skills`, `.agents/skills` and `.claude/skills` of the project (and its
git root), in installed plugins, then in `~/.karox6/skills`, `~/.agents/skills` and
`~/.claude/skills`; the first skill of a name wins. Only names and descriptions go into the
system prompt (bounded); the model loads a skill's instructions with the `skill` tool when a
task fits its description. In the chat `/skills [TEXT]` lists them and `/NAME [ARGS]` sends a
skill with your message (`$ARGUMENTS` in its text becomes ARGS). `karox skills` lists what
it finds in the current folder; `skills = false` in `config.toml` (or `KAROX_SKILLS=0`)
turns skills off.

**Slash commands** are prompts you keep as files: `.karox/commands/NAME.md` or
`.claude/commands/NAME.md` in the project, `~/.karox6/commands`, `~/.claude/commands`
(`group/name.md` becomes `/group:name`). `/NAME ARGS` sends the file's text; the model
never loads them on its own.

A **plugin** bundles skills, commands and MCP servers in one folder (a Claude Code plugin's
layout works): `skills/`, `commands/`, `.mcp.json` or `mcp.json`, optional
`.claude-plugin/plugin.json`. `${CLAUDE_PLUGIN_ROOT}` (or `${KAROX_PLUGIN_ROOT}`) in a
server's command, arguments, environment or URL is the plugin's folder.

```bash
karox plugin install https://github.com/someone/their-plugin.git   # or a local folder
karox plugin list
karox plugin disable their-plugin        # enable / remove
```

Plugins live in `~/.karox6/plugins`; your own `mcp.json` wins over a plugin's server of the
same name. Installing a plugin runs nothing, but its MCP servers start with every chat:
install plugins only from sources you trust.

## Looking at web pages

When Chrome, Edge, Chromium or Brave is installed, the agent has a `page_screenshot` tool:
it opens an `.html` file of the workspace (with an optional `?query` or `#hash`) or an
http(s) URL in a headless browser on your GPU, lets the page run for `wait_ms` of page
time, and returns the picture with the page's console messages and uncaught errors. One
browser at a time, at below-normal priority, at most 90 seconds and 2 GB (Windows) per
call; everything it started is killed and its throwaway profile deleted afterwards.
`script` runs your JavaScript in the page first (on a copy next to it), for other views.
Commands the agent runs start at below-normal priority on Windows, so they never take the
CPU from your own programs; `KAROX_COMMAND_PRIORITY=normal` keeps the normal priority.
`KAROX_BROWSER=<path>` picks the browser, `KAROX_BROWSER=0` turns the tool off.

## Using the web

With the same browser installed, the agent also has a `browser` tool to use sites the way
you do: open pages, click, type, choose, scroll, switch tabs, answer dialogs, upload
files. It drives your installed Chrome or Edge over the DevTools protocol (no Playwright,
nothing to install) with KaroX's own profile in `~/.karox6/browser/profile`: logins stay
between sessions, and your everyday browser profile is never touched. The browser runs in
the background, dies with KaroX and closes after 15 idle minutes.

A page reaches the model as text, one line per block, with a ref for each thing it can
use: `[e5] textbox "Email"`, `[e9] button "Sign in"`. That costs about 1,500 tokens for a
long page (a screenshot costs more and says less), and after an action the model gets only
the lines that changed. Frames of other sites (cookie banners, embedded forms) are read
in place. Screenshots are taken when the look matters; the model can then click by
position for canvas and unlabeled spots.

Clicks, typed keys and `drag` (press, move, release, between two refs or positions) are real
input, as from a mouse and keyboard: the page moves focus, fires blur and runs its own drag
and drop. Events that a script in the page makes do none of that, so the agent is told to
check the pages it builds this way. `steps` runs a list of actions in one call and stops at
the first that fails.

A page of your workspace is loaded again before the next action when its file, or a script or
style it uses, has changed since. With no page open yet, `browser` takes the one that
`page_screenshot` showed last.

Logins, CAPTCHAs and payments are yours: `action=show` opens the window on your screen
for you to do the step, and the agent goes on after it. A click on a buy, pay, order or
subscribe button (or Enter on one) is asked first like a dangerous command, and so is
running the model's own JavaScript on a site, once per site. Downloads go to your Downloads
folder (`KAROX_DOWNLOADS` changes it).

## Using desktop apps

On Windows the agent also has a `desktop` tool for the apps on your screen: it lists the
windows, reads one as text with a ref per control, and clicks, types, presses keys,
chooses from lists and scrolls there. The text comes from UI Automation, the interface
screen readers use, so a window usually costs a few hundred to 1,500 tokens instead of a
picture; after an action the model gets only what changed. Terminals and documents show
their visible text. A screenshot is there when the look matters, and the model can then
click by position.

It works in the background: clicks go through the controls' own automation (a button is
invoked, a checkbox toggled, a field's text set) or as messages to that one window. Your
mouse pointer and keyboard are never taken and no window is brought to the front, so you
can keep working. Some apps ignore background key combinations such as Ctrl+S; the model
then uses the menu instead.

Reading windows is free; controlling one is asked once per window ("control the window
"Mail"?"), and a click on a buy, pay or order button is asked again. `KAROX_DESKTOP=0`
turns the tool off. It needs no extra install.

Only the newest 8 pictures of a conversation are sent again with each request (older ones
become a line of text; the session keeps them all), and a provider's limit on pictures per
request ("at most 20 images") lowers that number instead of being taken for "this model
sees nothing".

## Hooks

Hooks are your own commands that run at fixed points of the agent loop, in the Claude Code
format. Put them in `~/.karox6/hooks.json` (a plugin brings its own in `hooks/hooks.json`):

```json
{"hooks": {
  "PreToolUse": [{"matcher": "Bash|Write", "hooks": [
    {"type": "command", "command": "python ~/guard.py", "timeout": 30}]}],
  "Stop": [{"hooks": [{"type": "command", "command": "python ~/tests_ran.py"}]}]
}}
```

Events: `PreToolUse`, `PostToolUse`, `UserPromptSubmit`, `Stop`, `SessionStart`. A hook reads
a JSON object on stdin (`tool_name`, `tool_input`, `tool_response`, `prompt`,
`last_assistant_message` and so on) and answers with its exit code: 0 is fine (stdout may be
JSON such as `{"decision": "block", "reason": "..."}` or `additionalContext`; plain stdout of
`UserPromptSubmit` / `SessionStart` goes to the model with your message), 2 blocks (stderr is
the reason: the tool call is not run, the prompt is not sent, or the model is sent back to
work, at most three times per message), anything else is a warning. `matcher` is a regular
expression on the tool name; KaroX names (`bash`, `write`, `mcp__server__tool`) and Claude
Code names (`Bash`, `Write`) both match. Project folders never add hooks (a repository could
run commands on your machine). `{"continue": false, "stopReason": "..."}` ends the run; a
`PreToolUse` hook may rewrite the call with `hookSpecificOutput.updatedInput`; `tool_name` on
stdin is the Claude Code name (`Bash`). A plugin's command gets `CLAUDE_PLUGIN_ROOT` as an
environment variable: write `"${CLAUDE_PLUGIN_ROOT}/check.py"` in quotes. Off with
`hooks = false` or `KAROX_HOOKS=0`.

## KaroX as an MCP server

`karox mcp` serves KaroX over stdio; `karox mcp --http 8765` serves Streamable HTTP on
`127.0.0.1` with a bearer token. Clients get seven tools: `karox_run` (start a task;
idempotent with `request_id`), `karox_status` (long-poll with `wait_seconds`; a short
one-line-per-action `log`), `karox_approve`, `karox_cancel`, `karox_diff`, `karox_files`,
`karox_runs`. Runs start inside `--root` unless `--any-cwd` is given (their commands and file tools can
reach the rest of the computer, as in the terminal).

Example for a client that starts servers itself (Claude Desktop, Cursor and similar):

```json
{"mcpServers": {"karox": {"command": "karox", "args": ["mcp", "--root", "/path/to/project"]}}}
```

Claude Code: `claude mcp add karox -- karox mcp --root /path/to/project`. Codex CLI, in
`~/.codex/config.toml`:

```toml
[mcp_servers.karox]
command = "karox"
args = ["mcp", "--root", "/path/to/project"]
```

The model, provider and key come from your KaroX settings and environment as usual (or add
`--model ...` to the arguments). When the client goes away (it closes the connection, stops
the server with SIGTERM, or kills it outright on Windows), running tasks are cancelled and
their commands stopped; a request the client cancels gets no answer, while its run goes on
until `karox_cancel`.

Using KaroX from ChatGPT, Claude and other web clients (Tailscale tunnel built in): [chatgpt.md](chatgpt.md).

## fint: a strong model checks the cheap one

Experimental, off by default. A cheap model does the work; when it is done, a stronger one reads the change once and names
at most three faults it can show; the cheap one checks each of them and repairs what is really wrong.

```bash
karox --fint strong                        # a saved provider (/setup saves them, /provider lists them)
karox run --fint strong/claude-opus-5-6 "fix the failing test"   # a certain model of it
karox --fint some/bigger-model             # another model of the provider in use
```

In the chat: `/fint`, `/fint NAME`, `/fint off`. To have it always: `fint = "strong"` in `config.toml`
(`--fint off` for one run without it). It works in the chat and in `karox run`, not in `karox mcp`; `karox local` takes
it only from the command line, so that nothing leaves the computer unasked.

- The second model gets one request a turn, without tools: your messages, the changed functions in full, what
  they call, who uses them and where else the words of the change stand (8,000 tokens on average). KaroX
  collects that itself. Nothing is sent after a turn that changed no file. A review ends after
  16,000 tokens of output (Claude 4.5 models: more, by what they may think) or five minutes at the latest.
- That code goes to the second provider. Files that usually hold keys (`.env*`, `credentials.json`, `id_rsa`,
  `*.pem`, `*.key` and the like) are left out, and so are files git does not know that were there before the turn and that
  KaroX did not write. A file that appears while KaroX works counts as part of the change, whoever made it. Values that look like a key or a password are taken out of the rest and of your messages; that is a guess and can miss one.
- KaroX shows what the review found and what it cost. For a price in dollars put `price_input` and
  `price_output` (USD per 1M tokens) into the second provider's `[profiles.NAME]`; without them, and for another
  model than the one in that table, `--max-cost` does not count the reviews.
- It needs git, and the code around a change is collected for Python only; of other files the second model sees
  the diff. When a review fails, or the repair breaks off before it changed
  anything, the turn ends as it would have without `fint`.

**Its use is not proven.** Measured on 86 changes that a cheap model had made on real GitHub issues, 40 of them wrong by the
hidden tests. After the review and one repair 9 of the 40 were right, and 1 of the 46 good ones was broken. Most changes are
good to begin with, so on balance that is about zero to a little better. With Opus 5.6 a review costs about $0.10, several times what
Haiku 5.5 took for the work. The changes came from Haiku 5.5, the reviews from Opus 5.6, the repairs from GLM-5.3-Flash. Use it where a fault is dear, not for every task.

Take another, stronger model for the review. A model that read its own work in eleven live runs named no real fault
in any of the five wrong changes (it did find one in a good change). A review also takes time: 40 seconds to five minutes there.

## Experimental options

All are off by default and stay so until they win an A/B run on the benchmark.

- `--subagents` adds `agent`: the agent hands an investigation to a child session with a
  fresh context (read, search and shell only) and gets back only its report.

## Troubleshooting

- `--model is required`: pass `-m` or set `model` in `config.toml`.
- 429 and provider outages (502/503/529) are retried with backoff; `retry` events show it.
- On Windows `python3` is often only the Microsoft Store placeholder; KaroX tells the agent
  which interpreter really works.
- `karox debug rss` loads the headless stack and prints its resident memory.
