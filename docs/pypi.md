# KaroX

A light coding agent for the terminal: it reads your project, edits files, runs the tests and
says what it did. Works with Claude, OpenAI, Gemini, DeepSeek, GLM and any OpenAI-compatible
server, and with a model on your own computer.

```bash
uvx karox6 local        # a model on this computer: Ollama, LM Studio, llama.cpp, vLLM
uv tool install karox6  # stay with it: the command is `karox`
karox                   # asks for a model once, then start with a task
```

`karox local` needs no key and no account, and your code stays on your computer. KaroX asks the
server for a window an agent can work in (Ollama gives 4,096 tokens by default and silently
drops the beginning of a longer conversation), lets the model read the instructions while you
type, and sends about 2,900 tokens before your task where other agents send 7,000 to 12,000.

[Repository](https://github.com/kar0777/KaroX) ·
[Guide](https://github.com/kar0777/KaroX/blob/main/docs/guide.md) ·
[Benchmarks](https://github.com/kar0777/KaroX/blob/main/docs/benchmarks.md) ·
[На русском](https://github.com/kar0777/KaroX/blob/main/README.ru.md)
