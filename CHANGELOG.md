# Changelog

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
