# Contributing

Bug reports with the exact steps are the most useful thing you can send. For a new feature,
open an issue first: KaroX is kept small on purpose.

## Setup

```bash
git clone -b karox6/main https://github.com/kar0777/KaroX && cd KaroX
uv sync
uv run karox --version
```

## Before a pull request

```bash
uv run ruff check . && uv run ruff format --check .
uv run mypy
uv run python scripts/code_size.py
uv run pytest tests/test_what_you_changed.py
```

CI runs the whole suite on Linux, macOS and Windows.

- A fix comes with a test that fails without it.
- No file over 400 lines, no function with more than 20 branches; `code_size.py` checks it.
- A new runtime dependency needs a reason: starting fast and staying light matter here.
- A claim that something is faster, cheaper or better needs the measurement. Write down what
  you will count before you run it. How we measure: [docs/benchmarks.md](docs/benchmarks.md).
- What users notice goes into `CHANGELOG.md` under *Unreleased*.

Pull requests go to `karox6/main`.
