import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from xml.etree import ElementTree

from supysonic import db
from supysonic.album_discovery_credits import apple_confirms, propose_names
from supysonic.llm_client import LlmInvalidResponseError
from supysonic.metadata_pricing import MODEL, PROFILE_MODEL
from supysonic.nfo import artist_search
from supysonic.nfo.artist_jobs import process_pending, queue_album
from supysonic.track_metadata_background import BudgetedMetadataProvider


URL = "https://music.apple.com/cn/artist/543129153"
ENTRY = {"name": "泳儿", "url": URL, "evidence": "发行资料 列出专辑及艺人"}
ITEM = {"id": "1", "status": "matched", "candidates": [ENTRY]}


def web_result(items):
    return {
        "model": MODEL, "service_tier": "default", "status": "completed",
        "usage": {"input_tokens": 100, "output_tokens": 120, "total_tokens": 220},
        "tool_usage": {"web_search": {"num_requests": 1}},
        "output": [
            {"type": "web_search_call", "status": "completed",
             "action": {"type": "search", "sources": [{"url": URL}]}},
            {"type": "message", "role": "assistant",
             "content": [{"type": "output_text", "text": json.dumps({"artists": items})}]},
        ],
    }


class ImportArtistSearchTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        db.init_database("sqlite:///" + (root / "test.db").as_posix())
        self.addCleanup(db.release_database)
        library = db.Folder.create(root=True, path=str(root), name="root")
        self.path = root / "new" / "album.nfo"
        self.path.parent.mkdir()
        folder = db.Folder.create(root=False, path=str(self.path.parent), parent=library, name="new")
        artist = db.Artist.create(name="Vincy Chan")
        self.album = db.Album.create(name="Dark light of the soul", artist=artist)
        self.track = db.Track.create(album=self.album, artist=artist, disc=1, number=1, duration=216,
                                     title="所有遺失的東西", path=str(self.path.with_suffix(".flac")),
                                     bitrate=256, folder=folder, root_folder=library, last_modification=0)
        self.config = SimpleNamespace(TRACK_METADATA_LLM=dict(
            web_search_enabled=True, model=MODEL, api_base_url="https://api.openai.com/v1",
            api_key="unit-test", monthly_budget_usd=60, daily_budget_usd=3,
        ), RECOMMENDATION_AGENT=dict(
            enabled=True, provider="openai", api_base_url="https://api.openai.com/v1",
            model=MODEL, api_key="unit-test", discovery_model=PROFILE_MODEL,
        ))
        self.items = {"private-key": {"artist": artist.name, "album": self.album.name,
                                      "track": self.track.title, "album_id": self.album.id}}
        self.provider = BudgetedMetadataProvider(self.config.TRACK_METADATA_LLM)
        web = patch("supysonic.track_metadata_background.post_web_response")
        self.calls = web.start()
        self.addCleanup(web.stop)
        self.calls.return_value = web_result([ITEM])

    def propose(self):
        return propose_names(self.config, {"private-key": "Vincy Chan"}, self.items)

    def test_original_import_only_budget_and_ready_callback_reuses_search(self):
        self.assertEqual(self.propose(), {})
        self.calls.assert_not_called()
        artist_search.register_import(self.track)
        self.assertTrue(artist_search.eligible_album(self.album.id))
        self.assertEqual(self.propose(), {"private-key": "泳儿"})
        payload = self.calls.call_args.args[1]
        self.assertEqual(json.loads(payload["input"]), {"1": {
            "artist": "Vincy Chan", "album": self.album.name, "track": self.track.title,
        }})
        self.assertEqual(payload["tool_choice"], "required")
        self.assertFalse(payload["store"])
        self.assertEqual(payload["tools"], [{"type": "web_search", "search_context_size": "low"}])
        self.assertNotIn(self.album.id.hex, json.dumps(payload))
        self.assertEqual(propose_names(self.config, {"543129153": "Vincy Chan"},
                                       {"543129153": self.items["private-key"]}), {"543129153": "泳儿"})
        self.assertEqual(self.calls.call_count, 1)
        budget = self.provider.budget.snapshot()
        self.assertGreater(budget["day_spent_micro_usd"], 10000)
        self.assertEqual(budget["day_reserved_micro_usd"], 0)
        self.path.write_text("<album><locked>True</locked></album>")
        self.assertFalse(artist_search.eligible_album(self.album.id))

    def test_missing_retrieval_fabrication_unknown_and_duplicates(self):
        for items in ([dict(ITEM, id="9")], [ITEM, ITEM],
                      [dict(ITEM, candidates=[dict(ENTRY, url=URL + "/made-up")])],
                      [dict(ITEM, status="not_found")], [dict(ITEM, candidates=[])]):
            self.calls.return_value = web_result(items)
            self.assertEqual(artist_search.search_batch(self.provider, self.items, lambda: None), {})
        self.calls.return_value = web_result([ITEM])
        self.calls.return_value["output"].pop(0)
        with self.assertRaises(LlmInvalidResponseError):
            artist_search.search_batch(self.provider, self.items, lambda: None)

    @patch("supysonic.album_discovery_credits.request_recommendation_json")
    def test_review_cannot_introduce_an_unsourced_name(self, sol):
        artist_search.register_import(self.track)
        self.calls.return_value = web_result([dict(ITEM, status="ambiguous")])
        sol.return_value = {"aliases": [{"id": "private-key", "name": "随意音译"}], "review": []}
        self.assertEqual(self.propose(), {})
        self.assertEqual(sol.call_args.args[0]["discovery_model"], PROFILE_MODEL)
        self.assertIn(URL, sol.call_args.args[1][1]["content"])
        self.assertNotIn(str(self.album.id), sol.call_args.args[1][1]["content"])
        self.assertEqual(self.propose(), {})
        self.assertEqual(self.calls.call_count, 1)

    @patch("supysonic.nfo.artist_jobs._SETTLE_SECONDS", 0)
    @patch("supysonic.nfo.artist_jobs.load_album_discovery_settings",
           return_value=SimpleNamespace(storefront="tr"))
    @patch("supysonic.nfo.artist_jobs._recording_artist", return_value="543129153")
    @patch("supysonic.nfo.artist_jobs.apple_confirms")
    def test_writes_nfo_only_after_identity_match(self, confirm, *_):
        artist_search.register_import(self.track)
        confirm.return_value = False
        queue_album(self.album.id, discover=True)
        self.assertEqual(process_pending(self.config)["localized"], 0)
        self.assertFalse(self.path.exists())
        confirm.return_value = True
        queue_album(self.album.id, discover=True)
        self.assertEqual(process_pending(self.config)["localized"], 1)
        self.assertEqual(self.calls.call_count, 1)
        doc = ElementTree.parse(self.path)
        self.assertEqual(doc.findtext("track/artist"), "泳儿")
        self.assertEqual(doc.find("emosonicArtistAlias").get("appleArtistId"), "543129153")

    def test_unsafe_text_and_disabled_search_never_sent(self):
        item = self.items["private-key"]
        for title in ("/private/music", "C:\\Users\\music", "https://example.com", "Bearer example"):
            with self.assertRaises(LlmInvalidResponseError):
                artist_search.search_batch(self.provider, {"x": dict(item, track=title)}, lambda: None)
        self.config.TRACK_METADATA_LLM["artist_web_search_enabled"] = False
        self.assertFalse(artist_search.enabled(self.config))
        self.calls.assert_not_called()

    @patch("supysonic.nfo.artist_jobs._SETTLE_SECONDS", 0)
    @patch("supysonic.nfo.artist_jobs.load_album_discovery_settings",
           return_value=SimpleNamespace(storefront="tr"))
    def test_web_budget_refusal_does_not_consume_album_or_repeat_paid_work(self, _):
        artist_search.register_import(self.track)
        queue_album(self.album.id, discover=True)
        self.config.TRACK_METADATA_LLM["daily_budget_usd"] = 0.50
        self.assertEqual(process_pending(self.config)["localized"], 0)
        self.assertEqual(process_pending(self.config)["localized"], 0)
        self.assertEqual(db.Meta.get(db.Meta.key.startswith("ai:")).value, self.album.id.hex)
        self.assertEqual(db.Meta.select().where(db.Meta.key.startswith("nfo:")).count(), 1)
        self.calls.assert_not_called()

    def test_a_later_addition_to_an_existing_album_does_not_opt_in_the_back_catalog(self):
        second = db.Track.create(album=self.album, artist=self.track.artist, disc=1, number=2,
                                 duration=212, title="Another song", path=str(self.path.with_suffix(".mp3")),
                                 bitrate=256, folder=self.track.folder, root_folder=self.track.root_folder,
                                 last_modification=0)
        artist_search.register_import(second)
        self.assertFalse(artist_search.was_imported(self.album.id))
        self.assertEqual(self.propose(), {})
        self.calls.assert_not_called()

    def test_traditional_artist_output_is_normalized_after_citation_check(self):
        artist_search.register_import(self.track)
        self.calls.return_value = web_result([dict(ITEM, candidates=[dict(ENTRY, name="泳兒")])])
        self.assertEqual(self.propose(), {"private-key": "泳儿"})

    @patch("supysonic.album_discovery_credits.requests.get")
    def test_traditional_script_never_overrides_the_apple_id(self, get):
        response = get.return_value.__enter__.return_value
        response.status_code = 200
        row = {"artistName": "鄧紫棋", "artistId": 425208570}
        response.json.return_value = {"results": [row]}
        self.assertTrue(apple_confirms("425208570", "G.E.M.", "邓紫棋"))
        self.assertFalse(apple_confirms("425208571", "G.E.M.", "邓紫棋"))
        response.json.return_value["results"].append(dict(row, artistId=7, artistName="邓紫棋"))
        self.assertFalse(apple_confirms("425208570", "G.E.M.", "邓紫棋"))
