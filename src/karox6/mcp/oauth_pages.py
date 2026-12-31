"""The pages of the sign-in."""

from __future__ import annotations

import html

_STYLE = (
    "body{font-family:system-ui,sans-serif;background:#0f1115;color:#e6e6e6;display:flex;"
    "justify-content:center;padding-top:12vh;margin:0}main{background:#181b22;padding:32px 36px;"
    "border-radius:14px;max-width:420px;width:90%;box-shadow:0 8px 30px #0008}"
    "h1{font-size:20px;margin:0 0 8px}p{color:#aab;line-height:1.5}"
    "input{font:600 22px ui-monospace,monospace;letter-spacing:4px;width:100%;"
    "box-sizing:border-box;"
    "padding:10px 12px;border-radius:8px;border:1px solid #333a48;background:#0f1115;color:#fff;"
    "text-transform:uppercase}button{margin-top:16px;width:100%;padding:12px;border:0;"
    "border-radius:8px;background:#4f7cff;color:#fff;font-size:16px;cursor:pointer}"
    ".err{color:#ff7b7b}"
)
Response = tuple[int, dict[str, str], bytes]


def _page(status: int, title: str, text: str) -> Response:
    body = (
        f"<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'>"
        f"<title>KaroX</title><style>{_STYLE}</style><main><h1>{html.escape(title)}</h1>"
        f"<p>{html.escape(text)}</p></main>"
    )
    return status, {"Content-Type": "text/html; charset=utf-8"}, body.encode()


def _approval_page(request_id: str, client: str, error: str) -> Response:
    err = f"<p class=err>{html.escape(error)}</p>" if error else ""
    body = (
        "<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'>"
        f"<title>Connect to KaroX</title><style>{_STYLE}</style><main>"
        f"<h1>Connect {html.escape(client)} to KaroX</h1>"
        "<p>It will be able to read, edit and run commands in your project on this computer. "
        "Type the approval code shown in your KaroX terminal.</p>"
        f"{err}<form method=post action=authorize>"
        f"<input type=hidden name=request_id value='{html.escape(request_id, quote=True)}'>"
        "<input name=code autocomplete=off autofocus placeholder='ABCD-EFGH' maxlength=12>"
        "<button type=submit>Approve</button></form></main>"
    )
    return 200, {"Content-Type": "text/html; charset=utf-8"}, body.encode()
