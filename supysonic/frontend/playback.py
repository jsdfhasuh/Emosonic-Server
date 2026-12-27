"""Read-only, session-scoped resources for the web player and controller."""

import hashlib
import re
import uuid

from flask import Response, abort, jsonify, request, url_for

from ..db import (
    Album, Artist, Track,
    EmoBroadcast, EmoBroadcastParticipant, EmoDevicePlaybackState, EmoPlaybackContext,
)
from ..home_smart_cards import HOME_SMART_CARD_DEFINITIONS
from ..mood_scene_playlists import SCENE_PLAYLISTS
from ..natural_language_track_search import search_tracks_by_natural_language
from ..similar_tracks import get_similar_tracks
from . import (
    _no_store, _player_query_limit, _player_track_payload, build_home_smart_cards,
    frontend, getConnectedDevices, login_only, state,
)
from .mood_playlists import _build_mood_playlist_cards, _configured_playlist_limit, getRecommendationDay
from .playlist import ordinary_playlists, ordered_tracks, playlist_ids, readable


@frontend.after_request
def web_account(response: Response) -> Response:
    if request.user and (response.is_json or response.mimetype == "text/html"):
        response.headers["X-Web-Account"] = str(request.user.id)
        response.headers.setdefault("Cache-Control", "private, no-store")
    return response


@frontend.app_template_filter("music_reason")
def music_reason(value: object) -> tuple[str, str]:
    text = str(value or "").strip()
    labels = [
        (r"深夜|夜晚|late night", "Late night", "适合深夜"),
        (r"粤语|\byue\b|cantonese", "Cantonese", "粤语"),
        (r"学习|专注|focus|study", "Focus", "适合学习"),
        (r"平静|calm", "Calm", "平静"),
        (r"怀旧|nostalgi", "Nostalgia", "怀旧"),
        (r"器乐|instrumental", "Instrumental", "器乐"),
        (r"放松|relax", "Unwind", "放松"),
        (r"通勤|commute", "Commuting", "适合通勤"),
        (r"运动|workout", "Workout", "适合运动"),
        (r"同一艺人|same artist", "Same artist", "同一艺人"),
        (r"同一专辑|same album", "Same album", "同一专辑"),
        (r"\bnear match\b", "Close match", "近似匹配"),
    ]
    matches = [(en, zh) for pattern, en, zh in labels if re.search(pattern, text, re.I)][:2]
    if matches:
        return (" · ".join(x[0] for x in matches), " · ".join(x[1] for x in matches))
    if re.search(r"[:：_{}\[\]]", text) or not text:
        return "", ""
    return text, text


def revision(key: str, tracks: list[Track]) -> str:
    values = [str(request.user.id), key, *(str(t.id) for t in tracks)]
    return hashlib.sha256("\n".join(values).encode()).hexdigest()


def web_smart_cards() -> list[dict]:
    cards = build_home_smart_cards(request.user)
    for card in cards:
        card["revision"] = revision(card["key"], [item["track"] for item in card["tracks"]])
    return cards


def track_response(key: str, tracks: list[Track]) -> Response:
    if not tracks or not all(tracks):
        abort(404)
    return _no_store(jsonify(
        key=key, revision=revision(key, tracks),
        tracks=[_player_track_payload(t) for t in tracks],
    ))


@frontend.get("/player/smart-cards/<key>")
@login_only
def player_smart_card(key: str) -> Response:
    if key not in {item["key"] for item in HOME_SMART_CARD_DEFINITIONS}:
        abort(404)
    for card in web_smart_cards():
        if card["key"] == key:
            return track_response(key, [item["track"] for item in card["tracks"]])
    abort(404)


@frontend.get("/player/playlists/<uuid:uid>")
@login_only
def player_playlist(uid: uuid.UUID) -> Response:
    from ..db import Playlist

    playlist = ordinary_playlists().where(Playlist.id == uid).first()
    if not playlist or not readable(playlist):
        abort(404)
    return track_response(str(uid), ordered_tracks(playlist_ids(playlist)))


@frontend.get("/player/moods/<key>")
@login_only
def player_mood(key: str) -> Response:
    if key not in SCENE_PLAYLISTS:
        abort(404)
    card = _build_mood_playlist_cards(
        request.user, getRecommendationDay(), _configured_playlist_limit(), only=key,
    )[0]
    return track_response(key, card["full_tracks"])


@frontend.get("/player/albums/<uuid:uid>")
@login_only
def player_album(uid: uuid.UUID) -> Response:
    tracks = (Track.select(Track, Artist, Album)
              .join(Artist, on=(Track.artist == Artist.id)).switch(Track)
              .join(Album, on=(Track.album == Album.id))
              .where(Track.album == uid).order_by(Track.disc, Track.number, Track.id))
    return track_response(str(uid), list(tracks))


