import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from charge_analyzer.log_search import prepare_search
from charge_analyzer.search_jobs import SearchJobs, _Worker


class ParallelSearchTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.hilog = self.root / "hilog"
        self.hilog.mkdir()
        cache = self.root / "cache"
        cache.mkdir()
        self.jobs = SearchJobs(cache)
        self.addCleanup(self.jobs.close)
        for target, value in (("os.process_cpu_count", lambda: 4), ("_BYTES_PER_WORKER", 1)):
            patched = patch(f"charge_analyzer.search_jobs.{target}", value, create=True)
            patched.start()
            self.addCleanup(patched.stop)

    def request(self, pattern, files):
        names = []
        for number, content in enumerate(files):
            name = f"hilog.{number}.20261118-153700.txt"
            names.append(name)
            (self.hilog / name).write_text(content, encoding="utf-8")
        return prepare_search(self.root, {
            "files": {"upper": names, "kernel": []},
            "pattern": pattern, "regex": True, "match_case": True,
            "whole_word": False, "highlight": True,
        })

    def wait_for_result(self, job_id):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            result = self.jobs.inspect(0, job_id)["search"]
            if result["done"]:
                return result
            time.sleep(0.02)
        self.fail("Search did not finish")

    def test_parallel_ranges_keep_file_order_counts_and_highlights(self):
        request = self.request("hit", ["hit hit\n", "unmatched\n" * 10, "😀 hit\n", "hit\n" * 3])
        job_id = self.jobs.start(0, request)["id"]
        self.assertEqual(len(self.jobs._jobs[0].workers), 4)
        result = self.wait_for_result(job_id)
        self.assertIsNone(result["error"])
        self.assertEqual((result["matches"], result["lines"], result["rows"]), (6, 5, 8))
        self.assertEqual([(header["start"], header["name"]) for header in result["headers"]], [
            (0, request["files"][0]["name"]),
            (2, request["files"][2]["name"]),
            (4, request["files"][3]["name"]),
        ])
        rows = self.jobs.inspect(0, job_id, window=(1, 4))["rows"]
        self.assertEqual(rows[0]["spans"], [[0, 3], [4, 7]])
        self.assertEqual(rows[2], {"line": 1, "text": "😀 hit", "spans": [[2, 5]]})

    def test_cancellation_stops_every_worker_before_removing_indexes(self):
        request = self.request("(a+)+$", ["a" * 1000 + "!" for _ in range(4)])
        job_id = self.jobs.start(0, request)["id"]
        job = self.jobs._jobs[0]
        result = self.jobs.inspect(0, job_id, cancel=True)["search"]
        self.assertEqual(result["error"], "查询已取消。")
        self.assertTrue(all(worker.process.poll() is not None for worker in job.workers))
        self.assertFalse(job.directory.exists())

    def test_partial_launch_failure_stops_started_workers(self):
        request = self.request("(a+)+$", ["a" * 1000 + "!" for _ in range(4)])
        started = []
        start_worker = _Worker.start

        def start(directory, options):
            if started:
                raise OSError("worker unavailable")
            worker = start_worker(directory, options)
            started.append(worker)
            return worker

        with patch.object(_Worker, "start", side_effect=start):
            with self.assertRaisesRegex(OSError, "worker unavailable"):
                self.jobs.start(0, request)
        self.assertTrue(all(worker.process.poll() is not None for worker in started))
        self.assertEqual(list(self.jobs.directory.iterdir()), [])
