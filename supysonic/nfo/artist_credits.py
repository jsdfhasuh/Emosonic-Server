"""Write confirmed artist names into the portable album.nfo beside the music."""

from collections import defaultdict
from pathlib import Path
import os
import re
import shutil
import tempfile
from xml.dom import Node, minidom

from ..db import AlbumArtist, Artist, Folder, Meta, Track, TrackArtist
from .nfo import NfoHandler

APPLE_ALIAS_PREFIX = "apple-id:"


def split_artist_names(value: str) -> list:
    """Read comma-delimited NFO credits, retaining a literal comma in a stage name."""
    names = []
    for part in value.split(","):
        name = part.strip()
        if names and names[-1].casefold() == "tyler" and name.casefold() == "the creator":
            names[-1] = "Tyler, The Creator"
        elif name:
            names.append(name)
    return names


def verified_aliases() -> dict:
    """Export evidence only while the originally verified alias still points to the same ID."""
    target = Artist.alias()
    active = {(alias, name, artist_id.hex) for alias, name, artist_id in
              Artist.select(Artist.name, target.name, target.id)
              .join(target, on=Artist.real_artist == target.id)
              .where(target.real_artist.is_null()).tuples()}
    bindings = {}
    for row in Meta.select().where(Meta.key.startswith(APPLE_ALIAS_PREFIX)):
        values = row.value.split(":")
        if len(values) != 4:
            continue
        artist_id, country, source, name = values
        if (source, name, artist_id) in active:
            bindings[name] = {
                "original": source, "canonical": name,
                "appleArtistId": row.key[len(APPLE_ALIAS_PREFIX):],
                "verifiedBy": "apple-music", "storefront": country, "localizedStorefront": "cn",
            }
    return bindings


def artist_aliases() -> dict:
    target = Artist.alias()
    pairs = dict(Artist.select(Artist.name, target.name)
                 .join(target, on=Artist.real_artist == target.id).tuples())
    aliases = {}
    for name in pairs:
        current, visited = name, set()
        while current in pairs and current not in visited:
            visited.add(current)
            current = pairs[current]
        if current not in visited and current and "," not in current:
            aliases[name] = current
    return aliases


def _elements(node, names):
    return [c for c in node.childNodes if c.nodeType == Node.ELEMENT_NODE and c.tagName in names]


def _text(node):
    return "".join(c.data for c in node.childNodes if c.nodeType in (Node.TEXT_NODE, Node.CDATA_SECTION_NODE))


def _locked(album) -> bool:
    return any(_text(lock).strip().casefold() not in ("false", "0", "no")
               for lock in _elements(album, {"lock_data", "lockdata", "locked"}))


def allows_localization(folder: Folder) -> bool:
    directory = Path(folder.path)
    path = album_nfo_path(directory)
    if folder.root or not directory.is_dir() or directory.resolve() != directory or path.is_symlink():
        return False
    if not path.exists():
        return True
    raw = path.read_bytes()
    if b"<!DOCTYPE" in raw.upper() or b"\x00" in raw:
        return False
    with minidom.parseString(raw) as doc:
        return doc.documentElement.tagName == "album" and not _locked(doc.documentElement)


def update_xml(raw: bytes, aliases: dict, identities=None) -> bytes:
    """Only edit whole credited names in album/track fields. Preserve custom XML."""
    if b"<!DOCTYPE" in raw.upper() or b"\x00" in raw:
        raise ValueError("unsupported NFO")
    with minidom.parseString(raw) as doc:
        album = doc.documentElement
        if album.tagName != "album":
            raise ValueError("not an album NFO")
        if _locked(album):
            return raw
        changed = False
        credited = set()
        for parent in [album] + _elements(album, {"track"}):
            for node in _elements(parent, {"albumartist", "artist"}):
                if any(c.nodeType == Node.ELEMENT_NODE for c in node.childNodes):
                    continue
                original = split_artist_names(_text(node))
                credited.update(aliases.get(name, name) for name in original)
                if not any(name in aliases for name in original):
                    continue
                names = list(dict.fromkeys(aliases.get(name, name) for name in original if name))
                for child in list(node.childNodes):
                    if child.nodeType in (Node.TEXT_NODE, Node.CDATA_SECTION_NODE):
                        node.removeChild(child)
                node.appendChild(doc.createTextNode(", ".join(names)))
                changed = True
        if identities:
            for name in sorted(credited.intersection(identities)):
                identity = identities[name]
                nodes = _elements(album, {"emosonicArtistAlias"})
                if any(n.getAttribute("appleArtistId") == identity["appleArtistId"]
                       or n.getAttribute("original") == identity["original"] for n in nodes):
                    continue
                alias = doc.createElement("emosonicArtistAlias")
                for key, value in identity.items():
                    alias.setAttribute(key, value)
                album.appendChild(alias)
                changed = True
        return doc.toxml(encoding="utf-8") if changed else raw


