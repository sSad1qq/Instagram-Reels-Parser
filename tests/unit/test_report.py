import json
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from reels.adapters.synthetic import synthetic_observation
from reels.application.probe import FRAME_COUNT, Media, Sample
from reels.runtime.paths import data_root
from reels.runtime.report import Report


class ReportTests(unittest.TestCase):
    def test_roundtrip_and_purge(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = Report.create(root)
            obs = replace(synthetic_observation(), session_id=report.folder.name)
            row = Sample(1, obs, None, Media(True, None, "unknown"), "private caption")
            report.append(row, [b"FRAME"] * FRAME_COUNT)
            report.append(Sample(2, None, "смена карточки"), [])
            loaded = Report.load(root, report.folder.name)
            self.assertEqual(loaded, report)
            self.assertFalse(loaded.save()["matching_passed"])
            with self.assertRaises(ValueError):
                loaded.purge()
            loaded.verdicts[1] = "correct"
            loaded.save()
            loaded.purge()
            self.assertFalse(report.private.exists())
            raw = (report.folder / "report.json").read_text()
            for item in [obs.reel_code, obs.source_url, *obs.authors, "private caption", "FRAME"]:
                self.assertNotIn(item, raw)
            self.assertEqual(json.loads(raw)["correct"], 1)
            with self.assertRaises(ValueError):
                Report.load(root, report.folder.name)

    def test_no_evidence_or_invalid_id(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaises(ValueError):
                Report.load(root, "../other")
            report = Report.create(root)
            obs = replace(synthetic_observation(), session_id=report.folder.name)
            with self.assertRaises(ValueError):
                report.append(Sample(1, obs, None), [])

    def test_private_files_cannot_be_placed_in_checkout(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".git").mkdir()
            for unsafe in ["./local", str(root / "test" / "data")]:
                with (
                    patch.dict("os.environ", {"REELS_HOME": unsafe}),
                    self.assertRaises(ValueError),
                ):
                    data_root()
