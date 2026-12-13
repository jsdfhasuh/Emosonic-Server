import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from xml.etree import ElementTree as ET
from xml.parsers.expat import ExpatError

from supysonic import db
from supysonic.frontend.metadata_actions import assignPrimaryArtist
from supysonic.nfo.artist_credits import (
    album_nfo_path, artist_aliases, plan_folder, update_xml, write_plan,
)
from supysonic.nfo.artist_jobs import process_pending, queue_album
from supysonic.scanner_func.scanner_file import resolveAlbumContext
from supysonic.scanner_func.scanner_nfo import readNfo
from supysonic.scanner_func.scanner_persist import resolveTrackArtists


SAMPLE = """<album attribute="keep">
<!--keep--><title>Hebe Tien</title><albumartist>Hebe Tien</albumartist>
<artist>Hebe Tien, K/DA, 于果</artist>
<track><cdnum>1</cdnum><position>01</position><title>Song</title>
<artist>Hebe Tien, 于果</artist><comment>Hebe Tien</comment></track>
<other><artist>Hebe Tien</artist></other></album>""".encode()


class ArtistNfoTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.path = root / "Release" / "album.nfo"
        self.path.parent.mkdir()
        db.init_database("sqlite:///" + (root / "nfo.sqlite").as_posix())
        self.addCleanup(db.release_database)
        self.library = db.Folder.create(name="root", root=True, path=str(root))
        self.folder = db.Folder.create(name="Release", root=False, path=str(self.path.parent), parent=self.library)
        self.source = db.Artist.create(name="Hebe Tien")
        self.target = db.Artist.create(name="田馥甄")
        self.guest = db.Artist.create(name="于果")
        self.album = db.Album.create(name="Release", artist=self.source)
        self.track = db.Track.create(
            album=self.album, title="Song", path=str(self.path.with_name("01.flac")),
            disc=1, number=1, duration=210, bitrate=256, artist=self.source,
            folder=self.folder, root_folder=self.library, last_modification=1,
        )
        for artist in [self.source, self.guest]:
            db.AlbumArtist.create(album_id=self.album, artist_id=artist)
            db.TrackArtist.create(track_id=self.track, artist_id=artist)

    def run_jobs(self, watcher=None):
        with patch("supysonic.nfo.artist_jobs._SETTLE_SECONDS", 0):
            return process_pending(None, watcher)

    def test_manual_alias_persists_and_rescans_without_alias_db(self):
        self.path.write_bytes(SAMPLE)
        assignPrimaryArtist(self.source, self.target)
        watcher = Mock()
        self.assertEqual(self.run_jobs(watcher)["written"], 1)
        watcher.suppress_nfo_path.assert_called_once_with(str(self.path), 30)
        root = ET.parse(self.path).getroot()
        self.assertEqual(root.findtext("artist"), "田馥甄, K/DA, 于果")
        self.assertEqual(root.findtext("other/artist"), "Hebe Tien")
        self.assertEqual(root.findtext("title"), "Hebe Tien")
        self.assertEqual(root.findtext("track/comment"), "Hebe Tien")
        self.assertIn(b"<!--keep-->", self.path.read_bytes())
        self.assertIsNone(plan_folder(self.folder, artist_aliases()))
        db.Artist.update(real_artist=None).where(db.Artist.id == self.source.id).execute()
        db.Artist.create(name="K/DA")
        tag = SimpleNamespace(album="Release", artist="Hebe Tien", albumartist="Hebe Tien")
        scanner = SimpleNamespace()
        data, artists, album, _ = resolveAlbumContext(scanner, self.track.path, tag)
        self.assertEqual(album.artist.name, "田馥甄")
        self.assertEqual(artists, ["田馥甄", "K/DA", "于果"])
        names, primary = resolveTrackArtists(scanner, data, {"disc": 1, "number": 1}, artists)
        self.assertEqual(names, ["田馥甄", "于果"])
        self.assertEqual(primary.name, "田馥甄")

    def test_create_and_retry_without_losing_guests(self):
        assignPrimaryArtist(self.source, self.target)
        queue_album(self.album.id)
        with patch("supysonic.nfo.artist_credits.os.link", side_effect=OSError):
            self.assertEqual(self.run_jobs()["failed"], 1)
        self.assertFalse(self.path.exists())
        self.assertEqual(self.run_jobs()["written"], 1)
        data = readNfo(str(self.path))["album"]
        self.assertEqual(data["artist"], ["田馥甄", "于果"])
        self.assertEqual(data["track"][0]["artist"], ["田馥甄", "于果"])
        self.assertEqual(self.run_jobs()["written"], 0)

    def test_lock_invalid_and_changed_file(self):
        aliases = {"Hebe Tien": "田馥甄"}
        locked = SAMPLE.replace(b"<title>", b"<lock_data>True</lock_data><title>", 1)
        self.assertEqual(update_xml(locked, aliases), locked)
        with self.assertRaises(ExpatError):
            update_xml(b"<album>", aliases)
        self.path.write_bytes(SAMPLE)
        plan = plan_folder(self.folder, aliases)
        self.path.write_bytes(locked)
        with self.assertRaises(OSError):
            write_plan(plan)
        self.assertEqual(self.path.read_bytes(), locked)

    def test_parent_disc_and_incomplete_or_mixed_folders(self):
        self.path.write_bytes(SAMPLE)
        self.assertEqual(album_nfo_path(self.path.parent / "CD1"), self.path)
        self.assertNotEqual(album_nfo_path(self.path.parent / "Collection"), self.path)
        album = db.Album.create(name="Other", artist=self.source)
        db.Track.create(album=album, title="Other", path=str(self.path.with_name("02.flac")),
                        disc=1, number=2, duration=21, bitrate=256, artist=self.source,
                        folder=self.folder, root_folder=self.library, last_modification=1)
        self.assertIsNone(plan_folder(self.folder, {"Hebe Tien": "田馥甄"}))

    @patch("supysonic.nfo.artist_jobs.validate_recommendation_settings")
    @patch("supysonic.nfo.artist_jobs.load_album_discovery_settings", return_value=SimpleNamespace(storefront="tr"))
    @patch("supysonic.nfo.artist_jobs.propose_names", return_value={"1": "田馥甄"})
    @patch("supysonic.nfo.artist_jobs._recording_artist", return_value="123")
    @patch("supysonic.nfo.artist_jobs.apple_confirms")
    def test_ordinary_import_requires_apple_confirmation(self, confirm, recording, propose, *unused):
        self.path.write_bytes(SAMPLE)
        queue_album(self.album.id, discover=True)
        confirm.return_value = False
        self.assertEqual(self.run_jobs()["written"], 0)
        self.assertEqual(self.path.read_bytes(), SAMPLE)
        confirm.return_value = True
        queue_album(self.album.id, discover=True)
        queue_album(self.album.id, discover=True)
        self.assertEqual(self.run_jobs(), {"localized": 1, "written": 1, "failed": 0})
        self.assertEqual(propose.call_count, 2)
        self.assertEqual(recording.call_args.args[2], "tr")
        self.assertEqual(readNfo(str(self.path))["album"]["albumartist"], ["田馥甄"])
