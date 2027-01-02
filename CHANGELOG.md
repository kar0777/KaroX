# Changelog

## [Unreleased]

## [6.0.0b16] - 2027-01-02

### Added

- `fint`, experimental, off by default: a cheap model works, a stronger one reads the finished change once and the cheap one repairs what it found. `--fint WHO` on the command line, `/fint WHO` in the chat, `fint = "WHO"` in `config.toml`; WHO is a saved provider, PROVIDER/MODEL or another model of the same provider. KaroX collects the code around the change itself, so a review is one request of 8,000 tokens on average. Its use is not proven: on 86 recorded changes it repaired 9 of 40 wrong ones and broke 1 of 46 good ones.

### Fixed

- On Windows `final_check` sometimes ran the tests on your change and on the original code one after the other though there was enough memory, so it took longer and the early answer in the chat did not come. It had counted the memory of other programs: Windows gives the number of an ended process to a new one, and what the ended one had started looked like its child.

## [6.0.0b15] - 2027-01-01

### Fixed

- `/bridge` said "online" also when Tailscale had signed this computer out, which it does by itself after some months, and nobody reached the bridge any more. It now offers to sign in again, the address stays the same, and two weeks before the end it says how to prevent it.
- The sign-in from `/bridge` failed for users who had changed a Tailscale setting before.
- The final check that goes on beside the chat could lose a failure: when it came during your next turn and that turn edited a file, nobody heard of it. Now the check is run again on the code as it is after the turn.
- The same check: `/undo` of a question no longer ends it, `/undo` of the repair keeps the failure, a check that is stopped says so, and a change you took back by hand no longer starts a repair.
- The same check: the answer is not given early when KaroX could not tell later whether the code is still the same, and the early answer keeps the warnings about test files that do not exist.

## [6.0.0b14] - 2027-01-01

### Changed

- In the chat you no longer wait for the last of a long final check. When the new tests have shown the change and nothing has failed for 45 seconds, KaroX answers and the remaining tests go on beside the chat. A pass is one line; after a failure KaroX comes back by itself and repairs it, once, and what you are typing stays. When the code changes meanwhile, the check is run again on it. `karox run` waits for the end as before.
- A command that runs on in the background without printing anything is mentioned to the model after 15 minutes, then after an hour, four hours and so on. Before, a command that hung was forgotten and could keep a processor core busy for days.

## [6.0.0b13] - 2027-01-01

### Added

- `karox local`: work with a model on this computer, without a key or an account. It finds a running Ollama (also where `OLLAMA_HOST` says), LM Studio, llama.cpp or vLLM; with Ollama and no model yet it offers to download one that fits this computer's memory. `karox local run "TASK"` does one task. While llama.cpp is still loading its model, KaroX waits for it. The first start of `karox` lists the servers it finds at the top.
- A model on this computer gets ready while you type: KaroX has it loaded and lets it read the instructions, later the conversation so far. On four processor cores without a graphics card (qwen3.5:4b) the first short answer was complete after 7.8 s instead of 38.5 s, and the answer to a second message began after 0.4 s instead of 7.4 s.

### Changed

- `write` on a file the model has not read: a short one that git has as it is now is replaced at once, and the lines it held are shown; a longer one comes with the refusal. Before, every refusal cost a small model two or three steps, most often for an empty stub.
- `read` with a mistyped path: when the project has one file of that name, KaroX shows it and says so; with a few, it names them.
- The package can also be started as `karox6`.
- `final_check` no longer lists `__pycache__` and other caches as changed files: the test run makes them itself, and a model spent a step on deleting them.

### Fixed

