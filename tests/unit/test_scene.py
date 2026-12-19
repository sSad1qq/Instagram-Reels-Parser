import math
import subprocess
import unittest
from base64 import b64encode
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from reels.adapters.media.scene import _mean, preview_vector, scene_vector
from reels.application.media import SCENE_VECTOR_SIZE, pack_vector, unpack_vector


def line(axis: int) -> bytes:
    return b64encode(pack_vector(float(i == axis) for i in range(SCENE_VECTOR_SIZE)))


class SceneVectorTests(unittest.TestCase):
    def test_preview_uses_one_image_and_does_not_change_the_six_frame_contract(self) -> None:
        with (
            patch("reels.adapters.media.scene.available", return_value=True),
            patch("reels.adapters.media.scene.subprocess.run") as run,
        ):
            run.return_value.stdout = line(2)
            vector = preview_vector(b"frame")
            assert vector is not None
            self.assertAlmostEqual(unpack_vector(vector)[2], 1.0, places=6)
            self.assertEqual(run.call_args.kwargs["input"], b64encode(b"frame") + b"\n")
            run.return_value.stdout = b"invalid"
            self.assertIsNone(preview_vector(b"frame"))
            with self.assertRaises(ValueError):
                _mean(line(2))

    def test_six_valid_frames_give_a_unit_mean_independent_of_order(self) -> None:
        rows = [line(0), line(1)] * 3
        vector = _mean(b"\n".join(rows))
        self.assertEqual(_mean(b"\n".join(rows[::-1])), vector)
        values = unpack_vector(vector)
        self.assertAlmostEqual(math.hypot(*values), 1.0, places=6)
        self.assertAlmostEqual(values[0], math.sqrt(0.5), places=6)
        self.assertEqual(values[0], values[1])
        for raw in (b"bad!", b64encode(b"0" * 8), b64encode(bytes(SCENE_VECTOR_SIZE * 4))):
            with self.assertRaises(ValueError):
                _mean(b"\n".join([*rows[:-1], raw]))
        with self.assertRaises(ValueError):
            _mean(b"\n".join(rows[:-1]))

    def test_no_paths_on_command_line_and_no_vision_required(self) -> None:
        file = Path(self.enterContext(TemporaryDirectory())) / "private.jpg"
        file.write_bytes(b"fixture")
        frames = (file,) * 6
        with (
            patch("reels.adapters.media.scene.available", return_value=False) as available,
            patch("reels.adapters.media.scene.subprocess.run") as run,
        ):
            self.assertIsNone(scene_vector(frames))
            run.assert_not_called()
            available.return_value = True
            run.return_value.stdout = b"\n".join([line(0)] * 6)
            self.assertIsNotNone(scene_vector(frames))
            self.assertNotIn(str(file), str(run.call_args.args))
            self.assertEqual(run.call_args.kwargs["input"], (b64encode(b"fixture") + b"\n") * 6)
            run.side_effect = subprocess.TimeoutExpired("swift", 1)
            self.assertIsNone(scene_vector(frames))
