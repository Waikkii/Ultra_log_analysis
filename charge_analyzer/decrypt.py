"""Run the local hilog decoder and publish its verified outputs."""

from collections import deque
from collections.abc import Callable, Iterable, Iterator
import json
from pathlib import Path, PureWindowsPath
import shutil
import subprocess
import tempfile

from .logs import _is_directory, _log_files, encrypted_upper_files, log_status


def _json_objects(lines: Iterable[str], diagnostic_tail: deque[str]) -> Iterator[dict]:
    decoder = json.JSONDecoder()
    buffer = ""
    for line in lines:
        diagnostic = line.strip()
        if diagnostic:
            diagnostic_tail.append(diagnostic[:240])
        buffer += line
        start = buffer.find("{")
        while start != -1:
            try:
                result, end = decoder.raw_decode(buffer, start)
            except json.JSONDecodeError as error:
                if error.pos == len(buffer):
                    # Retain an incomplete object for the next line of output.
                    buffer = buffer[start:]
                    break
                start = buffer.find("{", start + 1)
            else:
                yield result
                start = buffer.find("{", end)
        else:
            buffer = ""


def decrypt_upper(
    capture: Path, *, progress: Callable[[int, int, int], None] | None = None
) -> list[str]:
    """Run hilog parse for the capture and report processed, total and failed counts."""
    capture = capture.resolve(strict=True)
    sources = encrypted_upper_files(capture)
    outputs = {source.name: source.with_suffix(".txt").name for source in sources}
    total = len(outputs)
    if progress is not None:
        progress(0, total, 0)
    if not outputs:
        return []

    executable = shutil.which("hilog")
    if executable is None:
        raise OSError("找不到 hilog 命令。请安装 hilog 工具并将其目录加入 PATH。")

    results = {}
    failures = {}
    published = []
    diagnostic_tail = deque(maxlen=4)
    with tempfile.TemporaryDirectory(prefix=".hilog-decrypt-", dir=capture) as temporary:
        staged_out = Path(temporary) / "out"
        staged_out.mkdir()
        with subprocess.Popen(
            [str(Path(executable).absolute()), "parse", "-o", str(staged_out)],
            cwd=capture / "hilog",
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            encoding="utf-8-sig",
            errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ) as process:
            try:
                for record in _json_objects(process.stdout, diagnostic_tail):
                    filename, message, status = record.get("filename"), record.get("msg"), record.get("status")
                    if not isinstance(filename, str) or not isinstance(message, str) or type(status) is not int:
                        continue
                    name = PureWindowsPath(filename).name
                    if name not in outputs or name in results:
                        continue
                    results[name] = status == 200 and message == "success"
                    if not results[name]:
                        failures[name] = f"{message or '命令未说明原因'}（状态 {status}）"
                    if progress is not None:
                        progress(len(results), total, len(failures))
                return_code = process.wait()
            except BaseException:
                if process.poll() is None:
                    process.kill()
                raise

        reported_failures = len(failures)
        staged_names = {
            name for kind, name, _, extension in _log_files(staged_out)
            if kind == "hilog" and extension == "txt"
        } if _is_directory(staged_out) else set()
        final_out = capture / "out"
        for source, output in outputs.items():
            if source not in results:
                failures[source] = "命令未返回此文件的处理结果"
            elif results[source] and output not in staged_names:
                failures[source] = "命令报告成功，但未生成同名 .txt 文件"
            elif results[source]:
                try:
                    final_out.mkdir(exist_ok=True)
                    if not _is_directory(final_out):
                        raise NotADirectoryError(f"无法使用输出目录 {final_out}")
                    (staged_out / output).replace(final_out / output)
                except OSError as error:
                    failures[source] = str(error)
                else:
                    published.append(output)

    ready = {entry["name"] for entry in log_status(capture)["upper"] if entry["ready"]}
    for source, output in outputs.items():
        if source not in failures and output not in ready:
            failures[source] = "写入后未找到同名 .txt 文件"

    if progress is not None and (len(results) != total or len(failures) != reported_failures):
        progress(total, total, len(failures))
    problems = [f"{name}：{reason}" for name, reason in failures.items()]
    if return_code:
        exit_message = f"hilog 命令退出码为 {return_code}"
        if not results and diagnostic_tail:
            exit_message += "：" + " ".join(diagnostic_tail)
        problems.append(exit_message)
    if problems:
        raise OSError("上层日志解密失败：" + "；".join(problems))
    return published
