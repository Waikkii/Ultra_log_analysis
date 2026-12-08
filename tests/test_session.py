from contextlib import redirect_stdout
from io import BytesIO, StringIO
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from charge_analyzer.session import serve_reports


UPPER = "hilog.0.20261118-153700.txt"
KERNEL = "hilog_kmsg.0.20261118-153700.txt"


class _Connection:
    def __init__(self, request: bytes):
        self.input = BytesIO(request)
        self.output = BytesIO()

    def makefile(self, mode, buffering=None):
        return self.input

    def sendall(self, data):
        self.output.write(data)

    def settimeout(self, timeout):
        pass


class _LocalServer:
    """Run the request handler without requiring sockets in the test environment."""

    server_port = 35412

    def __init__(self, address, handler):
        self.handler = handler

    def __enter__(self):
        return self

    def __exit__(self, *exception):
        pass

    def handle_request(self):
        self.exercise()
        raise KeyboardInterrupt

    def request(self, address: str, path: str, values: dict | None = None, *, same_origin: bool = True):
        if values is None:
            wire = f"GET {path} HTTP/1.1\r\nHost: {address}\r\n\r\n".encode()
        else:
            body = json.dumps(values).encode()
            origin = f"http://{address}" if same_origin else "http://example.com"
            wire = (f"POST {path} HTTP/1.1\r\nHost: {address}\r\nOrigin: {origin}\r\n"
                    f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n").encode() + body
        connection = _Connection(wire)
        self.handler(connection, ("127.0.0.1", 0), self)
        headers, _, payload = connection.output.getvalue().partition(b"\r\n\r\n")
        return int(headers.split()[1]), json.loads(payload)


class LogSourceSessionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.captures = [self.root / name for name in ("a", "b")]
        for capture in self.captures:
            (capture / "hilog").mkdir(parents=True)
            (capture / "out").mkdir()
            (capture / "hilog" / UPPER).write_text("local upper\n", encoding="utf-8")
            (capture / "out" / UPPER).write_text("before\n😀 hit\nlast\n", encoding="utf-8")
            (capture / "hilog" / KERNEL).write_text("kernel first\nkernel second\n", encoding="utf-8")

    def with_session(self, exercise):
        servers = []

        def server(*args):
            instance = _LocalServer(*args)
            servers.append(instance)
            return instance

        def open_report(url, new):
            location = urlsplit(url)

            def request(relative, values=None, *, same_origin=True, capture=0):
                base = location.path.rsplit("/", 2)[0]
                return servers[0].request(location.netloc, f"{base}/{capture}/{relative}", values,
                                          same_origin=same_origin)

            servers[0].exercise = lambda: exercise(request)
            return True

        with (patch("charge_analyzer.session.ThreadingHTTPServer", side_effect=server),
              patch("charge_analyzer.session.webbrowser.open", side_effect=open_report),
              patch("charge_analyzer.session.add_history") as history,
              redirect_stdout(StringIO())):
            self.assertTrue(serve_reports(self.root, self.captures, lambda capture: {}, {}))
        return history

    def wait_for_job(self, request, path):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            status, data = request(path)
            self.assertEqual(status, 200)
            if data["search"]["done"]:
                self.assertIsNone(data["search"]["error"])
                return data["search"]
            time.sleep(0.01)
        self.fail("Log job did not finish")

    def test_previews_use_independent_jobs_and_original_line_windows(self):
        def exercise(request):
            status, search = request("search-logs", {"files": {"upper": [UPPER], "kernel": []},
                                      "pattern": "hit", "regex": False, "match_case": False,
                                      "whole_word": False, "highlight": True})
            self.assertEqual(status, 202)
            status, upper = request("log-source/upper", {"name": UPPER})
            self.assertEqual(status, 202)
            status, kernel = request("log-source/kernel", {"name": KERNEL})
            self.assertEqual(status, 202)

            search_path = f"search-logs/{search['search']['id']}"
            upper_path = f"log-source/upper/{upper['search']['id']}"
            kernel_path = f"log-source/kernel/{kernel['search']['id']}"
            self.assertEqual(self.wait_for_job(request, search_path)["matches"], 1)
            raw = self.wait_for_job(request, upper_path)
            self.assertEqual((raw["lines"], raw["rows"]), (3, 4))
            self.assertEqual(raw["headers"][0]["start"], 0)
            self.assertEqual(self.wait_for_job(request, kernel_path)["lines"], 2)
            self.assertEqual(request(f"{upper_path}/2/1"), (200, {"start": 2, "rows": [
                {"line": 2, "text": "😀 hit", "spans": []}
            ]}))
            self.assertEqual(request(f"{search_path}/1/1")[1]["rows"][0]["spans"], [[2, 5]])
            self.assertEqual(request(f"{upper_path}/1/257")[0], 400)
            self.assertEqual(request(upper_path, capture=1)[0], 404)
            self.assertEqual(request(upper_path.replace("/upper/", "/kernel/"))[0], 404)

            self.assertEqual(request("log-source/upper", {"name": UPPER})[0], 202)
            self.assertEqual(request(upper_path)[0], 404)
            self.assertEqual(request(kernel_path)[0], 200)
            self.assertEqual(request(search_path)[0], 200)
            self.assertEqual(request(f"{kernel_path}/cancel", {})[0], 200)

        history = self.with_session(exercise)
        history.assert_called_once_with({"pattern": "hit", "regex": False, "match_case": False, "whole_word": False})

    def test_preview_uses_the_same_origin_and_prepared_file_allowlist(self):
        def exercise(request):
            self.assertEqual(request("log-source/upper", {"name": UPPER}, same_origin=False)[0], 403)
            self.assertEqual(request("log-source/upper", {"name": f"../out/{UPPER}"})[0], 400)
            self.assertEqual(request("log-source/kernel", {"name": UPPER})[0], 400)
            self.assertEqual(request("log-source/upper", {"name": UPPER, "pattern": "overrides"})[0], 400)

        self.with_session(exercise).assert_not_called()
