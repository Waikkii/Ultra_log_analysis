"""Search prepared logs and read indexed rows directly from the sources."""

from collections.abc import Callable, Iterator
from contextlib import ExitStack
from itertools import islice
import json
import os
from pathlib import Path
import re
import stat
from struct import Struct, error as StructError
import sys
from typing import BinaryIO

from .logs import _hilog_directory, _is_directory, _is_reparse_point, _log_files


MAX_ROWS = 256
_BLOCK_BYTES = 64 * 1024
_CHECKPOINT_LINES = 512
_MAX_SPANS = 128
_SHORT_LINE_BYTES = 4096
_CANDIDATE_LIMIT = 64
_UTF8_BOM = b"\xef\xbb\xbf"
_OPTIONS = ("regex", "match_case", "whole_word")
_KINDS = ("upper", "kernel")
_FIXED_ALTERNATIVES = re.compile(r"[A-Za-z0-9_ -]+(?:\|[A-Za-z0-9_ -]+)*")
_FIXED_PREFIX = re.compile(r"\^([A-Za-z0-9_ :\-]+)(?=[.(\[$]|\\[dDsSwWbB]|$)")
_CHECKPOINT = Struct("<Q")
_MATCH = Struct("<QQQ")  # source byte offset, byte length, source line number
_HIGHLIGHTED_MATCH = Struct("<QQQQI")  # plus span byte offset and count
_SPAN = Struct("<QQ")  # start and end in Unicode codepoints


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
    highlight = values.get("highlight", True)
    if not isinstance(choices, dict) or set(choices) != set(_KINDS):
        raise ValueError("请选择要分析的上层日志或内核日志。")
    if (not isinstance(pattern, str) or type(highlight) is not bool
            or any(type(values.get(option)) is not bool for option in _OPTIONS)):
        raise ValueError("分析条件格式无效。")
    for names in choices.values():
        if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
            raise ValueError("所选日志文件格式无效。")
    if not any(choices.values()):
        raise ValueError("请至少选择一个已准备的日志文件。")

    request = {"pattern": pattern, "highlight": highlight, **{option: values[option] for option in _OPTIONS}}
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


def _byte_blocks(stream: BinaryIO) -> Iterator[bytes]:
    """Read in blocks without splitting physical source lines or CRLF endings."""
    pending = []
    while block := stream.read(_BLOCK_BYTES):
        if pending and pending[-1].endswith(b"\r"):
            if block.startswith(b"\n"):
                pending.append(b"\n")
                block = block[1:]
            yield b"".join(pending)
            pending.clear()
        if not block:
            continue
        # A final CR might be the first byte of a CRLF in the next read.
        end = 1 + max(block.rfind(b"\n"), block.rfind(b"\r", 0, len(block) - 1))
        if not end:
            pending.append(block)
            continue
        complete = block[:end]
        if pending:
            pending.append(complete)
            complete = b"".join(pending)
            pending.clear()
        yield complete
        if end < len(block):
            pending.append(block[end:])
    if pending:
        yield b"".join(pending)


def _byte_lines(stream: BinaryIO) -> Iterator[bytes]:
    for block in _byte_blocks(stream):
        yield from block.splitlines(keepends=True)


def _line_content(record: bytes, line: int) -> bytes:
    content = record.rstrip(b"\r\n")
    return content.removeprefix(_UTF8_BOM) if line == 1 else content


def _open_source(path: Path) -> BinaryIO:
    info = path.lstat()
    if not _is_directory(path.parent) or not stat.S_ISREG(info.st_mode) or _is_reparse_point(info):
        raise OSError("日志文件已不可用")
    return path.open("rb")


def _fingerprint(stream: BinaryIO) -> list[int]:
    info = os.fstat(stream.fileno())
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def _check_source(stream: BinaryIO, fingerprint: list[int]) -> None:
    if _fingerprint(stream) != fingerprint:
        raise OSError("日志文件已更改，请重新查询")


