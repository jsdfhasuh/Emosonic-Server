# This file is part of Supysonic.
# Supysonic is a Python implementation of the Subsonic server API.
#
# Copyright (C) 2018-2020 Alban 'spl0k' Féron
#
# Distributed under terms of the GNU AGPLv3 license.

import os.path
import re
import warnings
from functools import lru_cache
from pathlib import Path

from PIL import Image
from os import scandir


EXTENSIONS = (".jpg", ".jpeg", ".png", ".bmp")
IMAGE_SIZES = {"small": (240, 240), "medium": (600, 600), "large": (1200, 1200)}


def write_artist_images(directory: Path, source: Image.Image) -> dict[str, str]:
    """Save the three local sizes consumed by the artist metadata API."""
    paths = {}
    for name, size in IMAGE_SIZES.items():
        resized = source.copy()
        resized.thumbnail(size)
        path = directory / f"{name}.png"
        resized.save(path, format="PNG")
        paths[name] = str(path)
    return paths


NAMING_SCORE_RULES = (
    ("cover", 5),
    ("albumart", 5),
    ("folder", 5),
    ("front", 10),
    ("back", -10),
    ("large", 2),
    ("small", -2),
)


class CoverFile:
    __clean_regex = re.compile(r"[^a-z]")

    @staticmethod
    def __clean_name(name):
        return CoverFile.__clean_regex.sub("", name.lower())

    def __init__(self, name, album_name=None):
        self.name = name
        self.score = 0

        for part, score in NAMING_SCORE_RULES:
            if part in name.lower():
                self.score += score

        if album_name:
            basename, _ = os.path.splitext(name)
            clean = CoverFile.__clean_name(basename)
            album_name = CoverFile.__clean_name(album_name)
            if clean in album_name or album_name in clean:
                self.score += 20


def is_valid_cover(path):
    _, ext = os.path.splitext(path)
    if ext.lower() not in EXTENSIONS:
        return False
    return readable_cover(path)


def readable_cover(path: str) -> bool:
    """Allow indexed formats such as WebP, even outside the folder scanner."""
    try:
        stat = os.stat(path)
        return _check_cover(path, stat.st_size, stat.st_mtime_ns)
    except FileNotFoundError:
        return False


@lru_cache(maxsize=4096)
def _check_cover(path: str, size: int, mtime_ns: int) -> bool:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            with Image.open(path) as picture:
                # JPEG headers survive a truncated download. Decode suspect files
                # at reduced resolution so even large scans stay bounded.
                if picture.format == "JPEG":
                    with open(path, "rb") as source:
                        source.seek(max(0, size - 2))
                        complete = source.read(2) == b"\xff\xd9"
                    if not complete:
                        picture.draft("RGB", (96, 96))
                        picture.load()
                return True
    except (OSError, ValueError, Image.DecompressionBombError):
        return False


def  find_cover_in_folder(path, album_name=None):
    if not os.path.isdir(path):
        raise ValueError("Invalid path")

    candidates = []
    for entry in scandir(path):
        if not is_valid_cover(entry.path):
            continue

        cover = CoverFile(entry.name, album_name)
        candidates.append(cover)

    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0]

    return sorted(candidates, key=lambda c: c.score, reverse=True)[0]
