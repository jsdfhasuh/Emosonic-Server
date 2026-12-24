"""Regional previews consume only synthetic catalog and listening metadata."""

import json
import unittest
from collections import Counter
from unittest.mock import patch
from uuid import UUID

from supysonic.album_discovery_oracle import OracleAlbumClient
from supysonic.regional_listening import _rank_seeds
from supysonic.regional_preview import build_pool, checked_selection, ranking_inputs


def seed(i, genre=""):
    return {
        "artist": f"Artist {i}", "title": f"Seed {i}", "genre": genre,
        "days": 3, "days14": 2, "days90": 4, "plays": 6, "last_day": 700000, "starred": False,
    }


def song(i, artist="Artist 1", **changes):
    return {
        "title": f"Song {i}", "artist": artist, "track_id": str(i),
        "album": f"Album {i}", "album_id": str(1000 + i),
        "genre": "Rock", "track_count": 4, "year": 2025, "duration": 200, **changes,
    }


class RegionalPreviewTest(unittest.TestCase):
    def setUp(self):
        self.listens = {"seeds": [seed(1)], "library": [], "hidden_songs": []}
        self.bili = {"songs": [], "artists": []}

    def test_legacy_priority_distinct_artists_and_seed_limit(self):
        rows = {UUID(int=i): seed(i) for i in range(1, 47)}
        rows[UUID(int=2)]["artist"] = "ARTIST 1"
        chosen = _rank_seeds(rows, [UUID(int=46)])
        self.assertEqual(chosen[0]["artist"], "Artist 46")
        self.assertEqual(len(chosen), 40)
        self.assertEqual(len({s["artist"].casefold() for s in chosen}), 40)

    def test_two_supporters_required_with_eight_styles_and_ten_recordings_each(self):
        self.listens["seeds"] = [seed(i, f"Style {i // 2}") for i in range(19)]
        records = [song(i, "Guest", genre=f"Style {i // 12}", editorial=True) for i in range(120)]
        pool, stats = build_pool(self.listens, self.bili, {"tr": records})
        self.assertEqual(len(stats["eligible_styles"]), 8)
        self.assertEqual(Counter(r["genre"] for r in pool), {f"Style {i}": 10 for i in range(8)})
        self.listens["seeds"] = [seed(1, "Rock"), seed(2, "摇滚")]
        self.assertFalse(build_pool(self.listens, self.bili, {"tr": [song(1, "Guest")]})[0])
        self.listens["seeds"][0]["days"] = 1
        self.assertFalse(build_pool(self.listens, self.bili, {"tr": [song(1, "Guest", editorial=True)]})[0])

    def test_prolific_artist_cannot_crowd_out_others(self):
        self.listens["seeds"] = [seed(i) for i in range(1, 42)]
        records = [song(i) for i in range(1, 200)] + [song(200, "Artist 40"), song(201, "Artist 41")]
        pool, _ = build_pool(self.listens, self.bili, {"tr": records})
        self.assertEqual(len(pool), 150)
        self.assertEqual(pool[1]["artist"], "Artist 40")
        self.assertNotIn("Artist 41", {r["artist"] for r in pool})

    def test_exclusions_versions_and_duplicate_recordings(self):
        self.listens.update(
            library=[dict(title="Song 1", artist="Artist 1", album="Old", duration=160)],
            hidden_songs=[{"title": "Song 2", "artist": "Artist 1"}],
            hidden_albums=[{"title": "Album 3", "artist": "Artist 1"}],
            hidden_genres=["舞曲"], hidden_artists=["Artist 2"],
            historical=[{"artist": "Artist 1", "title": "Album 5 - EP", "album_id": "222", "storefront": "tr"}],
        )
        self.bili["songs"] = [song(1), song(22, "Artist 2")]
        rows = [
            song(1), song(2), song(3), song(4, genre="Dance"), song(5), song(6, album_id="222"),
            song(7, title="Song (Live)"), song(8, album_artist="Various Artists"), song(9, duration=162),
            song(10, album_id="invalid"), song(11, track_id="bad"), song(22, "Artist 2"),
            song(23, "Artist 1 & Artist 2"), song(24, album_id=None), song(25, track_id=25),
            song(12, isrc="USXYZ2000001"), song(13, isrc="USXYZ2000001"),
            song(14, album_id="1012"), song(15), song(16, title="SONG 15"),
        ]
        pool, stats = build_pool(self.listens, self.bili, {"tr": rows})
        self.assertEqual([r["track_id"] for r in pool], ["12", "15"])
        self.assertEqual(stats["bili_tracks_in_library"], 1)

    def test_country_partition_and_verified_aliases_preserve_work_evidence(self):
        self.bili["songs"] = [{"artist": "甲", "title": "Song 2"}]
        catalog = {
            "tr": [song(2, "A")], "cn": [song(3)],
            "artist_names": [{"artist": a, "artist_id": "55"} for a in ("甲", "A")],
        }
        with patch.object(OracleAlbumClient, "submit", side_effect=AssertionError) as submit:
            pool, _ = build_pool(self.listens, self.bili, catalog)
            self.assertEqual(pool[0]["evidence"], ["甲", "Song 2"])
            self.assertEqual(pool[0]["reason"], "bilibili_song")
            cn, _ = build_pool(self.listens, self.bili, catalog, storefront="cn")
            self.assertEqual([row["track_id"] for row in cn], ["3"])
            messages, _ = ranking_inputs(self.listens["seeds"], pool, "tr")
            self.assertEqual(json.loads(messages[1]["content"])["storefront"], "tr")
            self.assertEqual(checked_selection(pool, [1]), pool)
            submit.assert_not_called()
        catalog["jp"] = [song(3), song(4)]
        self.listens["historical"] = [
            {"album_id": "1003", "artist": "Artist 1", "title": "Album 3", "storefront": "cn"},
            {"album_id": "1004", "artist": "Artist 1", "title": "Album 4", "storefront": "jp"},
        ]
        jp, _ = build_pool(self.listens, self.bili, catalog, storefront="jp")
        self.assertEqual([row["track_id"] for row in jp], ["3"])
        with self.assertRaises(ValueError):
            build_pool(self.listens, self.bili, catalog, storefront="JP")
        catalog["artist_names"].append({"artist": "A", "artist_id": "99"})
        self.assertFalse(build_pool(self.listens, self.bili, catalog)[0])

    def test_seed_with_collaborator_disambiguates_same_name_artist(self):
        rows = [
            song(1, "Artist 1 & Guest", title="Seed 1", artist_id="101"),
            song(2, "Artist 1", artist_id="102"),
            song(3, "Artist 1", artist_id="101"),
        ]
        self.listens["library"] = [rows[0]]
        pool, _ = build_pool(self.listens, self.bili, {"tr": rows})
        self.assertEqual([item["track_id"] for item in pool], ["3"])

    def test_localized_seed_resolves_conflicting_artist_ids(self):
        credits = [{"artist": "Artist 1", "artist_id": key} for key in ("101", "102")]
        rows = [
            song(1, "Translated artist", title="Seed 1", artist_id="101"),
            song(2, "Artist 1", artist_id="102"),
        ]
        pool, _ = build_pool(self.listens, self.bili, {"tr": rows, "artist_names": credits})
        self.assertFalse(pool)

    def test_only_unique_in_range_integer_ranks_are_accepted(self):
        pool = [song(1), song(2)]
        for bad in ([True], [1, 1], [0], [3], ["1"], None):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                checked_selection(pool, bad)
        self.assertEqual(checked_selection(pool, []), [])
        self.assertEqual(checked_selection(pool, [2, 1]), pool[::-1])

    def test_performer_needs_distinct_days_and_original_album_has_priority(self):
        self.bili["artists"] = [{"artist": "Guest", "day": "2026-12-01"}] * 2
        catalog = {"tr": [
            song(1, "Guest", album="Deluxe", year=2026, isrc="USXYZ2000002"),
            song(2, "Guest", isrc="USXYZ2000002"),
        ]}
        self.assertFalse(build_pool(self.listens, self.bili, catalog)[0])
        self.bili["artists"].append({"artist": "Guest", "day": "2026-12-02"})
        result, _ = build_pool(self.listens, self.bili, catalog)
        self.assertEqual([(r["album"], r["reason"]) for r in result], [("Album 2", "bilibili_artist")])
