"""Daily pool contention and the cross-artist regional evidence contract."""

import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from supysonic import recommendation_openai_daily as daily
from supysonic.regional_preview import build_pool, ranking_inputs


class TasteIntegrationTest(unittest.TestCase):
    def test_preserve_bilibili_and_distinct_candidates(self):
        tracks = [SimpleNamespace(id=i) for i in range(1, 8)]
        evidence = {str(n): {"sharedTags": ["rock"]} for n in (2, 6, 7)}
        with patch.object(daily, "album_gems", return_value=([tracks[1], *tracks[5:]], evidence)):
            merged, signals = daily._add_album_neighbors(None, tracks[:5], set(), 5, {"4", "5"})
        self.assertEqual([t.id for t in merged], [2, 4, 5, 6, 7])
        self.assertEqual(signals, evidence)
        with patch.object(daily, "album_gems", return_value=([tracks[1], *tracks[5:]], evidence)):
            merged, signals = daily._add_album_neighbors(None, tracks[:5], set(), 5, {"1", "3", "4", "5"})
        self.assertEqual([t.id for t in merged], [1, 2, 3, 4, 5])
        self.assertEqual(set(signals), {"2"})

    def test_fine_style_uses_normal_privacy_exclusion_and_ranking(self):
        seeds = tuple(dict(artist=name, title="Seed " + name, days=3, genre="Rock",
                           track_id="internal-" + name) for name in ("First", "Second"))
        listens = {"seeds": list(seeds), "hidden_songs": [], "library": []}
        bili = {"songs": [], "artists": []}
        row = dict(artist="Third", title="Fresh", album="Side B", year="2024", track_id="34",
                   album_id="444", track_count=9, genre="Alternative", artist_id="56",
                   fine_style="电子摇滚", style_seeds=seeds, duration=210)
        pool, counts = build_pool(listens, bili, {"tr": [row]})
        self.assertEqual(counts["sources"], {"style": 1})
        self.assertEqual(pool[0]["evidence"], ["电子摇滚", "First", "Second"])
        prompt, _ = ranking_inputs(list(seeds), pool, "tr")
        self.assertNotIn("internal-", prompt[1]["content"])
        self.assertIn("电子摇滚", json.dumps(json.loads(prompt[1]["content"]), ensure_ascii=False))
        if "sources" in pool[0]:
            from supysonic.regional_discovery import _evidence
            evidence = _evidence(pool[0], "Fresh")
            self.assertEqual(evidence.style, "电子摇滚")
            self.assertEqual(evidence.supporting_seed_track_id, "internal-Second")
        for hidden in ({"hidden_genres": ["Alternative"]}, {"hidden_artists": ["Third"]},
                       {"hidden_songs": [{"artist": "Third", "title": "Fresh"}]},
                       {"library": [{"artist": "Third", "title": "Fresh", "album": "Old", "duration": 210}]}):
            self.assertFalse(build_pool(dict(listens, **hidden), bili, {"tr": [row]})[0])
        self.assertFalse(build_pool(listens, bili, {"tr": [dict(row, title="Fresh (Live)")]})[0])
