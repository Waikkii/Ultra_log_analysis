import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from charge_analyzer.log_search import PAGE_ROWS, prepare_search, read_page, run_search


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
               regex: bool = False, match_case: bool = False, whole_word: bool = False) -> dict:
        return {"files": {"upper": upper or [], "kernel": kernel or []}, "pattern": pattern,
                "regex": regex, "match_case": match_case, "whole_word": whole_word}

    def save_request(self, values: dict) -> None:
        request = prepare_search(self.root, values)
        (self.search_dir / "request.json").write_text(json.dumps(request), encoding="utf-8")

    def search(self, values: dict) -> tuple[dict, dict]:
        self.save_request(values)
        result = run_search(self.search_dir)
        return result, read_page(self.search_dir, 0)

    def test_prepare_prefers_out_and_rejects_unprepared_or_arbitrary_files(self):
        (self.hilog / UPPER).touch()
        (self.out / UPPER).touch()
        (self.out / KERNEL).touch()
        (self.hilog / KERNEL).with_suffix(".gz").touch()

        request = prepare_search(self.root, self.values(upper=[UPPER, UPPER]))
        self.assertEqual(request["files"], [{"kind": "upper", "name": UPPER, "path": str(self.out / UPPER)}])
        for files in (self.values(kernel=[KERNEL]), self.values(upper=[f"../out/{UPPER}"]),
                      self.values(upper=[str(self.out / UPPER)]), self.values(kernel=[UPPER])):
            with self.assertRaisesRegex(ValueError, "未准备好"):
                prepare_search(self.root, files)

    def test_literal_exact_counts_and_codepoint_highlights(self):
        (self.out / UPPER).write_bytes("\ufeff略过\r\n😀A+B a+b\r\n无匹配\r\nA+B".encode("utf-8"))
        result, page = self.search(self.values("a+b", upper=[UPPER]))
        self.assertEqual(result, {"matches": 3, "lines": 2, "pages": 1, "error": None})
        self.assertEqual(page["groups"], [{
            "name": UPPER, "kind": "upper", "matches": 3, "rows": [
                {"line": 2, "text": "😀A+B a+b", "spans": [[1, 4], [5, 8]]},
                {"line": 4, "text": "A+B", "spans": [[0, 3]]},
            ],
        }])

        result, page = self.search(self.values("a+b", upper=[UPPER], match_case=True))
        self.assertEqual(result["matches"], 1)
        self.assertEqual(page["groups"][0]["rows"][0]["spans"], [[5, 8]])

    def test_regex_whole_word_alternation_and_inline_flags(self):
        (self.hilog / KERNEL).write_text("A AA AAA 1AA A_A\n😀aa!", encoding="utf-8")
        options = self.values("(?i)a|aa", regex=True, match_case=True, whole_word=True, kernel=[KERNEL])
        result, page = self.search(options)
        self.assertEqual(result["matches"], 3)
        rows = page["groups"][0]["rows"]
        self.assertEqual([row["spans"] for row in rows], [[[0, 1], [2, 4]], [[1, 3]]])
        result, _ = self.search({**options, "pattern": "(?x) # ignore\n(?i) a | aa # trailing"})
        self.assertEqual(result["matches"], 3)
        with self.assertRaisesRegex(ValueError, "正则表达式无效"):
            prepare_search(self.root, {**options, "pattern": "("})

    def test_pages_keep_file_boundaries_and_global_file_counts(self):
        (self.hilog / UPPER).write_text("key key\n" * (PAGE_ROWS + 1), encoding="utf-8")
        (self.hilog / KERNEL).write_text("no\nkey\nkey\n", encoding="utf-8")
        result, first = self.search(self.values("key", upper=[UPPER], kernel=[KERNEL]))
        self.assertEqual(result, {"matches": (PAGE_ROWS + 1) * 2 + 2, "lines": PAGE_ROWS + 3,
                                  "pages": 2, "error": None})
        self.assertEqual(len(first["groups"][0]["rows"]), PAGE_ROWS)
        next_page = read_page(self.search_dir, 1)
        self.assertEqual([(group["kind"], group["matches"]) for group in next_page["groups"]],
                         [("upper", (PAGE_ROWS + 1) * 2), ("kernel", 2)])
        self.assertEqual([row["line"] for row in next_page["groups"][0]["rows"]], [PAGE_ROWS + 1])
        self.assertEqual([row["line"] for row in next_page["groups"][1]["rows"]], [2, 3])
        with self.assertRaises(ValueError):
            read_page(self.search_dir, 2)
        (self.search_dir / "results.sqlite3").unlink()
        with self.assertRaisesRegex(OSError, "无法读取分析结果"):
            read_page(self.search_dir, 0)

    def test_empty_query_displays_every_line_and_no_matches_remain_browsable(self):
        (self.hilog / KERNEL).write_bytes(b"first\r\n\r\ninvalid\xff")
        result, page = self.search(self.values(kernel=[KERNEL], regex=True))
        self.assertEqual(result, {"matches": 0, "lines": 3, "pages": 1, "error": None})
        self.assertEqual(page["groups"][0]["rows"], [
            {"line": 1, "text": "first", "spans": []},
            {"line": 2, "text": "", "spans": []},
            {"line": 3, "text": "invalid\ufffd", "spans": []},
        ])
        result, page = self.search(self.values("missing", kernel=[KERNEL]))
        self.assertEqual(result, {"matches": 0, "lines": 0, "pages": 0, "error": None})
        self.assertEqual(page, {"page": 0, "pages": 0, "groups": []})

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
        self.assertEqual(read_page(self.search_dir, 0)["groups"][0]["name"], KERNEL)
