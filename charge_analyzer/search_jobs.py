"""Run log searches in child processes and serve ranges from their temporary indexes."""

from dataclasses import dataclass
import json
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
from threading import Lock
from time import monotonic

from .log_search import read_rows


SEARCH_SECONDS = 120


@dataclass
class _Job:
    id: str
    directory: Path
    process: subprocess.Popen
    deadline: float
    result: dict | None = None


class SearchJobs:
    def __init__(self, directory: Path):
        self.directory = directory
        self._jobs: dict[int, _Job] = {}
        self._lock = Lock()
        self._closed = False

    @staticmethod
    def _stop(job: _Job) -> None:
        if job.process.poll() is None:
            job.process.kill()
            job.process.wait()

    def start(self, index: int, request: dict) -> dict:
        with self._lock:
            if self._closed:
                raise OSError("本机分析会话已关闭。")
            job_id = secrets.token_urlsafe(12)
            directory = self.directory / job_id
            directory.mkdir()
            try:
                (directory / "request.json").write_text(json.dumps(request), encoding="utf-8")
                process = subprocess.Popen(
                    [sys.executable, "-m", "charge_analyzer.log_search", str(directory)],
                    cwd=Path(__file__).resolve().parents[1],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            except OSError:
                shutil.rmtree(directory, ignore_errors=True)
                raise

            previous = self._jobs.get(index)
            self._jobs[index] = _Job(job_id, directory, process, monotonic() + SEARCH_SECONDS)
            if previous is not None:
                self._stop(previous)
                shutil.rmtree(previous.directory, ignore_errors=True)
            return {"id": job_id, "done": False}

    def _refresh(self, job: _Job) -> None:
        if job.result is not None:
            return
        code = job.process.poll()
        if code is None:
            if monotonic() >= job.deadline:
                self._stop(job)
                shutil.rmtree(job.directory, ignore_errors=True)
                job.result = {"error": "查询超过 2 分钟。请缩小文件范围或调整表达式后重试。"}
        else:
            try:
                result = json.loads((job.directory / "result.json").read_text(encoding="utf-8"))
                if result["rows"]:
                    index = json.loads((job.directory / "index.json").read_text(encoding="utf-8"))
                    result["headers"] = [
                        {key: source[key] for key in ("start", "name", "kind", "matches")}
                        for source in index["files"]
                    ]
                job.result = result
            except (OSError, ValueError, KeyError):
                job.result = {"error": f"日志查询未能完成（退出码 {code}）。"}

    def inspect(self, index: int, job_id: str, *, window: tuple[int, int] | None = None, cancel: bool = False) -> dict | None:
        with self._lock:
            job = self._jobs.get(index)
            if job is None or job.id != job_id:
                return None
            self._refresh(job)
            if cancel and job.result is None:
                self._stop(job)
                shutil.rmtree(job.directory, ignore_errors=True)
                job.result = {"error": "查询已取消。"}
            if window is not None:
                if job.result is None or "rows" not in job.result:
                    raise ValueError("没有可查看的查询结果。")
                return read_rows(job.directory, *window)
            return {
                "search": {
                    "id": job.id,
                    "done": job.result is not None,
                    "matches": 0,
                    "lines": 0,
                    "rows": 0,
                    "headers": [],
                    "error": None,
                    **(job.result or {}),
                }
            }

    def expire(self) -> None:
        with self._lock:
            for job in self._jobs.values():
                self._refresh(job)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            for job in self._jobs.values():
                self._stop(job)
