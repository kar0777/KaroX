# KaroX 6.0.0b4 beta

Fourth beta of KaroX 6: you can start without an API key. ChatGPT or Claude in the browser does the work in your project folder through `/bridge`.

## Install or update

Nothing has to be installed first. The script gets uv, and uv gets Python 3.12+, when they are missing.

**Windows** (PowerShell):

```powershell
irm https://raw.githubusercontent.com/kar0777/KaroX/main/install.ps1 | iex
```

**macOS / Linux:**

```bash
curl -LsSf https://raw.githubusercontent.com/kar0777/KaroX/main/install.sh | sh
```

Then type `karox` in your project folder.

## What's new since 6.0.0b3

- **No API key needed to start.** The first setup lists "No API key: use ChatGPT or Claude in the browser". The chat opens with `/bridge` already typed: press Enter, and KaroX sets up Tailscale and shows the connector link for ChatGPT or Claude. A task typed without a model says how to add one; `/setup` adds it to the same chat.
- **A friendlier first setup.** A short welcome, where to get each provider's key, and an "Ollama on this computer" entry that asks no key.
- **Esc no longer closes KaroX** during the first setup: the chat opens without a model (Ctrl+D quits).
- **Fix.** `karox uninstall`, `karox update`, `--version` and `--help` work even with a broken config.toml.

## Uninstall

```bash
karox uninstall
```

If KaroX no longer starts:

```powershell
irm https://raw.githubusercontent.com/kar0777/KaroX/main/uninstall.ps1 | iex
```

```bash
curl -LsSf https://raw.githubusercontent.com/kar0777/KaroX/main/uninstall.sh | sh
```
