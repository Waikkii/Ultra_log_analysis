"""Find capture folders and prepare their system and kernel logs."""

from collections import deque
from collections.abc import Callable, Iterator
from datetime import datetime, timezone
import gzip
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile
import zlib


_LOG_NAME = re.compile(r"(hilog|hilog_kmsg)\.[0-9]+\.([0-9]{8}-[0-9]{6})\.(gz|txt)")


def _is_reparse_point(info: os.stat_result) -> bool:
    return bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _is_direct(entry: os.DirEntry) -> bool:
    return os.name != "nt" or not _is_reparse_point(entry.stat(follow_symlinks=False))


def _is_directory(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISDIR(info.st_mode) and not _is_reparse_point(info)


def find_captures(folder: Path) -> list[Path]:
    """Find sibling charge-log and hilog directories, nearest matches first."""
    captures = []
    queue = deque([folder])
    while queue:
        candidate = queue.popleft()
        try:
            with os.scandir(candidate) as entries:
                children = sorted(
                    entry.name for entry in entries if entry.is_dir(follow_symlinks=False) and _is_direct(entry)
                )
        except (PermissionError, FileNotFoundError, NotADirectoryError):
            if candidate == folder:
                raise
            continue
        if "charge-log" in children and "hilog" in children:
            captures.append(candidate)
        queue.extend(candidate / name for name in children)
    return captures


def _log_files(folder: Path) -> Iterator[tuple[str, str, int, str]]:
    with os.scandir(folder) as entries:
        for entry in entries:
            match = _LOG_NAME.fullmatch(entry.name)
            if match is None or not entry.is_file(follow_symlinks=False) or not _is_direct(entry):
                continue
            kind, date, extension = match.groups()
            try:
                start = datetime.strptime(date, "%Y%m%d-%H%M%S").replace(tzinfo=timezone.utc)
            except ValueError:
                continue
            yield kind, entry.name.rsplit(".", 1)[0] + ".txt", int(start.timestamp()) * 1000, extension


def _hilog_directory(capture: Path) -> Path:
    hilog = capture / "hilog"
    if not _is_directory(hilog):
        raise NotADirectoryError(f"找不到 hilog 目录：{hilog}")
    return hilog


def encrypted_upper_files(capture: Path) -> list[Path]:
    """List original archives for the upper log stream."""
    hilog = _hilog_directory(capture)
    return sorted(
        (hilog / name).with_suffix(".gz")
        for kind, name, _, extension in _log_files(hilog)
        if kind == "hilog" and extension == "gz"
    )


def log_status(capture: Path) -> dict:
    """Inventory exact basename matches for the two hilog streams."""
    hilog = _hilog_directory(capture)

    upper = {}
    kernel = {}
    for kind, name, start, extension in _log_files(hilog):
        files = kernel if kind == "hilog_kmsg" else upper
        entry = files.setdefault(name, {"name": name, "start": start, "ready": False})
        entry["ready"] = entry["ready"] or extension == "txt"

    out = capture / "out"
    if _is_directory(out):
        for kind, name, start, extension in _log_files(out):
            if kind == "hilog" and extension == "txt":
                upper[name] = {"name": name, "start": start, "ready": True}

    kernel_starts = sorted({entry["start"] for entry in kernel.values()})
    kernel_ends = dict(zip(kernel_starts, kernel_starts[1:] + [None]))
    for entry in kernel.values():
        entry["end"] = kernel_ends[entry["start"]]

    def order(entry: dict) -> tuple[int, str]:
        return entry["start"], entry["name"]

    return {"upper": sorted(upper.values(), key=order), "kernel": sorted(kernel.values(), key=order)}


def _unpack_file(source: Path, target: Path) -> bool:
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as output:
            temporary = Path(output.name)
            with source.open("rb") as raw:
                if not raw.peek(2).startswith(b"\x1f\x8b"):
                    raise gzip.BadGzipFile("不是有效的 gzip 文件")
                with gzip.GzipFile(fileobj=raw) as compressed:
                    shutil.copyfileobj(compressed, output)

        try:
            # Publish the complete file without replacing a concurrent extraction.
            if os.name == "nt":
                temporary.rename(target)
            else:
                os.link(temporary, target)
        except FileExistsError:
            info = target.lstat()
            if not stat.S_ISREG(info.st_mode) or _is_reparse_point(info):
                raise
            return False
        return True
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def unpack_kernel(
    capture: Path, start: int, end: int, *, progress: Callable[[int, int, int], None] | None = None
) -> list[str]:
    """Extract pending kernel logs whose periods intersect the selected window."""
    if type(start) is not int or type(end) is not int or start > end:
        raise ValueError("请选择有效的分析时间窗口。")

    hilog = capture / "hilog"
    pending = [
        entry for entry in log_status(capture)["kernel"]
        if not entry["ready"] and entry["start"] <= end and (entry["end"] is None or entry["end"] > start)
    ]
    total = len(pending)
    if progress is not None:
        progress(0, total, 0)
    extracted = []
    failures = []
    for processed, entry in enumerate(pending, start=1):
        target = hilog / entry["name"]
        source = target.with_suffix(".gz")
        try:
            if _unpack_file(source, target):
                extracted.append(target.name)
        except (OSError, EOFError, zlib.error) as error:
            failures.append(f"{source.name}：{error}")
        if progress is not None:
            progress(processed, total, len(failures))
    if failures:
        raise OSError("内核日志解压失败：" + "；".join(failures))
    return extracted