def _make_matcher(request: dict, query: re.Pattern) -> Callable[[bytes], tuple[int, list[tuple[int, int]]]]:
    pattern = request["pattern"]
    match_case = request["match_case"]
    highlight = request["highlight"]
    count_short_lines = not highlight and query.groups == 0
    literal = None
    if not request["regex"] and not request["whole_word"] and pattern.isascii():
        literal = (pattern if match_case else pattern.lower()).encode("ascii")

    def matches(content: bytes) -> tuple[int, list[tuple[int, int]]]:
        if literal is not None and content.isascii():
            text = content if match_case else content.lower()
            count = text.count(literal)
            spans = []
            if highlight and 0 < count <= _MAX_SPANS:
                end = 0
                for _ in range(count):
                    start = text.index(literal, end)
                    end = start + len(literal)
                    spans.append((start, end))
            return count, spans

        text = content.decode("utf-8", errors="replace")
        # Count in the regex engine for ordinary short lines. Stream longer lines
        # and matches with capture groups to avoid a large temporary list.
        if count_short_lines and len(content) <= _SHORT_LINE_BYTES:
            return len(query.findall(text)), []
        found = query.finditer(text)
        first = next(found, None)
        if first is None:
            return 0, []
        if not highlight:
            return 1 + sum(1 for _ in found), []
        spans = [first.span()]
        spans.extend(match.span() for match in islice(found, _MAX_SPANS - 1))
        remaining = sum(1 for _ in found)
        return len(spans) + remaining, [] if remaining else spans

    return matches


def _make_prefilter(request: dict) -> Callable[[bytes], list[int] | None] | None:
    """Find required literal occurrences for simple regular expressions."""
    if not request["regex"]:
        return None
    pattern = request["pattern"]
    expression = pattern.removeprefix(r"\b").removesuffix(r"\b")
    if expression.startswith("(?:") and expression.endswith(")"):
        expression = expression[3:-1]
    if _FIXED_ALTERNATIVES.fullmatch(expression):
        tokens = expression.split("|")
    elif "|" not in pattern and "(?" not in pattern and (prefix := _FIXED_PREFIX.match(pattern)):
        # The first token cannot be optional or bypassed by an alternative.
        tokens = [prefix[1]]
    else:
        return None

    if len(tokens) > 8 or min(map(len, tokens)) < 2:
        return None
    match_case = request["match_case"]
    needles = tuple(dict.fromkeys((token if match_case else token.lower()).encode("ascii") for token in tokens))
    # Python IGNORECASE recognizes four non-ASCII spellings for i, s and k.
    # On non-ASCII data, use an unchanged part of each alternative as its anchor.
    unicode_needles = needles if match_case else tuple(max(re.split(br"[isk]", token), key=len) for token in needles)

    def candidates(block: bytes) -> list[int] | None:
        required = needles
        if not match_case:
            if not block.isascii():
                if any(not token for token in unicode_needles):
                    return None
                required = unicode_needles
            block = block.lower()
        positions = []
        for token in required:
            position = block.find(token)
            if position >= 0 and block.count(token, position) > _CANDIDATE_LIMIT - len(positions):
                return None
            while position >= 0:
                positions.append(position)
                if len(positions) > _CANDIDATE_LIMIT:
                    return None
                position = block.find(token, position + 1)
        positions.sort()
        return positions

    return candidates


def _line_breaks(block: bytes, start: int, end: int, has_cr: bool) -> int:
    count = block.count(b"\n", start, end)
    if has_cr:
        count += block.count(b"\r", start, end) - block.count(b"\r\n", start, end)
    return count


def _candidate_records(block: bytes, positions: list[int], has_cr: bool) -> Iterator[tuple[int, int, bytes]]:
    line = previous_end = 0
    for position in positions:
        if position < previous_end:
            continue
        start = block.rfind(b"\n", previous_end, position) + 1
        end = block.find(b"\n", position) + 1
        if has_cr:
            start = max(start, block.rfind(b"\r", previous_end, position) + 1)
            cr = block.find(b"\r", position)
            if cr >= 0 and (not end or cr < end):
                end = cr + (2 if block[cr:cr + 2] == b"\r\n" else 1)
        start = max(previous_end, start)
        end = end or len(block)
        line += _line_breaks(block, previous_end, start, has_cr) + 1
        yield line, start, block[start:end]
        previous_end = end


