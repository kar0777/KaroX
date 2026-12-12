"""Browser use: the installed Chrome / Edge driven over the DevTools protocol (CDP).

No Playwright and no Node: a small WebSocket client (``ws``), a CDP connection (``cdp``),
the browser process and its tabs (``chrome``) and the page script that turns a page into
compact text with element refs (``page_js``). The ``browser`` tool (tools/web.py) is the
model's side of it.
"""
