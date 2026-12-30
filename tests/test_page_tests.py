"""browser action=test: a file of page tests in Playwright's words, run by KaroX."""

# ruff: noqa: E501  (the tests' JavaScript)
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

from karox6.core.prompt import BASE_PROMPT, FINAL_CHECK_PROMPT, PAGE_TESTS_RULE, with_page_tests
from karox6.tools.base import ToolContext, ToolResult
from karox6.tools.browser import find_browser
from karox6.tools.files import FileTracker
from karox6.tools.jobs import JobManager
from karox6.tools.shell import detect_shell
from karox6.tools.web import BrowserTool

browser = find_browser()
needs_browser = pytest.mark.skipif(not browser, reason="no Chrome or Edge here")

PAGE = """<!doctype html><meta charset=utf-8><title>List</title>
<style>#box{position:absolute;left:300px;top:300px;width:60px;height:60px;background:red}
#far{position:absolute;top:3000px} #under{position:absolute;left:600px;top:40px}
#cover{position:absolute;left:590px;top:30px;width:200px;height:60px;background:#eee}</style>
<label>Name <input id=name></label> <button id=add>Add</button>
<label><input type=checkbox id=done> Done</label>
<select id=kind><option value=a>Apple</option><option value=b>Pear</option></select>
<input type=date id=day><ul id=list></ul><p id=sum></p><div id=box></div>
<button id=far>Far away</button><button id=under>Under</button><div id=cover></div>
<button id=ask>Delete all</button><p id=keys></p>
<script>
const $ = id => document.getElementById(id);
let items = JSON.parse(localStorage.items || '[]');
function draw() { $('list').innerHTML = items.map(i => `<li>${i} <button>x</button></li>`).join('');
  $('sum').textContent = items.length + ' items'; localStorage.items = JSON.stringify(items); }
$('add').onclick = () => { items.push($('name').value); $('name').value = ''; draw(); };
$('list').onclick = e => { if (e.target.tagName !== 'BUTTON' || !e.isTrusted) return;
  items.splice([...$('list').children].indexOf(e.target.parentNode), 1); setTimeout(draw, 200); };
$('ask').onclick = () => { if (confirm('Sure?')) { items = []; draw(); } };
addEventListener('keydown', e => { $('keys').textContent += (e.shiftKey ? 'S+' : '') + e.key + ' '; });
let from = null; const box = $('box');
box.onpointerdown = e => { from = [e.clientX - box.offsetLeft, e.clientY - box.offsetTop]; };
onpointermove = e => { if (from) { box.style.left = e.clientX - from[0] + 'px'; box.style.top = e.clientY - from[1] + 'px'; } };
onpointerup = () => { from = null; };
draw();
</script>"""


trackers: list[FileTracker] = []  # what each run's model is known to have read


def run(workspace: Path, *calls: dict[str, object]) -> list[ToolResult]:
    assert browser
    ctx = ToolContext(
        workspace=workspace,
        session_dir=workspace / "session",
        files=FileTracker(workspace),
        jobs=JobManager(),
        shell=detect_shell(),
    )
    trackers.append(ctx.files)
    tool = BrowserTool(browser, workspace / "home", page_tests=True)

    async def go() -> list[ToolResult]:
        try:
            return [await tool.run({"action": "test", **call}, ctx) for call in calls]
        finally:
            await tool.close()

    return asyncio.run(go())


def test_the_action_is_offered_only_when_asked_for(tmp_path: Path):
    plain, tests = (BrowserTool("chrome", tmp_path, page_tests=on) for on in (False, True))
    assert "test" not in plain.parameters["properties"]["action"]["enum"]
    assert "test" in tests.parameters["properties"]["action"]["enum"]
    assert "Playwright" in tests.description
    assert "Playwright" not in plain.description


