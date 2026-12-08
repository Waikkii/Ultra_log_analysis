"""Serve the report and its log operations on a private loopback session."""

from collections.abc import Callable
from dataclasses import asdict, dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import secrets
import sys
from tempfile import TemporaryDirectory
from threading import Lock, Thread
from time import monotonic
import webbrowser

from .decrypt import decrypt_upper
from .log_search import prepare_search
from .logs import log_status, unpack_kernel
from .report import render_report
from .search_history import add_history, clear_history, load_history
from .search_jobs import SearchJobs, SearchKey


IDLE_SECONDS = 300
LOG_ACTIONS = ("decrypt-upper", "unpack-kernel")
SOURCE_ACTION = re.compile(r"log-source/(?P<kind>upper|kernel)")
SEARCH_ITEM = re.compile(
    r"(?:search-logs|log-source/(?P<kind>upper|kernel))/(?P<id>[A-Za-z0-9_-]{16})"
    r"(?:/(?P<cancel>cancel)|/(?P<start>[0-9]{1,12})/(?P<count>[0-9]{1,3}))?"
)


def _search_key(index: int, route: re.Match) -> SearchKey:
    kind = route["kind"]
    return (index, kind) if kind is not None else index


@dataclass
class _Operation:
    id: str
    action: str
    processed: int = 0
    total: int = 0
    failed: int = 0
    done: bool = False
    count: int = 0
    error: str | None = None


