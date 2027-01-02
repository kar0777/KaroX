<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/karox-logo-white.png">
    <img src="docs/assets/karox-logo-black.png" alt="KaroX" width="460">
  </picture>
</p>

<p align="center">
  <strong>A small, fast coding agent for your terminal.<br>And the bridge that lets ChatGPT and Claude work on your own computer.</strong>
</p>

<p align="center">
  <a href="CHANGELOG.md"><img src="https://img.shields.io/badge/version-6.0.0b16_beta-e0a23f" alt="Version 6.0.0b16 beta"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-4bdc9c" alt="License: MIT"></a>
  <a href="pyproject.toml"><img src="https://img.shields.io/badge/python-%3E%3D3.12-6f8a80" alt="Python 3.12 or newer"></a>
  <a href="#supported-by"><img src="https://img.shields.io/badge/supporters-33-7C3AED" alt="33 supporters"></a>
</p>

<p align="center">
  <a href="#install">Install</a> ·
  <a href="#local">Local models</a> ·
  <a href="#chatgpt">ChatGPT & Claude</a> ·
  <a href="#how-it-compares">Benchmarks</a> ·
  <a href="docs/guide.md">Guide</a> ·
  <a href="README.ru.md">Русский</a>
</p>

<p align="center">
  <a href="https://github.com/kar0777/KaroX/releases/download/v6.0.0b7/karox-chatgpt-demo.mp4"><img src="docs/assets/karox-chatgpt-demo.webp" alt="ChatGPT builds a Pomodoro app on a local disk through KaroX" width="860"></a><br>
  <sub>ChatGPT Plus builds and tests an app on my PC through <code>/bridge</code>. <a href="https://github.com/kar0777/KaroX/releases/download/v6.0.0b7/karox-chatgpt-demo.mp4">Watch with sound (43 s)</a></sub>
</p>

> [!TIP]
> **Already pay for ChatGPT?** Connect it to your project with `/bridge`. On ChatGPT Plus and higher plans that includes **dots**: up to 6 Astra 6.3 subagents on max effort, now working on your local files.

## <img src="docs/assets/icons/bolt.svg" width="24" height="24" alt=""> Why people use it

