"""browser action=test: a file of page tests in Playwright's words, run by KaroX."""

# ruff: noqa: E501  (the tests' JavaScript)
from __future__ import annotations

import asyncio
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


def run(workspace: Path, *calls: dict[str, object]) -> list[ToolResult]:
    assert browser
    ctx = ToolContext(
        workspace=workspace,
        session_dir=workspace / "session",
        files=FileTracker(workspace),
        jobs=JobManager(),
        shell=detect_shell(),
    )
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
    await page.reload();
    await expect(page.getByText('milk')).toBeVisible();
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
  await page.emulateMedia({ colorScheme: 'dark' });
  expect(await page.evaluate(() => matchMedia('(prefers-color-scheme: dark)').matches)).toBeTruthy();
});
test('values and the page\'s own drag and drop', async ({ page }) => {
  expect(await page.evaluate(() => null)).toBeNull();
  expect(await page.evaluate(() => {})).toBeUndefined();
  expect(await page.evaluate('0/0')).toBeNaN();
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
test('dialogs', async ({ page }) => {
  await add(page, 'milk');
  await page.click('#ask'); await expect(page.locator('li')).toHaveCount(1);
  page.on('dialog', d => d.accept());
  await page.click('#ask'); await expect(page.locator('li')).toHaveCount(0);
});
test('storage set before the page', async ({ page }) => {
  await page.addInitScript(() => { localStorage.items = '["old"]'; });
  await page.goto('/'); await expect(page.locator('li')).toHaveCount(1);
});
"""
    first, again = run(tmp_path, {"url": "index.html", "code": code}, {})
    assert "8 of 8 page tests passed" in first.content, first.content
    assert "session/page.test.js" in first.content
    assert first.meta["page_tests"] is True
    assert again.content.startswith("8 of 8 page tests passed")
    assert "page.test.js" not in again.content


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
test('good', async ({ page }) => { await expect(page.locator('#sum')).not.toHaveText('5 items'); });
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
    assert '"good"' not in said
    assert result.meta["page_tests"] is False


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
  await page.waitForTimeout(500);
  await page.title();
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