@needs_browser
def test_tests_in_playwrights_words_pass_on_a_page_that_works(tmp_path: Path):
    (tmp_path / "index.html").write_text(PAGE, encoding="utf-8")
    code = r"""
import { test, expect } from '@playwright/test';
const add = async (page, name) => { await page.fill('#name', name); await page.click('#add'); };
test.beforeEach(async ({ page }) => { await page.goto('file:///index.html'); });
test.describe('list', () => {
  test('adds and counts', async ({ page }) => {
    await add(page, 'milk'); await add(page, 'bread');
    await expect(page.locator('#list li')).toHaveCount(2);
    await expect(page.locator('#sum')).toHaveText('2 items');
    await expect(page.locator('#list li')).toContainText(['milk', 'bread']);
    await page.fill('#name', 'typed'); await page.reload();
    await expect(page.locator('#name')).toHaveValue('');
    if (!await page.getByText('milk').count()) await page.reload(); // kept
    await expect(page.getByText('milk')).toBeVisible(); // kept
  });
  test('starts empty again', async ({ page }) => { expect(await page.locator('li').count()).toBe(0); });
  test('waits for what comes later', async ({ page }) => {
    await add(page, 'milk'); await add(page, 'eggs');
    await page.locator('li:has-text("milk") button').click();
    await expect(page.locator('li')).toHaveCount(1);
    await expect(page.locator('li').first()).toContainText('eggs');
  });
});
test('fields', async ({ page }) => {
  await page.getByLabel('Name').fill('Ann');
  expect(await page.inputValue('#name')).toBe('Ann');
  await page.locator('#name').press('End'); await page.keyboard.type('a');
  await expect(page.locator('#name')).toHaveValue('Anna');
  await page.getByLabel('Done').check(); await expect(page.locator('#done')).toBeChecked();
  await page.selectOption('#kind', 'Pear'); await expect(page.locator('#kind')).toHaveValue('b');
  await page.fill('#day', '2026-02-03'); await expect(page.locator('#day')).toHaveValue('2026-02-03');
  await page.getByRole('button', { name: 'Far away' }).click();
  expect(await page.evaluate(() => scrollY)).toBeGreaterThan(1000);
  expect(await page.evaluate(n => n * 3, 0.1)).toBeCloseTo(0.3);
  expect(await page.locator('#kind').evaluate((el, n) => [el.id, el.options.length + n, items.length], 1)).toEqual(['kind', 3, 0]);
  expect(await page.locator('option').evaluateAll(all => all.map(el => el.value))).toEqual(['a', 'b']);
});
test('mouse, keys and window', async ({ page }) => {
  await page.mouse.move(330, 330); await page.mouse.down(); await page.mouse.move(430, 380, { steps: 5 }); await page.mouse.up();
  const box = await page.locator('#box').boundingBox();
  expect([box.x, box.y]).toEqual([400, 350]);
  await page.keyboard.down('Shift'); await page.keyboard.press('ArrowLeft'); await page.keyboard.up('Shift');
  await page.keyboard.press('KeyA');
  await expect(page.locator('#keys')).toHaveText('S+Shift S+ArrowLeft a');
  await page.setViewportSize({ width: 375, height: 700 });
  expect(await page.evaluate(() => innerWidth)).toBe(375);
  expect(await page.evaluate(() => matchMedia('(prefers-color-scheme: light)').matches)).toBeTruthy();
  await page.emulateMedia({ colorScheme: 'dark' });
  expect(await page.evaluate(() => matchMedia('(prefers-color-scheme: dark)').matches)).toBeTruthy();
});
test('values and the page\'s own drag and drop', async ({ page }) => {
  expect(await page.evaluate(() => null)).toBeNull();
  expect(await page.evaluate(() => {})).toBeUndefined();
  expect(await page.evaluate('0/0')).toBeNaN();
  expect(['b', { n: 3, s: 'abc' }, 'a']).toEqual(expect.arrayContaining(['a', { n: expect.any(Number), s: expect.stringContaining('bc') }]));
  expect({ n: 1, m: 2 }).not.toEqual(expect.objectContaining({ n: 2 }));
  expect((await page.evaluate(() => document.getElementById('box').getBoundingClientRect())).width).toBe(60);
  expect(await page.evaluate(() => document.hasFocus())).toBe(true);
  await page.emulateMedia({ media: 'print' });
  expect(await page.evaluate(() => matchMedia('print').matches)).toBe(true);
  await page.evaluate(() => { document.body.innerHTML = '<p id=a draggable=true>drag me</p><p id=b>here</p>'; const b = document.getElementById('b');
    document.getElementById('a').ondragstart = e => e.dataTransfer.setData('text/plain', 'moved'); b.ondragover = e => e.preventDefault(); b.ondrop = e => { b.textContent += e.dataTransfer.getData('text/plain') + ' '; }; });
  const [a, b] = [await page.locator('#a').boundingBox(), await page.locator('#b').boundingBox()];
  await page.mouse.move(a.x + 9, a.y + 5); await page.mouse.down(); await page.mouse.move(b.x + 9, b.y + 5, { steps: 6 }); await page.mouse.up();
  await expect(page.locator('#b')).toHaveText('heremoved');
  await page.dragAndDrop('#a', '#b'); await expect(page.locator('#b')).toHaveText('heremoved moved');
});
test('under a header that stays', async ({ page }) => {
  await page.evaluate(() => { document.body.innerHTML = '<div id=s style="height:200px;overflow:auto"><div style="position:sticky;top:0;height:50px;background:#eee">head</div>' +
    [...Array(30).keys()].map(n => `<p id=p${n} style="margin:0;height:30px">${n}</p>`).join('') + '</div><b id=got></b>'; document.getElementById('s').onclick = e => { document.getElementById('got').textContent = e.target.id; };
    document.getElementById('s').scrollTop = 335; });
  await page.click('#p10'); await expect(page.locator('#got')).toHaveText('p10');
});
test('a download', async ({ page }) => {
  await page.evaluate(() => { const a = document.createElement('a'); a.id = 'csv'; a.download = 'x.csv'; a.textContent = 'CSV'; a.href = URL.createObjectURL(new Blob(['a;b\\nä;2'])); document.body.prepend(a); });
  const [file] = await Promise.all([page.waitForEvent('download'), page.click('#csv')]);
  expect(file.suggestedFilename()).toBe('x.csv');
  const fs = require('fs'); expect(fs.readFileSync(await file.path(), 'utf8')).toBe('a;b\\nä;2');
});
test('dialogs', async ({ page }) => {
  await add(page, 'milk');
  await page.click('#ask'); await expect(page.locator('li')).toHaveCount(1);
  const asked = page.waitForEvent('dialog'); const click = page.click('#ask');
  const d = await asked; expect(d.message()).toBe('Sure?'); await d.dismiss(); await click; await expect(page.locator('li')).toHaveCount(1);
  page.on('dialog', d => d.accept());
  await page.click('#ask'); await expect(page.locator('li')).toHaveCount(0);
});
test('storage set before the page', async ({ page }) => {
  await page.addInitScript(() => { localStorage.items = '["old"]'; });
  await page.goto('/'); await expect(page.locator('li')).toHaveCount(1);
});
"""
    if sys.platform != "win32":
        # Chrome 159 on Linux shows a file:// page its old localStorage after 3 of 100 reloads
        # (plain Playwright, too: 33 of 1063; over http 0 of 379; seen once on macOS and once on Windows, hence the second reload).
        code = "\n".join(line for line in code.split("\n") if "// kept" not in line)
    few = "test('few', async ({ page }) => { await page.locator('#add').dispatchEvent('click'); await expect(page.locator('li')).toHaveCount(1); });"
    call = {"url": "index.html", "code": code}
    first, trial, again = run(tmp_path, call, {"code": few}, {})
    assert "1 of 1 page tests passed" in trial.content, trial.content
    assert "A trial: the 10 tests kept in" in trial.content
    assert trackers[-1].check_fresh(tmp_path / "session" / "page.test.js") is None
    assert "10 of 10 page tests passed" in first.content, first.content
    assert "session/page.test.js" in first.content
    assert first.meta["page_tests"] is True
    assert again.content.startswith("10 of 10 page tests passed")
    assert "page.test.js" not in again.content


