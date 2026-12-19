"""Apply album and track metadata repairs from album.nfo files."""

from __future__ import annotations

import logging
import os
from typing import Any, Dict, List, Optional, Tuple, TYPE_CHECKING

from ..db import Album, AlbumArtist, Folder, Track, TrackArtist
from ..nfo.artist_credits import split_artist_names
from ..nfo.nfo import NfoHandler
from .scanner_lookup import findArtist
from .scanner_persist import match_nfo_track
from .scanner_relations import recordAlbumArtists, recordTrackArtists
from .scanner_trace import logTrace

if TYPE_CHECKING:
    from ..scanner import Scanner


def _splitArtists(value: Optional[str]) -> List[str]:
    values = value if isinstance(value, list) else [value]
    return [part for name in values if isinstance(name, str)
            for part in split_artist_names(name)]


def readNfo(nfoPath: str) -> Dict[str, Any]:
    if not os.path.exists(nfoPath):
        return {}

    nfoData = NfoHandler.read(nfoPath) or {}
    # Normalize artist-like fields to lists so later scan steps can treat
    # file-backed and folder-backed NFO data the same way.
    if "album" in nfoData:
        nfoData["album"]["artist"] = _splitArtists(nfoData["album"].get("artist"))
        nfoData["album"]["albumartist"] = _splitArtists(nfoData["album"].get("albumartist"))
        albumTracks = nfoData["album"].get("track", [])
        if isinstance(albumTracks, list):
            for track in albumTracks:
                track["artist"] = _splitArtists(track.get("artist"))
        else:
            albumTracks["artist"] = _splitArtists(albumTracks.get("artist"))
            nfoData["album"]["track"] = [albumTracks]
        return nfoData

    nfoData["artist"] = _splitArtists(nfoData.get("artist"))
    nfoData["albumartist"] = _splitArtists(nfoData.get("albumartist"))
    for track in nfoData.get("track", []):
        track["artist"] = _splitArtists(track.get("artist"))
    return nfoData


def _loadAlbumNfo(scanner: Scanner, path: str) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    nfoData = None
    folderPath = None

    if not os.path.exists(path):
        return None, None
    if os.path.isfile(path):
        nfoData = readNfo(path)
        folderPath = os.path.dirname(path)
    elif os.path.isdir(path):
        folderPath = path
        nfoPath = os.path.join(path, "album.nfo")
        if os.path.exists(nfoPath):
            nfoData = readNfo(nfoPath)

    return nfoData, folderPath


def _loadAlbumFolderState(folderPath: str) -> Tuple[Optional[Folder], Optional[Track], Optional[List[Track]]]:
    folderElement = Folder.get_or_none(path=folderPath)
    if not folderElement:
        return None, None, None

    trackElement = folderElement.tracks.select().first()
    allTracks = list(folderElement.tracks)
    if not trackElement:
        return None, None, None

    return folderElement, trackElement, allTracks


def _renowAlbumMetadata(
    scanner: Scanner,
    albumElement: Album,
    nfoData: Dict[str, Any],
    logger: logging.Logger,
) -> None:
    nfoYear = nfoData.get("album", {}).get("year", None)
    if nfoYear:
        albumElement.year = nfoYear
        logger.info(f"renow album {albumElement.name} year to {nfoYear}")
        albumElement.save()

    albumArtists = nfoData.get("album", {}).get("albumartist", None)
    albumArtist = albumArtists[0] if albumArtists else None
    if albumArtist:
        albumElement.artist = findArtist(scanner, albumArtist)
        albumElement.save()
        logger.info(f"renow album {albumElement.name} artist to {albumArtist}")

    nfoArtists = nfoData.get("album", {}).get("artist", None)
    if nfoArtists:
        AlbumArtist.delete().where(AlbumArtist.album_id == albumElement).execute()
        recordAlbumArtists(
            scanner,
            nfoArtists,
            albumElement.name,
            main_artist=albumElement.artist, existing=albumElement,
        )
        albumElement.save()


def _validateTrackNumbers(allTracks: List[Track], logger: logging.Logger) -> bool:
    positions = set()
    for track in allTracks:
        identity = (track.disc, track.number, track.title)
        if not track.disc or not track.number or identity in positions:
            logger.warning("Ambiguous track identity, skipping NFO refresh")
            return False
        positions.add(identity)
    return True


def _renowTrackArtists(
    scanner: Scanner,
    albumElement: Album,
    nfoData: Dict[str, Any],
    logger: logging.Logger,
) -> None:
    nfoTracks = nfoData.get("album", {}).get("track", [])
    for track in albumElement._nfo_folder_tracks:
        nfoTrack = match_nfo_track(nfoTracks, track.disc, track.number, track.title)
        if not nfoTrack:
            continue
        if not nfoTrack.get("artist"):
            continue
        track.artist = findArtist(scanner, nfoTrack["artist"][0])
        TrackArtist.delete().where(TrackArtist.track_id == track).execute()
        recordTrackArtists(scanner, nfoTrack.get("artist"), track)
        track.save()
        logger.info(f"renow track {track.title} artist to {nfoTrack.get('artist')}")


def renowAlbumByNfo(scanner: Scanner, path: str, logger: logging.Logger) -> None:
    nfoData, folderPath = _loadAlbumNfo(scanner, path)
    if not nfoData or not folderPath:
        return

    trace_details = ["album.nfo found", "album metadata updated from nfo"]
    _, trackElement, allTracks = _loadAlbumFolderState(folderPath)
    if not trackElement:
        logTrace(
            logger,
            "NFO_TRACE",
            {"folder": folderPath, "path": path},
            trace_details + ["track artist renow skipped: no scanned tracks found"],
        )
        return

    albumElement = trackElement.album
    if any(t.album != albumElement for t in allTracks):
        logger.warning("Multiple albums in folder, skipping NFO refresh")
        return
    albumElement._nfo_folder_tracks = allTracks
    _renowAlbumMetadata(scanner, albumElement, nfoData, logger)
    if not _validateTrackNumbers(allTracks, logger):
        logTrace(
            logger,
            "NFO_TRACE",
            {"folder": folderPath, "path": path, "album": albumElement.name},
            trace_details + ["track artist renow skipped: invalid track numbers"],
        )
        return
    _renowTrackArtists(scanner, albumElement, nfoData, logger)
    logTrace(
        logger,
        "NFO_TRACE",
        {"folder": folderPath, "path": path, "album": albumElement.name},
        trace_details + ["track artist renow applied"],
    )
