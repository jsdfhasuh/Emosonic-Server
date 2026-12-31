from io import BytesIO
from unittest import TestCase
from unittest.mock import MagicMock, patch

from PIL import Image

from supysonic.commons_portrait import commons_portrait


class CommonsPortraitTest(TestCase):
    def setUp(self):
        session = patch("supysonic.commons_portrait.requests.Session").start()
        patch("supysonic.commons_portrait.time.sleep").start()
        self.addCleanup(patch.stopall)
        self.session = session.return_value.__enter__.return_value
        self.item = {
            "person": {"value": "http://www.wikidata.org/entity/Q42"},
            "photo": {"value": "http://commons.wikimedia.org/wiki/Special:FilePath/Example%20Photo.jpg"},
        }
        self.info = {
            "descriptionurl": "https://commons.wikimedia.org/wiki/File:Example_Photo.jpg",
            "thumburl": "https://thumb.wikimedia.org/wikipedia/commons/thumb/a/ab/Example_Photo.jpg/960px-x.jpg",
            "mime": "image/jpeg",
            "extmetadata": {
                "LicenseShortName": {"value": "CC BY-SA 4.0"},
                "LicenseUrl": {"value": "https://creativecommons.org/licenses/by-sa/4.0/"},
                "Artist": {"value": "<a>Jane &amp; Co</a>"},
            },
        }
        self.file = {"title": "File:Example Photo.jpg", "imageinfo": [self.info]}
        self.url = "https://music.apple.com/cn/artist/example/123"

    def lookup(self, rows):
        replies = [MagicMock() for _ in range(3)]
        for reply in replies:
            reply.__enter__.return_value = reply
            reply.status_code = 200
        replies[0].json.return_value = {"results": {"bindings": rows}}
        replies[1].json.return_value = {"query": {"pages": [self.file]}}
        image = BytesIO()
        Image.new("RGB", (480, 600)).save(image, "JPEG")
        replies[2].headers = {"Content-Type": "image/jpeg"}
        replies[2].iter_content.return_value = [image.getvalue()]
        self.session.get.reset_mock()
        self.session.get.side_effect = replies
        return commons_portrait(self.url)

    def test_single_link_keeps_credit_and_checks_source(self):
        photo, source = self.lookup([self.item])
        self.assertEqual(photo.size, (480, 600))
        self.assertEqual(source["wikidata"], "https://www.wikidata.org/wiki/Q42")
        self.assertEqual(source["author"], "Jane & Co")
        self.assertEqual(source["license"], "CC BY-SA 4.0")
        query = self.session.get.call_args_list[0].kwargs["params"]["query"]
        self.assertIn('wdt:P2850 "123"', query)
        self.assertIn("wdt:P31 wd:Q5", query)
        for call in self.session.get.call_args_list:
            self.assertFalse(call.kwargs["allow_redirects"])

    def test_no_guessing_between_people_or_missing_files(self):
        for rows in ([], [self.item, self.item], [{"person": self.item["person"]}]):
            self.assertIsNone(self.lookup(rows))
            self.session.get.assert_called_once()
        self.file["title"] = "File:Unrelated.jpg"
        self.assertIsNone(self.lookup([self.item]))
        self.assertEqual(self.session.get.call_count, 2)

    def test_untrusted_hosts_and_unattributed_files_do_not_download(self):
        for key, value in (("thumburl", "https://example.com/wikipedia/commons/photo.jpg"),
                           ("descriptionurl", "https://commons.wikimedia.org/wiki/File:Other.jpg"),
                           ("extmetadata", {})):
            with patch.dict(self.info, {key: value}):
                self.assertIsNone(self.lookup([self.item]))
                self.assertEqual(self.session.get.call_count, 2)
        self.url = "https://example.com/cn/artist/example/123"
        self.assertIsNone(self.lookup([self.item]))
        self.session.get.assert_not_called()
