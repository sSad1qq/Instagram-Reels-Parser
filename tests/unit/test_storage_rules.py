import unittest
from dataclasses import replace

from reels.adapters.synthetic import synthetic_observation
from reels.application.probe import Sample
from reels.application.storage import validate_sample
from reels.domain.statistics import Details


class StorageRuleTests(unittest.TestCase):
    def test_wrong_session_position_or_missing_skip_reason(self) -> None:
        obs = synthetic_observation()
        for event in (
            Sample(0, None, "нет ссылки"),
            Sample(1, None, " "),
            Sample(1, None, "смена карточки", caption="чужой текст"),
            Sample(1, None, "смена карточки", details=Details()),
            Sample(1, obs, "смена автора"),
            Sample(2, obs, None),
            Sample(1, replace(obs, session_id="other"), None),
        ):
            with self.subTest(event=event), self.assertRaises(ValueError):
                validate_sample(obs.session_id, event)

    def test_invalid_supplement(self) -> None:
        obs = synthetic_observation()
        naive = obs.observed_at.replace(tzinfo=None)
        for extra in (
            Details(views_checked_at=naive),
            Details(post_checked_at=naive),
            Details(profile_views=obs.views),
            Details(post_time="2026-01-01T10:00:00Z"),
            Details(author_index=len(obs.authors)),
            Details(author_index=-1),
            Details(profile_views=obs.views, views_checked_at=obs.observed_at, views_reason="нет"),
        ):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                validate_sample(obs.session_id, Sample(1, obs, None, details=extra))