def search_response(items: list[dict], fallback: bool) -> Response:
    tracks = []
    for item in items:
        track = _player_track_payload(item["track"])
        track["reason"] = music_reason(" · ".join(item.get("reasons") or []))
        tracks.append(track)
    return _no_store(jsonify(tracks=tracks, fallback=fallback))


@frontend.get("/player/semantic-search")
@login_only
def player_semantic_search() -> Response:
    query = request.args.get("q", "").strip()
    if not query or len(query) > 256:
        abort(400)
    result = search_tracks_by_natural_language(
        query, limit=min(30, _player_query_limit()), user=request.user
    )
    return search_response(result["items"], result["fallback"])


@frontend.get("/player/similar-tracks/<uuid:eid>")
@login_only
def player_similar(eid: uuid.UUID) -> Response:
    return search_response(get_similar_tracks(
        eid, limit=min(30, _player_query_limit()), user=request.user,
    ), False)


@frontend.get("/emo/active-playback-summary")
@login_only
def active_playback_summary() -> Response:
    name = request.user.name
    rows = {}
    for device in getConnectedDevices(user_name=name):
        if device["userName"] != name or "player" not in device["roles"]:
            continue
        pair = device["clientId"], device["deviceSessionId"]
        volume = state.get_device_volume_state(name, *pair)
        rows[pair] = {
            "clientId": pair[0], "deviceSessionId": pair[1],
            "name": device.get("alias") or device.get("deviceName") or pair[0],
            "volume": volume["volume"] if volume else None,
            "bindings": [], "state": "idle",
        }

    context, feedback = EmoPlaybackContext, EmoDevicePlaybackState
    # Read only the current feedback and binding. Never materialize queue_json here.
    query = (context.select(
        context.playback_context_id, context.authority_client_id, context.authority_device_session_id,
        context.epoch, context.track_id, context.queue_revision, context.control_version,
    ).where(context.user_name == name, context.lifecycle == "active"))
    groups = {g.playback_context_id: g for g in EmoBroadcast.select(
        EmoBroadcast.broadcast_id, EmoBroadcast.playback_context_id, EmoBroadcast.lifecycle_state,
        EmoBroadcast.authority_client_id, EmoBroadcast.authority_device_session_id,
    ).where(EmoBroadcast.user_name == name, EmoBroadcast.terminal_at_ms.is_null())}
    members = {(m.client_id, m.device_session_id): m.broadcast_id
               for m in EmoBroadcastParticipant.select(
                   EmoBroadcastParticipant.client_id, EmoBroadcastParticipant.device_session_id,
                   EmoBroadcastParticipant.broadcast_id,
               ).where(
                   EmoBroadcastParticipant.user_name == name,
                   EmoBroadcastParticipant.broadcast_id.in_([g.broadcast_id for g in groups.values()]))}
    for binding in query:
        pair = binding.authority_client_id, binding.authority_device_session_id
        if pair in rows:
            rows[pair]["bindings"].append(binding)
    by_context = {(s.playback_context_id, s.owner_client_id, s.device_session_id): s
                  for s in feedback.select().where(feedback.user_name == name,
                      feedback.playback_context_id.in_([b.playback_context_id for b in query]))}
    for pair, row in rows.items():
        bindings = row.pop("bindings")
        row["ambiguous"] = len(bindings) > 1
        if pair in members:
            row.update(broadcastId=members[pair], state="member")
            continue
        if len(bindings) != 1:
            continue
        binding = bindings[0]
        cid = binding.playback_context_id
        row.update(playbackContextId=cid, epoch=binding.epoch, queueRevision=binding.queue_revision,
                   controlVersion=binding.control_version)
        if cid in groups:
            group = groups[cid]
            row.update(broadcastId=group.broadcast_id, groupState=group.lifecycle_state)
            if group.lifecycle_state == "waitingForSource":
                row["state"] = "waiting"
                continue
        report = by_context.get((cid, *pair))
        if (report and report.context_epoch == binding.epoch and report.is_authority
                and report.applied_control_version == binding.control_version
                and report.track_id == binding.track_id and report.track_id):
            row.update(state=report.state, trackId=report.track_id, positionMs=report.position_ms)
    current = [row for row in rows.values() if row.get("trackId")]
    for row, track in zip(current, ordered_tracks([r["trackId"] for r in current])):
        if track:
            row.update(title=track.title, artist=track.artist.get_artist_name(),
                       coverUrl=url_for("frontend.player_cover", eid=track.id, size=96))
    # A recovering group may have no online players at all. Keep it separate
    # from the list of live devices and never supply the pre-restart position.
    return _no_store(jsonify(devices=list(rows.values()), groups=[{
        "broadcastId": group.broadcast_id, "playbackContextId": group.playback_context_id,
        "clientId": group.authority_client_id, "deviceSessionId": group.authority_device_session_id,
        "lifecycleState": group.lifecycle_state,
    } for group in groups.values()]))
