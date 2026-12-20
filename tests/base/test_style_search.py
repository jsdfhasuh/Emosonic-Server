"""Fine-style searches retain only independent seeds and exact regional recordings."""

import json
from unittest.mock import Mock, patch

from supysonic import style_search
from supysonic.db import Album, Artist, Folder, Track, TrackMetadata
from supysonic.openai_recommendations import OpenAIRecommendationError

from ..testbase import TestBase


class StyleSearchTest(TestBase):
    def setUp(self):
        super().setUp()
        self.folder = Folder.create(root=True, name="Music", path="/music")
        self.seeds = []
        self.metadata = []
        for i, label in enumerate(("電子搖滾", "Electronic Rock")):
            artist = Artist.create(name=f"Artist {i}")
            album = Album.create(name=f"Album {i}", artist=artist)
            track = Track.create(title=f"Seed {i}", artist=artist, album=album, genre="Rock",
                                 number=1, disc=1, duration=180, bitrate=320, last_modification=9,
                                 path=f"/music/{i}.flac", root_folder=self.folder, folder=self.folder)
            self.seeds.append(dict(artist=artist.name, title=track.title, track_id=str(track.id),
                                   days=3, genre=track.genre, album=album.name, plays=8))
            self.metadata.append(TrackMetadata.create(
                track=track, track_last_modification=9, provider="llm", confidence=0.9,
                tags_json=json.dumps([label, "K-Pop", "抒情", "钢琴", "深夜", "摇滚"]),
            ))
        self.listens = {"seeds": self.seeds, "hidden_artists": ["Blocked"],
                        "hidden_songs": [{"artist": "Other", "title": "Hidden"}]}
        self.hint = {"artist": "Guest", "title": "New Song", "tag": "电子摇滚"}
        self.hit = {"artist": "Guest", "title": "New Song", "track_id": "75", "album_id": "52",
                    "artist_id": "68", "genre": "Rock"}
        patcher = patch.object(style_search, "request_recommendation_json")
        self.request = patcher.start()
        self.addCleanup(patcher.stop)
        self.request.return_value = {"queries": [self.hint]}

    def test_private_fields_stay_local_and_bad_hints_are_not_searched(self):
        self.request.return_value = {"queries": [
            self.hint, dict(self.hint, artist="GUEST", title="Second"),
            dict(self.hint, artist="Artist 1"), dict(self.hint, artist="Blocked"),
            dict(self.hint, artist="Other", title="Hidden"), dict(self.hint, artist="https://example.org"),
        ]}
        result = style_search.style_queries({}, self.listens)
        self.assertEqual(result, [dict(self.hint, sources=tuple(self.seeds))])
        self.request.assert_called_once()
        self.assertEqual(self.request.call_args.kwargs["workload"], "style")
        message = self.request.call_args.args[1][1]["content"]
        self.assertEqual(json.loads(message), [{"tag": "电子摇滚", "examples": [
            {"artist": "Artist 0", "title": "Seed 0"}, {"artist": "Artist 1", "title": "Seed 1"},
        ]}])
        self.assertNotIn(self.seeds[0]["track_id"], message)
        self.assertNotIn("Blocked", message)

    def test_insufficient_or_hidden_support_avoids_paid_request(self):
        for changes in ({"days": 1}, {"artist": "ARTIST 0"}, {"track_id": "invalid"},
                        {"track_id": self.seeds[0]["track_id"]}):
            altered = [self.seeds[0], dict(self.seeds[1], **changes)]
            self.assertEqual(style_search.style_queries({}, {"seeds": altered}), [])
        for genre in ("rock", "摇滚", "电子摇滚", "Electronic Rock"):
            self.assertEqual(style_search.style_queries({}, dict(self.listens, hidden_genres=[genre])), [])
        for changes in ({"confidence": 0.25}, {"track_last_modification": 8},
                        {"tags_json": json.dumps(["K-Pop", "抒情", "钢琴", "深夜", "摇滚"])}):
            TrackMetadata.update(confidence=0.9, track_last_modification=9).execute()
            TrackMetadata.update(**changes).where(TrackMetadata.id == self.metadata[1].id).execute()
            self.assertEqual(style_search.style_queries({}, self.listens), [])
        self.request.assert_not_called()

    def test_optional_budget_failure(self):
        self.request.side_effect = OpenAIRecommendationError("denied", reason="budget")
        self.assertEqual(style_search.style_queries({}, self.listens), [])
        self.request.assert_called_once()

    def test_exact_match_preserves_catalog_fields_but_rejects_ambiguity(self):
        hints = style_search.style_queries({}, self.listens)
        for hits in ([dict(self.hit, title="New Song (Live)")], [dict(self.hit, artist="Guest & Other")],
                     [dict(self.hit, artist_id="")], [self.hit, dict(self.hit, track_id="56")]):
            songs = {}
            self.assertEqual(style_search.match_style_queries(hints, Mock(return_value=hits), songs), 0)
            self.assertEqual(songs, {})
        songs = {"75": dict(self.hit, artist_id="99")}
        self.assertEqual(style_search.match_style_queries(hints, Mock(return_value=[self.hit]), songs), 0)
        self.assertNotIn("fine_style", songs["75"])
        songs = {"75": dict(self.hit, year="1997")}
        search = Mock(return_value=[self.hit, dict(self.hit, artist="Somebody Else")])
        self.assertEqual(style_search.match_style_queries(hints, search, songs), 1)
        search.assert_called_once_with("Guest New Song")
        self.assertEqual(songs["75"], dict(self.hit, year="1997", fine_style="电子摇滚",
                                           style_seeds=tuple(self.seeds)))
        self.assertNotIn("editorial", songs["75"])

    def test_choose_only_a_unique_standard_album_by_the_same_artist(self):
        hints = style_search.style_queries({}, self.listens)
        album = dict(self.hit, track_count=12, album="Original")
        single = dict(self.hit, track_count=1, album="New Song - Single", track_id="101")
        deluxe = dict(self.hit, track_count=18, album="Original (Deluxe)", track_id="102")
        songs = {}
        self.assertEqual(style_search.match_style_queries(
            hints, Mock(return_value=[single, album, deluxe]), songs), 1)
        self.assertEqual(list(songs), ["75"])
        for other in (dict(album, track_id="103"), dict(single, artist_id="99")):
            self.assertEqual(style_search.match_style_queries(hints, Mock(return_value=[album, other]), {}), 0)
