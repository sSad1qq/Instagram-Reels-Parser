import unittest
from unittest.mock import Mock

from reels.adapters.synthetic import synthetic_observation
from reels.application.demo import Settings, run_demo


class DemoTests(unittest.TestCase):
    def test_offline_by_default_and_reads_once(self) -> None:
        source = Mock(return_value=synthetic_observation())
        self.assertEqual(run_demo(source, Settings()), source.return_value)
        source.assert_called_once_with()

    def test_external_actions_are_rejected_before_reading(self) -> None:
        for settings in (
            Settings(collection_enabled=True),
            Settings(judging_enabled=True),
            Settings(delivery_enabled=True),
        ):
            with self.subTest(settings=settings):
                source = Mock()
                with self.assertRaises(ValueError):
                    run_demo(source, settings)
                source.assert_not_called()
