from io import BytesIO
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from charge_analyzer.log_search import MAX_ROWS, _byte_blocks, _make_prefilter, prepare_search, read_rows, run_search


UPPER = "hilog.0.20261118-153700.txt"
KERNEL = "hilog_kmsg.0.20261118-153700.txt"


class LogSearchTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.hilog = self.root / "hilog"
        self.hilog.mkdir()
        self.out = self.root / "out"
        self.out.mkdir()
        self.search_dir = self.root / "工作目录"
        self.search_dir.mkdir()

    def values(self, pattern: str = "", *, upper: list[str] | None = None, kernel: list[str] | None = None,
               regex: bool = False, match_case: bool = False, whole_word: bool = False, highlight: bool = True) -> dict:
        return {"files": {"upper": upper or [], "kernel": kernel or []}, "pattern": pattern,
                "regex": regex, "match_case": match_case, "whole_word": whole_word, "highlight": highlight}

    def save_request(self, values: dict) -> None:
        request = prepare_search(self.root, values)
        (self.search_dir / "request.json").write_text(json.dumps(request), encoding="utf-8")

    def search(self, values: dict) -> tuple[dict, dict]:
        self.save_request(values)
        result = run_search(self.search_dir)
        return result, read_rows(self.search_dir, 0, MAX_ROWS)

    def test_prepare_prefers_out_and_rejects_unprepared_or_arbitrary_files(self):
        (self.hilog / UPPER).touch()
        (self.out / UPPER).touch()
        (self.out / KERNEL).touch()
        (self.hilog / KERNEL).with_suffix(".gz").touch()

        request = prepare_search(self.root, self.values(upper=[UPPER, UPPER]))
        self.assertEqual(request["files"], [{"kind": "upper", "name": UPPER, "path": str(self.out / UPPER)}])
        values = self.values(upper=[UPPER])
        del values["highlight"]
        self.assertIs(prepare_search(self.root, values)["highlight"], True)
        for files in (self.values(kernel=[KERNEL]), self.values(upper=[f"../out/{UPPER}"]),
                      self.values(upper=[str(self.out / UPPER)]), self.values(kernel=[UPPER])):
            with self.assertRaisesRegex(ValueError, "未准备好"):
                prepare_search(self.root, files)

    def test_literal_exact_counts_and_codepoint_highlights(self):
        (self.out / UPPER).write_bytes("\ufeff略过\r\n😀A+B a+b\r\n无匹配\r\nA+B".encode("utf-8"))
        result, first = self.search(self.values("a+b", upper=[UPPER]))
        self.assertEqual(result, {"matches": 3, "lines": 2, "rows": 3, "error": None})
        self.assertEqual(first["rows"], [
            {"name": UPPER, "kind": "upper", "matches": 3},
            {"line": 2, "text": "😀A+B a+b", "spans": [[1, 4], [5, 8]]},
            {"line": 4, "text": "A+B", "spans": [[0, 3]]},
        ])

        result, first = self.search(self.values("a+b", upper=[UPPER], match_case=True))
        self.assertEqual(result["matches"], 1)
        self.assertEqual(first["rows"][1]["spans"], [[5, 8]])

    def test_ascii_literal_falls_back_to_unicode_case_semantics(self):
        (self.out / UPPER).write_text("K k K 你\n", encoding="utf-8")
        result, first = self.search(self.values("k", upper=[UPPER]))
        self.assertEqual(result["matches"], 3)
        self.assertEqual(first["rows"][1]["spans"], [[0, 1], [2, 3], [4, 5]])

    def test_regex_whole_word_alternation_and_inline_flags(self):
        (self.hilog / KERNEL).write_text("A AA AAA 1AA A_A\n😀aa!", encoding="utf-8")
        options = self.values("(?i)a|aa", regex=True, match_case=True, whole_word=True, kernel=[KERNEL])
        result, first = self.search(options)
        self.assertEqual(result["matches"], 3)
        rows = first["rows"][1:]
        self.assertEqual([row["spans"] for row in rows], [[[0, 1], [2, 4]], [[1, 3]]])
        result, _ = self.search({**options, "pattern": "(?x) # ignore\n(?i) a | aa # trailing"})
        self.assertEqual(result["matches"], 3)
        with self.assertRaisesRegex(ValueError, "正则表达式无效"):
            prepare_search(self.root, {**options, "pattern": "("})

    def test_required_tokens_match_full_regex_across_blocks_and_unicode(self):
        content = ("\ufeffBatteryService: other\r\n"
                   "BatteryService: 😀 thermal throttle\n"
                   "unrelated ſystem and Kelvin only\r"
                   "İdle ıdle idle _system kelvinated\r\n"
                   "BatteryService: already thermal throttle").encode("utf-8")
        (self.hilog / KERNEL).write_bytes(content)
        cases = (
            self.values(r"\b(?:thermal throttle|idle|system|kelvin)\b", regex=True, kernel=[KERNEL]),
            self.values(r"^BatteryService: .*thermal throttle", regex=True, kernel=[KERNEL]),
        )
        with patch("charge_analyzer.log_search._BLOCK_BYTES", 17):
            for values in cases:
                with self.subTest(pattern=values["pattern"]):
                    self.assertIsNotNone(_make_prefilter(values))
                    indexed = self.search(values)
                    with patch("charge_analyzer.log_search._make_prefilter", return_value=None):
                        reference = self.search(values)
                    self.assertEqual(indexed, reference)
        self.assertEqual([row["line"] for row in indexed[1]["rows"][1:]], [2, 5])

    def test_twelve_structured_alternatives_preserve_matches_and_highlights(self):
        tags = ("BatteryManager", "ChargeState", "FuelGauge", "KernelDrain", "ThermalRouter", "PowerSupply",
                "VoltageReader", "CurrentReader", "UsbController", "PowerDaemon", "WiredSwitch", "ChargePolicy")
        branches = [rf"\b{tag}(?:\s+|:)\d{{2,3}}\s+(?=ready)ready\b" for tag in tags]
        pattern = rf"(?:{'|'.join(branches)})"
        expected = [f"电池 😀 {tag.lower()}:42 ready then {tag}:123 ready" for tag in tags]
        content = "\r\n".join(f"unmatched {tag}:x ready\r{hit}" for tag, hit in zip(tags, expected))
        (self.hilog / UPPER).write_bytes(content.encode("utf-8"))
        values = self.values(pattern, upper=[UPPER], regex=True)

        self.assertIsNotNone(_make_prefilter(values))
        with patch("charge_analyzer.log_search._BLOCK_BYTES", 53):
            indexed = self.search(values)
            with patch("charge_analyzer.log_search._make_prefilter", return_value=None):
                self.assertEqual(indexed, self.search(values))
        self.assertEqual(indexed[0]["matches"], len(tags) * 2)
        self.assertEqual([row["text"] for row in indexed[1]["rows"][1:]], expected)
        self.assertEqual(indexed[1]["rows"][1]["spans"][0][0], len("电池 😀 "))

    def test_required_tokens_use_scoped_flags_and_lossy_utf8_safely(self):
        source = "状态甲=123\r\nİdleProbe\rſystem is ready\nKelvin\nſtram12\rOTHER\n".encode("utf-8")
        (self.hilog / KERNEL).write_bytes(source + b"\xffbattery\n")
        pattern = r"(?-i:状态甲=)\d+|(?i:idleprobe|system is|kelvin|ſtram)\d*|\ufffdbattery"
        values = self.values(pattern, regex=True, kernel=[KERNEL], match_case=True)
        self.assertIsNotNone(_make_prefilter(values))
        with patch("charge_analyzer.log_search._BLOCK_BYTES", 23):
            indexed = self.search(values)
            with patch("charge_analyzer.log_search._make_prefilter", return_value=None):
                self.assertEqual(indexed, self.search(values))
        self.assertEqual([row["line"] for row in indexed[1]["rows"][1:]], [1, 2, 3, 4, 5, 7])

    def test_optional_and_alternative_prefixes_cannot_filter_valid_matches(self):
        (self.hilog / KERNEL).write_text("BatteryService: active\nz\nBatter\n", encoding="utf-8")
        cases = ((r"(?:^BatteryService: .*)?(z)", [2]),
                 (r"^BatteryService: .*|^z", [1, 2]),
                 (r"^Battery(?#comment)*$", [3]))
        for pattern, lines in cases:
            with self.subTest(pattern=pattern):
                _, response = self.search(self.values(pattern, regex=True, kernel=[KERNEL]))
                self.assertEqual([row["line"] for row in response["rows"][1:]], lines)

    def test_windows_keep_file_boundaries_and_global_file_counts(self):
        (self.hilog / UPPER).write_text("key key\n" * MAX_ROWS, encoding="utf-8")
        (self.hilog / KERNEL).write_text("no\nkey\nkey\n", encoding="utf-8")
        result, first = self.search(self.values("key", upper=[UPPER], kernel=[KERNEL]))
        self.assertEqual(result, {"matches": MAX_ROWS * 2 + 2, "lines": MAX_ROWS + 2,
                                  "rows": MAX_ROWS + 4, "error": None})
        self.assertEqual(len(first["rows"]), MAX_ROWS)
        self.assertEqual(first["rows"][0]["matches"], MAX_ROWS * 2)
        with patch("charge_analyzer.log_search._compile_query", side_effect=AssertionError):
            tail = read_rows(self.search_dir, MAX_ROWS, MAX_ROWS)
        self.assertEqual(tail, {"start": MAX_ROWS, "rows": [
            {"line": MAX_ROWS, "text": "key key", "spans": [[0, 3], [4, 7]]},
            {"name": KERNEL, "kind": "kernel", "matches": 2},
            {"line": 2, "text": "key", "spans": [[0, 3]]},
            {"line": 3, "text": "key", "spans": [[0, 3]]},
        ]})
        with self.assertRaises(ValueError):
            read_rows(self.search_dir, result["rows"] + 1, MAX_ROWS)
        with self.assertRaises(ValueError):
            read_rows(self.search_dir, 0, MAX_ROWS + 1)
        (self.search_dir / "0.idx").unlink()
        with self.assertRaisesRegex(OSError, "无法读取分析结果"):
            read_rows(self.search_dir, 0, MAX_ROWS)

    def test_empty_query_displays_every_line_and_no_matches_remain_browsable(self):
        (self.hilog / KERNEL).write_bytes(b"first\r\n\r\ninvalid\xff")
        result, first = self.search(self.values(kernel=[KERNEL], regex=True))
        self.assertEqual(result, {"matches": 0, "lines": 3, "rows": 4, "error": None})
        self.assertEqual(first["rows"][1:], [
            {"line": 1, "text": "first", "spans": []},
            {"line": 2, "text": "", "spans": []},
            {"line": 3, "text": "invalid\ufffd", "spans": []},
        ])
        result, first = self.search(self.values("missing", kernel=[KERNEL]))
        self.assertEqual(result, {"matches": 0, "lines": 0, "rows": 0, "error": None})
        self.assertEqual(first, {"start": 0, "rows": []})

    def test_raw_checkpoints_can_seek_across_mixed_line_endings(self):
        rows = [f"行{i}😀" for i in range(1, 1542)]
        endings = ["\r\n", "\r", "\n"]
        content = "\ufeff" + "".join(text + endings[index % 3] for index, text in enumerate(rows[:-1])) + rows[-1]
        (self.hilog / UPPER).write_bytes(content.encode("utf-8"))
        with patch("charge_analyzer.log_search._BLOCK_BYTES", 7):
            result, first = self.search(self.values(upper=[UPPER]))
            tail = read_rows(self.search_dir, 1537, MAX_ROWS)
        self.assertEqual(result["lines"], len(rows))
        self.assertEqual(first["rows"][1], {"line": 1, "text": rows[0], "spans": []})
        self.assertEqual(tail["rows"], [{"line": line, "text": rows[line - 1], "spans": []}
                                        for line in range(1537, len(rows) + 1)])
        self.assertLess((self.search_dir / "0.idx").stat().st_size, 64)

    def test_cr_at_each_read_boundary_does_not_buffer_the_entire_source(self):
        record = b"word\r"
        stream = BytesIO(record * 100)
        with patch("charge_analyzer.log_search._BLOCK_BYTES", len(record)):
            blocks = _byte_blocks(stream)
            self.assertEqual(next(blocks), record)
            self.assertEqual(stream.tell(), 2 * len(record))
            self.assertEqual(list(blocks), [record] * 99)

    def test_bom_only_source_has_no_rows_or_empty_regex_match(self):
        (self.hilog / UPPER).write_bytes(b"\xef\xbb\xbf")
        for pattern in ("", "^$"):
            result, first = self.search(self.values(pattern, upper=[UPPER], regex=True))
            self.assertEqual(result, {"matches": 0, "lines": 0, "rows": 0, "error": None})
            self.assertEqual(first["rows"], [])

    def test_optional_and_dense_highlights_preserve_match_counts(self):
        (self.hilog / UPPER).write_text("a" * 1000 + "\nAA\n", encoding="utf-8")
        result, first = self.search(self.values("a", upper=[UPPER], regex=True))
        self.assertEqual(result["matches"], 1002)
        self.assertEqual(first["rows"][1]["spans"], [])
        self.assertEqual(first["rows"][2]["spans"], [[0, 1], [1, 2]])
        result, first = self.search(self.values("a", upper=[UPPER], highlight=False))
        self.assertEqual(result["matches"], 1002)
        self.assertEqual([row["spans"] for row in first["rows"][1:]], [[], []])
        self.assertFalse((self.search_dir / "0.spans").exists())
        result, first = self.search(self.values("(?=a)", upper=[UPPER], regex=True, highlight=False))
        self.assertEqual(result["matches"], 1002)
        self.assertEqual(first["rows"][1]["spans"], [])

    def test_source_change_invalidates_old_offsets(self):
        source = self.hilog / UPPER
        source.write_text("old\n", encoding="utf-8")
        self.search(self.values(upper=[UPPER]))
        replacement = self.hilog / "replacement"
        replacement.write_text("new\n", encoding="utf-8")
        replacement.replace(source)
        with self.assertRaisesRegex(OSError, "请重新查询"):
            read_rows(self.search_dir, 1, MAX_ROWS)

    def test_worker_keeps_successful_results_if_an_input_disappears(self):
        (self.hilog / UPPER).touch()
        (self.hilog / KERNEL).write_text("kernel match", encoding="utf-8")
        self.save_request(self.values("match", upper=[UPPER], kernel=[KERNEL]))
        (self.hilog / UPPER).unlink()
        subprocess.run([sys.executable, "-m", "charge_analyzer.log_search", str(self.search_dir)],
                       cwd=Path(__file__).resolve().parents[1], capture_output=True, check=True, timeout=10)

        result = json.loads((self.search_dir / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(result["matches"], 1)
        self.assertIn(UPPER, result["error"])
        self.assertEqual(read_rows(self.search_dir, 0, MAX_ROWS)["rows"][0]["name"], KERNEL)
