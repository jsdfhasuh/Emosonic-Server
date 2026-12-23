# This file is part of Supysonic.
# Supysonic is a Python implementation of the Subsonic server API.
#
# Copyright (C) 2013-2022 Alban 'spl0k' Féron
#
# Distributed under terms of the GNU AGPLv3 license.

from __future__ import annotations

from collections import OrderedDict
from datetime import datetime
from functools import lru_cache, reduce
import logging
from operator import or_
import re

from flask import request
from opencc import OpenCC
from peewee import Expression, Field

from ..db import Folder, Track, Artist, Album

from . import api_routing, get_root_folder
from .exceptions import MissingParameter


logger = logging.getLogger(__name__)
_HAN = re.compile(r"[\u3400-\u9fff\uf900-\ufaff]")


@lru_cache(maxsize=2)
def _converter(direction: str) -> OpenCC:
    return OpenCC(direction)


def _search_terms(query: str) -> tuple[str, ...]:
    if not _HAN.search(query):
        return (query,)
    simplified = _converter("t2s").convert(query)
    traditional = _converter("s2t").convert(simplified)
    return tuple(dict.fromkeys((query, simplified, traditional)))


def _matches(field: Field, terms: tuple[str, ...]) -> Expression:
    return reduce(or_, (field.contains(term) for term in terms))


@api_routing("/search")
def old_search():
    artist, album, title, anyf, count, offset, newer_than = map(
        request.values.get,
        ("artist", "album", "title", "any", "count", "offset", "newerThan"),
    )

    count = int(count) if count else 20
    offset = int(offset) if offset else 0
    newer_than = int(newer_than) / 1000 if newer_than else 0
    min_date = datetime.fromtimestamp(newer_than)

    if artist:
        Child = Folder.alias()
        query = (
            Folder.select()
            .join(Child, on=Child.parent == Folder.id)
            .join(Track, on=Track.folder == Child.id)
            .where(_matches(Folder.name, _search_terms(artist)), Folder.created > min_date)
            .distinct()
        )
    elif album:
        query = (
            Folder.select()
            .join(Track, on=Track.folder)
            .where(_matches(Folder.name, _search_terms(album)), Folder.created > min_date)
            .distinct()
        )
    elif title:
        query = Track.select().where(
            _matches(Track.title, _search_terms(title)), Track.created > min_date
        )
    elif anyf:
        terms = _search_terms(anyf)
        folders = Folder.select().where(
            _matches(Folder.name, terms), Folder.created > min_date
        )
        tracks = Track.select().where(
            _matches(Track.title, terms), Track.created > min_date
        )
        res = folders[offset : offset + count]
        fcount = folders.count()
        if offset + count > fcount:
            toff = max(0, offset - fcount)
            tend = offset + count - fcount
            res = res[:] + tracks[toff:tend][:]

        return request.formatter(
            "searchResult",
            {
                "totalHits": folders.count() + tracks.count(),
                "offset": offset,
                "match": [
                    (
                        r.as_subsonic_child(request.user)
                        if isinstance(r, Folder)
                        else r.as_subsonic_child(request.user, request.client)
                    )
                    for r in res
                ],
            },
        )
    else:
        raise MissingParameter("search")

    return request.formatter(
        "searchResult",
        {
            "totalHits": query.count(),
            "offset": offset,
            "match": [
                (
                    r.as_subsonic_child(request.user)
                    if isinstance(r, Folder)
                    else r.as_subsonic_child(request.user, request.client)
                )
                for r in query[offset : offset + count]
            ],
        },
    )


@api_routing("/search2")
def new_search():
    terms = _search_terms(request.values["query"])
    (
        artist_count,
        artist_offset,
        album_count,
        album_offset,
        song_count,
        song_offset,
        mfid,
    ) = map(
        request.values.get,
        (
            "artistCount",
            "artistOffset",
            "albumCount",
            "albumOffset",
            "songCount",
            "songOffset",
            "musicFolderId",
        ),
    )

    artist_count = int(artist_count) if artist_count else 20
    artist_offset = int(artist_offset) if artist_offset else 0
    album_count = int(album_count) if album_count else 20
    album_offset = int(album_offset) if album_offset else 0
    song_count = int(song_count) if song_count else 20
    song_offset = int(song_offset) if song_offset else 0
    root = get_root_folder(mfid)

    Child = Folder.alias()
    artists = (
        Folder.select()
        .join(Child, on=Child.parent == Folder.id)
        .join(Track, on=Track.folder == Child.id)
        .where(_matches(Folder.name, terms))
        .distinct()
    )
    albums = (
        Folder.select()
        .join(Track, on=Track.folder)
        .where(_matches(Folder.name, terms))
        .distinct()
    )
    songs = Track.select().where(_matches(Track.title, terms))

    if root is not None:
        artists = artists.where(Track.root_folder == root)
        albums = albums.where(Track.root_folder == root)
        songs = songs.where(Track.root_folder == root)

    artists = artists.limit(artist_count).offset(artist_offset)
    albums = albums.limit(album_count).offset(album_offset)
    songs = songs.limit(song_count).offset(song_offset)

    return request.formatter(
        "searchResult2",
        OrderedDict(
            (
                ("artist", [a.as_subsonic_artist(request.user) for a in artists]),
                ("album", [f.as_subsonic_child(request.user) for f in albums]),
                (
                    "song",
                    [t.as_subsonic_child(request.user, request.client) for t in songs],
                ),
            )
        ),
    )


@api_routing("/search3")
def search_id3():
    query = request.values["query"]
    (
        artist_count,
        artist_offset,
        album_count,
        album_offset,
        song_count,
        song_offset,
        mfid,
    ) = map(
        request.values.get,
        (
            "artistCount",
            "artistOffset",
            "albumCount",
            "albumOffset",
            "songCount",
            "songOffset",
            "musicFolderId",
        ),
    )

    artist_count = int(artist_count) if artist_count else 100
    artist_offset = int(artist_offset) if artist_offset else 0
    album_count = int(album_count) if album_count else 100
    album_offset = int(album_offset) if album_offset else 0
    song_count = int(song_count) if song_count else 1000
    song_offset = int(song_offset) if song_offset else 0
    root = get_root_folder(mfid)
    if query == '""' or not query:
        artists = Artist.select()
        albums = Album.select()
        songs = Track.select().order_by(Track.created.desc())
    else:
        terms = _search_terms(query)
        artists = Artist.select().where(_matches(Artist.name, terms))
        albums = Album.select().where(_matches(Album.name, terms))
        songs = (
            Track.select()
            .where(_matches(Track.title, terms))
            .order_by(Track.created.desc())
        )
    logger.debug(
        "search3 query=%s raw_counts artists=%s albums=%s songs=%s",
        query,
        len(artists),
        len(albums),
        len(songs),
    )
    if root is not None:
        artists = artists.join(Track).where(Track.root_folder == root)
        albums = albums.join(Track).where(Track.root_folder == root)
        songs = songs.where(Track.root_folder == root)

    artists = artists.limit(artist_count).offset(artist_offset)
    albums = albums.limit(album_count).offset(album_offset)
    songs = songs.limit(song_count).offset(song_offset)

    return request.formatter(
        "searchResult3",
        OrderedDict(
            (
                ("artist", [a.as_subsonic_artist(request.user) for a in artists]),
                ("album", [a.as_subsonic_album(request.user,request.client.client_name) for a in albums]),
                (
                    "song",
                    [t.as_subsonic_child(request.user, request.client) for t in songs],
                ),
            )
        ),
    )
