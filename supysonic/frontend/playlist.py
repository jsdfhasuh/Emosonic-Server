"""Web playlist access. Reading a playlist must never repair it as a side effect."""

import hashlib
import uuid
from functools import wraps
from typing import Callable
from urllib.parse import quote

from flask import Response, abort, flash, redirect, render_template, request, url_for

from ..db import Album, Artist, Playlist, Track, User
from ..mood_scene_playlist_service import non_system_mood_scene_playlist_where
from ..recommend import non_recommended_playlist_where
from . import frontend


def ordinary_playlists():
    return Playlist.select(Playlist, User).join(User).where(
        non_recommended_playlist_where(), non_system_mood_scene_playlist_where()
    )


def ordered_tracks(ids: list[str]) -> list[Track | None]:
    keys = []
    for value in ids:
        try:
            keys.append(uuid.UUID(value))
        except ValueError:
            keys.append(None)
    unique = list(set(keys) - {None})
    tracks = {}
    for start in range(0, len(unique), 500):
        query = (Track.select(Track, Artist, Album)
                 .join(Artist, on=(Track.artist == Artist.id)).switch(Track)
                 .join(Album, on=(Track.album == Album.id))
                 .where(Track.id.in_(unique[start:start + 500])))
        tracks.update((t.id, t) for t in query)
    return [tracks.get(key) for key in keys]


def playlist_ids(playlist: Playlist) -> list[str]:
    return playlist.tracks.split(",") if playlist.tracks else []


def playlist_revision(playlist: Playlist) -> str:
    return hashlib.sha256(f"{playlist.id}:{playlist.tracks or ''}".encode()).hexdigest()


def readable(playlist: Playlist) -> bool:
    return playlist.public or request.user.admin or playlist.user_id == request.user.id


@frontend.get("/playlist")
def playlist_index() -> str:
    playlists = list(ordinary_playlists().where(
        (Playlist.user == request.user) | Playlist.public
    ).order_by(Playlist.created.desc()))
    ids = [playlist_ids(p) for p in playlists]
    lookup = dict(zip((key for group in ids for key in group),
                      ordered_tracks([key for group in ids for key in group])))
    for playlist, group in zip(playlists, ids):
        playlist.items = [lookup[key] for key in group if lookup[key]]
        playlist.missing_count = len(group) - len(playlist.items)
    return render_template("playlists.html", playlists=playlists)


@frontend.post("/playlist")
def playlist_create() -> Response:
    name = request.form.get("name", "").strip()
    if not name or len(name) > 255:
        flash("Missing or invalid playlist name.", "danger")
        return redirect(url_for("frontend.playlist_index"))
    playlist = Playlist.create(user=request.user, name=name, public="public" in request.form)
    return redirect(url_for("frontend.playlist_details", uid=playlist.id))


def resolve_and_inject_playlist(func: Callable) -> Callable:
    @wraps(func)
    def decorated(uid: str):
        try:
            playlist = ordinary_playlists().where(Playlist.id == uuid.UUID(uid)).get()
        except ValueError:
            flash("Invalid playlist id", "warning")
        except Playlist.DoesNotExist:
            flash("Unknown playlist", "warning")
        else:
            if request.method == "POST" and playlist.user_id != request.user.id:
                flash("You're not allowed to edit this playlist", "danger")
            elif readable(playlist):
                return func(playlist)
            else:
                abort(404)
        return redirect(url_for("frontend.playlist_index"))
    return decorated


@frontend.get("/playlist/<uid>")
@resolve_and_inject_playlist
def playlist_details(playlist: Playlist) -> str:
    items = ordered_tracks(playlist_ids(playlist))
    return render_template(
        "playlist.html", playlist=playlist, revision=playlist_revision(playlist),
        items=items, missing_count=items.count(None),
    )


@frontend.get("/playlist/<uid>/export")
@resolve_and_inject_playlist
def playlist_export(playlist: Playlist) -> Response:
    tracks = ordered_tracks(playlist_ids(playlist))
    return Response(
        render_template("playlist_export.m3u", tracks=tracks),
        mimetype="audio/mpegurl",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(playlist.name, safe='')}.m3u"},
    )


@frontend.post("/playlist/<uid>")
@resolve_and_inject_playlist
def playlist_update(playlist: Playlist) -> Response:
    action = request.form.get("action", "rename")
    target = url_for("frontend.playlist_details", uid=playlist.id)
    if action == "rename":
        name = request.form.get("name", "").strip()
        if not name or len(name) > 255:
            flash("Missing or invalid playlist name", "danger")
            return redirect(target)
        updates = {"name": name, "public": request.form.get("public") in ("True", "1", "on", "checked")}
    else:
        if request.form.get("revision") != playlist_revision(playlist):
            flash("Playlist changed. Refresh and try again. 歌单已变化，请刷新后重试。", "warning")
            return redirect(target)
        ids = playlist_ids(playlist)
        position = request.form.get("position", type=int)
        if action == "append":
            track = ordered_tracks([request.form.get("track", "")])[0]
            if not track:
                abort(400)
            ids.append(str(track.id))
        elif position is None or not 0 <= position < len(ids):
            abort(400)
        elif action == "remove":
            ids.pop(position)
        elif action in ("up", "down"):
            dest = position + (1 if action == "down" else -1)
            if not 0 <= dest < len(ids):
                abort(400)
            ids[position], ids[dest] = ids[dest], ids[position]
        else:
            abort(400)
        updates = {"tracks": ",".join(ids)}
    changed = Playlist.update(**updates).where(
        Playlist.id == playlist.id, Playlist.user == request.user,
        Playlist.tracks == playlist.tracks, non_recommended_playlist_where(),
        non_system_mood_scene_playlist_where(),
    ).execute()
    if changed:
        flash("Playlist updated.", "success")
    else:
        flash("Playlist changed. Refresh and try again.", "warning")
    return redirect(target)


@frontend.post("/playlist/del/<uid>")
@resolve_and_inject_playlist
def playlist_delete(playlist: Playlist) -> Response:
    if Playlist.delete().where(
        Playlist.id == playlist.id, Playlist.user == request.user,
        non_recommended_playlist_where(), non_system_mood_scene_playlist_where(),
    ).execute():
        flash("Playlist deleted", "success")
    return redirect(url_for("frontend.playlist_index"))


@frontend.route("/playlist/import", methods=["POST", "GET"])
def playlist_import() -> Response:
    flash("Import is unavailable. 暂不支持导入。", "info")
    return redirect(url_for("frontend.playlist_index"))
