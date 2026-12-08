"""Run log searches in child processes and serve ranges from their temporary indexes."""

from dataclasses import dataclass
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
from threading import Lock
from time import monotonic

from .log_search import read_rows


SEARCH_SECONDS = 120
_MAX_WORKERS = 4
_BYTES_PER_WORKER = 16 * 1024 * 1024
SearchKey = int | tuple[int, str]


def _partition(request: dict) -> list[list[dict]]:
    files = request["files"]
    available_cpus = getattr(os, "process_cpu_count", os.cpu_count)() or 1
    limit = min(_MAX_WORKERS, available_cpus, len(files))
    if limit < 2 or not request["regex"] or not request["pattern"]:
        return [files]

    sizes = []
    for source in files:
        try:
            size = Path(source["path"]).stat().st_size
        except OSError:
            size = 0
        sizes.append(max(1, size))
    workers = min(limit, sum(sizes) // _BYTES_PER_WORKER)
    if workers < 2:
        return [files]

    batches = [[] for _ in range(workers)]
    loads = [0] * workers
    for size, source in sorted(zip(sizes, files), key=lambda item: item[0], reverse=True):
        batch = min(range(workers), key=loads.__getitem__)
        batches[batch].append(source)
        loads[batch] += size
    return batches


@dataclass
class _Worker:
    directory: Path
    process: subprocess.Popen

    @classmethod
    def start(cls, directory: Path, request: dict) -> "_Worker":
        (directory / "request.json").write_text(json.dumps(request), encoding="utf-8")
        process = subprocess.Popen(
            [sys.executable, "-m", "charge_analyzer.log_search", str(directory)],
            cwd=Path(__file__).resolve().parents[1],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return cls(directory, process)

    def output(self) -> tuple[dict, dict]:
        result = json.loads((self.directory / "result.json").read_text(encoding="utf-8"))
        index = json.loads((self.directory / "index.json").read_text(encoding="utf-8")) if result["rows"] else {}
        return result, index


@dataclass
class _Job:
    id: str
    directory: Path
    workers: list[_Worker]
    deadline: float
    order: dict[tuple[str, str], int]
    result: dict | None = None

    def stop(self) -> None:
        for worker in self.workers:
            if worker.process.poll() is None:
                worker.process.kill()
        for worker in self.workers:
            worker.process.wait()

    def output(self) -> tuple[dict, dict]:
        if len(self.workers) == 1:
            return self.workers[0].output()

        sources = []
        errors = []
        raw = highlight = False
        for worker in self.workers:
            try:
                result, index = worker.output()
            except (OSError, ValueError, KeyError):
                errors.append(f"一组日志查询未完成（退出码 {worker.process.returncode}）。")
                continue
            if result["error"]:
                errors.append(result["error"])
            if not index:
                continue

            raw, highlight = index["raw"], index["highlight"]
            extensions = ("idx", "spans") if highlight else ("idx",)
            for source in index["files"]:
                number = self.order[source["kind"], source["name"]]
                previous = source["number"]
                for extension in extensions:
                    (worker.directory / f"{previous}.{extension}").replace(self.directory / f"{number}.{extension}")
                sources.append({**source, "number": number})

        sources.sort(key=lambda source: source["number"])
        rows = lines = matches = 0
        for source in sources:
            source["start"] = rows
            rows += source["lines"] + 1
            lines += source["lines"]
            matches += source["matches"]

        for worker in self.workers:
            shutil.rmtree(worker.directory, ignore_errors=True)
        index = {"rows": rows, "files": sources, "raw": raw, "highlight": highlight}
        (self.directory / "index.json").write_text(json.dumps(index), encoding="utf-8")
        return {"rows": rows, "lines": lines, "matches": matches, "error": " ".join(errors) or None}, index


class SearchJobs:
    def __init__(self, directory: Path):
        self.directory = directory
        self._jobs: dict[SearchKey, _Job] = {}
        self._lock = Lock()
        self._closed = False

    def start(self, key: SearchKey, request: dict) -> dict:
        with self._lock:
            if self._closed:
                raise OSError("本机分析会话已关闭。")
            job_id = secrets.token_urlsafe(12)
            directory = self.directory / job_id
            directory.mkdir()
            order = {(source["kind"], source["name"]): number for number, source in enumerate(request["files"])}
            job = _Job(job_id, directory, [], monotonic() + SEARCH_SECONDS, order)
            try:
                batches = _partition(request)
                for number, batch in enumerate(batches):
                    worker_directory = directory
                    if len(batches) > 1:
                        worker_directory = directory / f"worker-{number}"
                        worker_directory.mkdir()
                    job.workers.append(_Worker.start(worker_directory, {**request, "files": batch}))
            except OSError:
                job.stop()
                shutil.rmtree(directory, ignore_errors=True)
                raise

            previous = self._jobs.get(key)
            self._jobs[key] = job
            if previous is not None:
                previous.stop()
                shutil.rmtree(previous.directory, ignore_errors=True)
            return {"id": job_id, "done": False}

    def _refresh(self, job: _Job) -> None:
        if job.result is not None:
            return
        if any(worker.process.poll() is None for worker in job.workers):
            if monotonic() >= job.deadline:
                job.stop()
                shutil.rmtree(job.directory, ignore_errors=True)
                job.result = {"error": "查询超过 2 分钟。请缩小文件范围或调整表达式后重试。"}
        else:
            try:
                result, index = job.output()
                if result["rows"]:
                    result["headers"] = [
                        {key: source[key] for key in ("start", "name", "kind", "matches")}
                        for source in index["files"]
                    ]
                job.result = result
            except (OSError, ValueError, KeyError):
                job.result = {"error": "日志查询未能完成，请重新查询。"}

    def inspect(
        self, key: SearchKey, job_id: str, *, window: tuple[int, int] | None = None, cancel: bool = False
    ) -> dict | None:
        with self._lock:
            job = self._jobs.get(key)
            if job is None or job.id != job_id:
                return None
            self._refresh(job)
            if cancel and job.result is None:
                job.stop()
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
                job.stop()
