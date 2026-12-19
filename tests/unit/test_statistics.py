import json
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from reels.adapters.synthetic import synthetic_observation
from reels.application.probe import FRAME_COUNT, Sample, summary
from reels.domain.observation import Metric
from reels.domain.statistics import Details, calculate
from reels.runtime.report import Report


class StatisticsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.at = datetime(2026, 12, 16, 5, tzinfo=UTC)
        self.feed = replace(
            synthetic_observation(),
            observed_at=self.at,
            views=None,
            likes=Metric(raw="100", value=100),
            reposts=Metric(raw="10", value=10),
            shares=Metric(raw="12", value=12),
        )
        self.details = Details(
            profile_views=Metric(raw="1K", value=1000, rounded=True),
            views_checked_at=self.at + timedelta(minutes=30),
            post_time="2026-12-16T06:30:00+03:00",
            post_checked_at=self.at + timedelta(minutes=1),
            author_index=0,
            pages=2,
            scrolls=2,
        )

    def test_views_are_timed_separately_and_percentages_use_views(self) -> None:
        stats = calculate(self.feed, None, self.details)
        self.assertEqual(stats.views_per_hour, 500)
        self.assertEqual(stats.views_source, "profile")
        self.assertEqual(stats.date_source, "post")
        self.assertEqual(stats.percentages, dict(likes=10, comments=0, reposts=1, shares=1.2))
        self.assertTrue(stats.views and stats.views.rounded)
        self.assertIsNone(self.feed.views)

    def test_undefined_ratios_and_missing_counts(self) -> None:
        stats = calculate(self.feed, None, None)
        self.assertIsNone(stats.views_per_hour)
        self.assertEqual(set(stats.percentages.values()), {None})
        zero = replace(self.feed, views=Metric(raw="0", value=0))
        stats = calculate(zero, self.details.post_time, None)
        self.assertEqual(stats.views_per_hour, 0)
        self.assertEqual(set(stats.percentages.values()), {None})
        self.assertEqual(stats.views_source, "feed")
        partial = calculate(replace(self.feed, shares=None), None, self.details)
        self.assertIsNone(partial.percentages["shares"])
        self.assertEqual(partial.percentages["comments"], 0)

    def test_imprecise_and_future_dates_never_produce_a_rate(self) -> None:
        for raw in (
            None,
            "bad",
            "2026-10-10",
            "2026-10-10T00:00:00",
            "2026-12-16T05:30:00Z",
            "2026-12-16T06:30:00Z",
        ):
            stats = calculate(self.feed, raw, replace(self.details, post_time=None))
            self.assertIsNone(stats.views_per_hour)

    def test_calendar_day_survives_export_without_fabricated_hour_or_rate(self) -> None:
        with TemporaryDirectory() as tmp:
            report = Report.create(Path(tmp))
            obs = replace(self.feed, session_id=report.folder.name)
            details = replace(self.details, post_time="2026-12-15")
            sample = Sample(1, obs, None, details=details)
            report.append(sample, [b"FRAME"] * FRAME_COUNT)
            report.verdicts[1] = "correct"
            report.purge()
            saved = json.loads((report.folder / "statistics.json").read_text())["rows"][0]
            self.assertEqual(saved["published_at"], "2026-12-15")
            self.assertEqual(saved["date_source"], "post")
            self.assertIsNone(saved["views_per_hour"])

    def test_only_confirmed_dates_count_in_statistics(self) -> None:
        for raw in ("вчера", "2026-02-29", "2026-01-01T10:00:00", "0001-01-01T00:00:00+01:00"):
            sample = Sample(1, self.feed, None, published_at=raw)
            self.assertIsNone(sample.statistics.published_at)
            self.assertEqual(summary([sample], {}, None)["publication_dates"], 0)
        stamp = "2026-12-15T20:30:00Z"
        result = calculate(self.feed, stamp, replace(self.details, post_time="2026-12-15"))
        self.assertEqual((result.published_at, result.date_source), (stamp, "feed"))

    def test_session_and_sanitized_summary(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = Report.create(root)
            obs = replace(self.feed, session_id=report.folder.name)
            sample = Sample(1, obs, None)
            report.append(sample, [b"FRAME"] * FRAME_COUNT)
            with self.assertRaises(ValueError):
                report.supplement(sample, self.details, {"../side": b"bad"})
            report.supplement(sample, self.details, {"views": b"views", "date": b"date"})
            raw = json.loads((report.private / "session.json").read_text())
            self.assertEqual(raw["samples"][0]["statistics"]["views_per_hour"], 500)
            loaded = Report.load(root, report.folder.name)
            self.assertEqual(loaded, report)
            loaded.verdicts[1] = "correct"
            result = loaded.save()
            self.assertEqual(result["date_sources"], {"post": 1})
            self.assertEqual(result["view_sources"], {"profile": 1})
            self.assertNotIn("2026-12", str(result))
            self.assertNotIn(obs.reel_code, str(result))
            self.assertNotIn("1K", str(result))
            loaded.purge()
            self.assertFalse(loaded.private.exists())
            output = (loaded.folder / "statistics.json").read_text()
            for item in (obs.reel_code, obs.source_url, *obs.authors):
                self.assertNotIn(item, output)
            saved = json.loads(output)["rows"][0]
            self.assertEqual(saved["views_source"], "profile")
            self.assertTrue(saved["views"]["rounded"])
            self.assertEqual(saved["feed"]["comments"]["value"], 0)
            self.assertEqual(saved["percentages"]["shares"], 1.2)
            self.assertEqual(saved["views_per_hour"], 500)
            self.assertEqual(saved["date_source"], "post")

    def test_incorrect_observation_is_excluded_from_saved_statistics(self) -> None:
        with TemporaryDirectory() as tmp:
            report = Report.create(Path(tmp))
            obs = replace(self.feed, session_id=report.folder.name)
            report.append(Sample(1, obs, None, details=self.details), [b"FRAME"] * FRAME_COUNT)
            path = report.folder / "statistics.json"
            self.assertFalse(path.exists())
            report.verdicts[1] = "wrong"
            report.purge()
            self.assertEqual(json.loads(path.read_text())["rows"], [])

    def test_partial_statistics_keep_missing_reasons(self) -> None:
        row = Sample(
            1, self.feed, None, details=Details(post_reason="нет даты", views_reason="нет кода")
        )
        result = summary([row], {}, None)
        self.assertEqual(result["publication_dates"], 0)
        self.assertEqual(result["view_sources"], {})
        self.assertIn("нет кода", str(result["extended"]))
