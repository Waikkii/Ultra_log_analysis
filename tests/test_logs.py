from datetime import datetime, timezone
import gzip
from pathlib import Path
import tempfile
import unittest

from charge_analyzer.logs import find_captures, log_status, unpack_kernel


def time_at(hour: int, minute: int = 0) -> int:
    return int(datetime(2026, 11, 18, hour, minute, tzinfo=timezone.utc).timestamp()) * 1000


def capture(folder: Path) -> Path:
    (folder / "charge-log").mkdir(parents=True)
    (folder / "hilog").mkdir()
    return folder


class LogPreparationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def test_discovery_requires_sibling_directories_and_prefers_nearest(self):
        nearest_a = capture(self.root / "a")
        nearest_b = capture(self.root / "b")
        nested = capture(self.root / "0" / "nested")
        (self.root / "separate" / "charge-log").mkdir(parents=True)
        (self.root / "other" / "hilog").mkdir(parents=True)
        (self.root / "file" / "hilog").mkdir(parents=True)
        (self.root / "file" / "charge-log").touch()

        self.assertEqual(find_captures(self.root), [nearest_a, nearest_b, nested])
        self.assertEqual(find_captures(nearest_a), [nearest_a])

    def test_discovery_does_not_follow_directory_symlinks(self):
        real = capture(self.root / "real")
        try:
            (self.root / "link").symlink_to(real, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("Directory symlinks are unavailable")
        self.assertEqual(find_captures(self.root), [real])

    def test_upper_log_status_matches_entire_name_in_hilog_or_out(self):
        folder = capture(self.root)
        hilog, out = folder / "hilog", folder / "out"
        out.mkdir()
        plain = "hilog.1.20261118-100000"
        decrypted = "hilog.2.20261118-110000"
        pending = "hilog.3.20261118-120000"
        for name in (plain, decrypted, pending):
            (hilog / f"{name}.gz").touch()
        (hilog / f"{plain}.txt").touch()
        (out / f"{decrypted}.txt").touch()
        (out / "hilog.3.20261131-120000.txt").touch()
        (out / "hilog_kmsg.4.20261118-120000.txt").touch()

        self.assertEqual(log_status(folder), {
            "upper": [
                {"name": f"{plain}.txt", "start": time_at(10), "ready": True},
                {"name": f"{decrypted}.txt", "start": time_at(11), "ready": True},
                {"name": f"{pending}.txt", "start": time_at(12), "ready": False},
            ],
            "kernel": [],
        })

    def test_kernel_unpack_uses_next_distinct_start_and_retains_inputs(self):
        folder = capture(self.root)
        hilog = folder / "hilog"
        names = ["hilog_kmsg.4.20261118-100000", "hilog_kmsg.2.20261118-100000",
                 "hilog_kmsg.5.20261118-110000", "hilog_kmsg.0.20261118-120000"]
        for name in names:
            (hilog / f"{name}.gz").write_bytes(gzip.compress(name.encode()))

        self.assertEqual([item["end"] for item in log_status(folder)["kernel"]],
                         [time_at(11), time_at(11), time_at(12), None])
        unpacked = unpack_kernel(folder, time_at(10, 30), time_at(11))
        self.assertCountEqual(unpacked, [f"{name}.txt" for name in names[:3]])
        for name in names[:3]:
            self.assertEqual((hilog / f"{name}.txt").read_text(), name)
            self.assertTrue((hilog / f"{name}.gz").is_file())
        self.assertEqual(unpack_kernel(folder, time_at(11), time_at(11, 30)), [])
        self.assertEqual(unpack_kernel(folder, time_at(13), time_at(13)), [f"{names[-1]}.txt"])

    def test_truncated_gzip_leaves_no_partial_output_and_can_be_retried(self):
        folder = capture(self.root)
        hilog = folder / "hilog"
        corrupt_name = "hilog_kmsg.1.20261118-100000"
        valid_name = "hilog_kmsg.2.20261118-110000"
        corrupt = hilog / f"{corrupt_name}.gz"
        compressed = gzip.compress(b"kernel log data" * 10)
        corrupt.write_bytes(compressed[:-5])
        (hilog / f"{valid_name}.gz").write_bytes(compressed)

        with self.assertRaisesRegex(OSError, corrupt_name):
            unpack_kernel(folder, time_at(10), time_at(11))
        self.assertCountEqual([path.name for path in hilog.iterdir()],
                              [corrupt.name, f"{valid_name}.gz", f"{valid_name}.txt"])
        self.assertEqual([item["ready"] for item in log_status(folder)["kernel"]], [False, True])
        corrupt.write_bytes(compressed)
        self.assertEqual(unpack_kernel(folder, time_at(10), time_at(11)), [f"{corrupt_name}.txt"])
