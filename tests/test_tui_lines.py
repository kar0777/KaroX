"""What a chat writes while the agent works."""

from __future__ import annotations

import asyncio

from tests.scripted import ScriptedProvider, Turn
from tests.tui_kit import FakeTerm, make_app

from karox6 import update_process, update_version


def test_update_rejects_a_typo_instead_of_installing(tmp_path, monkeypatch):
    """`/update chek` used to mean force=False check_only=False — a full network install."""
    from karox6 import update

    ran = []
    monkeypatch.setattr(update, "run_update", lambda *a, **k: ran.append((a, k)))
    term = FakeTerm(["/update chek", "/quit"])
    app, _ = make_app(tmp_path, [], term)
    asyncio.run(app.run())
    assert ran == []
    assert "unknown /update argument 'chek'" in term.text
    assert "/update check or /update force" in term.text


def test_update_paints_no_terminal_controls(tmp_path, monkeypatch):
    """Updater output is remote bytes (commit subjects, pip/git stderr, versions): the
    progress callback and the error line must not let CSI/OSC reach the terminal."""
    from karox6 import update

    def hostile(source, out, **_kwargs):
        out("fetching \x1b]8;;https://evil.test\x1b\\repo\x1b[2J")
        raise update_process.UpdateError(
            "git said:\n  \x1b[31mfatal\x1b[0m\n  \x1b]0;pwned\x07 boom"
        )

    monkeypatch.setattr(update, "run_update", hostile)
    term = FakeTerm(["/update", "/quit"])
    app, _ = make_app(tmp_path, [], term)
    asyncio.run(app.run())
    body = term.text.split("Type a task to start.", 1)[-1]
    assert "\x1b" not in body
    assert "\x07" not in body
    assert "  fetching repo\n" in body
    assert "update failed: git said:\n  fatal\n   boom" in body


def test_quit_aborts_a_running_update(tmp_path, monkeypatch):
    """The updater's child processes (a 600s clone, a 900s pip) used to keep the process
    hung after a quit: close() must call update_process.abort() while an update is in flight."""

    aborted = []
    monkeypatch.setattr(update_process, "abort", lambda: aborted.append(True))
    term = FakeTerm()
    app, _ = make_app(tmp_path, [], term)
    app.updates.running = True  # /update is running in its executor thread
    asyncio.run(app.close())
    assert aborted == [True]


def test_the_models_words_stand_apart_from_the_tool_lines(tmp_path):
    term = FakeTerm(["look", "/quit"])
    turns = [
        Turn(text="Let me look first.", calls=[("read", {"file_path": "notes.txt"})]),
        Turn(text="It says alpha."),
    ]
    app, _ = make_app(tmp_path, turns, term)
    (tmp_path / "ws" / "notes.txt").write_text("alpha\n")
    assert asyncio.run(app.run()) == 0
    text = term.text
    words = text.index("Let me look first.")
    tool = text.index("read notes.txt")
    between = text[words + len("Let me look first.") : tool]
    assert between.count("\n") >= 2  # a blank line before what the model ran
    assert "It says alpha." in text


def test_skills_and_slash_commands_in_the_chat(tmp_path, monkeypatch):
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "nobody"))
    monkeypatch.setenv("HOME", str(tmp_path / "nobody"))
    ws = tmp_path / "ws"
    skill = ws / ".karox" / "skills" / "fix-bugs"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: fix-bugs\ndescription: find and fix\n---\nHunt.\n")
    (ws / ".karox" / "commands").mkdir()
    (ws / ".karox" / "commands" / "ship.md").write_text("Ship $ARGUMENTS today.\n")
    term = FakeTerm(["/skills", "/ship v2", "/fix-bugs the parser", "/fix-bug", "/quit"])
    app, provider = make_app(tmp_path, [Turn(text="shipped"), Turn(text="fixed")], term)
    app.config.skills = True
    asyncio.run(app.run())
    assert "/fix-bugs" in term.text
    assert "/ship" in term.text
    sent = [r.messages[-1].content for r in provider.requests]
    assert "Ship v2 today." in sent[0]
    assert "Hunt." in sent[1]
    assert sent[1].endswith("Arguments: the parser")
    assert "did you mean" in term.text  # /fix-bug is close to /fix-bugs