def _index_raw(stream: BinaryIO, index: BinaryIO) -> int:
    offset = 0
    lines = 0
    for lines, record in enumerate(_byte_lines(stream), start=1):
        if lines == 1 and record == _UTF8_BOM:
            return 0
        if (lines - 1) % _CHECKPOINT_LINES == 0:
            index.write(_CHECKPOINT.pack(offset))
        offset += len(record)
    return lines


def _index_matches(stream: BinaryIO, index: BinaryIO, highlights: BinaryIO | None,
                   match: Callable[[bytes], tuple[int, list[tuple[int, int]]]],
                   prefilter: Callable[[bytes], list[int] | None] | None) -> tuple[int, int]:
    lines = matches = span_offset = 0

    def write_match(size: int, line: int, offset: int, count: int, spans: list[tuple[int, int]]) -> None:
        nonlocal lines, matches, span_offset
        if highlights is not None:
            index.write(_HIGHLIGHTED_MATCH.pack(offset, size, line, span_offset, len(spans)))
            if spans:
                encoded = b"".join(_SPAN.pack(start, end) for start, end in spans)
                highlights.write(encoded)
                span_offset += len(encoded)
        else:
            index.write(_MATCH.pack(offset, size, line))
        lines += 1
        matches += count

    offset = line = 0
    for block in _byte_blocks(stream):
        positions = prefilter(block) if prefilter is not None else None
        if positions is None:
            for record in block.splitlines(keepends=True):
                line += 1
                size = len(record)
                if line != 1 or record != _UTF8_BOM:
                    count, spans = match(_line_content(record, line))
                    if count:
                        write_match(size, line, offset, count, spans)
                offset += size
        else:
            has_cr = b"\r" in block
            for relative_line, start, record in _candidate_records(block, positions, has_cr):
                source_line = line + relative_line
                count, spans = match(_line_content(record, source_line))
                if count:
                    write_match(len(record), source_line, offset + start, count, spans)
            line += _line_breaks(block, 0, len(block), has_cr) + (not block.endswith((b"\r", b"\n")))
            offset += len(block)
    return lines, matches


def _write_index(search_dir: Path, request: dict, query: re.Pattern | None) -> tuple[dict, dict]:
    raw = query is None
    highlight = request["highlight"] and not raw
    match = _make_matcher(request, query) if query is not None else None
    prefilter = _make_prefilter(request) if match is not None else None
    sources = []
    errors = []
    rows = lines = matches = 0
    for number, source in enumerate(request["files"]):
        index_path = search_dir / f"{number}.idx"
        highlight_path = search_dir / f"{number}.spans"
        try:
            if not highlight:
                highlight_path.unlink(missing_ok=True)
            with ExitStack() as opened:
                stream = opened.enter_context(_open_source(Path(source["path"])))
                fingerprint = _fingerprint(stream)
                index = opened.enter_context(index_path.open("wb"))
                if match is None:
                    file_lines, file_matches = _index_raw(stream, index), 0
                else:
                    spans = opened.enter_context(highlight_path.open("wb")) if highlight else None
                    file_lines, file_matches = _index_matches(stream, index, spans, match, prefilter)
                _check_source(stream, fingerprint)
        except OSError as error:
            errors.append(f"{source['name']}：{error.strerror or error}")
            index_path.unlink(missing_ok=True)
            highlight_path.unlink(missing_ok=True)
            continue

        if file_lines:
            sources.append({**source, "number": number, "start": rows, "fingerprint": fingerprint,
                            "lines": file_lines, "matches": file_matches})
            rows += file_lines + 1
            lines += file_lines
            matches += file_matches
    summary = {"matches": matches, "lines": lines, "rows": rows,
               "error": "日志读取失败：" + "；".join(errors) if errors else None}
    return summary, {"rows": rows, "files": sources, "raw": raw, "highlight": highlight}


def _save_json(path: Path, data: dict) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=True), encoding="utf-8")
    temporary.replace(path)


