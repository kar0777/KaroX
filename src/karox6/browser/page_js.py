# ruff: noqa: E501  (JavaScript)
"""The script KaroX puts in a page: the page as compact text with element refs, and the
helpers actions use (find an element by ref, its point on the screen, focus, select).

A page becomes one line per block of text; interactive elements sit in the lines as
``[e5] link "Docs" -> /docs``. An element keeps its ref while it stays in the document, so
two snapshots of one page differ only where the page changed. Text inside an interactive
element is its name, not repeated; a modal dialog hides the page behind it.
"""

PAGE_JS = r"""
(() => {
if (window.__karox) return;
const refOf = new WeakMap();
const byRef = new Map();
let next = 0;
let lastChange = performance.now();
try {
  new MutationObserver(() => { lastChange = performance.now(); }).observe(document, {
    subtree: true, childList: true, attributes: true, characterData: true });
} catch (e) {}

const SKIP = new Set(['SCRIPT', 'STYLE', 'NOSCRIPT', 'TEMPLATE', 'HEAD', 'META', 'LINK', 'svg', 'SVG', 'PATH']);
const ROLES = new Set(['button', 'link', 'checkbox', 'radio', 'tab', 'menuitem',
  'menuitemcheckbox', 'menuitemradio', 'option', 'switch', 'combobox', 'textbox',
  'searchbox', 'slider', 'spinbutton', 'treeitem']);
const TEXT_INPUTS = new Set(['text', 'email', 'password', 'search', 'tel', 'url', 'number',
  'date', 'datetime-local', 'month', 'week', 'time', '']);
const INLINE = new Set(['inline', 'inline-block', 'inline-flex', 'inline-grid', 'contents']);

function squash(text) { return (text || '').replace(/\s+/g, ' ').trim(); }
function clip(text, n) { return text.length > n ? text.slice(0, n - 1) + '…' : text; }
function quote(text) { return '"' + text.replace(/"/g, "'") + '"'; }

let prefix = '';  // a frame in another process: its refs are f<N>e<M>

function refFor(el) {
  let ref = refOf.get(el);
  if (!ref) { ref = prefix + 'e' + (++next); refOf.set(el, ref); }
  byRef.set(ref, new WeakRef(el));
  return ref;
}

function roleOf(el, style) {
  const explicit = (el.getAttribute('role') || '').split(' ')[0];
  if (ROLES.has(explicit)) return explicit;
  const tag = el.tagName;
  if (tag === 'A') return el.hasAttribute('href') ? 'link' : (style.cursor === 'pointer' ? 'clickable' : '');
  if (tag === 'BUTTON' || tag === 'SUMMARY') return 'button';
  if (tag === 'SELECT') return 'select';
  if (tag === 'TEXTAREA') return 'textbox';
  if (tag === 'INPUT') {
    const type = (el.getAttribute('type') || '').toLowerCase();
    if (type === 'hidden') return '';
    if (['button', 'submit', 'reset', 'image'].includes(type)) return 'button';
    if (type === 'checkbox' || type === 'radio') return type;
    if (type === 'range') return 'slider';
    if (type === 'file') return 'file';
    if (type === 'color') return 'color';
    return 'textbox';
  }
  if (el.isContentEditable && !(el.parentElement && el.parentElement.isContentEditable)) return 'textbox';
  if (style.cursor === 'pointer') {
    const parent = el.parentElement;
    const inherited = parent && getComputedStyle(parent).cursor === 'pointer';
    if (!inherited && (el.onclick || el.hasAttribute('onclick') || el.tabIndex >= 0 ||
        squash(el.innerText).length <= 80)) return 'clickable';
  }
  if (el.tabIndex >= 0 && el.hasAttribute('tabindex') && !['DIV', 'SPAN', 'SECTION', 'MAIN', 'BODY'].includes(tag)) return 'clickable';
  return '';
}

function labelledBy(el) {
  const ids = (el.getAttribute('aria-labelledby') || '').split(/\s+/).filter(Boolean);
  return squash(ids.map(id => { const n = el.ownerDocument.getElementById(id); return n ? n.innerText || n.textContent : ''; }).join(' '));
}

function nameOf(el, role) {
  let name = squash(el.getAttribute('aria-label')) || labelledBy(el);
  if (!name && (role === 'textbox' || role === 'checkbox' || role === 'radio' || role === 'select' || role === 'slider' || role === 'file' || role === 'color')) {
    if (el.labels && el.labels.length) name = squash(el.labels[0].innerText);
    if (!name) name = squash(el.getAttribute('placeholder') || el.getAttribute('title') || el.getAttribute('name') || '');
    return name;
  }
  // A password never names anything, whatever role the page gives its field.
  if (!name && el.tagName === 'INPUT') name = squash((el.type === 'password' ? '' : el.value) || el.getAttribute('alt') || el.getAttribute('title'));
  if (!name) name = squash(el.innerText);
  if (!name) {
    const img = el.querySelector && el.querySelector('img[alt]');
    const title = el.querySelector && el.querySelector('svg title');
    const titled = el.querySelector && el.querySelector('[title]');
    name = squash((img && img.getAttribute('alt')) || (title && title.textContent) ||
      el.getAttribute('title') || (titled && titled.getAttribute('title')) || '');
  }
  return name;
}

// Where a link goes, said only when it adds something: another site's host, or the path
// of a link with no name. A same-site link is clicked by its ref; its URL costs tokens.
function shortHref(el, named) {
  const raw = el.getAttribute('href') || '';
  if (!raw || raw.startsWith('#') || /^javascript:/i.test(raw)) return '';
  try {
    const url = new URL(raw, el.baseURI);
    const here = location;
    if (url.protocol === 'file:') {
      const base = here.href.slice(0, here.href.lastIndexOf('/') + 1);
      return clip(url.href.startsWith(base) ? url.href.slice(base.length) : url.pathname.split('/').pop(), 60);
    }
    if (url.origin !== here.origin) return url.host.replace(/^www\./, '');
    return named ? '' : clip(url.pathname + url.search, 40);
  } catch (e) { return named ? '' : clip(raw, 40); }
}

function token(el, role) {
  const ref = refFor(el);
  const name = clip(nameOf(el, role), 80);
  let text = '[' + ref + '] ' + role + (name ? ' ' + quote(name) : '');
  if (role === 'link') {
    const href = shortHref(el, !!name);
    if (href && href !== name && !name.toLowerCase().includes(href.toLowerCase())) text += ' -> ' + href;
  }
  if (el.tagName === 'INPUT' && role === 'textbox') {
    const type = (el.getAttribute('type') || 'text').toLowerCase();
    if (type !== 'text' && TEXT_INPUTS.has(type)) text += ' ' + type;
  }
  if (role === 'textbox' || role === 'slider' || role === 'searchbox' || role === 'spinbutton' || role === 'color') {
    const value = el.isContentEditable ? squash(el.innerText) : (el.value || '');
    if (value) text += ' value=' + (el.type === 'password' ? '"•••"' : quote(clip(squash(value), 60)));
    else if (name !== squash(el.getAttribute('placeholder')) && el.getAttribute('placeholder')) text += ' placeholder=' + quote(clip(squash(el.getAttribute('placeholder')), 40));
  }
  if (role === 'checkbox' || role === 'radio' || role === 'switch') {
    const on = el.tagName === 'INPUT' ? el.checked : el.getAttribute('aria-checked') === 'true';
    text += on ? ' checked' : ' unchecked';
  }
  if (role === 'select') {
    const chosen = el.selectedOptions && el.selectedOptions[0];
    if (chosen) text += ' = ' + quote(clip(squash(chosen.text), 40));
    text += ' (' + el.options.length + ' options)';
  }
  if (role === 'file' && el.files && el.files.length) text += ' (' + el.files.length + ' file(s) chosen)';
  const expanded = el.getAttribute('aria-expanded');
  if (expanded) text += expanded === 'true' ? ' expanded' : ' collapsed';
  if (el.getAttribute('aria-selected') === 'true' || el.getAttribute('aria-current')) text += ' selected';
  if (el.disabled || el.getAttribute('aria-disabled') === 'true') text += ' disabled';
  // Only where typing goes: a focus mark on buttons would change at every click.
  if (el === el.ownerDocument.activeElement && role === 'textbox') text += ' focused';
  return text;
}

function frameOffset(el) {
  let x = 0, y = 0;
  let view = el.ownerDocument.defaultView;
  while (view && view !== window) {
    const frame = view.frameElement;
    if (!frame) break;
    const r = frame.getBoundingClientRect();
    x += r.left + frame.clientLeft; y += r.top + frame.clientTop;
    view = frame.ownerDocument.defaultView;
  }
  return [x, y];
}

function visible(el) {
  if (el.checkVisibility && !el.checkVisibility({ opacityProperty: true, visibilityProperty: true })) return false;
  return true;
}

function snapshot(opts) {
  opts = opts || {};
  const lines = [];
  let buffer = [];
  let block = null;
  let prefix = '';

  function flush() {
    const text = squash(buffer.join(' '));
    if (text) {
      let y = 0;
      if (block) { const r = block.getBoundingClientRect(); y = r.top + frameOffset(block)[1] + scrollY; }
      lines.push({ text: clip(prefix + text, 400), y });
    }
    buffer = []; prefix = '';
  }

  let inLabel = 0;  // inside a <label> that names its control: the name is already there

  function walk(node) {
    const children = node.shadowRoot ? [...node.shadowRoot.childNodes, ...node.childNodes] : node.childNodes;
    for (const child of children) {
      if (child.nodeType === 3) { const t = child.textContent; if (!inLabel && t && t.trim()) buffer.push(t); continue; }
      if (child.nodeType !== 1) continue;
      const el = child;
      if (SKIP.has(el.tagName) || el.getAttribute('aria-hidden') === 'true') continue;
      if (el.tagName === 'LABEL' && el.control && !el.control.getAttribute('aria-label') && el.control.labels && el.control.labels[0] === el) {
        const style = getComputedStyle(el);
        if (style.display === 'none') continue;
        if (!INLINE.has(style.display)) { flush(); block = el; }
        inLabel++; try { walk(el); } finally { inLabel--; }
        continue;
      }
      const style = getComputedStyle(el);
      if (style.display === 'none' || style.visibility === 'hidden' || style.visibility === 'collapse') continue;
      if (!visible(el)) continue;
      if (el.tagName === 'IFRAME' || el.tagName === 'FRAME') {
        let doc = null;
        try { doc = el.contentDocument; } catch (e) {}
        const r = el.getBoundingClientRect();
        if (r.width < 20 || r.height < 20) continue;  // trackers and hidden helpers
        flush();
        if (doc && doc.body) { block = el; walk(doc.body); flush(); }
        else {
          // Another site's frame runs in its own process: KaroX reads it separately and
          // puts its lines under this one.
          let host = '';
          try { host = new URL(el.src, location.href).host; } catch (e) {}
          buffer.push('[' + refFor(el) + '] frame ' + quote(host || 'embedded page'));
          block = el; flush();
        }
        continue;
      }
      const role = roleOf(el, style);
      if (role) {
        const r = el.getBoundingClientRect();
        const tiny = r.width < 1 || r.height < 1;
        const label = tiny && el.labels && el.labels[0];
        if (tiny && !label && role !== 'checkbox' && role !== 'radio' && role !== 'file') continue;
        if (!block) block = el;
        buffer.push(token(el, role));
        continue;
      }
      if (INLINE.has(style.display)) { if (!block) block = el; walk(el); continue; }
      if (style.display === 'table-cell') { if (buffer.length) buffer.push('|'); if (!block) block = el; walk(el); continue; }
      flush();
      block = el;
      const tag = el.tagName;
      const level = /^H([1-6])$/.exec(tag);
      const ariaLevel = el.getAttribute('role') === 'heading' ? (el.getAttribute('aria-level') || '2') : '';
      if (level || ariaLevel) prefix = '#'.repeat(Number(level ? level[1] : ariaLevel)) + ' ';
      else if (tag === 'LI') prefix = '- ';
      else if (tag === 'DIALOG' || el.getAttribute('role') === 'dialog' || el.getAttribute('role') === 'alertdialog') {
        lines.push({ text: '## dialog ' + quote(clip(squash(el.getAttribute('aria-label')) || labelledBy(el), 60)), y: el.getBoundingClientRect().top + scrollY });
      }
      walk(el);
      flush();
      block = null;
    }
  }

  let root = document.body || document.documentElement;
  let modal = null;
  for (const candidate of document.querySelectorAll('dialog[open], [aria-modal="true"]')) {
    if (visible(candidate) && candidate.getBoundingClientRect().width > 0) modal = candidate;
  }
  if (modal && !opts.all) {
    lines.push({ text: '(a modal dialog covers the page; only the dialog is shown)', y: 0 });
    flush(); block = modal; walk(modal); flush();
  } else if (root) { walk(root); flush(); }

  let shown = lines;
  let above = 0, below = 0;
  const max = opts.max || 6000;
  if (opts.find) {
    const words = String(opts.find).toLowerCase();
    shown = lines.filter(l => l.text.toLowerCase().includes(words));
  }
  const total = shown.reduce((n, l) => n + l.text.length + 1, 0);
  if (total > max) {
    let start = 0;
    if (!opts.find) {
      start = shown.findIndex(l => l.y >= scrollY - 50);
      if (start < 0) start = 0;
      start = Math.max(0, start - 3);
    }
    let used = 0, end = start;
    while (end < shown.length && used + shown[end].text.length + 1 <= max) { used += shown[end].text.length + 1; end++; }
    above = start; below = shown.length - end;
    shown = shown.slice(start, end);
  }
  const doc = document.documentElement;
  return {
    title: document.title, url: location.href, lines: shown.map(l => l.text),
    above, below, matches: opts.find ? lines.filter(l => l.text.toLowerCase().includes(String(opts.find).toLowerCase())).length : null,
    scrollY: Math.round(scrollY), height: Math.round(Math.max(doc.scrollHeight, document.body ? document.body.scrollHeight : 0)),
    viewport: [innerWidth, innerHeight], modal: !!modal,
  };
}

function element(ref) {
  const weak = byRef.get(ref);
  const el = weak && weak.deref();
  return el && el.isConnected ? el : null;
}

const ACTS = 'button, a[href], label, summary, [role=button], [role=link], [role=menuitem]';
function describe(el) {
  if (!el || el.nodeType !== 1) return 'nothing';
  const ref = refOf.get(el);
  const role = roleOf(el, getComputedStyle(el)) || el.tagName.toLowerCase();
  const name = clip(nameOf(el, role), 60);
  // a span or icon inside a button: a click on it is a click on the button
  const owner = el.parentElement && el.parentElement.closest(ACTS);
  return (ref ? '[' + ref + '] ' : '') + role + (name ? ' ' + quote(name) : '') +
    (owner && !el.matches(ACTS) ? ' in ' + describe(owner) : '');
}

function point(ref) {
  let el = element(ref);
  if (!el) return { error: 'stale' };
  let r = el.getBoundingClientRect();
  if ((r.width < 1 || r.height < 1) && el.labels && el.labels[0]) { el = el.labels[0]; }
  el.scrollIntoView({ block: 'center', inline: 'center', behavior: 'instant' });
  r = el.getBoundingClientRect();
  if (r.width < 1 || r.height < 1) return { error: 'invisible' };
  const [ox, oy] = frameOffset(el);
  const fx = r.left + Math.min(r.width / 2, 40 + r.width / 4), fy = r.top + r.height / 2;
  const hit = el.ownerDocument.elementFromPoint(fx, fy);
  const covered = hit && hit !== el && !el.contains(hit) && !(hit.contains && hit.contains(el)) ? describe(hit) : '';
  return { x: fx + ox, y: fy + oy, covered };
}

function focus(ref) {
  const el = element(ref);
  if (!el) return 'stale';
  el.scrollIntoView({ block: 'center', inline: 'center', behavior: 'instant' });
  el.focus();
  if ('select' in el && typeof el.select === 'function' && el.tagName !== 'SELECT') { try { el.select(); } catch (e) {} }
  else if (el.isContentEditable) {
    const range = document.createRange(); range.selectNodeContents(el);
    const sel = getSelection(); sel.removeAllRanges(); sel.addRange(range);
  }
  return el.ownerDocument.activeElement === el || el.contains(el.ownerDocument.activeElement) ? 'ok' : 'unfocusable';
}

function choose(ref, wanted) {
  const el = element(ref);
  if (!el) return 'stale';
  if (el.tagName !== 'SELECT') return 'not a select';
  const want = squash(wanted).toLowerCase();
  const option = [...el.options].find(o => squash(o.text).toLowerCase() === want || o.value === wanted)
    || [...el.options].find(o => squash(o.text).toLowerCase().includes(want));
  if (!option) return 'no option ' + quote(wanted) + '; options: ' + [...el.options].slice(0, 30).map(o => quote(squash(o.text))).join(', ');
  el.value = option.value;
  el.dispatchEvent(new Event('input', { bubbles: true }));
  el.dispatchEvent(new Event('change', { bubbles: true }));
  return 'ok';
}

// A CSS selector instead of a ref: the first visible match gets a ref.
function select(css) {
  let all;
  try { all = [...document.querySelectorAll(css)]; } catch (e) { return { error: 'not a valid CSS selector' }; }
  if (!all.length) return { error: 'nothing on the page matches it' };
  return { ref: refFor(all.find(visible) || all[0]), count: all.length };
}

// Where an element is now, without scrolling to it.
function box(ref) {
  const el = element(ref);
  if (!el) return null;
  const r = el.getBoundingClientRect(); const [ox, oy] = frameOffset(el);
  return { x: r.left + ox, y: r.top + oy, width: r.width, height: r.height, view: [innerWidth, innerHeight] };
}

function near(ref) {
  const el = element(ref);
  if (el) el.scrollIntoView({ block: 'nearest', inline: 'nearest', behavior: 'instant' });
  return !!el;
}

window.__karox = {
  near, snapshot, element, point, focus, choose, describe, select, box,
  quiet: () => performance.now() - lastChange,
  setPrefix: (value) => { prefix = value; },
  rect: (ref) => {
    const el = element(ref); if (!el) return null;
    el.scrollIntoView({ block: 'center', inline: 'center', behavior: 'instant' });
    const r = el.getBoundingClientRect(); const [ox, oy] = frameOffset(el);
    return { x: r.left + ox, y: r.top + oy, width: r.width, height: r.height };
  },
};
})();
"""
