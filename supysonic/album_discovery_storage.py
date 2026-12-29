"""Admission control for new album orders. No media or database writes."""
import json
import logging
import os
import shutil
import stat
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Optional, Tuple

from peewee import JOIN

from .album_discovery_quota import ASSOCIATED, RESERVED, SUBMITTED
from .db import AlbumDiscoveryOrder as Order, AlbumDiscoveryRelease as Release, now

logger = logging.getLogger(__name__)
GIB = 1024 ** 3
MIB = 1024 ** 2


@dataclass(frozen=True)
class LibrarySnapshot:
    root: Path
    started: datetime
    size: int
    device: int


def _directory_bytes(root):
    total = 0
    with os.scandir(root) as entries:
        for entry in entries:
            info = entry.stat(follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode):
                total += _directory_bytes(entry.path)
            elif stat.S_ISREG(info.st_mode):
                total += info.st_size
    return total


def snapshot(root: Path) -> Optional[LibrarySnapshot]:
    # Walk once per nightly pass, never under the library's SQL quota lock.
    try:
        started = now()
        device = root.stat().st_dev
        return LibrarySnapshot(root, started, _directory_bytes(root), device)
    except OSError as exc:
        logger.warning("Discovery library measurement failed: %s", type(exc).__name__)
        return None


def _duration(tracks):
    durations = [track["duration_ms"] for track in tracks]
    if not durations or any(type(n) is not int or n <= 0 for n in durations):
        raise ValueError("Unknown release duration")
    return sum(durations)


def _actual(payload):
    sizes = [track.get("size") for track in json.loads(payload).get("tracks", [])]
    return sum(size for size in sizes if type(size) is int and size > 0)


def _rate(library):
    # Bytes per millisecond: use recent verified audio, never less than 1.2 Mbps.
    history = (Release.select(Release.expected_tracks, Release.reconciliation)
               .where(Release.library_key == library, Release.ready_at.is_null(False))
               .order_by(Release.ready_at.desc(), Release.id).limit(50))
    size = duration = 0
    for expected, inventory in history.tuples():
        tracks = json.loads(expected)["tracks"]
        actual = _actual(inventory)
        if actual:
            duration += _duration(tracks)
            size += actual
    return max(150, (size + duration - 1) // duration) if duration else 150


def _estimate(tracks, rate):
    # 10% margin plus artwork, lyrics and metadata.
    return (_duration(tracks) * rate * 11 + 9) // 10 + 5 * MIB + len(tracks) * MIB


def _library_orders(library_key: str):
    # Pre-20261127 databases can have orders but no release manifests.
    return (Order.select().join(Release, JOIN.LEFT_OUTER, on=(
        (Order.library_key == Release.library_key) & (Order.storefront == Release.storefront)
        & (Order.album_id == Release.album_id)))
        .where(Order.library_key == library_key, Order.status.in_((RESERVED, SUBMITTED, ASSOCIATED))))


def orders_missing_release(library_key: str) -> Tuple[Order, ...]:
    """Report all storefronts sharing this library, even before protection is enabled."""
    return tuple(_library_orders(library_key).where(Release.id.is_null(True))
                 .order_by(Order.storefront, Order.quota_date, Order.id))


def _commitments(quota, measured, rate, replay_id):
    rows = (_library_orders(quota.library_key)
            .select(Order.status, Order.quota_date, Release.ready_at, Release.expected_tracks,
                    Release.reconciliation, Order.storefront, Order.album_id, Order.id)
            .where((Order.quota_date == quota.quota_date) | Release.ready_at.is_null(True)
                   | (Release.ready_at >= measured.started)))
    if replay_id is not None:
        rows = rows.where(Order.id != replay_id)
    daily = pending = 0
    for status, day, ready, expected, inventory, storefront, album_id, order_id in rows.tuples():
        if expected is None:
            logger.warning(
                "Missing discovery release: library=%r storefront=%s album=%s order=%s status=%s. "
                "Verify the original order at /recommendations/discovery.",
                quota.library_key, storefront, album_id, order_id, status,
            )
            raise ValueError("Missing discovery release")
        estimate = _estimate(json.loads(expected)["tracks"], rate)
        amount = max(estimate, _actual(inventory))
        if day == quota.quota_date and status != ASSOCIATED:
            daily += amount
        if not ready or ready >= measured.started:
            pending += amount
    return daily, pending


def storage_block(policy, measured, album, quota, *, replay_id=None) -> Optional[str]:
    if not policy.enabled:
        return None
    if measured is None or album is None:
        return "storage_unavailable"
    try:
        if measured.root.stat().st_dev != measured.device:
            return "storage_unavailable"
        free = shutil.disk_usage(measured.root).free
        rate = _rate(quota.library_key)
        size = _estimate(album.to_payload()["tracks"], rate)
        if size > policy.maxAlbumSizeGB * GIB:
            return "album_size_limit"
        daily, pending = _commitments(quota, measured, rate, replay_id)
        if daily + size > policy.maxDownloadGBPerDay * GIB:
            return "daily_size_limit"
        if measured.size + pending + size > policy.maxLibrarySizeGB * GIB:
            return "library_size_limit"
        available = free - pending
        if available - size < policy.minFreeSpaceGB * GIB:
            return "free_space_limit"
        if policy.adaptiveQuota:
            cap = next((count for threshold, count in ((100, 3), (150, 7), (200, 10))
                        if available < threshold * GIB), 13)
            if quota.reserved + quota.submitted >= cap:
                return "adaptive_limit"
    except (OSError, KeyError, TypeError, ValueError, AttributeError) as exc:
        logger.warning("Discovery storage check unavailable: %s", type(exc).__name__)
        return "storage_unavailable"
    return None