- Ollama gives a model a window of 4,096 tokens on most computers and cuts off the beginning of a longer conversation without a word, so an agent forgets its task after a few steps. KaroX now asks for 32,768 (less when that does not fit the memory or brings the whole model onto the graphics card, more when your model is set up for more or you say so with `--context-window`).
- LM Studio gave a model 8,192 tokens, so a small task already had its conversation shortened. KaroX has a model that is not loaded yet loaded with 32,768, or less when the memory holds no more.
- The window of a loaded model in LM Studio, of llama.cpp and of vLLM is read from the server; before, KaroX took 400,000 tokens for granted. When it is too small to work in, KaroX says what to change.
- A model that only passes through Ollama to its cloud (`:cloud`) is neither loaded nor read ahead: every request there counts.
- A small window is used better: the conversation is shortened later, and reading a file or a long test output brings less at once (the whole output is in a file, as before).
- A model server on this computer is reached directly, also when a proxy or VPN is set for the rest.

## [6.0.0b12] - 2026-12-31

### Changed

- The whole source is divided into small modules: no file over 400 lines, no function with more than 20 branches. CI refuses larger ones.

### Fixed

- KaroX started in the background of a script (`karox run ... &` on Linux or macOS): a test run that reached its time limit was killed 15 seconds later without its report, because the commands of such a program ignore the interrupt. They stop at once now.
- A patch with `*** Add File:` and no path says that the path is missing.
- Gemini: a tool whose schema has a `required` that is no list ended the request with an internal error.

## [6.0.0b11] - 2026-12-30

### Added

- `/compact what to keep`: the shortened conversation holds on to it in full detail.
- `/mcp login SERVER` signs in to a remote MCP server in the browser (OAuth with PKCE); the token is kept like the API key, sent to that address only and renewed by itself. `/mcp logout SERVER` removes it. The descriptions of 13 public servers (Linear, Notion, GitHub, Figma and others) are read correctly; a whole sign-in was tried only on a server of our own.

### Changed

- With GPT-5.4 and later a conversation stays below the 272,000 tokens where the price doubles.

### Fixed