HASH_PAGE = """<!doctype html><meta charset=utf-8><select id=region><option value="">All<option value=east>East<option value=west>West</select>
<p id=got></p><p id=how></p><div style="height:3000px"></div><p id=low>low</p><script>
const region = document.getElementById('region');
function show(how) { region.value = new URLSearchParams(location.hash.slice(1)).get('region') || ''; how && (document.getElementById('how').textContent = how);
  document.getElementById('got').textContent = 'region ' + (region.value || 'all'); }
region.onchange = () => setTimeout(() => { history.replaceState(null, '', '#region=' + region.value); show(); }, 150);
onhashchange = () => show('changed'); show('opened ' + location.search);
</script>"""


@needs_browser
def test_goto_opens_the_address_it_is_given(tmp_path: Path):
    (tmp_path / "index.html").write_text(HASH_PAGE, encoding="utf-8")
    (tmp_path / "other.html").write_text("<title>Other</title><p id=got>other</p>", "utf-8")
    code = r"""const path = require('path');
import { pathToFileURL } from 'node:url';
const FILE = 'file://' + process.cwd() + '/index.html';
const got = page => page.innerText('#got'), how = page => page.innerText('#how');
test('a first address with its #part', async ({ page }) => {
  await page.goto(FILE + '#region=east');
  expect([await got(page), await how(page)]).toEqual(['region east', 'opened']);
  expect(page.url()).toContain('index.html#region=east');
  await page.goto(FILE + '#region=west');
  expect([await got(page), await how(page)]).toEqual(['region west', 'changed']);
  await page.goto(FILE + '#region=west');  // the same address: Chrome stays on the page
  expect(await how(page)).toBe('changed');
});
test('the address follows the page', async ({ page }) => {
  await page.goto(FILE); await page.selectOption('#region', 'east'); await page.waitForTimeout(300);
  expect(page.url()).toMatch(/#region=east$/); await page.waitForURL(/east/); await page.reload();
  expect(await got(page)).toBe('region east');
  await page.selectOption('#region', 'west'); await page.waitForURL('**/index.html#region=west');
});
test('short and made-up addresses', async ({ page }) => {
  await page.goto('/?a=1#region=west'); expect([await got(page), await how(page)]).toEqual(['region west', 'opened ?a=1']);
  await page.goto('http://localhost:3000/#region=east'); expect(await got(page)).toBe('region east');
  await page.goto(pathToFileURL(path.resolve(__dirname, 'index.html')).href); expect(await got(page)).toBe('region all');
  await page.goto('other.html'); expect(await got(page)).toBe('other'); expect(await page.title()).toBe('Other');
});
test('outside the window', async ({ page }) => { const box = await page.locator('#low').boundingBox(); await page.mouse.move(box.x + 2, box.y + 2); });
test('a function that is not called', async ({ page }) => { expect(page.url).toContain('index'); });
test('no such page', async ({ page }) => { await page.goto('missing.html'); expect(await page.title()).toBe('x'); });
"""
    (result,) = run(tmp_path, {"url": "index.html", "code": code})
    said = result.content
    assert "3 of 6 page tests passed" in said, said
    assert "is outside the window of" in said
    assert "got a function: it is not called" in said
    assert "missing.html: there is no such file" in said


