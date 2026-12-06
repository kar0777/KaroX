# Changelog

## [6.0.0b2] — December 2026

Second beta: chat polish, effort that knows your model, and a calmer agent loop.

### Added

- Built-in reasoning-effort levels for every major model family (OpenAI, Claude, Gemini, DeepSeek, Grok, Mistral, Qwen, Kimi, GLM, MiniMax, OpenRouter, Ollama). `/effort` lists the active model's levels; a level the model lacks maps to the nearest one and the chat says so (for example `medium -> high` on DeepSeek). The same validation applies to `karox run --effort`; per-model overrides live in `config.toml`.
- The current effort is shown next to the model in the status line and stays visible in narrow terminals.
- The chat scrollbar can be dragged with the mouse; clicking the track pages up or down.

### Fixed

- Word-aware wrapping in the chat: words, Cyrillic text and paths no longer break mid-word; wide characters are measured correctly; copying wrapped text keeps its spaces.
- Markdown tables wrap text inside cells instead of cutting it with an ellipsis.
- The collapsed tool line shows the last meaningful output line instead of `}` or `COMMIT;`; notices are no longer truncated.
- The slash-command menu comes back after typing a filter and deleting it; Esc no longer lets a late completion reopen it.
- The progress guard no longer fires during long read-only audits that keep reading new files, and its wrap-up notice no longer asks for edits; endless analysis is still caught by a higher ceiling, and failed commands do not count as progress.
- The terminal's mouse reporting is switched off on any chat exit, and the reason an exit happened is logged to `<KAROX_HOME>/logs/chat-exit.log`.

## [6.0.0b1] — December 2026

First beta of KaroX 6.

### Added

- One agent core shared by three surfaces: `karox run` for headless tasks with a JSON-lines event stream, `karox chat` for interactive terminal work, and `karox mcp` for MCP clients over stdio or HTTP.
- Providers: OpenAI-compatible chat, OpenAI Responses, Anthropic and Gemini, including OpenAI-compatible endpoints such as DeepSeek, GLM and local Ollama.
- MCP in both directions: KaroX as an MCP server, and external MCP servers as tools inside the agent.
- Remote MCP use from ChatGPT, Claude and other web clients through the built-in Tailscale tunnel, including direct mode.
- Interactive sessions with streaming answers, resume, fork, diff view, undo/redo, file input and image input.
- Safety controls for destructive commands, root confinement for MCP runs and secret masking in MCP output.
- Cross-platform support for Windows, Linux and macOS.

### Changed

- `karox` is the terminal command. The retired `karox6` command is no longer installed; the Python package remains `karox6`, and `python -m karox6` continues to work.

### Status

Beta quality: the headless API agent is the strongest part; the MCP bridge and TUI are still maturing. Behavior and configuration may change before the stable release.

### Evaluation

Early benchmark results on the `speed15` task set are documented in [docs/benchmarks.md](docs/benchmarks.md). They come from 15 tasks with one attempt per task per CLI and should be read with that caveat.
