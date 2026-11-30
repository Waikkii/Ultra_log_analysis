"""Verify the persisted queries and named pattern configuration."""

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from charge_analyzer.config import load_config
from charge_analyzer.search_history import add_history, clear_history, load_history


def query(pattern: str, *, match_case: bool = False) -> dict:
    return {"pattern": pattern, "regex": True, "match_case": match_case, "whole_word": False}


class SearchHistoryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.path = self.root / "state" / "search-history.json"
        path_override = patch("charge_analyzer.search_history._history_path", return_value=self.path)
        path_override.start()
        self.addCleanup(path_override.stop)

    def test_empty_search_does_not_create_or_change_history(self):
        self.assertEqual(load_history(), [])
        self.assertEqual(add_history(query("")), [])
        self.assertFalse(self.path.exists())
        saved = add_history(query("error"))
        self.assertEqual(add_history(query("")), saved)

    def test_deduplicates_identical_options_and_can_clear(self):
        first = query("battery")
        second = query("battery", match_case=True)
        add_history(first)
        add_history(second)
        self.assertEqual(add_history(first), [first, second])
        self.assertEqual(load_history(), [first, second])
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8")), [first, second])
        clear_history()
        self.assertEqual(load_history(), [])

    def test_concurrent_queries_preserve_records_and_limit(self):
        records = [query(f"pattern-{index}") for index in range(20)]
        with ThreadPoolExecutor(max_workers=4) as executor:
            list(executor.map(add_history, records))
        self.assertCountEqual(load_history(), records)
        newest = query("latest")
        history = add_history(newest)
        self.assertEqual(history[0], newest)
        self.assertEqual(len(history), 20)

    def test_corruption_can_be_reported_and_cleared(self):
        self.path.parent.mkdir()
        self.path.write_text("{invalid", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "无法读取查询历史文件"):
            load_history()
        clear_history()
        self.assertEqual(load_history(), [])


class SearchPresetTests(unittest.TestCase):
    def test_custom_regex_is_preserved_and_presets_are_optional(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = root / "config.json"
            config.write_text("{}", encoding="utf-8")
            self.assertEqual(load_config(root)["log_search_presets"], {})

            pattern = r"^sERROR "
            config.write_text(json.dumps({"log_search_presets": {" 错误 ": pattern}}), encoding="utf-8")
            self.assertEqual(load_config(root)["log_search_presets"], {"错误": pattern})

            config.write_text(json.dumps({"log_search_presets": {"错误": []}}), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "log_search_presets"):
                load_config(root)
