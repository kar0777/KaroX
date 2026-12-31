"""A Tailscale that only remembers its routes."""

from __future__ import annotations

import json

HOST = "box.tail1234.ts.net"
TARGET = "http://127.0.0.1:8765"


class FakeTailscale:
    """Answers the tailscale CLI calls open_tailscale makes and records them."""

    def __init__(
        self,
        *,
        state: str = "Running",
        dns: str = HOST + ".",
        serve: dict | None = None,
        publish: tuple[int, str] = (0, ""),
        serve_status: tuple[int, str] | None = None,
        applied: bool = True,
    ) -> None:
        self.state = state
        self.dns = dns
        self.serve = serve or {}
        self.publish = publish
        self.serve_status = serve_status
        self.applied = applied  # a publish that timed out may still have been applied
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str], timeout_s: float) -> tuple[int, str]:
        args = argv[1:]
        self.calls.append(args)
        if args == ["status", "--json"]:
            return 0, json.dumps({"BackendState": self.state, "Self": {"DNSName": self.dns}})
        if args == ["serve", "status", "--json"]:
            return self.serve_status or (0, json.dumps(self.serve))
        port = int(next(a for a in args if a.startswith("--https="))[8:])
        path = next((a[11:] for a in args if a.startswith("--set-path=")), "/")
        key = f"{HOST}:{port}"
        handlers = self.serve.get("Web", {}).get(key, {}).get("Handlers", {})
        if path != "/":  # one path on a listener: the other routes stay
            if args[-1] == "off":
                handlers.pop(path, None)
            elif self.applied:
                handlers[path] = {"Proxy": args[-1]}
            return (0, "") if args[-1] == "off" else self.publish
        if args[-1] == "off":
            for part in ("TCP", "Web", "AllowFunnel"):
                self.serve.get(part, {}).pop(str(port), None)
                self.serve.get(part, {}).pop(f"{HOST}:{port}", None)
            return 0, ""
        if self.applied:
            route = busy(port, args[-1], funnel=args[0] == "funnel")
            self.serve = merged(self.serve, route)
        return self.publish


def busy(port: int, target: str, *, funnel: bool = True) -> dict:
    key = f"{HOST}:{port}"
    return {
        "TCP": {str(port): {"HTTPS": True}},
        "Web": {key: {"Handlers": {"/": {"Proxy": target}}}},
        "AllowFunnel": {key: True} if funnel else {},
    }


def merged(*configs: dict) -> dict:
    out: dict = {"TCP": {}, "Web": {}, "AllowFunnel": {}}
    for config in configs:
        for part, section in out.items():
            section.update(config.get(part, {}))
    return out