- **Solves as much as Claude Code and OpenCode**, on the same model and tasks ([numbers](#how-it-compares)).
- **Light:** about 540 MB per task, against 1.3 GB for Claude Code and 2.6 GB for OpenCode.
- **Any model:** OpenAI, Anthropic, Gemini, DeepSeek, GLM, OpenRouter.
- **Made for local models too:** `karox local` works with Ollama, LM Studio, llama.cpp and vLLM ([more](#local)).
- **No API key needed:** use the ChatGPT or Claude plan you already have.
- **Uses websites and desktop apps:** through your Chrome or Edge, and Windows apps in the background, without taking your mouse.
- **Asks before anything risky:** payments, uploads, destructive commands.

<a id="install"></a>

## <img src="docs/assets/icons/rocket.svg" width="24" height="24" alt=""> Install

One line. It brings everything it needs (uv and Python 3.12+).

**Windows** (PowerShell):

```powershell
irm https://raw.githubusercontent.com/kar0777/KaroX/main/install.ps1 | iex
```

**macOS / Linux:**

```bash
curl -LsSf https://raw.githubusercontent.com/kar0777/KaroX/main/install.sh | sh
```

The same line updates KaroX. `karox uninstall` removes everything and asks first. More options: [guide](docs/guide.md#install).

## <img src="docs/assets/icons/timer.svg" width="24" height="24" alt=""> Start

Open a terminal in your project and type:

```bash
karox
```

Pick a provider and a model, paste a key, and give it a task. `/` shows every command.

No key? Choose **"No API key: use ChatGPT or Claude in the browser"**.

KaroX in the terminal:

https://github.com/user-attachments/assets/412a993c-6663-4246-88f7-f9d73d02cc20

<a id="local"></a>

## <img src="docs/assets/icons/bolt.svg" width="24" height="24" alt=""> A model on your own computer

```bash
karox local
```

<p align="center">
  <img src="docs/assets/karox-local-demo.webp" alt="karox local finds a bug and fixes it with a 4B model on a processor" width="860"><br>
  <sub>A 4B model (qwen3.5:4b) on four processor cores, no graphics card. After Enter the film runs 10 times faster: the fix took 3 minutes.</sub>
</p>

No key, no account, no bill, and your code stays on your computer. KaroX finds Ollama, LM Studio, llama.cpp or vLLM. If there is no model yet, it offers one that fits your memory.

Small models drown in what coding agents tell them before your task even begins. This is the first request each one sends, instructions and tools together:

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/first-request-dark.png">
  <img src="docs/assets/first-request-light.png" alt="Tokens in the first request: aider 876, pi 1,314, KaroX 2,892, OpenCode 7,149, Qwen Code 7,685, Codex 9,050, Claude Code 12,069" width="860">
</picture>

- **It works right after installing Ollama.** Ollama gives a model 4,096 tokens on most computers. Most agents do not fit their own instructions in that, and a longer conversation silently loses its beginning. KaroX asks for the window it needs. With nothing set up by hand it solved 10 of 10 small exercises, Aider 6, and Claude Code, Codex, OpenCode, pi and Qwen Code none ([numbers](docs/benchmarks.md#ollama-as-it-is-installed)).
- **It does not make you wait.** The model loads and reads the instructions while you type. On four processor cores without a graphics card that takes about half a minute; once it was done, the first answer came after 6 to 8 seconds instead of 39 to 53.
- **It leaves the memory to the model.** KaroX itself took 35 MB, six other agents 200 to 1,300. With the window set by hand for everybody, the seven came out level in what they solved with a 4B model, and pi was faster ([numbers](docs/benchmarks.md#a-small-model-on-an-ordinary-computer-seven-agents)).

Details: [guide](docs/guide.md#a-model-on-this-computer).

<a id="chatgpt"></a>

## <img src="docs/assets/icons/plug.svg" width="24" height="24" alt=""> Use your ChatGPT plan on your own code

1. Type `/bridge` in KaroX. It sets up a private tunnel (Tailscale) and offers to install it if needed.
2. Add the URL it shows as a connector in ChatGPT or Claude.
3. Ask in the chat. The model reads, edits and runs your project, browses sites and uses desktop apps, all on your computer.

Anything that spends money or sends your files somewhere is asked in the chat first. Step by step: [docs/chatgpt.md](docs/chatgpt.md).

## <img src="docs/assets/icons/bot.svg" width="24" height="24" alt=""> Scripts and CI

```bash
karox run "fix the failing test in tests/test_api.py"
karox run --json "fix the failing test" > events.jsonl
karox mcp        # KaroX as an MCP server over stdio
```

<a id="why-karox"></a>
<a id="how-it-compares"></a>

## <img src="docs/assets/icons/trophy.svg" width="24" height="24" alt=""> How it compares

<!-- live-bench:start -->

### Live leaderboard

*Updated automatically from 11 complete benchmark runs (December 2026): real GitHub and Terminal-Bench-style tasks, hidden tests, 3 attempts per task, same free model and gateway for every CLI. Only runs where every CLI finished the same number of attempts without provider rate limiting are counted.*

| # | CLI | solved | solve rate | agent time per attempt |
|---:|---|---:|---:|---:|
| 1 | **KaroX 6** | 1069/1614 | 66.2% | 14.1 min |
| 2 | OpenCode | 1036/1614 | 64.2% | 14.2 min |
| 3 | Claude Code | 1036/1614 | 64.2% | 14.7 min |

<!-- live-bench:end -->

Read this as a tie on solves: two points over 1,614 attempts is about one standard error. Where KaroX stands out is memory:

| CLI | peak memory per task |
|---|---:|
| KaroX 6 | **542 MB** |
| Claude Code | 1,279 MB |
| OpenCode | 2,585 MB |

*Correction, 13 December 2026: this section used to compare costs on GLM-5.3-Flash ($3.88 for KaroX, $16.67 for Claude Code). We removed that because our benchmark gateway dropped the model's reasoning for Claude Code, which put it at a disadvantage. [Details](docs/benchmarks.md#glm-53-flash).*

**Against Claude Code on Claude Haiku 5.5** (66 GitHub tasks, one attempt each, Anthropic's own API, December 2026):

| CLI | solved | agent time per task (median) | list price, all tasks | peak memory (mean) |
|---|---:|---:|---:|---:|
| KaroX 6.0.0b8 (development build) | 46/66 | **56 s** | $1.30 | **503 MB** |
| Claude Code 2.1.353 | 43/66 | 109 s | **$1.04** | 1,537 MB |

Solves are a tie (95% interval of the difference: -2 to +8 tasks). Per task KaroX took 0.55 of the time (0.41 to 0.72), mostly on long tasks; on tasks that Claude Code finishes within two minutes both are equally fast. [Details and caveats](docs/benchmarks.md#claude-code-66-tasks-on-claude-haiku-55).

**Against Codex CLI** (36 GitHub tasks, one attempt each, GLM-5.3-Flash, December 2026):

| CLI | solved | agent time per task (median) | cost per task (median) | peak memory (median) |
|---|---:|---:|---:|---:|
| KaroX 6.0.0b7 | 29/36 | 6.5 min | $0.15 | **383 MB** |
| Codex CLI 0.174.0 | 26/36 | **2.2 min** | **$0.05** | 1,242 MB |

Solves are a tie: the 95% interval of the difference is -1 to +7 tasks. Codex was about 4x faster and almost 3x cheaper, and that gap is real. KaroX used about a third of the memory. [How we measured it, and why we ran Codex twice](docs/benchmarks.md#codex-cli-36-tasks).

Every run, table and caveat, plus how to reproduce them: [docs/benchmarks.md](docs/benchmarks.md).

## <img src="docs/assets/icons/toolbox.svg" width="24" height="24" alt=""> Features

| Area | What KaroX does |
|---|---|
| Models | OpenAI-compatible, OpenAI Responses, Anthropic, Gemini; DeepSeek, GLM, OpenRouter, local Ollama |
| Chat | Streaming, resume and fork, diffs, undo/redo, files and images |
| Headless | `karox run`, JSON event stream, limits, exit codes for CI |
| ChatGPT and Claude web | `/bridge` with a built-in tunnel; direct mode runs on the chat's own model |
| Browser | Your Chrome or Edge: pages as compact text, clicks, forms, tabs, uploads, screenshots |
| Desktop (Windows) | Apps read through UI Automation and used in the background |
| MCP | Serve KaroX over stdio or HTTP, and use other MCP servers as tools |
| Safety | Approvals for payments, uploads and destructive commands; secret checks on MCP output |
| Platforms | Windows, macOS, Linux |

## <img src="docs/assets/icons/flask.svg" width="24" height="24" alt=""> Beta

KaroX 6.0.0b16 is a beta. The terminal agent is the most mature part; the bridge and the chat UI are still growing. The command is `karox`, and the Python package is `karox6`.

Found a bug or have an idea? [Open an issue](https://github.com/kar0777/KaroX/issues). Pull requests are welcome; CI runs lint, types, tests and a speed check on all three systems.

## <img src="docs/assets/icons/books.svg" width="24" height="24" alt=""> Docs

[User guide](docs/guide.md) · [ChatGPT and Claude](docs/chatgpt.md) · [Benchmarks](docs/benchmarks.md) · [Changelog](CHANGELOG.md) · [Release notes](docs/releases) · [Русский](README.ru.md)

<a id="sponsors"></a>
<a id="supported-by"></a>

## <img src="docs/assets/icons/heart.svg" width="24" height="24" alt=""> Supported by

KaroX is built by one student and kept alive by these teams. Their model access, credits and tools make every benchmark and release possible. Thank you!

<div align="center">

<table>
<tr>
<td align="center"><a href="https://routing.run"><img src="https://www.google.com/s2/favicons?domain=routing.run&sz=128" width="38" height="38" alt="routing.run"><br><sub><b>routing.run</b></sub></a></td>
<td align="center"><a href="https://vivgrid.com"><img src="https://www.google.com/s2/favicons?domain=vivgrid.com&sz=128" width="38" height="38" alt="Vivgrid"><br><sub><b>Vivgrid</b></sub></a></td>
<td align="center"><a href="https://puter.com"><img src="https://www.google.com/s2/favicons?domain=puter.com&sz=128" width="38" height="38" alt="Puter"><br><sub><b>Puter</b></sub></a></td>
<td align="center"><a href="https://www.verda.com"><img src="https://www.google.com/s2/favicons?domain=verda.com&sz=128" width="38" height="38" alt="Verda"><br><sub><b>Verda</b></sub></a></td>
<td align="center"><a href="https://tinfoil.sh"><img src="https://www.google.com/s2/favicons?domain=tinfoil.sh&sz=128" width="38" height="38" alt="Tinfoil"><br><sub><b>Tinfoil</b></sub></a></td>
<td align="center"><a href="https://www.stepfun.com"><img src="https://www.google.com/s2/favicons?domain=stepfun.com&sz=128" width="38" height="38" alt="StepFun"><br><sub><b>StepFun</b></sub></a></td>
</tr>
<tr>
<td align="center"><a href="https://browser-use.com"><img src="https://www.google.com/s2/favicons?domain=browser-use.com&sz=128" width="38" height="38" alt="Browser Use"><br><sub><b>Browser Use</b></sub></a></td>
<td align="center"><a href="https://tavily.com"><img src="https://www.google.com/s2/favicons?domain=tavily.com&sz=128" width="38" height="38" alt="Tavily"><br><sub><b>Tavily</b></sub></a></td>
<td align="center"><a href="https://sentry.io"><img src="https://www.google.com/s2/favicons?domain=sentry.io&sz=128" width="38" height="38" alt="Sentry"><br><sub><b>Sentry</b></sub></a></td>
<td align="center"><a href="https://wandb.ai"><img src="https://www.google.com/s2/favicons?domain=wandb.ai&sz=128" width="38" height="38" alt="W&B"><br><sub><b>W&amp;B</b></sub></a></td>
<td align="center"><a href="https://openrouter.ai"><img src="https://www.google.com/s2/favicons?domain=openrouter.ai&sz=128" width="38" height="38" alt="OpenRouter"><br><sub><b>OpenRouter</b></sub></a></td>
<td align="center"><a href="https://www.blockrun.ai"><img src="https://www.google.com/s2/favicons?domain=blockrun.ai&sz=128" width="38" height="38" alt="BlockRun"><br><sub><b>BlockRun</b></sub></a></td>
</tr>
</table>

**[All 33 supporters and personal thank-yous →](SUPPORTERS.md)**

</div>

## <img src="docs/assets/icons/scale.svg" width="24" height="24" alt=""> License

[MIT](LICENSE). Third-party notices: [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