def run_search(search_dir: Path) -> dict:
    """Run a previously validated request inside the search worker."""
    try:
        request = json.loads((search_dir / "request.json").read_text(encoding="utf-8"))
        request.setdefault("highlight", True)
        query = _compile_query(request)
        result, index = _write_index(search_dir, request, query)
    except (OSError, ValueError, KeyError, TypeError, StructError) as error:
        result = {"matches": 0, "lines": 0, "rows": 0, "error": f"日志分析失败：{error}"}
        index = {"rows": 0, "files": []}
    _save_json(search_dir / "index.json", index)
    _save_json(search_dir / "result.json", result)
    return result


def _read_exact(stream: BinaryIO, size: int) -> bytes:
    data = stream.read(size)
    if len(data) != size:
        raise OSError("分析索引或日志文件已更改，请重新查询")
    return data


def _display_line(line: int, record: bytes, spans: list) -> dict:
    return {"line": line, "text": _line_content(record, line).decode("utf-8", errors="replace"), "spans": spans}


def _read_raw(stream: BinaryIO, index: BinaryIO, start: int, count: int) -> Iterator[dict]:
    checkpoint, skip = divmod(start, _CHECKPOINT_LINES)
    index.seek(checkpoint * _CHECKPOINT.size)
    offset, = _CHECKPOINT.unpack(_read_exact(index, _CHECKPOINT.size))
    stream.seek(offset)
    records = islice(_byte_lines(stream), skip, skip + count)
    read = 0
    for read, record in enumerate(records, start=1):
        yield _display_line(start + read, record, [])
    if read != count:
        raise OSError("日志文件已更改，请重新查询")


def _read_matches(stream: BinaryIO, index: BinaryIO, highlights: BinaryIO | None,
                  start: int, count: int) -> Iterator[dict]:
    layout = _HIGHLIGHTED_MATCH if highlights is not None else _MATCH
    index.seek(start * layout.size)
    position = 0
    for record in layout.iter_unpack(_read_exact(index, count * layout.size)):
        offset, size, line, *span_location = record
        if offset != position:
            stream.seek(offset)
        contents = _read_exact(stream, size)
        position = offset + size
        spans = []
        if highlights is not None:
            span_offset, span_count = span_location
            if span_count:
                highlights.seek(span_offset)
                encoded = _read_exact(highlights, span_count * _SPAN.size)
                spans = [list(span) for span in _SPAN.iter_unpack(encoded)]
        yield _display_line(line, contents, spans)


def read_rows(search_dir: Path, start: int, count: int) -> dict:
    """Read a contiguous range of file headers and log lines in result order."""
    if type(start) is not int or start < 0 or type(count) is not int or not 1 <= count <= MAX_ROWS:
        raise ValueError("结果行范围无效。")
    index = json.loads((search_dir / "index.json").read_text(encoding="utf-8"))
    if start > index["rows"]:
        raise ValueError("结果行范围无效。")

    rows = []
    end = min(start + count, index["rows"])
    for source in index["files"]:
        header = source["start"]
        first = max(0, start - header - 1)
        last = min(source["lines"], end - header - 1)
        if header >= end:
            break
        if header < start and first >= last:
            continue

        try:
            with ExitStack() as opened:
                stream = opened.enter_context(_open_source(Path(source["path"])))
                _check_source(stream, source["fingerprint"])
                if start <= header:
                    rows.append({key: source[key] for key in ("name", "kind", "matches")})
                if first < last:
                    number = source["number"]
                    positions = opened.enter_context((search_dir / f"{number}.idx").open("rb"))
                    if index["raw"]:
                        rows.extend(_read_raw(stream, positions, first, last - first))
                    else:
                        spans = (opened.enter_context((search_dir / f"{number}.spans").open("rb"))
                                 if index["highlight"] else None)
                        rows.extend(_read_matches(stream, positions, spans, first, last - first))
                _check_source(stream, source["fingerprint"])
        except (OSError, StructError) as error:
            raise OSError(f"无法读取分析结果中的 {source['name']}，请重新查询。") from error

    return {"start": start, "rows": rows}


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("Usage: python -m charge_analyzer.log_search SEARCH_DIR")
    run_search(Path(sys.argv[1]))
