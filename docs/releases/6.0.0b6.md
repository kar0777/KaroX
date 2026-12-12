# KaroX 6.0.0b6 beta

Sixth beta of KaroX 6: a reply the provider cut off is no longer silent.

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

## What's new since 6.0.0b5

- **A hint when an answer was likely cut off.** Some gateways end a reply early and still report a normal finish. When the server itself flags the reply as broken, or the answer ends inside an unclosed code block, a dim line below it suggests saying "continue" to get the rest. Ordinary short answers get no hint: from the text alone a cut word and a terse ending look the same.
- **Cut-off replies can be diagnosed.** What the server says about how a reply ended (such as `response_error` or its own finish reason) is kept in the session's usage record, and a reply the server aborts names those fields in its error.

## Uninstall

```bash
karox uninstall
```
