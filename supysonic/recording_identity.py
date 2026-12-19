"""Conservatively compare FLAC recordings without decoding or hashing media."""
from collections import defaultdict
from unicodedata import normalize


def _bucket(track):
    return getattr(track, "artist_id", None), normalize(
        "NFKC", getattr(track, "title", "") or ""
    ).casefold().strip()


def recording_key(track):
    path = getattr(track, "path", None)
    if isinstance(path, str) and path.lower().endswith(".flac"):
        try:
            with open(path, "rb") as stream:
                header = stream.read(42)
        except OSError:
            header = b""
        # STREAMINFO first, length 34. Compare sample format, count and nonzero PCM MD5.
        if (len(header) == 42 and header[:4] == b"fLaC" and header[4] & 127 == 0
                and header[5:8] == b'\x00\x00"' and any(header[26:])):
            return _bucket(track), header[18:42]
    return "id", track.id


class RecordingSet:
    """Only read file headers when two distinct tracks share artist and title."""

    def __init__(self, tracks=()):
        self.groups = defaultdict(dict)
        self.keys = {}
        for track in tracks:
            self.add(track)

    def add(self, track):
        self.groups[_bucket(track)][track.id] = track

    def _key(self, track):
        if track.id not in self.keys:
            self.keys[track.id] = recording_key(track)
        return self.keys[track.id]

    def contains_other(self, track):
        return any(
            other.id != track.id and self._key(other) == self._key(track)
            for other in self.groups.get(_bucket(track), {}).values()
        )
