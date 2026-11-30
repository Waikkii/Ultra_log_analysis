"""Persist search queries for the current user across analysis sessions."""

from collections.abc import Iterator
from contextlib import contextmanager
import json
import os
from pathlib import Path
import tempfile
from threading import Lock


_FIELDS = ("regex", "match_case", "whole_word")
_HISTORY_LIMIT = 20
_LOCK = Lock()


def _history_path() -> Path:
    if os.name == "nt":
        root = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
        return root / "UltraLogAnalysis" / "search-history.json"

    root = Path(os.environ.get("XDG_STATE_HOME", ""))
    if not root.is_absolute():
        root = Path.home() / ".local" / "state"
    return root / "ultra-log-analysis" / "search-history.json"


@contextmanager
def _locked_history(path: Path) -> Iterator[None]:
    with _LOCK:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # A separate file keeps the lock valid while the JSON is atomically replaced.
        with path.with_suffix(".lock").open("a+b") as lock:
            if os.name == "nt":
                import msvcrt

                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl

                fcntl.flock(lock, fcntl.LOCK_EX)
            yield


def _normalize(query: object) -> dict:
    if (
        not isinstance(query, dict)
        or not isinstance(query.get("pattern"), str)
        or any(type(query.get(field)) is not bool for field in _FIELDS)
    ):
        raise ValueError("查询历史条目必须包含表达式和有效的搜索选项。")
    return {"pattern": query["pattern"], **{field: query[field] for field in _FIELDS}}


def _read_history(path: Path) -> list[dict]:
    try:
        entries = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError(f"无法读取查询历史文件 {path}。") from error
    if not isinstance(entries, list):
        raise ValueError(f"查询历史文件 {path} 必须包含数组。")

    history = []
    for entry in entries:
        query = _normalize(entry)
        if query["pattern"] and query not in history:
            history.append(query)
            if len(history) == _HISTORY_LIMIT:
                break
    return history


def load_history() -> list[dict]:
    path = _history_path()
    if not path.parent.is_dir():
        return []
    with _locked_history(path):
        return _read_history(path)


def add_history(query: dict) -> list[dict]:
    query = _normalize(query)
    if not query["pattern"]:
        return load_history()

    path = _history_path()
    with _locked_history(path):
        history = [query, *[entry for entry in _read_history(path) if entry != query]][:_HISTORY_LIMIT]
        temporary_path = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as temporary:
                temporary_path = Path(temporary.name)
                json.dump(history, temporary, ensure_ascii=True, indent=2)
            temporary_path.replace(path)
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)
        return history


def clear_history() -> None:
    path = _history_path()
    if path.parent.is_dir():
        with _locked_history(path):
            path.unlink(missing_ok=True)
