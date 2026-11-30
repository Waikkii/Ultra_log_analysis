"""Search prepared log files and page through disk-backed results."""

from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3
import stat
import sys

from .logs import _hilog_directory, _is_directory, _is_reparse_point, _log_files


PAGE_ROWS = 200
_OPTIONS = ("regex", "match_case", "whole_word")
_KINDS = ("upper", "kernel")
_DATABASE = "results.sqlite3"


def _compile_query(values: dict) -> re.Pattern | None:
    pattern = values["pattern"]
    if not pattern:
        return None
    expression = pattern if values["regex"] else re.escape(pattern)
    flags = 0 if values["match_case"] else re.IGNORECASE
    try:
        query = re.compile(expression, flags)
        if not values["whole_word"]:
            return query

        # Keep global inline flags at the start, outside the boundary wrapper.
        prefix_parts = r"\(\?[aiLmsux]+\)|\(\?#(?:\\[\s\S]|[^\\)])*\)"
        separator = ""
        if query.flags & re.VERBOSE:
            prefix_parts += r"|[ \t\n\r\v\f]+|#[^\n]*\n?"
            separator = "\n"
        prefix = re.match(rf"(?:{prefix_parts})*", expression)[0]
        body = expression[len(prefix):]
        return re.compile(rf"{prefix}{separator}(?<!\w)(?:{body}{separator})(?!\w)", flags)
    except (re.error, RecursionError, OverflowError) as error:
        raise ValueError(f"正则表达式无效：{error}") from error


def _plain_log_paths(capture: Path) -> dict[str, dict[str, Path]]:
    paths: dict[str, dict[str, Path]] = {kind: {} for kind in _KINDS}
    hilog = _hilog_directory(capture)
    for kind, name, _, extension in _log_files(hilog):
        if extension == "txt":
            paths["upper" if kind == "hilog" else "kernel"][name] = hilog / name

    out = capture / "out"
    if _is_directory(out):
        for kind, name, _, extension in _log_files(out):
            if kind == "hilog" and extension == "txt":
                paths["upper"][name] = out / name
    return paths


def prepare_search(capture: Path, values: dict) -> dict:
    """Validate the controls and resolve selected names to prepared plaintext files."""
    if not isinstance(values, dict):
        raise ValueError("分析条件格式无效。")
    choices = values.get("files")
    pattern = values.get("pattern")
    if not isinstance(choices, dict) or set(choices) != set(_KINDS):
        raise ValueError("请选择要分析的上层日志或内核日志。")
    if not isinstance(pattern, str) or any(type(values.get(option)) is not bool for option in _OPTIONS):
        raise ValueError("分析条件格式无效。")
    for names in choices.values():
        if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
            raise ValueError("所选日志文件格式无效。")
    if not any(choices.values()):
        raise ValueError("请至少选择一个已准备的日志文件。")

    request = {"pattern": pattern, **{option: values[option] for option in _OPTIONS}}
    _compile_query(request)
    available = _plain_log_paths(capture.absolute())
    selected = []
    for kind in _KINDS:
        for name in dict.fromkeys(choices[kind]):
            path = available[kind].get(name)
            if path is None:
                raise ValueError(f"所选日志文件未准备好或已不存在：{name!r}")
            selected.append({"kind": kind, "name": name, "path": str(path)})
    return {**request, "files": selected}


def _write_results(database: sqlite3.Connection, request: dict, query: re.Pattern | None) -> dict:
    database.executescript("""
        CREATE TABLE files (id INTEGER PRIMARY KEY, name TEXT, kind TEXT, matches INTEGER);
        CREATE TABLE rows (id INTEGER PRIMARY KEY, file_id INTEGER, line INTEGER, text TEXT, spans TEXT);
    """)
    matches = lines = 0
    errors = []
    for file_id, source in enumerate(request["files"], start=1):
        path = Path(source["path"])
        file_matches = 0
        try:
            info = path.lstat()
            if not _is_directory(path.parent) or not stat.S_ISREG(info.st_mode) or _is_reparse_point(info):
                raise OSError("日志文件已不可用")
            with path.open(encoding="utf-8-sig", errors="replace") as stream:
                for line_number, line in enumerate(stream, start=1):
                    text = line.removesuffix("\n")
                    spans = [] if query is None else [match.span() for match in query.finditer(text)]
                    if query is not None and not spans:
                        continue
                    database.execute("INSERT INTO rows (file_id,line,text,spans) VALUES (?,?,?,?)", (
                        file_id, line_number, text, json.dumps(spans, separators=(",", ":")),
                    ))
                    lines += 1
                    file_matches += len(spans)
        except OSError as error:
            errors.append(f"{source['name']}：{error.strerror or error}")
        database.execute("INSERT INTO files VALUES (?,?,?,?)", (file_id, source["name"], source["kind"], file_matches))
        matches += file_matches
    return {
        "matches": matches,
        "lines": lines,
        "pages": (lines + PAGE_ROWS - 1) // PAGE_ROWS,
        "error": "日志读取失败：" + "；".join(errors) if errors else None,
    }


def run_search(search_dir: Path) -> dict:
    """Run a previously validated request inside the search worker."""
    working_db = search_dir / "results.tmp.sqlite3"
    try:
        request = json.loads((search_dir / "request.json").read_text(encoding="utf-8"))
        query = _compile_query(request)
        working_db.unlink(missing_ok=True)
        with closing(sqlite3.connect(working_db)) as database, database:
            result = _write_results(database, request, query)
        working_db.replace(search_dir / _DATABASE)
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error) as error:
        result = {"matches": 0, "lines": 0, "pages": 0, "error": f"日志分析失败：{error}"}
    finally:
        working_db.unlink(missing_ok=True)

    result_path = search_dir / "result.json"
    temporary = result_path.with_suffix(".tmp")
    temporary.write_text(json.dumps(result, ensure_ascii=True), encoding="utf-8")
    temporary.replace(result_path)
    return result


def read_page(search_dir: Path, page: int) -> dict:
    """Read one result page in file order, with exact one-based source line numbers."""
    result = json.loads((search_dir / "result.json").read_text(encoding="utf-8"))
    pages = result["pages"]
    if type(page) is not int or not 0 <= page < max(1, pages):
        raise ValueError("结果页码超出范围。")

    groups = []
    if pages:
        start = page * PAGE_ROWS + 1
        database_uri = (search_dir / _DATABASE).absolute().as_uri() + "?mode=ro"
        try:
            with closing(sqlite3.connect(database_uri, uri=True)) as database:
                rows = database.execute("""
                    SELECT files.id, files.name, files.kind, files.matches, rows.line, rows.text, rows.spans
                    FROM rows JOIN files ON rows.file_id = files.id
                    WHERE rows.id BETWEEN ? AND ? ORDER BY rows.id
                """, (start, start + PAGE_ROWS - 1))
                previous = None
                for file_id, name, kind, matches, line, text, spans in rows:
                    if file_id != previous:
                        groups.append({"name": name, "kind": kind, "matches": matches, "rows": []})
                        previous = file_id
                    groups[-1]["rows"].append({"line": line, "text": text, "spans": json.loads(spans)})
        except sqlite3.Error as error:
            raise OSError(f"无法读取分析结果：{error}") from error
    return {"page": page, "pages": pages, "groups": groups}


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("Usage: python -m charge_analyzer.log_search SEARCH_DIR")
    run_search(Path(sys.argv[1]))
