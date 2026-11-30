"""Serve the report and its log operations on a private loopback session."""

from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import secrets
import sys
from threading import Lock
from time import monotonic
import webbrowser

from .logs import log_status, unpack_kernel
from .report import render_report


IDLE_SECONDS = 300


def serve_reports(
    root: Path, captures: list[Path], read_report: Callable[[Path], dict], first_report: dict
) -> bool:
    token = secrets.token_urlsafe(24)
    route = re.compile(rf"/{token}/([0-9]+)/(status|unpack-kernel)?")
    labels = [str(path.relative_to(root)) if path != root else f"{path.name}（所选目录）" for path in captures]
    activity = monotonic()
    operation_lock = Lock()

    class Handler(BaseHTTPRequestHandler):
        timeout = 10

        def log_message(self, format, *args):
            pass

        def respond(self, code: int, payload: dict | str) -> None:
            if isinstance(payload, dict):
                content_type = "application/json; charset=utf-8"
                content = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            else:
                content_type = "text/html; charset=utf-8"
                content = payload.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                "object-src 'none'; base-uri 'none'; frame-ancestors 'none'",
            )
            self.end_headers()
            self.wfile.write(content)

        def target(self) -> tuple[int, str | None] | None:
            nonlocal activity
            match = route.fullmatch(self.path)
            if self.headers.get("Host") == address and match and len(match[1]) <= len(str(len(captures))):
                index = int(match[1])
                if index < len(captures):
                    activity = monotonic()
                    return index, match[2]
            self.respond(404, {"error": "找不到此分析页面。"})
            return None

        def do_GET(self) -> None:
            target = self.target()
            if target is None:
                return
            index, action = target
            capture = captures[index]
            try:
                if action == "status":
                    payload = log_status(capture)
                elif action is None:
                    report = first_report if index == 0 else read_report(capture)
                    payload = render_report({
                        **report,
                        "log_status": log_status(capture),
                        "log_session": {"index": index, "captures": labels},
                    })
                else:
                    self.respond(405, {"error": "此操作需要通过页面按钮发起。"})
                    return
            except (OSError, ValueError) as error:
                self.respond(500, {"error": str(error)})
                return
            self.respond(200, payload)

        def do_POST(self) -> None:
            nonlocal activity
            target = self.target()
            if target is None:
                return
            index, action = target
            if action != "unpack-kernel":
                self.respond(405, {"error": "此地址不支持写入操作。"})
                return
            if self.headers.get("Origin") != f"http://{address}":
                self.respond(403, {"error": "请从本机分析页面发起解压。"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 512 or self.headers.get_content_type() != "application/json":
                    raise ValueError
                window = json.loads(self.rfile.read(length))
                if not isinstance(window, dict):
                    raise ValueError
                start, end = window.get("start"), window.get("end")
                if type(start) is not int or type(end) is not int or start > end:
                    raise ValueError
            except (OSError, ValueError):
                self.respond(400, {"error": "请选择有效的分析时间窗口。"})
                return

            try:
                with operation_lock:
                    files = unpack_kernel(captures[index], start, end)
            except (OSError, ValueError) as error:
                self.respond(500, {"error": str(error)})
            else:
                self.respond(200, {"count": len(files)})
            finally:
                activity = monotonic()

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.timeout = 1
        address = f"127.0.0.1:{server.server_port}"
        url = f"http://{address}/{token}/0/"
        if sys.stdout is not None:
            print(url, flush=True)
        if not webbrowser.open(url, new=1) and sys.stdout is None:
            return False
        try:
            while monotonic() - activity < IDLE_SECONDS or operation_lock.locked():
                server.handle_request()
        except KeyboardInterrupt:
            pass
        return True
