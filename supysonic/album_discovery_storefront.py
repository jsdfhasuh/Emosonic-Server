"""Storefront codes and identities for whole Apple Music releases."""

import re
from typing import Optional, Tuple
from urllib.parse import unquote, urlsplit


DEFAULT_STOREFRONT = "cn"
_STOREFRONT = re.compile(r"[a-z]{2}")
_ALBUM_ID = re.compile(r"[1-9][0-9]{0,63}")


def validate_storefront(value: object) -> str:
    if not isinstance(value, str) or not _STOREFRONT.fullmatch(value):
        raise ValueError("storefront must be a two-letter lowercase Apple Music storefront code")
    return value


def album_url_identity(url: object, *, allow_query: bool = False) -> Optional[Tuple[str, str]]:
    if not isinstance(url, str) or any(ord(c) <= 32 or ord(c) == 127 for c in url):
        return None
    if not allow_query and ("?" in url or "#" in url):
        return None
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    if parsed.scheme != "https" or parsed.netloc.lower() != "music.apple.com":
        return None
    path = parsed.path[:-1] if parsed.path.endswith("/") else parsed.path
    parts = path.split("/")
    if len(parts) not in (4, 5) or parts[0] or parts[2] != "album":
        return None
    storefront, album_id = parts[1], parts[-1]
    if not _STOREFRONT.fullmatch(storefront) or not _ALBUM_ID.fullmatch(album_id):
        return None
    if len(parts) == 5:
        slug = unquote(parts[3])
        if (slug in ("", ".", "..") or "/" in slug or "\\" in slug
                or any(ord(c) < 32 or ord(c) == 127 for c in slug)):
            return None
    return storefront, album_id