def test_the_same_retry_reason_is_written_once(tmp_path):
    from karox6.core import events as ev

    term = FakeTerm([])
    app, _ = make_app(tmp_path, [], term)
    for attempt in (1, 2, 3):
        app.view.show(ev.Retry(attempt=attempt, delay_s=10, error="HTTP 429 busy"))
    app.view.show(ev.Retry(attempt=4, delay_s=10, error="HTTP 503 down"))
    app.view.show(ev.UsageUpdate(step=1, usage={}, total={}, cost_usd=None, total_cost_usd=None))
    app.view.show(ev.Retry(attempt=1, delay_s=10, error="HTTP 503 down"))
    text = term.text
    assert text.count("HTTP 429 busy") == 1
    assert text.count("HTTP 503 down") == 2  # a reply came between: news again


def test_the_chat_answers_while_update_check_runs(tmp_path, monkeypatch):
    """/update used to hold the chat for its whole network check with nothing on the
    screen: now it runs beside the chat, shown as a job, and says its outcome after."""
    import time as _time

    from karox6 import update

    seen: dict[str, object] = {}

    def slow_check(source, out, **kwargs):
        out("fetching the branch")
        deadline = _time.monotonic() + 10
        while not seen.get("answered") and _time.monotonic() < deadline:
            _time.sleep(0.02)  # until the chat has answered a message meanwhile
        seen["kwargs"] = kwargs
        old = update_version.Installed("6.0.0b4", "a" * 40, "uv")
        return update.Result("current", old, "6.0.0b4", "a" * 40)

    monkeypatch.setattr(update, "run_update", slow_check)
    term = FakeTerm(["/update check", "how are you?", "/quit"])
    app, _ = make_app(tmp_path, [Turn(text="fine, thanks")], term)

    jobs_during_turn = []
    original = app._consume

    async def consume(text, label=None):
        jobs_during_turn.append([what for what, _ in app.work.jobs()])
        result = await original(text, label)
        seen["answered"] = True
        return result

    app._consume = consume
    asyncio.run(app.run())
    assert seen["kwargs"] == {"force": False, "check_only": True, "armed": True}
    [[running]] = jobs_during_turn  # one turn, one job beside it
    assert running.startswith("checking for updates")
    text = term.text
    assert "checking for updates...\n" in text  # plain mode: said in text
    assert text.index("fine, thanks") < text.index("is up to date.")
    assert "fetching the branch" not in text.replace("checking for updates: ", "")  # no step spam


def test_a_slow_step_shows_on_the_activity_line(tmp_path):
    term = FakeTerm(["/quit"])
    app, _ = make_app(tmp_path, [], term)
    changes = []
    app.work.on_jobs = lambda: changes.append([what for what, _ in app.work.jobs()])
    with app.work.busy("asking the provider for its models") as job:
        job.phase = "asking the provider for its models: 120 found"
        assert app.work.jobs()[0][0] == "asking the provider for its models: 120 found"
    assert app.work.jobs() == []
    assert changes == [["asking the provider for its models"], []]
    assert "asking the provider for its models..." not in term.text  # the line shows it


def test_without_an_activity_line_a_slow_step_is_said_in_text(tmp_path):
    term = FakeTerm(["/quit"])
    app, _ = make_app(tmp_path, [], term)  # plain mode: no on_jobs
    with app.work.busy("asking the provider for its models"):
        pass
    assert "asking the provider for its models...\n" in term.text


def test_an_answer_the_server_flags_gets_a_hint_and_its_end_notes_are_saved(tmp_path, monkeypatch):
    import json as _json

    cut = "Коротко:\n\n## Что такое VINmate\nAI-помощник покупателя. Продукт рабо"
    terse = "Готово. Проверь у себя"  # ends without a dot, yet whole: no hint
    fenced = "Вот так:\n```python\nprint(1)"  # a code block never closed
    term = FakeTerm(["look around", "and now?", "and this?", "/quit"])
    app, _ = make_app(tmp_path, [Turn(text=cut), Turn(text=terse), Turn(text=fenced)], term)
    original = ScriptedProvider.complete
    calls = []

    async def complete(self, request, on_delta=None):
        response = await original(self, request, on_delta)
        calls.append(1)
        if len(calls) == 1:
            response.provider_notes = {"response_error": {"format_error": "truncated"}}
        return response

    monkeypatch.setattr(ScriptedProvider, "complete", complete)
    asyncio.run(app.run())
    hint = "may have been cut off by the provider"
    assert term.text.count(hint) == 2  # the flagged and the fenced answer, not the terse one
    between = term.text.split("Проверь у себя", 1)[1].split("print(1)", 1)[0]
    assert hint not in between
    records = [
        _json.loads(line)
        for line in (app.session.store.dir / "session.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    usage = [r for r in records if r["kind"] == "usage"]
    assert usage[0]["provider"] == {"response_error": {"format_error": "truncated"}}