@needs_browser
def test_a_failure_says_what_was_expected_and_where(tmp_path: Path):
    (tmp_path / "index.html").write_text(PAGE, encoding="utf-8")
    code = r"""test('wrong number', async ({ page }) => {
  expect(1 + 1, 'sum').toBe(3);
});
test('wrong text', async ({ page }) => {
  await expect(page.locator('#sum')).toHaveText('5 items');
});
test('not awaited', async ({ page }) => { expect(page.locator('#sum')).toHaveText('6 items'); });
test('covered', async ({ page }) => { await page.click('#under'); });
test('missing', async ({ page }) => { await page.click('#nope'); });
test('unknown', async ({ page }) => { await page.pdf(); });
test('several', async ({ page }) => { expect.soft(1).toBe(2); expect.soft('a').toBe('b'); });
test('page error', async ({ page }) => { await page.evaluate(() => { setTimeout(() => { throw new Error('boom'); }, 0); }); await page.waitForTimeout(100); });
test('good', async ({ page }) => { console.log('sum', await page.innerText('#sum'), { a: 1 }); await expect(page.locator('#sum')).not.toHaveText('5 items'); });
"""
    (result,) = run(tmp_path, {"url": "index.html", "code": code})
    said = result.content
    assert "1 of 9 page tests passed" in said, said
    assert 'FAILED "wrong number": line 2: sum: expected 3, got 2' in said
    assert 'line 5: #sum: expected text "5 items", got "0 items"' in said
    assert '"6 items"' in said
    assert "covered by" in said
    assert "#nope: nothing on the page matches it" in said
    assert "page.pdf is not available here" in said
    assert "expected 2, got 1 |" in said
    assert "boom" in said
    assert 'FAILED "good"' not in said
    assert 'LOG "good": sum 0 items {"a":1}' in said
    assert result.meta["page_tests"] is False