def serve_reports(
    root: Path, captures: list[Path], read_report: Callable[[Path], dict], first_report: dict
) -> bool:
    token = secrets.token_urlsafe(24)
    route = re.compile(rf"/{token}/([0-9]+)/([a-z0-9-]+(?:/[A-Za-z0-9_-]+)*)?")
    labels = [str(path.relative_to(root)) if path != root else f"{path.name}（所选目录）" for path in captures]
    activity = monotonic()
    operation_lock = Lock()
    operations: dict[int, _Operation] = {}
    active: int | None = None

    def run_operation(index: int, operation: _Operation, start: int, end: int) -> None:
        nonlocal activity, active

        def progress(processed: int, total: int, failed: int) -> None:
            with operation_lock:
                operation.processed = processed
                operation.total = total
                operation.failed = failed

        error = None
        try:
            if operation.action == "decrypt-upper":
                files = decrypt_upper(captures[index], progress=progress)
            else:
                files = unpack_kernel(captures[index], start, end, progress=progress)
            count = len(files)
        except Exception as failure:
            error = str(failure) or type(failure).__name__
            count = operation.processed - operation.failed

        with operation_lock:
            operation.count = count
            operation.error = error
            operation.done = True
            activity = monotonic()
            active = None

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

        def read_json(self, limit: int) -> dict:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= limit or self.headers.get_content_type() != "application/json":
                raise ValueError
            values = json.loads(self.rfile.read(length))
            if not isinstance(values, dict):
                raise ValueError
            return values

        def do_GET(self) -> None:
            target = self.target()
            if target is None:
                return
            index, action = target
            capture = captures[index]
            search_item = SEARCH_ITEM.fullmatch(action or "")
            try:
                if action == "status":
                    payload = log_status(capture)
                elif action == "operation":
                    with operation_lock:
                        job = operations.get(index)
                        payload = {"operation": asdict(job) if job is not None else None}
                elif action is None:
                    report = first_report if index == 0 else read_report(capture)
                    payload = render_report({
                        **report,
                        "log_status": log_status(capture),
                        "log_session": {"index": index, "captures": labels},
                    })
                elif action == "search-history":
                    payload = {"history": load_history()}
                elif search_item and search_item["cancel"] is None:
                    window = None
                    if search_item["start"] is not None:
                        window = (int(search_item["start"]), int(search_item["count"]))
                    payload = searches.inspect(_search_key(index, search_item), search_item["id"], window=window)
                    if payload is None:
                        self.respond(404, {"error": "找不到这次查询，请重新查询。"})
                        return
                else:
                    self.respond(405, {"error": "此操作需要通过页面按钮发起。"})
                    return
            except ValueError as error:
                self.respond(400 if search_item else 500, {"error": str(error)})
                return
            except OSError as error:
                self.respond(500, {"error": str(error)})
                return
            self.respond(200, payload)

        def do_POST(self) -> None:
            nonlocal active
            target = self.target()
            if target is None:
                return
            index, action = target
            search_item = SEARCH_ITEM.fullmatch(action or "")
            source = SOURCE_ACTION.fullmatch(action or "")
            cancel_search = search_item is not None and search_item["cancel"] is not None
            if action not in (*LOG_ACTIONS, "search-logs", "search-history") and source is None and not cancel_search:
                self.respond(405, {"error": "此地址不支持写入操作。"})
                return
            if self.headers.get("Origin") != f"http://{address}":
                self.respond(403, {"error": "请从本机分析页面发起日志处理。"})
                return
            try:
                values = self.read_json(512 * 1024 if action == "search-logs" else 512)
            except (OSError, ValueError):
                self.respond(400, {"error": "日志处理请求的数据格式无效。"})
                return

            if action == "search-logs" or source is not None:
                options = values
                key: SearchKey = index
                if source is not None:
                    kind = source["kind"]
                    name = values.get("name")
                    if not isinstance(name, str) or set(values) != {"name"}:
                        self.respond(400, {"error": "请选择一个已准备的日志文件。"})
                        return
                    key = _search_key(index, source)
                    files = {"upper": [], "kernel": []}
                    files[kind] = [name]
                    options = {
                        "files": files,
                        "pattern": "",
                        "regex": False,
                        "match_case": False,
                        "whole_word": False,
                        "highlight": False,
                    }
                try:
                    request = prepare_search(captures[index], options)
                    payload = {"search": searches.start(key, request)}
                except ValueError as error:
                    self.respond(400, {"error": str(error)})
                    return
                except OSError as error:
                    self.respond(500, {"error": str(error)})
                    return
                if options["pattern"]:
                    try:
                        add_history({key: values[key] for key in ("pattern", "regex", "match_case", "whole_word")})
                    except (OSError, ValueError) as error:
                        payload["history_warning"] = f"未能保存查询历史：{error}"
                self.respond(202, payload)
                return

            if action == "search-history":
                try:
                    clear_history()
                except (OSError, ValueError) as error:
                    self.respond(500, {"error": str(error)})
                else:
                    self.respond(200, {"history": []})
                return

            if cancel_search:
                payload = searches.inspect(_search_key(index, search_item), search_item["id"], cancel=True)
                if payload is None:
                    self.respond(404, {"error": "找不到这次查询。"})
                else:
                    self.respond(200, payload)
                return

            start, end = 0, 0
            if action == "unpack-kernel":
                start, end = values.get("start"), values.get("end")
                if type(start) is not int or type(end) is not int or start > end:
                    self.respond(400, {"error": "请选择有效的分析时间窗口。"})
                    return

            with operation_lock:
                if active is None:
                    job = _Operation(secrets.token_urlsafe(12), action)
                    operations[index] = job
                    active = index
                    payload = {"operation": asdict(job)}
                else:
                    job = None
                    payload = {"error": "已有日志处理任务运行，请等待完成。"}
                    if active == index:
                        payload["operation"] = asdict(operations[index])

            if job is None:
                self.respond(409, payload)
            else:
                Thread(target=run_operation, args=(index, job, start, end), daemon=True).start()
                self.respond(202, payload)

    with TemporaryDirectory(prefix="ultra-log-search-") as directory, ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        searches = SearchJobs(Path(directory))
        server.timeout = 1
        address = f"127.0.0.1:{server.server_port}"
        url = f"http://{address}/{token}/0/"
        if sys.stdout is not None:
            print(url, flush=True)
        if not webbrowser.open(url, new=1) and sys.stdout is None:
            return False
        try:
            while True:
                with operation_lock:
                    if active is None and monotonic() - activity >= IDLE_SECONDS:
                        break
                server.handle_request()
                searches.expire()
        except KeyboardInterrupt:
            pass
        finally:
            searches.close()
        return True
