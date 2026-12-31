# This file is part of Supysonic.
# Supysonic is a Python implementation of the Subsonic server API.
#
# Copyright (C) 2017-2022 Alban 'spl0k' Féron
#
# Distributed under terms of the GNU AGPLv3 license.

import os.path
import shutil
import tempfile
import unittest
import uuid

from contextlib import closing
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock, patch

import mediafile
from mutagen.flac import FLAC
from PIL import Image

from supysonic.api.media import _FlacNoPictureFile, _open_flac_no_picture
from supysonic.db import Folder, Artist, Album, Track

from .apitestbase import ApiTestBase


class MediaTestCase(ApiTestBase):
    def setUp(self):
        super().setUp()

        folder = Folder.create(
            name="Root",
            path=os.path.abspath("tests/assets"),
            root=True,
            cover_art="cover.jpg",
        )
        folder = Folder.get(name="Root")
        self.folderid = folder.id

        artist = Artist.create(name="Artist")
        album = Album.create(artist=artist, name="Album")

        track = Track.create(
            title="23bytes",
            number=1,
            disc=1,
            artist=artist,
            album=album,
            path=os.path.abspath("tests/assets/23bytes"),
            root_folder=folder,
            folder=folder,
            duration=2,
            bitrate=320,
            last_modification=0,
        )
        self.trackid = track.id

        self.formats = ["mp3", "flac", "ogg", "m4a"]
        self.format_trackids = {}
        for i, format_name in enumerate(self.formats):
            track_embeded_art = Track.create(
                title="[silence]",
                number=1,
                disc=1,
                artist=artist,
                album=album,
                path=os.path.abspath(f"tests/assets/formats/silence.{format_name}"),
                root_folder=folder,
                folder=folder,
                duration=2,
                bitrate=320,
                last_modification=0,
            )
            self.format_trackids[format_name] = track_embeded_art.id
            self.formats[i] = track_embeded_art.id

    def test_lyrics_ignores_malformed_external_response(self):
        self.config.WEBAPP["online_lyrics"] = True
        response = Mock(content=b"<SearchLyricResult></Lyric>")

        with patch("supysonic.api.media.requests.get", return_value=response):
            rv, child = self._make_request(
                "getLyrics",
                {"artist": "Nobody", "title": "Nowhere"},
                tag="lyrics",
            )

        self.assertIsNone(child.text)

    def test_stream(self):
        self._make_request("stream", error=10)
        self._make_request("stream", {"id": "string"}, error=0)
        self._make_request("stream", {"id": str(uuid.uuid4())}, error=70)
        self._make_request("stream", {"id": str(self.folderid)}, error=0)
        self._make_request(
            "stream", {"id": str(self.trackid), "maxBitRate": "string"}, error=0
        )
        self._make_request(
            "stream", {"id": str(self.trackid), "timeOffset": 2}, error=0
        )
        self._make_request(
            "stream", {"id": str(self.trackid), "size": "640x480"}, error=0
        )

        with closing(
            self.client.get(
                "/rest/stream.view",
                query_string={
                    "u": "alice",
                    "p": "Alic3",
                    "c": "tests",
                    "id": str(self.trackid),
                },
            )
        ) as rv:
            self.assertEqual(rv.status_code, 200)
            self.assertEqual(len(rv.data), 23)
        self.assertEqual(Track[self.trackid].play_count, 1)

    def test_stream_media_headers_head_and_range_probe(self):
        trackid = self.format_trackids["flac"]
        track = Track[trackid]
        args = {
            "u": "alice",
            "p": "Alic3",
            "c": "tests",
            "id": str(trackid),
        }

        with closing(
            self.client.head("/rest/stream.view", query_string=args)
        ) as rv:
            self.assertEqual(rv.status_code, 200)
            self.assertEqual(rv.data, b"")
            self.assertEqual(rv.headers["Accept-Ranges"], "bytes")
            self.assertEqual(rv.headers["EmoSonic-Source-Container"], "flac")
            self.assertEqual(rv.headers["EmoSonic-Output-Container"], "flac")
            self.assertEqual(
                rv.headers["EmoSonic-Source-Attached-Picture-Count"], "1"
            )
            self.assertEqual(
                rv.headers["EmoSonic-Output-Attached-Picture-Count"], "1"
            )
            self.assertEqual(rv.headers["EmoSonic-Sanitized-Available"], "true")
            self.assertEqual(
                rv.headers["EmoSonic-Preferred-Compatible-Variant"],
                "flac_no_picture",
            )
            self.assertEqual(rv.headers["EmoSonic-Stream-Variant"], "original")
            self.assertEqual(
                rv.headers["EmoSonic-Output-Content-Length"],
                str(os.path.getsize(track.path)),
            )
        self.assertEqual(Track[trackid].play_count, 0)

        with closing(
            self.client.get(
                "/rest/stream.view",
                query_string=args,
                headers={"Range": "bytes=0-0"},
            )
        ) as rv:
            self.assertEqual(rv.status_code, 206)
            self.assertEqual(rv.headers["Content-Length"], "1")
            self.assertEqual(
                rv.headers["Content-Range"],
                f"bytes 0-0/{os.path.getsize(track.path)}",
            )
            self.assertEqual(
                rv.headers["EmoSonic-Output-Content-Length"],
                str(os.path.getsize(track.path)),
            )
            self.assertEqual(len(rv.data), 1)
        self.assertEqual(Track[trackid].play_count, 0)

    def test_stream_flac_no_picture_variant(self):
        trackid = self.format_trackids["flac"]
        args = {
            "u": "alice",
            "p": "Alic3",
            "c": "tests",
            "id": str(trackid),
            "variant": "flac_no_picture",
        }

        with closing(self.client.get("/rest/stream.view", query_string=args)) as rv:
            self.assertEqual(rv.status_code, 200)
            self.assertEqual(rv.mimetype, "audio/flac")
            self.assertEqual(rv.headers["Accept-Ranges"], "bytes")
            self.assertEqual(
                rv.headers["EmoSonic-Stream-Variant"], "flac_no_picture"
            )
            self.assertEqual(
                rv.headers["EmoSonic-Source-Attached-Picture-Count"], "1"
            )
            self.assertEqual(
                rv.headers["EmoSonic-Output-Attached-Picture-Count"], "0"
            )
            self.assertIn("EmoSonic-Sanitized-Fingerprint", rv.headers)
            self.assertEqual(
                rv.headers["EmoSonic-Output-Content-Length"],
                rv.headers["Content-Length"],
            )
            self.assertEqual(len(FLAC(BytesIO(rv.data)).pictures), 0)
        self.assertEqual(Track[trackid].play_count, 1)

    def test_flac_picture_padding_preserves_audio_and_byte_ranges(self):
        track = Track[self.format_trackids["flac"]]
        args = {
            "u": "alice", "p": "Alic3", "c": "tests", "id": str(track.id),
            "variant": "flac_no_picture",
        }
        endpoint = "/rest/stream.view"
        original = Path(track.path).read_bytes()
        flac = FLAC(BytesIO(original))
        audio_start = 4 + sum(4 + len(block.write()) for block in flac.metadata_blocks)
        audio = original[audio_start:]
        prefix = original[:4 + 4 + 34]  # native marker and STREAMINFO
        picture = flac.pictures[0]
        first = picture.write()
        picture.data += bytes(70_000)
        last = picture.write()
        first_length = len(first).to_bytes(3, "big")
        last_length = len(last).to_bytes(3, "big")
        source = (
            prefix + b"\x06" + first_length + first
            + b"\x86" + last_length + last + audio
        )
        expected = (
            prefix + b"\x01" + first_length + bytes(len(first))
            + b"\x81" + last_length + bytes(len(last)) + audio
        )
        with tempfile.TemporaryDirectory() as directory, patch(
            "supysonic.api.media._get_or_create_flac_no_picture",
            side_effect=AssertionError("native FLAC must not materialize a copy"),
        ):
            path = Path(directory) / "pictures.flac"
            path.write_bytes(source)
            track.path = str(path)
            track.save()
            with closing(self.client.get(endpoint, query_string=args)) as response:
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.data, expected)
                self.assertEqual(FLAC(BytesIO(response.data)).pictures, [])
                self.assertEqual(response.headers["EmoSonic-Source-Attached-Picture-Count"], "2")
                self.assertNotEqual(
                    response.headers["EmoSonic-Media-Fingerprint"],
                    response.headers["EmoSonic-Sanitized-Fingerprint"],
                )
                etag = response.headers["ETag"]
            last_offset = len(prefix) + 4 + len(first)
            for start in (
                len(prefix) - 2, last_offset, last_offset + 1, last_offset + 4,
                65534, len(source) - len(audio) - 2, len(source) - 9,
            ):
                with self.subTest(start=start), closing(self.client.get(
                    endpoint, query_string=args,
                    headers={"Range": f"bytes={start}-{start + 8}", "If-Range": etag},
                )) as response:
                    self.assertEqual(response.status_code, 206)
                    self.assertEqual(response.data, expected[start:start + 9])
                    self.assertEqual(response.content_length, 9)
                    self.assertEqual(
                        response.headers["EmoSonic-Output-Content-Length"], str(len(source))
                    )
            self.assertEqual(path.read_bytes(), source)

    def test_flac_no_picture_cold_head_and_tail_do_not_copy_or_read_whole_track(self):
        track = Track[self.format_trackids["flac"]]
        args = {"u": "alice", "p": "Alic3", "c": "tests", "id": str(track.id)}
        endpoint = "/rest/stream.view"
        size = 163_091_422
        reads = []
        read = _FlacNoPictureFile.read

        def record_read(view, requested=-1):
            reads.append((view.tell(), requested))
            return read(view, requested)

        with tempfile.TemporaryDirectory() as directory, patch(
            "supysonic.api.media._write_flac_no_picture",
            side_effect=AssertionError("must not copy the source"),
        ), patch.object(_FlacNoPictureFile, "read", record_read):
            path = Path(directory) / "large.flac"
            shutil.copyfile(track.path, path)
            with path.open("r+b") as source:
                source.seek(size - 4)
                source.write(b"tail")
            track.path = str(path)
            track.save()
            variant = dict(args, variant="flac_no_picture")
            with closing(self.client.head(endpoint, query_string=variant)) as response:
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.content_length, size)
                etag = response.headers["ETag"]
            with closing(self.client.head(endpoint, query_string=args)) as response:
                self.assertNotEqual(response.headers["ETag"], etag)
            with closing(self.client.get(
                endpoint, query_string=variant, headers={"If-None-Match": etag}
            )) as response:
                self.assertEqual(response.status_code, 304)
            with closing(self.client.get(
                endpoint, query_string=variant, headers={"Range": f"bytes={size}-"}
            )) as response:
                self.assertEqual(response.status_code, 416)
            self.assertEqual(reads, [])
            with closing(self.client.get(
                endpoint, query_string=variant, headers={"Range": "bytes=-4"}
            )) as response:
                self.assertEqual(response.status_code, 206)
                self.assertEqual(response.data, b"tail")
            self.assertEqual(reads, [(size - 4, 65536)])

    def test_flac_picture_scan_rejects_unknown_or_incomplete_layouts(self):
        track = Track[self.format_trackids["flac"]]
        self.assertIsNone(_open_flac_no_picture(track.path, 2))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "unsupported.flac"
            for data in (b"ID3", b"fLaC\x00\x00\x00\x22", b"fLaC\x86\x00\x00\x01X"):
                path.write_bytes(data)
                self.assertIsNone(_open_flac_no_picture(str(path), 1))

    @patch("supysonic.api.media._open_flac_no_picture", return_value=None)
    def test_flac_no_picture_retry_and_cached_range(self, scan):
        track_id = self.format_trackids["flac"]
        args = {
            "u": "alice", "p": "Alic3", "c": "tests", "v": self.apiVersion,
            "id": str(track_id), "variant": "flac_no_picture",
        }
        endpoint = "/rest/stream.view"
        with patch("supysonic.api.media._write_flac_no_picture", side_effect=OSError):
            with closing(self.client.head(endpoint, query_string=args)) as response:
                self.assertEqual(response.status_code, 500)

        with closing(self.client.head(endpoint, query_string=args)) as response:
            self.assertEqual(response.status_code, 200)
            length = int(response.headers["Content-Length"])
        with patch("supysonic.api.media._write_flac_no_picture") as writer:
            with closing(self.client.get(
                endpoint, query_string=args, headers={"Range": "bytes=0-0"}
            )) as response:
                self.assertEqual(response.status_code, 206)
                self.assertEqual(response.headers["Content-Range"], f"bytes 0-0/{length}")
                self.assertEqual(response.data, b"f")
            writer.assert_not_called()
        self.assertEqual(Track[track_id].play_count, 0)
        scan.assert_called()

    def test_range_requests_reuse_media_info_until_file_changes(self):
        track = Track[self.format_trackids["flac"]]
        args = {"u": "alice", "p": "Alic3", "c": "tests", "id": str(track.id)}

        def check_range(start, picture_count):
            with closing(self.client.get(
                "/rest/stream.view", query_string=args,
                headers={"Range": f"bytes={start}-{start + 1}"},
            )) as response:
                self.assertEqual(response.status_code, 206)
                self.assertEqual(response.data, path.read_bytes()[start:start + 2])
                self.assertEqual(
                    response.headers["Content-Range"],
                    f"bytes {start}-{start + 1}/{path.stat().st_size}",
                )
                self.assertEqual(
                    response.headers["EmoSonic-Source-Attached-Picture-Count"], picture_count
                )

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "range.flac"
            shutil.copyfile(track.path, path)
            track.path = str(path)
            track.save()
            with patch(
                "supysonic.api.media.mediafile.MediaFile", wraps=mediafile.MediaFile
            ) as read_tag:
                check_range(0, "1")
                check_range(5, "1")
                self.assertEqual(read_tag.call_count, 1)
                changed = FLAC(path)
                changed.clear_pictures()
                changed.save()
                check_range(10, "0")
                self.assertEqual(read_tag.call_count, 2)

    def test_stream_cache_uses_current_catalog_fallback(self):
        track = Track[self.format_trackids["mp3"]]
        args = {"u": "alice", "p": "Alic3", "c": "tests", "id": str(track.id)}
        tag = Mock(
            type="mp3", length=0, bitrate=0, samplerate=44100, bitdepth=0, channels=2, images=[]
        )
        with patch("supysonic.api.media.mediafile.MediaFile", return_value=tag) as read_tag:
            for duration in (2, 5):
                track.duration = duration
                track.save()
                with closing(self.client.get(
                    "/rest/stream.view", query_string=args, headers={"Range": "bytes=0-0"},
                )) as response:
                    self.assertEqual(response.status_code, 206)
                    self.assertEqual(
                        response.headers["EmoSonic-Source-Audio-Duration-Ms"], str(duration * 1000)
                    )
            self.assertEqual(read_tag.call_count, 2)

    def test_partial_flac_metadata_is_retried(self):
        track = Track[self.format_trackids["flac"]]
        args = {"u": "alice", "p": "Alic3", "c": "tests", "id": str(track.id)}
        with patch(
            "supysonic.api.media.FLAC", side_effect=[OSError(), FLAC(track.path)]
        ) as read_flac:
            for count in ("0", "1", "1"):
                with closing(self.client.get(
                    "/rest/stream.view", query_string=args, headers={"Range": "bytes=0-0"},
                )) as response:
                    self.assertEqual(response.status_code, 206)
                    self.assertEqual(
                        response.headers["EmoSonic-Source-Attached-Picture-Count"], count
                    )
            self.assertEqual(read_flac.call_count, 2)

    def test_stream_media_headers_tolerate_none_images(self):
        trackid = self.format_trackids["mp3"]
        args = {
            "u": "alice",
            "p": "Alic3",
            "c": "tests",
            "id": str(trackid),
        }
        fake_tag = Mock(
            type="mp3",
            samplerate=44100,
            bitdepth=0,
            channels=2,
            bitrate=128000,
            length=4.8,
            images=None,
        )

        with patch("supysonic.api.media.mediafile.MediaFile", return_value=fake_tag):
            with closing(
                self.client.get("/rest/stream.view", query_string=args)
            ) as rv:
                self.assertEqual(rv.status_code, 200)
                self.assertEqual(
                    rv.headers["EmoSonic-Source-Attached-Picture-Count"], "0"
                )
                self.assertEqual(
                    rv.headers["EmoSonic-Output-Attached-Picture-Count"], "0"
                )
                self.assertEqual(rv.headers["EmoSonic-Sanitized-Available"], "false")

    def test_stream_flac_headers_fall_back_to_mutagen_pictures(self):
        trackid = self.format_trackids["flac"]
        args = {
            "u": "alice",
            "p": "Alic3",
            "c": "tests",
            "id": str(trackid),
        }
        fake_tag = Mock(
            type="flac",
            samplerate=96000,
            bitdepth=24,
            channels=2,
            bitrate=2867904,
            length=180.0,
            images=None,
        )
        fake_flac = Mock(
            pictures=[
                Mock(
                    mime="image/png",
                    width=4000,
                    height=4000,
                    data=b"image",
                )
            ]
        )

        with patch("supysonic.api.media.mediafile.MediaFile", return_value=fake_tag):
            with patch("supysonic.api.media.FLAC", return_value=fake_flac):
                with closing(
                    self.client.head("/rest/stream.view", query_string=args)
                ) as rv:
                    self.assertEqual(rv.status_code, 200)
                    self.assertEqual(
                        rv.headers["EmoSonic-Source-Attached-Picture-Count"], "1"
                    )
                    self.assertEqual(
                        rv.headers["EmoSonic-Source-Attached-Picture-Codec"], "png"
                    )
                    self.assertEqual(
                        rv.headers["EmoSonic-Source-Attached-Picture-Width"], "4000"
                    )
                    self.assertEqual(
                        rv.headers["EmoSonic-Source-Attached-Picture-Height"], "4000"
                    )
                    self.assertEqual(
                        rv.headers["EmoSonic-Sanitized-Available"], "true"
                    )

    def test_stream_variant_errors_have_http_status(self):
        base_args = {
            "u": "alice",
            "p": "Alic3",
            "c": "tests",
            "id": str(self.trackid),
        }

        args = dict(base_args, variant="unknown")
        with closing(self.client.get("/rest/stream.view", query_string=args)) as rv:
            self.assertEqual(rv.status_code, 400)

        args = dict(base_args, variant="flac_no_picture")
        with closing(self.client.get("/rest/stream.view", query_string=args)) as rv:
            self.assertEqual(rv.status_code, 404)

        args = dict(
            base_args,
            id=str(self.format_trackids["flac"]),
            variant="flac_no_picture",
        )
        with patch(
            "supysonic.api.media._open_flac_no_picture",
            side_effect=OSError("boom"),
        ):
            with closing(
                self.client.get("/rest/stream.view", query_string=args)
            ) as rv:
                self.assertEqual(rv.status_code, 500)

    def test_download(self):
        self._make_request("download", error=10)
        self._make_request("download", {"id": "string"}, error=0)
        self._make_request("download", {"id": str(uuid.uuid4())}, error=70)

        # download single file
        with closing(
            self.client.get(
                "/rest/download.view",
                query_string={
                    "u": "alice",
                    "p": "Alic3",
                    "c": "tests",
                    "id": str(self.trackid),
                },
            )
        ) as rv:
            self.assertEqual(rv.status_code, 200)
            self.assertEqual(len(rv.data), 23)
        self.assertEqual(Track[self.trackid].play_count, 0)

        # dowload folder
        rv = self.client.get(
            "/rest/download.view",
            query_string={
                "u": "alice",
                "p": "Alic3",
                "c": "tests",
                "id": str(self.folderid),
            },
        )
        self.assertEqual(rv.status_code, 200)
        self.assertEqual(rv.mimetype, "application/zip")

    def __assert_image_data(self, resp, format, size):
        with Image.open(BytesIO(resp.data)) as im:
            self.assertEqual(im.format, format)
            self.assertEqual(im.size, (size, size))

    def test_get_cover_art(self):
        self._make_request("getCoverArt", error=10)
        self._make_request("getCoverArt", {"id": "string"}, error=0)
        self._make_request("getCoverArt", {"id": str(uuid.uuid4())}, error=70)
        self._make_request("getCoverArt", {"id": str(self.trackid)}, error=70)
        self._make_request(
            "getCoverArt", {"id": str(self.folderid), "size": "large"}, error=0
        )

        args = {"u": "alice", "p": "Alic3", "c": "tests", "id": str(self.folderid)}
        with closing(
            self.client.get("/rest/getCoverArt.view", query_string=args)
        ) as rv:
            self.assertEqual(rv.status_code, 200)
            self.assertEqual(rv.mimetype, "image/jpeg")
            self.__assert_image_data(rv, "JPEG", 420)

        args["size"] = 600
        with closing(
            self.client.get("/rest/getCoverArt.view", query_string=args)
        ) as rv:
            self.assertEqual(rv.status_code, 200)
            self.assertEqual(rv.mimetype, "image/jpeg")
            self.__assert_image_data(rv, "JPEG", 420)

        args["size"] = 120
        with closing(
            self.client.get("/rest/getCoverArt.view", query_string=args)
        ) as rv:
            self.assertEqual(rv.status_code, 200)
            self.assertEqual(rv.mimetype, "image/jpeg")
            self.__assert_image_data(rv, "JPEG", 120)

        # rerequest, just in case
        with closing(
            self.client.get("/rest/getCoverArt.view", query_string=args)
        ) as rv:
            self.assertEqual(rv.status_code, 200)
            self.assertEqual(rv.mimetype, "image/jpeg")
            self.__assert_image_data(rv, "JPEG", 120)

        # TODO test non square covers

        # Test extracting cover art from embeded media
        for args["id"] in self.formats:
            with closing(
                self.client.get("/rest/getCoverArt.view", query_string=args)
            ) as rv:
                self.assertEqual(rv.status_code, 200)
                self.assertEqual(rv.mimetype, "image/png")
                self.__assert_image_data(rv, "PNG", 120)

    def test_get_avatar(self):
        self._make_request("getAvatar", error=70)
        self._make_request("getAvatar", {"u": "bob", "p": "B0b", "username": "alice"}, error=50)

    def test_get_cover_art_16bit_png(self):
        args = {"u": "alice", "p": "Alic3", "c": "tests", "id": str(self.folderid), "size": 64}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cover.png"
            Image.new("I;16", (512, 512), 32768).save(path)
            with patch("supysonic.api.media.__new_get_cover_path", return_value=str(path)), closing(
                self.client.get("/rest/getCoverArt.view", query_string=args)
            ) as rv:
                self.assertEqual(rv.status_code, 200)
                with Image.open(BytesIO(rv.data)) as im:
                    self.assertEqual(im.size, (64, 64))
                    self.assertIn(im.getpixel((0, 0)), (127, 128))

    def test_get_cover_art_does_not_print_debug_output(self):
        args = {"u": "alice", "p": "Alic3", "c": "tests", "id": str(self.folderid)}

        with patch("builtins.print") as print_mock, closing(
            self.client.get("/rest/getCoverArt.view", query_string=args)
        ) as rv:
            self.assertEqual(rv.status_code, 200)

        print_mock.assert_not_called()


if __name__ == "__main__":
    unittest.main()