@needs_browser
def test_a_test_that_has_failed_does_not_take_long_any_more(tmp_path: Path):
    (tmp_path / "index.html").write_text(PAGE, encoding="utf-8")
    code = r"""test('all wrong', async ({ page }) => {
  const took = [];
  for (let n = 1; n < 9; n++) {
    const start = Date.now();
    await expect.soft(page.locator('#sum')).toHaveText(n + ' things');
    took.push(Date.now() - start);
    console.log(n, 'done', n === 2 ? 'second is ' + (took[1] < took[0] - 500 ? 'shorter' : took) : '');
  }
});
"""
    (result,) = run(tmp_path, {"url": "index.html", "code": code})
    assert "second is shorter" in result.content, result.content
    assert "5 things" in result.content
    assert "4 done" in result.content
    assert "5 done" not in result.content  # five failures are told, so it ends there


@needs_browser
def test_a_page_that_breaks_as_it_opens_is_said_once(tmp_path: Path):
    broken = PAGE.replace(
        "draw();\n</script>", "function start() {\n  none.x = 1;\n}\nstart();\n</script>"
    )
    (tmp_path / "index.html").write_text(broken, encoding="utf-8")
    (tmp_path / "list.test.js").write_text(
        "test('a', async () => {});\ntest.only('b', async () => { expect(1).toBe(2); });", "utf-8"
    )
    call = {"url": "index.html", "code": "list.test.js"}
    (result,) = run(tmp_path, call)
    line = broken.splitlines().index("  none.x = 1;") + 1
    assert "no test was run" in result.content, result.content
    assert "list.test.js: change them there" in result.content
    assert (
        f"none is not defined (at start index.html:{line} < index.html:{line + 2})"
        in result.content
    )
    (tmp_path / "index.html").write_text(PAGE, encoding="utf-8")
    named, again = run(tmp_path, call, {})
    assert "0 of 1 page tests passed" in named.content, named.content
    assert "1 skipped" in named.content
    assert "list.test.js" in named.content
    assert "0 of 1 page tests passed" in again.content


@needs_browser
def test_a_hanging_test_does_not_take_the_others_with_it(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("karox6.browser.page_tests.TEST_LIMIT_S", 1.5)
    (tmp_path / "index.html").write_text(PAGE, encoding="utf-8")
    code = """test('stuck test', async () => { for (;;) {} });
test('stuck page', async ({ page }) => { await page.evaluate(() => { for (;;) {} }); });
test('good', async ({ page }) => { await expect(page.locator('#sum')).toHaveText('0 items'); });
"""
    (result,) = run(tmp_path, {"url": "index.html", "code": code})
    assert "1 of 3 page tests passed" in result.content, result.content
    assert '"good"' not in result.content


@needs_browser
def test_tests_stay_on_local_pages(tmp_path: Path):
    (tmp_path / "index.html").write_text(PAGE, encoding="utf-8")
    away = """test('away', async ({ page }) => {
  await page.evaluate("location = 'http://192.0.2.1/'");
  for (let n = 0; n < 60; n++) { await page.waitForTimeout(100); await page.title(); }
});"""
    remote, nothing, broken, empty, left = run(
        tmp_path,
        {"url": "https://example.com", "code": away},
        {"url": "index.html"},
        {"url": "index.html", "code": "test('x', async () => {\n  let 5;\n});"},
        {"url": "index.html", "code": "const x = 1;"},
        {"url": "index.html", "code": away},
    )
    assert "local pages only" in remote.content
    assert "needs code=" in nothing.content
    assert "the test file: line 2" in broken.content
    assert "no test(" in empty.content
    assert "0 of 1 page tests passed" in left.content, left.content


def test_the_prompt_asks_for_page_tests_only_with_the_flag():
    for base in (BASE_PROMPT, FINAL_CHECK_PROMPT):
        assert "page tests" not in base
        verify, _, rest = with_page_tests(base).partition("\n\n# Efficiency")
        assert verify.endswith(PAGE_TESTS_RULE)
        assert rest


@needs_browser
def test_a_file_of_one_test_is_not_given_to_the_next(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text(PAGE, encoding="utf-8")
    get = "const a = document.createElement('a'); a.download = 'x.csv'; a.href = URL.createObjectURL(new Blob(['1'])); a.click();"
    code = f"""
test('downloads and does not look', async ({{ page }}) => {{
  await page.evaluate(() => {{ {get} }}); await page.waitForTimeout(1000); }});
test('waits for a file that never comes', async ({{ page }}) => {{
  await page.waitForEvent('download'); }});
"""
    (result,) = run(tmp_path, {"url": "index.html", "code": code})
    assert "1 of 2 page tests passed" in result.content, result.content
