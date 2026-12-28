from __future__ import annotations

import json
import logging
import os
from collections.abc import Iterator, Mapping
from contextlib import ExitStack, contextmanager, nullcontext
from pathlib import Path
from shutil import copy2
from tempfile import TemporaryDirectory
from typing import BinaryIO

from PIL import Image

from supysonic.covers import write_artist_images
from supysonic.db import AlbumArtist, Artist, TrackArtist, db

logger = logging.getLogger(__name__)


def resolvePrimaryArtist(artist):
  visitedArtistIds = set()
  currentArtist = artist

  while getattr(currentArtist, "real_artist", None):
    artistId = getattr(currentArtist, "id", id(currentArtist))
    if artistId in visitedArtistIds:
      raise ValueError("Primary artist mapping contains a cycle")
    visitedArtistIds.add(artistId)
    currentArtist = currentArtist.real_artist

  return currentArtist


def getArtistMetadataDirectory(config, artist):
  baseDir = config["BASE"].get("tempdatafolder") or config["WEBAPP"]["cache_dir"]
  return os.path.join(baseDir, "artist", str(artist.id))


def getArtistMetadataPath(config, artist):
  if getattr(artist, "artist_info_json", None):
    return artist.artist_info_json
  return os.path.join(getArtistMetadataDirectory(config, artist), "info.json")


def loadArtistMetadata(config: Mapping, artist: Artist) -> tuple[str, dict]:
  infoPath = getArtistMetadataPath(config, artist)
  # The general JSON reader creates a file on a miss, even during validation.
  try:
    payload = json.loads(Path(infoPath).read_text(encoding="utf-8"))
  except FileNotFoundError:
    payload = {}
  except json.JSONDecodeError as exc:
    raise ValueError("Invalid artist metadata") from exc
  if not isinstance(payload, dict):
    raise ValueError("Invalid artist metadata")
  if "image" not in payload or not isinstance(payload["image"], dict):
    payload["image"] = {}
  if "biography" not in payload:
    payload["biography"] = ""
  return infoPath, payload


def _decode_artist_image(image_file: BinaryIO) -> Image.Image:
  try:
    image_file.seek(0)
    with Image.open(image_file) as source:
      return source.convert("RGB")
  except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
    raise ValueError("Invalid artist image") from exc


def _install_artist_file(staged: Path, target: Path, rollback: ExitStack) -> None:
  # Keep the previous file beside the staged one until the database commits.
  if target.exists():
    backup = staged.with_suffix(".bak")
    copy2(target, backup)
    staged.replace(target)
    rollback.callback(backup.replace, target)
  else:
    staged.replace(target)
    rollback.callback(target.unlink, missing_ok=True)


def _artist_staging_dir(directory: Path, work: ExitStack) -> Path:
  created = not directory.exists()
  directory.mkdir(parents=True, exist_ok=True)
  temp = TemporaryDirectory(dir=directory)

  def cleanup() -> None:
    try:
      temp.cleanup()
      if created and not any(directory.iterdir()):
        directory.rmdir()
    except OSError:
      # An unavailable scratch file must not turn a committed edit into a reported failure.
      logger.warning("Could not clean up temporary artist files", exc_info=True)

  work.callback(cleanup)
  return Path(temp.name)


def _save_artist_profile(config: Mapping, artist: Artist, profile: Artist,
                         biography: str | None, image: Image.Image | None,
                         work: ExitStack, rollback: ExitStack) -> None:
  _, payload = loadArtistMetadata(config, profile)
  info = Path(getArtistMetadataPath(config, artist))
  staged = _artist_staging_dir(info.parent, work) / "info.json"
  if biography is not None:
    payload["biography"] = biography
  images = {}
  if image is not None:
    directory = Path(getArtistMetadataDirectory(config, artist))
    temp = _artist_staging_dir(directory, work)
    images = write_artist_images(temp, image)
    payload["image"] = {size: str(directory / Path(path).name) for size, path in images.items()}
  staged.write_text(json.dumps(payload, ensure_ascii=False, indent=4), encoding="utf-8")
  for size, path in images.items():
    _install_artist_file(Path(path), Path(payload["image"][size]), rollback)
  _install_artist_file(staged, info, rollback)
  if artist.artist_info_json != str(info):
    artist.artist_info_json = str(info)
    artist.save()


