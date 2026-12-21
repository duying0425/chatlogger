"""A local fake of the business service's ``/api/keys/check`` endpoint.

Tests register keys with ``add``; the endpoint answers in the documented
shape. It records what it was asked, so tests can assert on ``source`` and
count calls (the verifier is supposed to cache).
"""

from __future__ import annotations

import http.server
import json
import secrets
import threading
from dataclasses import dataclass, field


@dataclass
class CheckCall:
    auth: str
    key: str
    scope: str
    source: str


@dataclass
class FakeCheckService:
    secret: str
    port: int = 0
    calls: list[CheckCall] = field(default_factory=list)
    keys: dict[str, dict] = field(default_factory=dict)  # key -> reply dict (ok or refused)

    def add(self, subject: str, *, name: str = "", prefix: str = "pk_", reply: dict | None = None) -> str:
        key = prefix + secrets.token_urlsafe(32)
        self.keys[key] = reply if reply is not None else {
            "ok": True, "open_id": subject, "account": "u_1", "name": name or subject,
            "key": key[:11] + "…", "scopes": ["chatlog.read"],
        }
        return key

    def refuse(self, reason: str) -> dict:
        return {"ok": False, "reason": reason}

    def start(self) -> None:
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length) or b"{}")
                outer.calls.append(CheckCall(
                    auth=self.headers.get("Authorization", ""),
                    key=str(body.get("key", "")),
                    scope=str(body.get("scope", "")),
                    source=str(body.get("source", "")),
                ))
                reply = outer.keys.get(str(body.get("key", "")))
                if reply is None:
                    reply = outer.refuse("密钥无效")
                if self.headers.get("Authorization", "") != f"Bearer {outer.secret}":
                    reply = {"ok": False, "reason": "unknown service"}
                raw = json.dumps(reply).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *args):
                pass

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/api/keys/check"

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def __enter__(self) -> "FakeCheckService":
        self.start()
        return self

    def __exit__(self, *exc) -> None:
        self.stop()
