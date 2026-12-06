# KaroX 6.0.0b2 beta

Second beta of KaroX 6: chat polish, reasoning effort that knows your model, and a calmer agent loop.

## What's new since 6.0.0b1

- **Effort that knows your model:** built-in levels for OpenAI, Claude, Gemini, DeepSeek, Grok, Mistral, Qwen, Kimi, GLM, MiniMax, OpenRouter and Ollama. `/effort` lists them; an unsupported level maps to the nearest one and the chat tells you. The effort is shown next to the model in the status line.
- **Readable chat:** word-aware wrapping (no more words split in half, Cyrillic included), tables that wrap inside cells, a meaningful one-line tool summary, full notices, copy that keeps spaces.
- **Mouse:** drag the scrollbar, click the track to page.
- **Fixes:** the slash-command menu after deleting a filter; the progress guard during read-only audits; mouse reporting switched off on any chat exit.
- **Benchmarks:** a 60-task × 3-attempt comparison is now in the README: KaroX 84/180, OpenCode 67, Claude Code 65 on the same free model.

## Install

KaroX needs Python 3.12 or newer. The package is `karox6`; the installed command is `karox`.

```bash
uv tool install --python 3.12 "git+https://github.com/kar0777/KaroX@v6.0.0b2"
uv tool update-shell
karox --version
```

See `docs/guide.md` in the repository for wheel installs, update behavior and the rescue install scripts.

## Benchmark summary

*Method: 15 real, recent GitHub issues from public Python repos (set `speed15`), each in an isolated Docker container, graded by the task's own hidden tests (Harbor). One attempt per task per CLI. All CLIs use the same model through the same gateway with the same sampling settings. Cost = model list price (GLM-5.3-Flash: $0.15 / 1M input, $0.03 / 1M cached input, $0.50 / 1M output). December 2026.*

Tested versions: KaroX 6.0.0.dev79, Claude Code 2.1.329, OpenCode 2.3.2.

| CLI | solved | agent time (sum) | model calls | input tokens | cost | cost/task |
|---|---:|---:|---:|---:|---:|---:|
| KaroX 6 | 9/15 | 276 min | 1,206 | 96M | $3.88 | $0.26 |
| Claude Code | 9/15 | 450 min | 4,887 | 501M | $16.67 | $1.11 |
| OpenCode | 8/15 | 286 min | 1,492 | 94M | $3.61 | $0.24 |

Additional results in `docs/benchmarks.md`:

- DeepSeek-V4.1-Flash, 14 valid tasks: KaroX solved 9, OpenCode solved 7.
- Blind review of solved patches, averaged reviewer scores for "would merge": KaroX 7.3, OpenCode 7.5, Claude Code 3.9.
- Median solved source patch size: KaroX 26 lines, OpenCode 34, Claude Code 47.

**Early results:** small sample — 15 tasks, one attempt each. Larger runs across Rust, Go, TypeScript, Python and ML are in progress. The public benchmark harness is [karox-hard12-bench](https://github.com/kar0777/karox-hard12-bench/tree/devin/bench).

## Known limitations

- This is a beta, not a stable-release guarantee; behavior and configuration may change.
- The headless API agent is currently stronger than the MCP bridge and TUI.
- The benchmark evidence is early and limited to the documented task sets, models, CLI versions and harness settings.

## Upgrade note

The `karox6` terminal command is retired. Use `karox` instead. The Python package remains `karox6`, and `python -m karox6` continues to work.
