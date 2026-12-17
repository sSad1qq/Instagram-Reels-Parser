import math
import unittest

from reels.application.media import caption_vector, pack_vector, unpack_vector


class VectorTests(unittest.TestCase):
    def test_text_vector_is_normalized_and_missing_is_not_zero(self) -> None:
        self.assertIsNone(caption_vector(None))
        self.assertIsNone(caption_vector("  !!! "))
        result = caption_vector("Кошка на ОКНЕ")
        assert result
        self.assertEqual(result, caption_vector("#кошка на окне!"))
        self.assertEqual(len(result), 4 * 1024)
        self.assertAlmostEqual(math.hypot(*unpack_vector(result)), 1.0, places=6)
        for values in ([0], [math.inf], [math.nan]):
            with self.assertRaises(ValueError):
                pack_vector(values)

    def test_common_words_and_parts_of_words_have_higher_similarity(self) -> None:
        def score(text: str) -> float:
            first, second = caption_vector("первый день весны"), caption_vector(text)
            assert first and second
            return math.sumprod(unpack_vector(first), unpack_vector(second))

        self.assertGreater(score("первые дни весны"), score("зимняя рыбалка"))