- Repositories with data, logs or packages that are not in `.gitignore`: KaroX had git name every such file several times a turn (292,000 files: 19 s before the first request, 43 s for one `grep`). Untracked folders with more than 1,000 entries are now left out once git turns out to be slow: start 5 s, steps under half a second, `grep` 1.7 s. `grep` names the folders it left out; given as `path` they are searched.
- A command that prints without end filled the disk: its log grew by 140 MB a second, also in the background after its timeout. It is stopped after 256 MB, and the model is told why.
- `grep` that takes more than a minute says so; it used to start all over with a slower search and no limit.
- Chat: a server or watcher the model started in the background was stopped at the end of the turn, without a word. It now runs until the chat ends (also after `/new` and `/resume`), and the chat says what still runs. The model is told that background jobs end with KaroX and how to start a service that has to go on.
- One broken picture, or a JPEG named `.png`, made KaroX remember that the model takes no pictures at all, for good. Only that picture is now left out, with a note to the model; the type is read from the picture itself.
- Half an emoji in a pasted text or in a tool call, or NaN in a call's arguments, could not be sent: the run ended with an internal error, and every later message of the chat with it. A reply of blank lines before a tool call was refused by the Claude API in the same way.
- A picture with too many pixels, or pictures that together exceed the provider's request size, ended the run, and every later message of the chat failed the same way. They are left out and the work goes on.
- Project rules: an `AGENTS.md`, `CLAUDE.md` or `KAROX.md` deeper in the repository was read only when the model looked for it. It is now shown with the first call that touches its folder, and again after the conversation was shortened. `@file` imports of a `CLAUDE.md`, `CLAUDE.local.md`, the folders between the git root and the workspace, and your own `~/.karox6/AGENTS.md` count too. Rules over 16,000 characters were cut without a word; now 32,000 are shown and the model is told where to read the rest.
- Cost of a chat with Claude: its cache now lives for an hour. An answer after more than five minutes had the whole conversation written to the cache again, at 25 times the price of reading it (Opus and Sonnet 5.6).
- `karox run` with Claude: a command or reply of more than five minutes no longer costs the cache. Until the next request the entry is read once more every 270 seconds, at 5 % of the input price; the loss was 1.4 to 3.4 % of the price of recorded sessions.
- Claude through OpenRouter was never cached: every step paid the full price for the whole conversation.
- GPT-6.2 and later through the Responses API: the system prompt is cached too; as `instructions` it was billed in full with every request. OpenAI models before GPT-5.6 get a cache key.
- A new message in a chat no longer takes the model's thinking out of the turns before (`--replay-reasoning` is `all` by default). DeepSeek refuses such a request with HTTP 400, GLM and Kimi lose the thread, and the whole last turn was paid again because it was no longer in the cache. GLM on Z.ai is asked to keep it.
- Resuming or forking a session keeps its system prompt. The number of changed files in it was another one after any work, so the cache was lost, and Claude also lost its thinking from before.
- Claude Opus 5.6, Sonnet 5.6 and the other models that tie their reasoning to the conversation: after a compaction, or once older pictures were no longer resent, the next request was refused with HTTP 400 and the run ended. The reasoning from before is now left out by the API and the work goes on.
- When a safeguard of a Claude model declines a request (Sonnet 5.6 did so for a harmless DNA analysis), KaroX goes on with the model that takes over for it, for example Sonnet 5.5, and says so. Before, the run ended at once without an answer.
- Claude 5.6 has its own row of effort levels: `medium` by default, and `none` becomes `low`, because these models and Opus 5.5 refuse to switch thinking off.
- `final_check` on Windows lost every result when the time limit came. Now it reports what ran until then and, on every system, names the test that was running. A test that hangs only with the change fails the check; before, the check counted as passed as far as it ran.
- `final_check` in a project whose pytest cannot load KaroX's reporting plugin: when two of its runs went on at once, the second could be reported as failed although its tests pass.
- `grep` no longer keeps every match in memory: a word in every line of a 42 MB log took 19 s and 2.5 GB, now 1.3 s and 90 MB. A match far into a long line says at which column it is, and one unreadable file no longer switches to the slow search.
- A chat or run that loses the network (a laptop asleep, a change of Wi-Fi) waits for it for up to 10 minutes and then goes on. Before, it gave up after about 15 s. A server that never answered is still given up quickly.
- Many tools of MCP servers (more than about 4,000 tokens of definitions) are no longer sent with every request. The model sees their names, looks a definition up with `mcp_tools` and runs a tool with `mcp_call`. Hooks and the display still see the tool's own name.
- With many skills installed the model sees all their names, with shorter descriptions. Before, the list ended when it was full, and it never heard of the later ones.
- `read` and `edit` work on UTF-16 text files (what `>` writes in Windows PowerShell) and keep their encoding. On Windows the same holds for old files in the system's code page (a CSV of Excel in cp1251). Editing `Readme.md` as `README.md` no longer renames it on Windows and macOS. `edit` refuses a file over 64 MB at once; before, a failed search in a 300 MB log took more than a minute. A PDF is reported as a binary file.
- `karox run ... | head` and other broken outputs end the run. Before, it could hang for good when the output closed while a command was starting.
- On Windows, output in the system's code page (Russian messages and file names from `ping`, `dir`, Windows PowerShell, compilers) is read correctly. Before, the model saw `����` instead. `wsl` output is readable too.
- An empty reply of the model to the request for a checkpoint no longer ends the run: KaroX asks once more without tools and otherwise shortens the conversation without the model.
- `/bridge` beside another site on the same address: the sign-in (OAuth) pages are also published where Claude looks for them, at the root of the host. Adding the connector failed with "could not register" when the other site did not answer.
- `grep` on a computer without ripgrep left out every file over 4 MB and said "No matches found.". Such files are searched too, and what a minute was not enough for is named.
- `git commit` without a message (also `git commit --amend`, `git merge`, `git rebase -i`) opened vim on Windows, where nobody can type, and waited until the time limit. No editor is opened now: git goes on with its default or says what is missing.
- Windows without Git (PowerShell): the exit code of a program arrived as 1 whatever it was, so a hook that blocks with 2 did not block. The real code is passed on now.
- One odd reply could end a conversation for good, because it is sent again with every request: a call with broken JSON (vLLM and SGLang answer HTTP 400) or a tool name with a dot or a space. Such a call now goes back in a form every server takes.
- `/model` from Kimi and others to Claude or GPT in the middle of a chat: their call ids (`functions.bash:0`, one id used twice, more than 64 characters) were refused with every request. They are rewritten on the way; the saved conversation stays as it is.
- After "context window exceeded" Claude and Gemini refused the request for a checkpoint, because it began with a reply of the model, and the run ended.
- A file with both kinds of line endings (CRLF and LF): an `edit` of several lines rewrote the endings of the whole file, so every line showed up in the diff. Lines outside the edit keep theirs. `write` over such a file no longer turns it all into CRLF.
- `write` over a file with a byte order mark keeps the mark (UTF-8 and UTF-16). Without it Windows PowerShell reads other than English letters of a script wrongly.
- `grep` with ripgrep left out hidden files such as `.github/workflows` and `.env.example` without a word. They are searched now (not `.git`, `.venv` and the like).
- `glob` found nothing for `{*.ts,*.tsx}`, for a pattern with the whole path, and for folders in brackets (`app/[id]/page.tsx`); `include` of `grep` found nothing for `./src/*.py`.
- An MCP server could make every request of a conversation fail with HTTP 400, because its tools' argument schemas went to the model's API as they were: a tool without arguments (OpenAI), a union at the top or an argument named `$top` (Anthropic), `exclusiveMinimum`, `const`, `$ref` or a list of types (Gemini). They are sent in a form all of them take.
- More than 80 MCP tools go behind `mcp_tools` and `mcp_call` even when they are small: OpenAI refuses more than 128.
- `null` for an argument that may be null reaches the tool (`"assignee": null` clears it). It was dropped, or refused when the argument is required.
- MCP over HTTP: a redirect on the same server is followed (`/mcp` to `/mcp/`), a reply is taken while the event stream stays open, questions of the server are answered, a web page instead of a reply is quoted.
- `${VAR:-default}` works in an MCP config.
- A model's refusal (`refusal` of the OpenAI APIs) and a prompt Gemini blocks are shown; KaroX called them an empty reply or a broken connection and asked again.
- Chat Completions servers that number every parallel call 0, leave the number out, answer without streaming, send content in parts (Mistral) or arguments as an object are understood.
- A PreToolUse hook that answers `ask` gets the question to you; without anybody to ask the call is not run. The answer was ignored.
- Config files that start with a byte order mark (Windows PowerShell writes one) are read.
- When a model's API still refuses the schema of an MCP tool, KaroX tells that tool's arguments in words and goes on, instead of ending the conversation.
- A conversation that is too long for the model is shortened also when Z.ai, Moonshot, Alibaba, Groq or GitHub Copilot say so, and when a gateway wraps the reason in a long text. Before, the run ended with an error.
- A saved session with damaged lines (a power cut, a full disk) can be continued: the damaged lines are left out, and so is a tool result whose call was lost, for which an API refused every further request.
- MCP config: the arguments of a server may be one line (`"args": "-y some-server"`, before every letter became an argument) and the command a list with its arguments.
- Hooks hold for subagents too, and a later PreToolUse hook sees the arguments an earlier one changed. Two approvals asked for at once through the MCP bridge no longer carry the same number.
- A repository whose `AGENTS.md` is a link to a private file of your computer no longer has that file sent to the model; links to other `.md` files still work. `grep` without ripgrep no longer follows links out of the folder it searches.
- `grep` with `context` in a log of gigabytes no longer reads the whole file into memory. `edit`, `write` and `apply_patch` refuse a named pipe instead of waiting for ever.
- Ctrl+C while the rules of a folder are read no longer loses the results of calls that had run.
- `/undo` of a file named like a pattern (`[id].ts`) also restored other files it matches (`i.ts`).
- `apply_patch` that deletes or moves a symbolic link acts on the link; it deleted the file the link points to.
- `read` with an offset past the end of a file no longer counts as having read it, so `write` cannot replace changes nobody saw.
- `karox update` that is stopped or takes too long puts `karox.exe` back (Windows), and its clean-up leaves the `.old` files of other programs alone.
- A command that cleans up after the tests (`mv a a.bak; pytest; mv a.bak a`) is no longer stopped in the middle for running all tests again.
- A file that had changes before the run and is changed again by a shell command is in the list of changed files.
- `Remove-Item -Recurse` and `cmd /c rd /s` outside the project ask first, as `rm -rf` does.
- The question before a dangerous command shows the whole command, also through the MCP bridge (it was cut at 2,000 characters, so its end could hide).
- `/bridge stop` and `karox mcp` say so when the public address could not be taken down. The bridge's log can be read only by you (Linux, macOS), and a slow address of one client no longer holds up the sign-in of others.
- A question before a dangerous command waits until you pause typing. It took the keyboard in the middle of a word, so the last letters and Enter could answer it (`a` allows everything).
- `karox chat` with piped input asks nothing: the next line of the pipe is a message and was taken for the answer. Such a command is refused; `--approve-dangerous allow` runs it.
- `karox run` and the chat close the browser they opened when they end (on Linux and macOS it went on running).
- An example of a tool call in a code block of a reply is no longer run as a call. Calls in a reply the provider filtered or broke off are not run either; a reply that was broken off is asked for again.
- Control codes in a background command, a refused command or the description of an MCP tool no longer reach the terminal, and a mouse click on suggestions that have just closed no longer interrupts the chat.
- Ctrl+C while a PostToolUse hook runs keeps the result of the tool: the model was told the call had been cancelled.
- Empty replies count towards the tokens and `--max-cost`, and a subagent gets what is left of `--max-cost` (it had no limit).
- `browser`: a wait for a text that never comes ends the list of steps, Enter on a payment button inside a frame asks first, a file downloaded in one page test is not given to the next. `desktop`: a click by position presses what is there now.
- `final_check` runs a test file that was named although pytest would not find it in its folder by itself. `job_kill` on Windows says when a process may be left.
- Sign-in to MCP servers and other secrets: a token goes only over https (or to this computer), also one that was saved before; a client description that was withdrawn no longer counts.
- Uninstall: a path with spaces (macOS, Linux) or brackets (Windows) could delete another folder; `KAROX_HOME` pointing at the home folder is never deleted.
- `/setup`: a second server with the same suggested name was sent the first one's saved key; a wrong server address ended the setup with an error; a key typed at the first message is kept for the provider in use.
- `/status` no longer shows the bridge's address with its token; two chats of one user no longer read each other's bridge log (address, approval code).
- `karox update`: a name and password inside `KAROX_UPDATE_REPO` are not printed or written to files.
- A reply of several calls repeated as a whole is stopped like a single repeated call.
- Long conversations: a task message larger than the compaction threshold no longer costs a checkpoint at every step; the cost, time and step limits hold right after a checkpoint; a checkpoint refused for its pictures is asked again without them; `/redo` after a compaction tells the model that the files are back.
- `browser`: a space or Enter typed without naming a field asks first when a frame of another site has the focus, as pressing Enter did.
- A call shown as an example in a code block is not run when a real call left in the text (DeepSeek's markup) stands before it.
- `/bridge stop` still says when the public route could not be removed; a second try for a checkpoint is not paid for once `--max-cost` is reached.
- `/undo` leaves a folder alone that holds newer files, where the turn had put it in the place of a file or link.
- `/undo` never deletes through a link to a folder: a turn that had replaced such a link by a folder cost files outside the project (macOS, Linux).
- A question comes before `rm -r` outside the project without `-f` too, and before commands piped or handed into a shell (`echo '...' | bash`).
- A full disk no longer empties the file being written; a patch that needs a folder where a file stands is refused before anything is changed.
- The list of changed files also names a file that was changed or new before the session and was restored or deleted in it.
- A `SessionStart` hook that answers `{"continue": false}` ends the run. A command that restores files after its tests is no longer cut before the tests.
- An edit whose text occurs very often in a large file is refused at once instead of after minutes.

## [6.0.0b10] - 2026-12-27

### Fixed

- `browser` checked an outdated page: after an edit of a local page (or of a script or style it uses) the page is loaded again before the next action, and the answer says so. In 35 of 100 recorded page-building sessions a check had been made on the page as it was before the edit, without a word.
- `browser` with no page of its own yet opens the page `page_screenshot` showed last; it used to run scripts on an empty tab and answer with puzzling errors. With nothing to open it says that no page is open.
- `browser`: x and y work without a screenshot first and on a full-page screenshot; scripts may use `return`, or a name the page uses too; a script that reloads the page is no error; a ref that is gone comes back with the page and its refs now; an id or `data-testid` works as a ref; the space key can be pressed.
- `page_screenshot` takes `file://` addresses.
- A reply cut off at the output limit after long thinking, with the file only just begun, is asked to write the file whole, not in pieces.
- Cost: tokens written to Anthropic's cache count at their price, a quarter above the input price.

## [6.0.0b9] - 2026-12-27

### Added

- Chat: `/effort`, `/status`, `/cost`, `/diff`, `/approve`, `/reasoning`, `/skills`, `/sessions`, `/mcp`, `/copy` and `/help` answer at once while the agent works; before, every command waited for the end of the turn. Tab completes commands then too, and Esc on an open command menu closes the menu instead of stopping the turn.
- Chat: the status bar shows the effort in use, also when it is the model's own default.

## [6.0.0b8] - 2026-12-26

### Added

- `final_check`, on by default in projects with pytest: one call checks a finished change (new tests on the new code and on the code before, plus the tests related to the change) instead of many test runs. Commands that would run the whole suite for a small change are answered with it. `--no-final-check` turns it off.
- `browser`: real dragging, key presses and lists of steps. `page_screenshot` shows the page at its exact size with animation in real time, and says when the page goes on below the picture.
- A thinking level is asked for on models that need one (GLM 5.3) when you chose none.
- Chat: the agent knows that you are there and answers in your language.
- `--page-tests` (experimental, off by default): the `browser` tool runs a file of tests for a page being built. The model writes them once in Playwright's words (no Playwright or Node needed), KaroX runs them with real mouse and key events, three at a time, and only failures come back.

### Removed

- Experimental options that did not prove themselves on the benchmark: `--review`, `--finish-gate`, `--wrap-up-steps`, `--deadline-notice`, `--command-wait-cap`, `--copy-notes`, `--code-mode`, `--baseline-check`, `--test-watch`. All were off by default. A `config.toml` that still sets one of them works as before; the setting is skipped.

### Fixed

- Newer Claude models (4.6 and later) may answer with up to 64,000 tokens instead of 32,000: on large pages the model was cut while it was still planning.
- Compaction: a summary that the model had put into the summary tags itself got them twice.
- Chat: on a busy computer `/undo` could lose the files of a turn without a word. The first change of a turn now waits (up to 30 seconds) for the snapshot it is undone from; if that is not enough, the chat says so at once.
- Cost: on models that charge several times more for long prompts (Claude Haiku 5.5: five times over 100,000 tokens) the conversation is shortened before that point. `--compact-at` still sets your own limit; `price_step` in `models.json` names it for other models.
- Dangerous commands: an escaped quote (`echo "a \"" && rm -rf /`) hid the rest of the line from the check, and so did `bash -c "…" > /dev/sda`. In Git Bash on Windows `rm -rf /tmp/x` was taken for a folder on the current drive and asked about.
- Hooks: an answer over 10,000 characters was cut and then ignored, so a hook that denied a call did not stop it. A hook that ends the run now also stops the other calls of the same step. PowerShell hooks know `${KAROX_PROJECT_DIR}`; a plugin that brings only hooks installs.
- In a workspace that is a folder inside a repository, changed files were looked up under wrong names.
- `edit`: a match that ignores indentation no longer mixes tabs and spaces, and blank lines at the ends of the replaced text stay as asked. `read` of several files shows their pictures. `grep` for literal text with spaces works with older ripgrep versions.
- The end of a background job whose shell had left earlier was not reported once its output had been looked at.
- `page_screenshot` says when the page is wider than the window: the picture ends at the window, so a page that scrolls sideways on a phone looked fine in it.
- Browser: a screenshot of an element below the visible part showed another place of the page; a dialog opened by a script or before a screenshot no longer blocks the call; a browser that fails to start is not left running; `open` takes `localhost:3000` and keeps `?query` of a file address.
- Desktop: a purchase is asked about once per action; the time limit no longer counts the time the user takes to answer; an action that closes the window is no error; a click in a list row presses the button in it.
- Sessions: a line torn by a crash costs only itself; a picture attached after a compaction could overwrite an earlier one; tool results are placed right after their calls; `compact_at_tokens` no longer exceeds what the model takes; `/resume` names forks and sessions that began with a picture.
- Providers: thinking or reasoning cut off before its signature is not sent back (the next request was refused); tool arguments that are no JSON object, and an empty Gemini turn, no longer make the next request fail; a stream ends with its last event even if the connection stays open.
- Providers: on servers that send the model's thinking under one name and read it under another (`reasoning`, `reasoning_content`), the thinking never came back to the model, so it planned the work anew at every step. It is now sent under both names; a name the server refuses is left out.
- Chat: Ctrl+O in a session of over 20,000 lines garbled the text; `/models` stayed empty after a wrong key was replaced; a message ending in a backslash lost it; a long paste sent while the agent works shows as its placeholder; a line starting with inline code in three backticks no longer turns the rest of the answer into code.
- Windows: a command or browser that was stopped while the PC was very busy could run on (`taskkill` did not answer in time, or could not start).
- Setup: a profile that names a key variable (`api_key_env`) keeps using it.
- MCP: closing does not wait for a server that hangs; a failed Tailscale sign-in says why at once; unusable redirect addresses are refused.

## [6.0.0b7] — December 2026

Seventh beta: KaroX and ChatGPT's direct mode use websites and Windows desktop apps.

### Added

- `browser`: the agent, and ChatGPT through the bridge's direct mode, use websites like a person: open pages, click, type, choose, scroll, tabs, dialogs, uploads, screenshots. It drives the installed Chrome or Edge over the DevTools protocol with KaroX's own profile (logins persist), with no new dependency. Pages are read as compact text with element refs (about 1,500 tokens for a long page), an action returns only what changed, and other sites' frames such as cookie banners are read in place. `action=show` hands the window to the user for logins, CAPTCHAs and payments; a click or key press that may spend money is asked first, and so is running JavaScript on a site (once per site). Only web pages and files the tools may read can be opened. In ChatGPT's direct mode a confirmation passes exactly the request the user was shown, once.
- `desktop` (Windows): the agent and ChatGPT's direct mode use desktop apps. A window is read through UI Automation as compact text with control refs (tens of milliseconds, a few hundred to 1,500 tokens; terminals and documents show their visible text), and clicks, typing, keys, list choices and scrolling go through the controls' own automation patterns or messages to that window: the user's pointer, keyboard and foreground window are never taken. Screenshots map clicks to the right pixel on scaled displays. Controlling a window is asked once per window. No new dependency.

### Security

- Anything that may spend money is asked first wherever it can happen: a click (also at screen coordinates, on a price label inside a button), Enter or Ctrl+Enter in a field whose form has a "Place order" button, OK on a dialog that asks to pay, and choosing a "Subscribe" option. Uploads name the site of the frame that receives the file; JavaScript runs only on the site the user allowed. A `file:` address on a network share is refused (Windows would send the user's login to that host), and a tab that leaves the allowed files is closed. Page helpers run in an isolated world, so a page cannot fake what KaroX reads.
- In direct mode a confirmation is used once even when two calls arrive together; `--no-screenshot` also turns off pictures of desktop windows, which never copy other windows on top of them.

### Fixed

- A Store app that Windows has suspended in the background shows only its frame: the agent is told so, and after a few seconds actions on it are refused with the reason instead of waiting and clicking in vain.
- A click at a point presses the button there its own way: WinForms ignored a posted click where another window covered it.

## [6.0.0b6] — December 2026

Sixth beta: a reply the provider cut off is no longer silent.

### Added

- An answer that was likely cut off gets a dim hint below it saying "continue" gets the rest: when the server itself flags the reply as broken (ReformBoss `response_error.format_error`), or when the answer ends inside an unclosed code block. Some gateways end a reply early and still report a normal finish. Prose is not guessed at: a cut word and a terse ending look the same.
- What the server says about how a reply ended (fields such as `response_error`, `native_finish_reason`, a renamed finish reason) is kept in the session's usage record, so a cut-off reply can be diagnosed later; a reply the server aborts names those fields in its error.

## [6.0.0b5] — December 2026

Fifth beta: slow commands no longer freeze the chat.

### Changed

- Slow commands no longer freeze the chat in silence. `/update` (and `/update check`) and starting `/bridge` run beside the chat: a line above the input shows what is happening with a spinner and the time, you can keep talking to the model, and the outcome is written when it is done (never in the middle of an answer). Fetching a provider's model list, installing and signing in to Tailscale and stopping the bridge show on the same line; a message typed meanwhile shows as "1 queued", and Esc takes it back.

### Fixed

- Quitting right after `/update` stops the update at once (it used to be able to run the whole clone and pip first), and quitting while a `/bridge` never comes up stops it instead of waiting out its two-minute start timeout.
- The Windows installer stops before changing anything while KaroX runs (it used to replace part of the files and then fail).
- In inline mode, lines from background work no longer write through the line being typed.

## [6.0.0b4] — December 2026

Fourth beta: a first start without an API key, through `/bridge`.

### Added

- First start without an API key: the setup lists "No API key: use ChatGPT or Claude in the browser". The chat opens with `/bridge` typed in; a task or a model command before a model exists says how to add one, and `/setup` makes its choice the chat's model.
- The first setup opens with a short welcome, says where each provider's key comes from, and has an "Ollama on this computer" entry; a saved server on this computer is not asked for a key again.

### Fixed

- Leaving the first-start setup with Esc no longer closes KaroX with exit code 2: the chat opens without a model (Ctrl+D still quits).
- `karox uninstall`, `karox update`, `--version` and `--help` work with a broken config.toml, also one that Windows PowerShell 5 saved as UTF-16.
- A direct `/bridge` (ChatGPT's model runs the tools) no longer passes the chat model's API key to its process; only the agent bridge, which talks to that model, gets it.
- A `--resume` that finds nothing is said once; the chat then starts a new session instead of failing again on the next command.

## [6.0.0b3] — December 2026

Third beta: one-line install and uninstall, a guided `/bridge`, and sturdier tool calls.

### Added

- One-line install: `irm https://raw.githubusercontent.com/kar0777/KaroX/main/install.ps1 | iex` (Windows) or `curl -LsSf https://raw.githubusercontent.com/kar0777/KaroX/main/install.sh | sh` (macOS, Linux). It installs uv when it is missing (uv brings Python 3.12+), then the newest release, and says what to type next. The same line updates.
- `karox uninstall` (and `uninstall.ps1` / `uninstall.sh` for a KaroX that no longer starts): removes the program, older venv installs with their launchers, and the data folder; it lists everything, stops a running KaroX or `/bridge`, and asks once (`--keep-data`, `--yes`).
- `/bridge` without Tailscale offers to install it (winget on Windows, Homebrew on macOS; Linux gets the commands), then to sign in, opening the login link, and points to the one DNS setting that may be left.
- Tool calls that a host leaves in the reply text instead of parsing them (DeepSeek DSML, DeepSeek tool tokens, `<tool_call>` tags of Qwen, Hermes and GLM) are recovered as real calls; before, the agent took them for its final answer and stopped.

### Changed

- The README quickstart is "type `karox`": the chat asks for the provider, the model and the key. The welcome line mentions `/bridge`.
- Benchmark claims in the README are the ones that hold across runs: a tie on solves, much less memory, lower cost than Claude Code.
- `todo_write` answers in one line; shell output keeps 12k characters inline with more of the tail; the spill notice names long lines.

### Fixed

- Changes the agent committed stay visible to the progress guard, the review and the run diff.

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
