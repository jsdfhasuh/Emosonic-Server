"""Optional Commons photos for performers identified by an Apple recording credit."""

from html import unescape
from io import BytesIO
import re
from threading import Lock
import time
from urllib.parse import unquote, urlsplit

from PIL import Image
import requests

from .album_discovery_catalog import CatalogError, catalog_identifier
from .album_discovery_public_catalog import _identity, _items, _object, _text

_AGENT = "EmoSonic/1.0 (https://github.com/jsdfhasuh/Emosonic-Server; personal music library metadata)"
_LOCK = Lock()
_MAX_BYTES = 8 * 1024 * 1024


def _photo_for_id(session: requests.Session, artist_id: str) -> tuple[str, str] | None:
    if not catalog_identifier(artist_id):
        return None
    # Keep all entities in the result. An ambiguous ID must not become unique
    # simply because only one of the entities has a photo.
    query = (
        'SELECT DISTINCT ?person ?photo WHERE { ?person wdt:P2850 "' + artist_id + '". '
        'OPTIONAL { ?person wdt:P31 wd:Q5; wdt:P18 ?photo. } } LIMIT 3'
    )
    with session.get("https://query.wikidata.org/sparql", params={"query": query, "format": "json"},
                     timeout=(5, 18), allow_redirects=False) as response:
        if response.status_code != 200:
            raise CatalogError("Wikidata artist lookup unavailable")
        rows = _items(_object(_object(response.json()).get("results")).get("bindings"))
    if len(rows) != 1:
        return None
    row = _object(rows[0])
    entity = _text(_object(row.get("person")).get("value"))
    photo = _text(_object(row.get("photo")).get("value"))
    qid = re.fullmatch(r"https?://www\.wikidata\.org/entity/(Q[1-9]\d*)", entity)
    link = re.fullmatch(r"https?://commons\.wikimedia\.org/wiki/Special:FilePath/([^?#]+)", photo)
    if not qid or not link:
        return None
    filename = unquote(link[1]).replace("_", " ")
    if (not filename.lower().endswith((".jpg", ".jpeg", ".png"))
            or re.search(r"[\x00-\x1f|/]", filename)):
        return None
    return qid[1], filename


def _attribution(info: dict, qid: str, filename: str) -> dict | None:
    metadata = _object(info.get("extmetadata"))

    def plain(key: str) -> str:
        value = _text(_object(metadata.get(key)).get("value"))
        return " ".join(unescape(re.sub("<[^>]+>", " ", value)).split())

    license_name, license_url = plain("LicenseShortName"), plain("LicenseUrl")
    author = plain("Attribution") or plain("Artist")
    if not author or not re.fullmatch(r"CC (?:BY(?:-SA)? [1-4]\.0|BY(?:-SA)? 2\.5|0|Zero)|CC0", license_name):
        return None
    if not re.fullmatch(r"https?://creativecommons\.org/(?:licenses/by(?:-sa)?/[\d.]+|publicdomain/zero/1\.0)/?", license_url):
        return None
    source = _text(info.get("descriptionurl"))
    if (not source.startswith("https://commons.wikimedia.org/wiki/File:")
            or unquote(urlsplit(source).path).replace("_", " ") != "/wiki/File:" + filename):
        return None
    return {"provider": "Wikimedia Commons", "wikidata": "https://www.wikidata.org/wiki/" + qid,
            "file": filename, "source": source, "author": author, "credit": plain("Credit"),
            "license": license_name, "license_url": license_url, "changes": "Resized to PNG"}


def _download(session: requests.Session, info: dict) -> Image.Image | None:
    url = _text(info.get("thumburl")) or _text(info.get("url"))
    parts = urlsplit(url)
    if (parts.scheme != "https" or parts.netloc not in {"upload.wikimedia.org", "thumb.wikimedia.org"}
            or not parts.path.startswith("/wikipedia/commons/") or parts.fragment
            or info.get("mime") not in {"image/jpeg", "image/png"}):
        return None
    data = BytesIO()
    with session.get(url, stream=True, timeout=(5, 15), allow_redirects=False) as response:
        if response.status_code != 200 or not response.headers.get("Content-Type", "").startswith("image/"):
            raise CatalogError("Commons photo unavailable")
        for part in response.iter_content(65536):
            if data.tell() + len(part) > _MAX_BYTES:
                raise CatalogError("Commons photo too large")
            data.write(part)
    data.seek(0)
    with Image.open(data, formats=("JPEG", "PNG")) as picture:
        width, height = picture.size
        if min(width, height) < 240 or max(width, height) > 2400 or width > 1.35 * height:
            return None
        return picture.convert("RGB")


def commons_portrait(apple_url: str) -> tuple[Image.Image, dict] | None:
    """Only a unique human with a unique P18 image and explicit attribution."""
    artist_id = _identity(apple_url, "artist")
    if not artist_id:
        return None
    with _LOCK, requests.Session() as session:
        session.headers["User-Agent"] = _AGENT
        try:
            photo = _photo_for_id(session, artist_id)
            if not photo:
                return None
            qid, filename = photo
            params = {"format": "json", "formatversion": 2, "action": "query", "prop": "imageinfo",
                      "iiprop": "url|mime|extmetadata|size", "iiurlwidth": 960, "titles": "File:" + filename}
            with session.get("https://commons.wikimedia.org/w/api.php", params=params,
                             timeout=(5, 15), allow_redirects=False) as response:
                if response.status_code != 200:
                    raise CatalogError("Commons metadata unavailable")
                pages = _items(_object(_object(response.json()).get("query")).get("pages"))
            if len(pages) != 1 or _object(pages[0]).get("title") != "File:" + filename:
                return None
            images = _items(pages[0].get("imageinfo"))
            info = _object(images[0]) if len(images) == 1 else {}
            credit = _attribution(info, qid, filename)
            if not credit or (image := _download(session, info)) is None:
                return None
            return image, credit
        finally:
            time.sleep(1)
