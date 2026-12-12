# KaroX 6.0.0b7 beta

Seventh beta of KaroX 6: the agent, and ChatGPT through the bridge's direct mode, use websites and Windows desktop apps.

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

## What's new since 6.0.0b6

- **Websites (`browser`).** KaroX drives the installed Chrome or Edge over the DevTools protocol, with its own profile so logins persist, and no new dependency. A page reads as compact text with element refs (about 1,500 tokens for a long page), and an action returns only what changed. It can open, click, type, choose, scroll, switch tabs, answer dialogs, upload and take screenshots. `action=show` hands the window to the user for logins, CAPTCHAs and payments.
- **Windows desktop apps (`desktop`).** A window is read through UI Automation as text with control refs in tens of milliseconds. Clicks, typing, keys, list choices and scrolling go to that window only: the user's mouse, keyboard and foreground window are never taken. Controlling a window is asked once per window.
- **The user decides about money and data.** Anything that may spend money is asked first: a click, Enter in an order form, OK on a "pay?" dialog, a "Subscribe" option. Running JavaScript on a site (once per site) and sending files to a site are asked too. Only web pages and files the tools may read can be opened. In ChatGPT's direct mode a confirmation passes exactly the request the user was shown, once.
- **Suspended Store apps.** Windows freezes Store apps (such as Calculator) while they are in the background. KaroX now says so and stops trying, and asks the user to switch to the window once. Ordinary Windows apps work in the background.

Tested on GLM-5.3-Flash: a Wikipedia lookup, Hacker News, a local shop page and a WinForms form were all solved in 2 to 9 steps.

## Uninstall

```bash
karox uninstall
```
