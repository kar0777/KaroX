# KaroX 6.0.0b5 beta

Fifth beta of KaroX 6: slow commands no longer freeze the chat.

## Install or update

Close KaroX first (Ctrl+D in the chat, and `/bridge stop`). Nothing else has to be installed: the script gets uv, and uv gets Python 3.12+, when they are missing.

**Windows** (PowerShell):

```powershell
irm https://raw.githubusercontent.com/kar0777/KaroX/main/install.ps1 | iex
```

**macOS / Linux:**

```bash
curl -LsSf https://raw.githubusercontent.com/kar0777/KaroX/main/install.sh | sh
```

Inside a running KaroX 6.0.0b4 or later, `/update` works too.

## What's new since 6.0.0b4

- **Slow commands run beside the chat.** `/update`, `/update check` and starting `/bridge` no longer hold the chat with nothing on the screen. A line above the input shows what is happening, with a spinner and the time; you can keep talking to the model, and the outcome is written after its answer.
- **Every wait shows.** Fetching a provider's model list, installing and signing in to Tailscale and stopping the bridge show on the same line. A message typed while a command waits shows as "1 queued"; Esc takes it back.
- **Quitting is quick.** Quitting right after `/update` stops the update at once, and a `/bridge` that never comes up is stopped instead of holding the quit for two minutes.
- **Safer install.** The Windows installer stops before changing anything while KaroX runs.

## Uninstall

```bash
karox uninstall
```
