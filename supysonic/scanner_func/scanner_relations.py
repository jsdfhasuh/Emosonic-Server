"""Persist album-artist and track-artist relation rows during scanning."""

from __future__ import annotations

from pathlib import Path
import re

from peewee import IntegrityError
from typing import Iterable, List, Optional, Tuple, TYPE_CHECKING, Union

from ..db import Album, AlbumArtist, Artist, Track, TrackArtist
from .scanner_common import sanitizeString
from .scanner_lookup import findArtist
from .scanner_review_tasks import rememberNewAlbum

if TYPE_CHECKING:
    from ..scanner import Scanner

def _normalize_artist_names(scanner: Scanner, artists: Iterable[Optional[str]]) -> List[str]:
    artist_names = [sanitizeString(artist) for artist in artists]
    artist_names = [name for name in artist_names if name]
    if not artist_names:
        artist_names = ["unknown"]
    return artist_names


def edition_directory(path: str) -> Path:
    directory = Path(path).parent
    if re.fullmatch(r"(?:cd|disc)\s*\d{1,3}", directory.name, re.I):
        return directory.parent
    return directory


def _album_for_file(name: str, artist: Artist, path: str) -> Tuple[Album, bool]:
    # A single edition may span CD1/CD2. Distinct release directories must not merge.
    directory = edition_directory(path)
    matches = Album.select().where(Album.name == name, Album.artist == artist)
    by_directory, empty = [], []
    for album in matches:
        paths = [row[0] for row in album.tracks.select(Track.path).tuples()]
        if path in paths:
            return album, False
        if not paths:
            empty.append(album)
        elif any(edition_directory(p) == directory for p in paths):
            by_directory.append(album)
    if len(by_directory) == 1:
        return by_directory[0], False
    if not by_directory and len(empty) == 1:
        return empty[0], False
    if len(by_directory) > 1:
        raise ValueError("Multiple matching albums in the same release directory")
    return Album.create(name=name, artist=artist), True


def recordAlbumArtists(
    scanner: Scanner,
    artists: Iterable[Optional[str]],
    album: str,
    main_artist: Optional[Union[Artist, str]] = None,
    *, path: Optional[str] = None, existing: Optional[Album] = None,
) -> Tuple[List[AlbumArtist], Album, Artist]:
    artist_names = _normalize_artist_names(scanner, artists)
    with Artist._meta.database.atomic():
        resolved_artists = [findArtist(scanner, name) for name in artist_names]

        if main_artist is None:
            main = resolved_artists[0]
        elif isinstance(main_artist, Artist):
            main = main_artist
        else:
            main = findArtist(scanner, main_artist)

        if existing is not None:
            album_row, created = existing, False
        elif path is not None:
            album_row, created = _album_for_file(album, main, path)
        else:
            album_row, created = Album.get_or_create(name=album, artist=main)
        if created:
            scanner.stats().added.albums += 1
            rememberNewAlbum(scanner, album_row)

        relations = []
        for artist in resolved_artists:
            try:
                relation, _ = AlbumArtist.get_or_create(album_id=album_row, artist_id=artist)
            except IntegrityError:
                refreshed_artist = Artist.get_or_none(Artist.id == artist.id)
                if refreshed_artist is None:
                    refreshed_artist = findArtist(scanner, artist.name)
                relation, _ = AlbumArtist.get_or_create(
                    album_id=album_row,
                    artist_id=refreshed_artist,
                )
            relations.append(relation)
    return relations, album_row, resolved_artists[0]


def recordTrackArtists(
    scanner: Scanner,
    artists: Iterable[Optional[str]],
    track: Track,
) -> Tuple[List[TrackArtist], Artist]:
    artist_names = _normalize_artist_names(scanner, artists)
    resolved_artists = [findArtist(scanner, name) for name in artist_names]
    relations = []
    for artist in resolved_artists:
        try:
            relation, _ = TrackArtist.get_or_create(track_id=track, artist_id=artist)
        except IntegrityError:
            refreshed_artist = Artist.get_or_none(Artist.id == artist.id)
            if refreshed_artist is None:
                refreshed_artist = findArtist(scanner, artist.name)
            relation, _ = TrackArtist.get_or_create(
                track_id=track,
                artist_id=refreshed_artist,
            )
        relations.append(relation)
    return relations, resolved_artists[0]


def replaceTrackArtists(
    scanner: Scanner,
    artists: Iterable[Optional[str]],
    track: Track,
) -> Tuple[List[TrackArtist], Artist]:
    TrackArtist.delete().where(TrackArtist.track_id == track).execute()
    return recordTrackArtists(scanner, artists, track)
