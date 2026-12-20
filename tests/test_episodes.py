"""Tests for episode folder creation.

Uses the standard-library unittest runner, so no extra packages are needed:

    python -m unittest discover -s tests -v
"""

import tempfile
import unittest
from pathlib import Path

from src.automation.episodes import (
    EPISODE_SUBDIRECTORIES,
    create_episode,
    format_episode_name,
)


class FormatEpisodeNameTests(unittest.TestCase):
    def test_pads_to_three_digits(self):
        self.assertEqual(format_episode_name(1), "day-001")
        self.assertEqual(format_episode_name(42), "day-042")
        self.assertEqual(format_episode_name(365), "day-365")

    def test_allows_more_than_three_digits(self):
        self.assertEqual(format_episode_name(1000), "day-1000")

    def test_rejects_zero_and_negative(self):
        for number in (0, -1):
            with self.assertRaises(ValueError):
                format_episode_name(number)

    def test_rejects_non_integers(self):
        for value in ("1", 1.0, True):
            with self.assertRaises(TypeError):
                format_episode_name(value)


class CreateEpisodeTests(unittest.TestCase):
    def setUp(self):
        # Each test gets its own temporary episodes folder.
        self._temp_dir = tempfile.TemporaryDirectory()
        self.episodes_root = Path(self._temp_dir.name) / "episodes"

    def tearDown(self):
        self._temp_dir.cleanup()

    def test_creates_episode_with_all_subdirectories(self):
        episode_path = create_episode(1, episodes_root=self.episodes_root)

        self.assertEqual(episode_path, self.episodes_root / "day-001")
        self.assertTrue(episode_path.is_dir())
        for subdirectory in EPISODE_SUBDIRECTORIES:
            self.assertTrue((episode_path / subdirectory).is_dir(), subdirectory)

    def test_existing_episode_is_not_overwritten(self):
        episode_path = create_episode(2, episodes_root=self.episodes_root)
        marker = episode_path / "script" / "script.json"
        marker.write_text('{"keep": true}', encoding="utf-8")

        with self.assertRaises(FileExistsError):
            create_episode(2, episodes_root=self.episodes_root)

        # The existing file must be untouched.
        self.assertEqual(marker.read_text(encoding="utf-8"), '{"keep": true}')

    def test_invalid_number_creates_nothing(self):
        with self.assertRaises(ValueError):
            create_episode(0, episodes_root=self.episodes_root)
        self.assertFalse(self.episodes_root.exists())


if __name__ == "__main__":
    unittest.main()
