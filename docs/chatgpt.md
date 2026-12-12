# Using KaroX from ChatGPT, Claude and other web clients

`karox mcp --http` serves KaroX as a remote MCP server (Streamable HTTP). ChatGPT, Claude
and any other client that takes a remote MCP URL can use it as a connector: you describe
the task in the chat, the assistant starts a KaroX run on your machine, follows its
progress and shows the diff. To let the chat's own model do the work instead, with no
second model or API key, see [Direct mode](#direct-mode-no-second-model).

## From the KaroX chat (simplest)

In `karox chat` type `/bridge`. Without Tailscale, KaroX first offers to install it (winget
on Windows, Homebrew on macOS; on Linux it prints the two commands) and to sign in. Then it
starts the server with Tailscale Funnel beside the
chat and shows the connector URL and where to paste it. The default is direct mode (the
ChatGPT/Claude model does the work, no API key); `/bridge agent` hands tasks to the chat's
own model (same provider and key). `/bridge` again shows the URL, `/bridge stop` stops
it; leaving the chat stops it too and removes its route.


## What the bridge costs

Measured on Windows 11 with the bridge from `/bridge` (direct mode) running for 31 hours:

- **Memory:** about 40 MB in total: the server ~25 MB and its supervisor ~14 MB (private
  bytes); two launcher stubs add ~1 MB each. The KaroX chat it runs beside uses ~40 MB.
- **CPU:** 203 CPU-seconds in 31 hours, including the requests it served: about 0.2% of
  one core on average, close to zero while idle.
- **Tailscale** itself (the `tailscaled` service and its tray app) runs whether or not the
  bridge does: ~120-150 MB.
- **Tokens in ChatGPT/Claude:** connecting adds the tool list to the assistant's context:
  10 tools, ~8.7k characters (~2.2k tokens), plus ~0.3k tokens of server instructions,
  once per conversation. Every tool call then adds its own output (file reads, command
  output), as with any connector. Agent mode (`/bridge agent`) exposes fewer tools, but its
  tasks spend tokens of the KaroX chat's own model and key.

## 1. Start the server

```bash
karox mcp --http 8765 --root ~/projects --model MODEL [provider flags]
```

The server listens on `127.0.0.1:8765`; its endpoint is
`http://127.0.0.1:8765/mcp/<token>`. The token in the path is the only credential: keep
the URL private. On the first start the server makes up a random token, keeps it in
`~/.karox6/mcp/http-token` (under `--home`; readable by you only) and prints the full URL.
Later starts reuse it, so a connector you added once keeps working after a restart: the
client's session carries on, and runs started before the restart are gone from the
server's memory but their changes are still on disk. `--new-token` makes a new token (the
old URL stops working; do it if the URL leaked). To choose the token yourself, set
`KAROX_MCP_TOKEN`: that token is neither saved nor printed. The server removes the token
and the API key variable from its environment, so the agent's commands cannot read them.
Everything the server sends back (command output, file contents, the diff, the final
answer) is checked for secrets first: private keys, API keys and tokens of common formats,
`Authorization` headers, passwords in URLs and in `password=` / `token:` style settings,
and the values of secret-looking environment variables show as `[secret removed: <kind>]`.
The files keep the real values, direct mode refuses to write such a marker back, and
`--no-redact` turns the masking off. Runs may only work inside `--root` (add `--any-cwd`
to lift that).

Dangerous commands (deletions, force pushes, ...) wait for approval by default: ChatGPT
sees a pending approval in `karox_status` and answers with `karox_approve`. Approve only
what you have read yourself: text in the repository can try to talk the model into
approving. Use `--approve-dangerous deny` to refuse them outright.

## 2. Make it reachable over HTTPS

Hosted assistants connect from the internet, so the local port needs a public HTTPS
address. With [Tailscale](https://tailscale.com/download) (signed in, MagicDNS and HTTPS
certificates on) KaroX sets it up itself:

```bash
karox mcp --http 8765 --root ~/projects --model MODEL --tunnel tailscale
```

It publishes the port with Tailscale Funnel and prints the connector URL,
`https://<machine>.<tailnet>.ts.net/mcp/<token>` (or with `:8443` / `:10000` when another
program already uses 443). The address stays the same across restarts, the certificate is
real, and the route is removed when KaroX stops; routes other programs configured are left
alone. If Tailscale says Funnel is not enabled, it prints the admin-console link that turns
it on. `--tunnel tailnet` uses Tailscale Serve instead: only devices in your tailnet reach
the URL (a client on your phone or laptop, not hosted assistants).

Any other HTTPS tunnel works too:

```bash
ngrok http 8765            # or: cloudflared tunnel --url http://127.0.0.1:8765
```