@contextmanager
def editArtist(config: Mapping, artist: Artist, *, primary_name: str | None = None,
               biography: str | None = None, image_file: BinaryIO | None = None,
               inherit_profile: bool = False) -> Iterator[Artist]:
  """Commit a form edit, including new artists, relations and files, as one operation."""
  with ExitStack() as work, ExitStack() as rollback:
    image = None
    if image_file is not None:
      image = work.enter_context(_decode_artist_image(image_file))
    with db.atomic() if isinstance(artist, Artist) else nullcontext():
      target = artist
      created = False
      if primary_name:
        primary, created = Artist.get_or_create(name=primary_name)
        target = assignPrimaryArtist(artist, primary)
      inherit = created and inherit_profile and artist.artist_info_json
      if biography is not None or image is not None:
        _save_artist_profile(config, target, artist if inherit else target,
                             biography, image, work, rollback)
      elif inherit:
        target.artist_info_json = artist.artist_info_json
        target.save(only=[Artist.artist_info_json])
      yield target
    rollback.pop_all()


def updateArtistMetadata(config: Mapping, artist: Artist, biography: str | None = None,
                         imageFile: BinaryIO | None = None) -> str:
  with editArtist(config, artist, biography=biography, image_file=imageFile) as target:
    return target.artist_info_json


def assignPrimaryArtist(oldArtist, primaryArtist):
  resolvedPrimaryArtist = resolvePrimaryArtist(primaryArtist)
  oldArtistId = getattr(oldArtist, "id", id(oldArtist))
  resolvedPrimaryArtistId = getattr(resolvedPrimaryArtist, "id", id(resolvedPrimaryArtist))

  if oldArtistId == resolvedPrimaryArtistId:
    raise ValueError("Primary artist must be different from the current artist")

  transactionContext = db.atomic() if getattr(db, "obj", None) is not None else nullcontext()

  with transactionContext:
    if isinstance(oldArtist, Artist):
      from supysonic.nfo.artist_jobs import queue_artist
      queue_artist(oldArtist)
    for album in list(oldArtist.albums):
      album.artist = resolvedPrimaryArtist
      album.save()

    for track in list(oldArtist.tracks):
      track.artist = resolvedPrimaryArtist
      track.save()

    for relation in list(oldArtist.artist_albums):
      if not hasattr(relation, "album_id"):
        relation.artist_id = resolvedPrimaryArtist
        relation.save()
        continue
      existingRelation = AlbumArtist.get_or_none(
        AlbumArtist.album_id == relation.album_id,
        AlbumArtist.artist_id == resolvedPrimaryArtist,
      )
      if existingRelation is not None:
        existingRelation.position = min(existingRelation.position, relation.position)
        existingRelation.save()
        relation.delete_instance()
      else:
        relation.artist_id = resolvedPrimaryArtist
        relation.save()

    for relation in list(oldArtist.artist_tracks):
      if not hasattr(relation, "track_id"):
        relation.artist_id = resolvedPrimaryArtist
        relation.save()
        continue
      existingRelation = TrackArtist.get_or_none(
        TrackArtist.track_id == relation.track_id,
        TrackArtist.artist_id == resolvedPrimaryArtist,
      )
      if existingRelation is not None:
        existingRelation.position = min(existingRelation.position, relation.position)
        existingRelation.save()
        relation.delete_instance()
      else:
        relation.artist_id = resolvedPrimaryArtist
        relation.save()

    oldArtist.real_artist = resolvedPrimaryArtist
    oldArtist.save()
  return resolvedPrimaryArtist