def _joined(primary, others):
    return ", ".join(dict.fromkeys([primary.get_artist_name(), *others]))


def album_data(tracks: list, aliases=None):
    """Include guests, reusing primary order for both review and automatic exports."""
    if not tracks or len({t.album_id for t in tracks}) != 1:
        return None
    positions = {(t.disc, t.number) for t in tracks}
    if aliases is not None and (len(positions) != len(tracks) or not all(d and n for d, n in positions)):
        return None
    album = tracks[0].album
    album_names = [r.artist_id.get_artist_name() for r in
                   AlbumArtist.select(AlbumArtist, Artist).join(Artist)
                   .where(AlbumArtist.album_id == album).order_by(AlbumArtist.position, AlbumArtist.id)]
    guests = defaultdict(list)
    for rel in (TrackArtist.select(TrackArtist, Artist).join(Artist)
                .where(TrackArtist.track_id.in_([t.id for t in tracks]))
                .order_by(TrackArtist.position, TrackArtist.id)):
        guests[rel.track_id_id].append(rel.artist_id.get_artist_name())
    names = [album.artist.get_artist_name(), *album_names]
    names.extend(t.artist.get_artist_name() for t in tracks)
    names.extend(n for group in guests.values() for n in group)
    if aliases is not None and (not set(names).intersection(aliases.values()) or any(split_artist_names(n) != [n] for n in names)):
        return None
    data = {"album": {
        "title": album.name, "year": album.year or "",
        "albumartist": album.artist.get_artist_name(), "artist": _joined(album.artist, album_names),
        "track": [{"title": t.title, "cdnum": t.disc, "position": t.number,
                   "artist": _joined(t.artist, guests[t.id])} for t in tracks],
    }}
    return data


def album_nfo_path(directory: Path) -> Path:
    path = directory / "album.nfo"
    if not path.exists() and not path.is_symlink() and re.fullmatch(
            r"(?:cd|disc)\s*\d{1,3}", directory.name, re.I):
        parent = directory.parent / "album.nfo"
        if parent.is_file() and not parent.is_symlink():
            return parent
    return path


def plan_folder(folder: Folder, aliases: dict, identities=None):
    """Return the file, old bytes and new bytes. No mutation during a preview."""
    directory = Path(folder.path)
    path = album_nfo_path(directory)
    if (folder.root or not directory.is_absolute() or not directory.is_dir()
            or directory.resolve() != directory or path.is_symlink()):
        return None
    if path.is_file():
        raw = path.read_bytes()
        updated = update_xml(raw, aliases, identities)
        if updated == raw:
            return None
    else:
        raw = None
    tracks = list(Track.select(Track, Artist).join(Artist, on=Track.artist == Artist.id)
                  .where(Track.folder == folder).order_by(Track.disc, Track.number))
    if not tracks or len({t.root_folder_id for t in tracks}) != 1:
        return None
    root = Path(tracks[0].root_folder.path).resolve()
    if (root not in path.parents or path.parent == root or any(Path(t.path).parent != directory for t in tracks)
            or len({t.album_id for t in tracks}) != 1):
        return None
    if raw is None:
        data = album_data(tracks, aliases)
        if not data:
            return None
        data["album"]["lock_data"] = "False"
        updated = NfoHandler.write(data, pretty=True).encode("utf-8")
        if identities:
            updated = update_xml(updated, {}, identities)
    return path, raw, updated


def write_plan(plan, watcher=None) -> None:
    path, raw, updated = plan
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".credits-", suffix=".tmp",
                                     delete=False) as output:
        tmp = Path(output.name)
        try:
            output.write(updated)
            output.flush()
            os.fsync(output.fileno())
        except OSError:
            output.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        if raw is not None:
            if path.is_symlink() or path.read_bytes() != raw:
                raise OSError("NFO changed before write")
            info = path.stat()
            if hasattr(os, "chown") and os.geteuid() == 0:
                os.chown(tmp, info.st_uid, info.st_gid)
            shutil.copymode(path, tmp)
        else:
            tmp.chmod(0o644)
        if watcher is not None and watcher.suppress_nfo_path(str(path), 30) is False:
            raise OSError("NFO watcher suppression unavailable")
        if raw is None:
            # Do not overwrite a concurrently delivered or hand-authored file.
            os.link(tmp, path)
        else:
            if path.is_symlink() or path.read_bytes() != raw:
                raise OSError("NFO changed during write")
            os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
