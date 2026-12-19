import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from supysonic.recording_identity import RecordingSet


class RecordingSetTest(unittest.TestCase):
    def test_duplicate_needs_same_artist_title_and_nonzero_pcm_signature(self):
        with TemporaryDirectory() as directory:
            def make(i, signature, artist=1, title="One"):
                path = Path(directory) / f"{i}.flac"
                path.write_bytes(b'fLaC\x00\x00\x00"' + bytes(18) + signature * 16)
                return SimpleNamespace(id=i, artist_id=artist, title=title, path=str(path))

            a = make(1, b"a")
            group = RecordingSet([a])
            self.assertFalse(group.contains_other(a))
            self.assertTrue(group.contains_other(make(2, b"a", title="ONE")))
            self.assertFalse(group.contains_other(make(3, b"b")))
            self.assertFalse(group.contains_other(make(4, b"\x00")))
            with patch("builtins.open", side_effect=AssertionError):
                self.assertFalse(group.contains_other(make(5, b"a", artist=2)))
                self.assertFalse(group.contains_other(make(6, b"a", title="One (Live)")))
            with patch("builtins.open", side_effect=OSError):
                self.assertFalse(group.contains_other(make(7, b"a")))