The connector URL is then `https://<tunnel-host>/mcp/<token>`. Anyone who learns the full
URL can start runs on your machine; stop the server or tunnel when you are done.

## 3. Add the connector

The token in the URL is the secret, so choose no authentication wherever the client asks.

- **ChatGPT**: in Settings > Apps & Connectors enable developer mode, create a connector
  with the URL from step 2, then enable it in a chat.
- **Claude** (claude.ai, desktop and mobile apps): Settings > Connectors > Add custom
  connector, paste the URL.
- **Other clients** (Le Chat, Cursor, VS Code, MCP Inspector, ...): add a remote /
  Streamable HTTP MCP server with that URL, or send `Authorization: Bearer <token>` to
  `https://<host>/mcp` if the client prefers a header.

Then ask, for example: "Use KaroX to fix the failing test in ~/projects/app and show me
the diff".

## 4. Keep it running

Add `--supervise` to keep the connector up unattended: `karox mcp` then runs the server as
a child process and starts it again when it stops unexpectedly, after 1 s, then twice as
long each time up to a minute (a server that ran five minutes starts the count over). Exit
code 2 (bad arguments or configuration) is not retried. Ctrl+C stops both, and the server
removes its Tailscale route as usual. With `--tunnel` the server also checks its route
every 30 s and puts it back if it vanished (Tailscale restarted, `tailscale serve reset`),
unless another program took the port meanwhile. Starting it at login is up to you: on
Windows, a Task Scheduler task with an "At log on" trigger can run the same command. On
Linux, a systemd user unit (`systemctl --user`) can run it as its `ExecStart=`.

## Direct mode: no second model

With `--direct` the assistant in the chat (ChatGPT's own model, Claude, ...) does the
work itself through KaroX's tools: no `--model`, no provider, no API key.

```bash
karox mcp --direct --http 8765 --root ~/projects/app --tunnel tailscale
```

The connector then offers the agent's own tools instead of `karox_*`: `read`, `grep`,
`glob`, `job_output`, `job_list` (marked read-only) and `write`, `edit`, `bash` (`pwsh` on
Windows without Git Bash), `job_kill` (marked destructive, so ChatGPT asks before it uses
them). Relative paths start at `--root`; paths outside it are refused unless `--any-cwd`.
As for KaroX's agent, an existing file must be read before `write` replaces it. A call
returns within 50 s: a longer command goes on as a background job (read it with
`job_output`); jobs live until the server stops, which stops them.

`screenshot` (read-only) lets the model see your screen: the whole desktop, or on Windows
one window by part of its title, even when other windows cover it and without bringing it
to the front (`list_windows: true` lists the windows); it only captures, never clicks or
types. Screenshots are sent as they are: secret masking covers text only, so keep
secrets off the screen while the model looks, or start the server with `--no-screenshot`
to leave the tool out.

`browser` lets the model use websites on your machine with KaroX's own browser profile
(see [Using the web](guide.md#using-the-web)): it reads pages as text with refs, clicks and
types, and opens the window for you (`action=show`) when a login, CAPTCHA or payment
needs a person. A click that may spend money is refused until you confirm it in the chat,
like a destructive command. `--no-browser` leaves the tool out.

`desktop` (Windows) lets the model use the apps on your desktop the same way (see
[Using desktop apps](guide.md#using-desktop-apps)): it reads a window as text with refs and
acts in the background without taking your mouse or keyboard. Controlling a window is
refused until you confirm it in the chat, once per window. `--no-desktop` leaves the tool
out.

Destructive commands (the same rules as for the agent) follow `--approve-dangerous`: `ask`
(default) refuses the call and tells the model to ask you in the chat; once you agree, it
repeats the call with `confirmed: true`. The confirmation runs only that refused call,
once, within 15 minutes. It still relies on the model asking honestly, so use
`deny` to refuse them outright (or `allow` to run them). The URL, token and tunnel work as
above; without `--http` the same tools are served over stdio to local clients.

## Tools (agent mode)

| Tool | What it does |
|---|---|
| `karox_run` | start a task in a directory (or continue a session); idempotent per `request_id` |
| `karox_status` | a short log (one line per action), final answer, usage and pending approvals; the long-poll gathers lines and wakes early only when the run ends or needs approval (`detail: full` gives raw events) |
| `karox_approve` | approve or deny a pending dangerous command |
| `karox_cancel` | stop a run |
| `karox_diff` / `karox_files` | the workspace diff / files the run changed |
| `karox_runs` | runs of this server process |

One reply holds at most 100,000 characters: `karox_status` sends longer event lists in
pages (ask again with `since` = `next`), and a longer diff or final answer is cut with a
note saying how much was left out.
