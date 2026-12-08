from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from main import main


class ChargeReportTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()

    def make_charge_folder(self, path: Path) -> Path:
        path.mkdir(parents=True)
        (path / "charge-log.0").write_text("Time\tvbat_v\n2026-11-18 15:37:17 >\t4100\n", encoding="utf-8")
        return path

    def analyze(self, folder: Path, *options: str) -> Path:
        stdout = StringIO()
        with redirect_stdout(stdout):
            self.assertEqual(main(["analyze", "charge-log", str(folder), *options]), 0)
        return Path(stdout.getvalue().strip())

    def report_data(self, output: Path) -> dict:
        html = output.read_text(encoding="utf-8")
        script = html.split('<script type="application/json" id="log-data">', 1)[1]
        return json.loads(script.split("</script>", 1)[0])

    def test_nested_capture_saves_beside_charge_folder(self):
        capture = self.root / "collector" / "设备 A"
        source = self.make_charge_folder(capture / "charge-log")
        (capture / "hilog").mkdir()

        output = self.analyze(self.root, "--capture", "--no-open")
        self.assertEqual(output, capture / "ChargeLogAnalysis.html")
        data = self.report_data(output)
        self.assertEqual(data["capture_folder"], str(capture))
        self.assertEqual(data["folder"], str(source))
        regenerated = self.analyze(self.root, "--capture", "--no-open")
        self.assertEqual(regenerated, output)
        self.assertNotEqual(self.report_data(regenerated)["report_id"], data["report_id"])

    def test_direct_log_folder_saves_in_parent(self):
        source = self.make_charge_folder(self.root / "legacy")
        output = self.analyze(source, "--no-open")

        self.assertEqual(output, self.root / "ChargeLogAnalysis.html")
        data = self.report_data(output)
        self.assertEqual(data["folder"], str(source))
        self.assertNotIn("capture_folder", data)

    def test_explicit_output_still_overrides_default(self):
        capture = self.root / "phone"
        self.make_charge_folder(capture / "charge-log")
        (capture / "hilog").mkdir()
        chosen = self.root / "export.html"

        output = self.analyze(self.root, "--no-open", "--output", str(chosen))
        self.assertEqual(output, chosen)
        self.assertEqual(self.report_data(output)["capture_folder"], str(capture))
        self.assertFalse((capture / "ChargeLogAnalysis.html").exists())

    def test_live_report_capture_metadata_follows_selected_capture(self):
        captures = [self.root / "a", self.root / "b"]
        for capture in captures:
            self.make_charge_folder(capture / "charge-log")
            (capture / "hilog").mkdir()

        def serve(root, discovered, read_report, first):
            self.assertEqual(root, self.root)
            self.assertEqual(discovered, captures)
            self.assertEqual(first["capture_folder"], str(captures[0]))
            second = read_report(captures[1])
            self.assertEqual(second["capture_folder"], str(captures[1]))
            self.assertEqual(second["folder"], str(captures[1] / "charge-log"))
            return True

        with patch("main.serve_reports", side_effect=serve) as server:
            self.analyze(self.root, "--capture")
        server.assert_called_once()
