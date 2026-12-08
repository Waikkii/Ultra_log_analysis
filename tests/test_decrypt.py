import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from charge_analyzer.decrypt import decrypt_upper


FAKE_HILOG = """
import json
from pathlib import Path
import sys
import time

assert sys.argv[1:3] == ["parse", "-o"]
output = Path(sys.argv[3])
assert output.is_absolute()
assert output.name == "out" and output.parent.parent == Path.cwd()
hilog = Path("hilog")
assert hilog.is_dir() and Path("charge-log").is_dir()
archives = {path.name for path in hilog.glob("hilog.*.gz") if path.is_file()}

fixture = json.loads((hilog / "responses.json").read_text(encoding="utf-8"))
print("preflight {info} and an unmatched brace {", flush=True)
for item in fixture["items"]:
    assert item["name"] in archives or item.get("unrelated")
    if item.get("contents") is not None:
        target = output / Path(item["name"]).with_suffix(".txt").name
        target.write_text(item["contents"], encoding="utf-8")
    result = {
        "filename": "D:\\\\A Capture\\\\hilog\\\\" + item["name"],
        "msg": item.get("msg", "success"),
        "status": item.get("status", 200),
    }
    print(json.dumps(result, indent=4), flush=True)
    if item.get("wait_for_progress"):
        acknowledgement = hilog / "progress-acknowledged"
        deadline = time.monotonic() + 5
        while not acknowledgement.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert acknowledgement.is_file(), "progress arrived after the command exited"
print("finished", flush=True)
for diagnostic in fixture.get("diagnostics", []):
    print(diagnostic, file=sys.stderr, flush=True)
sys.exit(fixture.get("exit_code", 0))
"""


class DecryptionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve() / "测试 抓取"
        self.hilog = self.root / "hilog"
        self.hilog.mkdir(parents=True)
        (self.root / "charge-log").mkdir()
        self.out = self.root / "out"
        self.script = Path(temporary.name) / "fake_hilog.py"
        self.script.write_text(FAKE_HILOG, encoding="utf-8")

    def source(self, sequence: int) -> str:
        name = f"hilog.{sequence}.20261118-153700.gz"
        (self.hilog / name).write_bytes(b"encrypted")
        return name

    def output(self, source: str) -> Path:
        return self.out / Path(source).with_suffix(".txt")

    def run_decrypt(self, items, progress, exit_code=0, diagnostics=()):
        (self.hilog / "responses.json").write_text(
            json.dumps({"items": items, "exit_code": exit_code, "diagnostics": diagnostics}), encoding="utf-8"
        )
        real_popen = subprocess.Popen

        def run_fake_cli(args, **kwargs):
            self.assertEqual(args[0], str(Path(sys.executable).absolute()))
            self.assertEqual(kwargs["cwd"], self.root)
            self.assertFalse(kwargs.get("shell"))
            return real_popen([args[0], str(self.script), *args[1:]], **kwargs)

        with (
            patch("charge_analyzer.decrypt.shutil.which", return_value=sys.executable) as which,
            patch("charge_analyzer.decrypt.subprocess.Popen", side_effect=run_fake_cli),
        ):
            try:
                return decrypt_upper(self.root, progress=progress)
            finally:
                which.assert_called_once_with("hilog")
                self.assertEqual(list(self.root.glob(".hilog-decrypt-*")), [])

    def test_streams_unique_results_for_every_encrypted_upper_log(self):
        first, second = self.source(1), self.source(2)
        (self.hilog / "hilog_kmsg.3.20261118-153700.gz").touch()
        self.out.mkdir()
        self.output(first).write_text("previous", encoding="utf-8")
        updates = []

        def progress(processed, total, failed):
            updates.append((processed, total, failed))
            if processed == 1:
                (self.hilog / "progress-acknowledged").touch()

        published = self.run_decrypt([
            {"name": "hilog.10.20261118-153700.gz", "contents": "unrelated", "unrelated": True},
            {"name": first, "contents": "updated", "wait_for_progress": True},
            {"name": first},
            {"name": second, "contents": "new", "status": 999},
        ], progress)

        self.assertEqual(updates, [(0, 2, 0), (1, 2, 0), (2, 2, 0)])
        self.assertEqual(published, [self.output(first).name, self.output(second).name])
        self.assertEqual(self.output(first).read_text(encoding="utf-8"), "updated")
        self.assertEqual(self.output(second).read_text(encoding="utf-8"), "new")
        self.assertCountEqual(list(self.out.iterdir()), [self.output(first), self.output(second)])
        self.assertTrue((self.hilog / first).is_file())

    def test_preserves_existing_outputs_and_publishes_only_verified_successes(self):
        success, failed, missing_output, missing_result = [self.source(i) for i in range(4)]
        self.out.mkdir()
        self.output(failed).write_text("previously ready", encoding="utf-8")
        self.output(missing_output).write_text("previous output", encoding="utf-8")
        updates = []

        with self.assertRaises(OSError) as caught:
            self.run_decrypt([
                {"name": failed, "contents": "partial", "msg": "decrypt {failed}", "status": 999},
                {"name": success, "contents": "new"},
                {"name": missing_output, "status": 999},
            ], lambda *values: updates.append(values), exit_code=3)

        error = str(caught.exception)
        self.assertIn(f"{failed}：decrypt {{failed}}（状态 999）", error)
        self.assertIn(f"{missing_output}：命令报告成功，但未生成同名 .txt 文件", error)
        self.assertIn(f"{missing_result}：命令未返回此文件的处理结果", error)
        self.assertIn("hilog 命令退出码为 3", error)
        self.assertNotIn("preflight", error)
        self.assertEqual(updates, [(0, 4, 0), (1, 4, 1), (2, 4, 1), (3, 4, 1), (4, 4, 3)])
        self.assertEqual(self.output(success).read_text(encoding="utf-8"), "new")
        self.assertEqual(self.output(failed).read_text(encoding="utf-8"), "previously ready")
        self.assertEqual(self.output(missing_output).read_text(encoding="utf-8"), "previous output")
        self.assertFalse(self.output(missing_result).exists())

    def test_reports_bounded_command_diagnostics_when_no_file_result_arrives(self):
        source = self.source(1)
        diagnostics = ["earlier output", "help item one", "help item two", "missing dictionary", "x" * 500]

        with self.assertRaises(OSError) as caught:
            self.run_decrypt([], None, exit_code=2, diagnostics=diagnostics)

        error = str(caught.exception)
        self.assertIn(f"{source}：命令未返回此文件的处理结果", error)
        self.assertIn("hilog 命令退出码为 2", error)
        self.assertIn("missing dictionary", error)
        self.assertNotIn("earlier output", error)
        self.assertNotIn("x" * 241, error)

    def test_missing_command_explains_path_requirement(self):
        self.source(1)
        updates = []
        with patch("charge_analyzer.decrypt.shutil.which", return_value=None):
            with self.assertRaisesRegex(OSError, "找不到 hilog 命令.*PATH"):
                decrypt_upper(self.root, progress=lambda *values: updates.append(values))
        self.assertEqual(updates, [(0, 1, 0)])
