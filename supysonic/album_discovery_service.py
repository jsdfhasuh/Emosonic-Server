"""Preview, confirm and reconcile discovery through the same release records."""

import json
import logging
from dataclasses import dataclass, replace
from functools import lru_cache
from datetime import date, datetime, timezone
from typing import Callable, Dict, Optional, Sequence, Tuple, Union
from uuid import UUID

from peewee import DatabaseError, JOIN, SqliteDatabase

from .album_discovery_storage import LibrarySnapshot, snapshot, storage_block
from .album_discovery import (
    AlbumDiscoveryAvailability,
    get_album_discovery_availability,
    reserve_discovered_album,
)
from .album_discovery_candidates import (
    AlbumDiscoveryCandidate,
    AlbumDiscoveryCandidates,
    album_discovery_candidate_allowed,
    discover_album_candidates,
)
from .album_discovery_catalog import AppleMusicCatalog, CatalogAlbum, CatalogError
from .album_discovery_delivery import AlbumReconciliation, reconcile_album
from .album_discovery_oracle import OracleAlbumClient, OracleAlbumState
from .album_discovery_public_catalog import PublicAppleMusicCatalog
from .album_discovery_quota import (
    RESERVED,
    SHANGHAI,
    AlbumDownloadOrder,
    AlbumReservationResult,
    associate_album_download,
    get_album_download_order,
    get_album_download_quota,
    locked_album_order,
    mark_album_download_submitted,
    record_album_discovery_reuse,
    release_album_download_reservation,
    update_album_download_task,
)
from .album_discovery_settings import (
    AlbumDiscoveryConfig,
    AlbumDiscoveryRuntimeSettings,
    AlbumDiscoverySettingsError,
    load_album_discovery_apple_token,
    load_album_discovery_oracle_tokens,
    load_album_discovery_runtime,
    load_album_discovery_settings,
)
from .album_discovery_storefront import DEFAULT_STOREFRONT, album_url_identity
from .db import (
    AlbumDiscoveryOrder,
    AlbumDiscoveryPlacement,
    AlbumDiscoveryPreview,
    AlbumDiscoveryRelease,
    AlbumDiscoverySelection,
    BilibiliDiscoveryCandidate,
    User,
    connection_scope,
    db,
    now as database_now,
)
from .openai_recommendations import OpenAIRecommendationError, recommendation_lease
from .regional_catalog import lookup_release
from .regional_discovery import discover_regional_candidates


logger = logging.getLogger(__name__)
_STABLE_PREVIEW = {None, "no_candidates", "no_selection"}
_REUSABLE_REMOTE = {"associated", "submitted"}


class AlbumDiscoveryError(ValueError):
    """Discovery cannot complete the requested action."""


@dataclass(frozen=True)
class AlbumDiscoveryAssessment:
    candidate: AlbumDiscoveryCandidate
    action: str
    reconciliation: AlbumReconciliation
    remote: Optional[OracleAlbumState]


@dataclass(frozen=True)
class _ReleaseAssessment:
    action: str
    reconciliation: AlbumReconciliation
    remote: Optional[OracleAlbumState]


@dataclass(frozen=True)
class AlbumDiscoveryPreviewView:
    preview_id: Optional[UUID]
    day: date
    discovery: Optional[AlbumDiscoveryCandidates]
    assessments: Tuple[AlbumDiscoveryAssessment, ...]
    availability: AlbumDiscoveryAvailability


@dataclass(frozen=True)
class AlbumDiscoveryConfirmation:
    album_id: str
    status: str
    order_id: Optional[UUID] = None
    detail: str = ""


@dataclass(frozen=True)
class AlbumDiscoveryTrackedRelease:
    album: CatalogAlbum
    order: Optional[AlbumDownloadOrder]
    status: str
    detail: str
    reconciliation: Optional[AlbumReconciliation]


def _json(payload: object) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _current_time(now: Optional[datetime]) -> datetime:
    if now is None:
        return datetime.now(timezone.utc).astimezone(SHANGHAI)
    if now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    return now.astimezone(SHANGHAI)


def _release_album(release: AlbumDiscoveryRelease) -> CatalogAlbum:
    album = CatalogAlbum.from_payload({
        **json.loads(release.expected_tracks),
        "album_id": release.album_id,
        "title": release.title,
        "artist": release.artist,
        "url": release.album_url,
    })
    if album.storefront != release.storefront:
        raise ValueError("Stored release URL does not match its storefront")
    return album


def _catalog_for_config(
    config: AlbumDiscoveryConfig,
) -> Union[AppleMusicCatalog, PublicAppleMusicCatalog]:
    token = load_album_discovery_apple_token(config)
    return AppleMusicCatalog(token) if token else PublicAppleMusicCatalog()


class AlbumDiscoveryService:
    def __init__(
        self,
        config: AlbumDiscoveryConfig,
        runtime: AlbumDiscoveryRuntimeSettings,
        *,
        catalog: Optional[Union[AppleMusicCatalog, PublicAppleMusicCatalog]],
        oracle: Optional[OracleAlbumClient],
    ) -> None:
        self.config = config
        self.runtime = runtime
        self.catalog = catalog
        self.oracle = oracle

    @classmethod
    def from_config(
        cls, config: AlbumDiscoveryConfig, *, with_catalog: bool = True
    ) -> "AlbumDiscoveryService":
        runtime = load_album_discovery_runtime(config)
        catalog = _catalog_for_config(config) if with_catalog else None
        oracle = None
        if runtime.oracle_url:
            try:
                access, delivery = load_album_discovery_oracle_tokens(config)
                if access and delivery:
                    oracle = OracleAlbumClient(runtime.oracle_url, access, delivery)
            except (ValueError, AlbumDiscoverySettingsError) as exc:
                logger.warning("Album discovery Oracle configuration unavailable: %s", type(exc).__name__)
        return cls(config, runtime, catalog=catalog, oracle=oracle)

    @property
    def library_key(self) -> str:
        return self.runtime.library_key

    def _check_user(self, user: User) -> None:
        if user.name != self.runtime.target_user:
            raise AlbumDiscoveryError("This account is not configured for album discovery.")

    def _get_release(
        self, album_id: str, storefront: str = DEFAULT_STOREFRONT,
    ) -> Optional[AlbumDiscoveryRelease]:
        return AlbumDiscoveryRelease.get_or_none(
            AlbumDiscoveryRelease.library_key == self.library_key,
            AlbumDiscoveryRelease.storefront == storefront,
            AlbumDiscoveryRelease.album_id == album_id,
        )

    def _dispatch_key(self, storefront: str, album_id: str) -> str:
        return f"album-discovery-order/{self.library_key}/{storefront}/{album_id}"

    def _dispatch_enabled(self, storefront: str, *, automatic: bool = False) -> bool:
        try:
            settings = load_album_discovery_settings(self.config)
        except AlbumDiscoverySettingsError:
            return False
        return (
            settings.storefront == storefront and settings.max_albums_per_day > 0
            and (not automatic or settings.auto_submit)
        )

    def _save_release(
        self, album: CatalogAlbum, inventory: AlbumReconciliation
    ) -> AlbumDiscoveryRelease:
        catalog_payload = album.to_payload()
        for field in ("album_id", "title", "artist", "url"):
            del catalog_payload[field]
        release, _ = AlbumDiscoveryRelease.get_or_create(
            library_key=self.library_key,
            storefront=album.storefront,
            album_id=album.album_id,
            defaults={
                "album_url": album.url, "title": album.title, "artist": album.artist,
                "expected_tracks": _json(catalog_payload),
                "reconciliation": _json(inventory.to_payload()),
            },
        )
        if json.loads(release.expected_tracks)["tracks"] != catalog_payload["tracks"]:
            raise AlbumDiscoveryError("The confirmed release track list has changed.")
        return release

    def _previous_tracks(self, release: Optional[AlbumDiscoveryRelease]) -> tuple:
        return tuple(json.loads(release.reconciliation).get("tracks", ())) if release else ()

    def _read_oracle(
        self, album: CatalogAlbum, order: Optional[AlbumDownloadOrder]
    ) -> Optional[OracleAlbumState]:
        identity = album_url_identity(album.url)
        if self.oracle is None or identity is None or identity[1] != album.album_id:
            return None
        if order is not None and (order.storefront, order.album_id) != identity:
            return None
        return self.oracle.inspect(
            album.album_id, album.url,
            task_id=order.oracle_task_id if order else None,
            order_id=str(order.id) if order and order.status != "associated" else None,
        )

    def _inventory(
        self,
        album: CatalogAlbum,
        representative: str,
        release: Optional[AlbumDiscoveryRelease],
        remote: Optional[OracleAlbumState],
        *,
        require_receipts: bool,
    ) -> AlbumReconciliation:
        return reconcile_album(
            album,
            representative,
            self.runtime.library_root,
            deliveries=remote.deliveries if remote else (),
            previous_tracks=self._previous_tracks(release),
            require_receipts=require_receipts,
        )

    def _assess_release(
        self, album: CatalogAlbum, song_id: str
    ) -> _ReleaseAssessment:
        with connection_scope():
            release = self._get_release(album.album_id, album.storefront)
        order = get_album_download_order(self.library_key, album.album_id, storefront=album.storefront)
        remote = self._read_oracle(album, order) if order else None
        inventory = self._inventory(
            album, song_id, release, remote,
            require_receipts=order is not None,
        )
        if not inventory.ready and order is None:
            remote = self._read_oracle(album, None)
            if remote and remote.deliveries:
                inventory = self._inventory(
                    album, song_id, release, remote,
                    require_receipts=False,
                )
        if inventory.ready:
            action = "reuse_local"
        elif order or (remote and remote.status in _REUSABLE_REMOTE):
            action = "reuse_oracle"
        elif remote and remote.status == "absent":
            action = "new_order"
        else:
            action = "wait_oracle"
        return _ReleaseAssessment(action, inventory, remote)

    def _assess(self, candidate: AlbumDiscoveryCandidate) -> AlbumDiscoveryAssessment:
        assessed = self._assess_release(candidate.album, candidate.representative_song_id)
        return AlbumDiscoveryAssessment(
            candidate, assessed.action, assessed.reconciliation, assessed.remote,
        )

    @staticmethod
    def _preview_candidates(row: AlbumDiscoveryPreview, *, nightly=False) -> AlbumDiscoveryCandidates:
        payload = json.loads(row.payload)
        discovery = AlbumDiscoveryCandidates.from_payload(payload["nightly"] if nightly else payload)
        if any(item.album.storefront != row.storefront for item in discovery.candidates):
            raise AlbumDiscoveryError("The preview contains a release from another storefront.")
        return discovery

    def _load_preview(
        self, user: User, current: datetime, *, generate: bool, storefront: str, nightly: bool = False,
    ) -> Tuple[Optional[AlbumDiscoveryPreview], Optional[AlbumDiscoveryCandidates]]:
        regional = storefront != DEFAULT_STOREFRONT
        evening = regional and current.hour >= self.runtime.auto_submit_hour

        def cached(row):
            if row is None:
                return None
            if nightly and regional:
                payload = json.loads(row.payload)
                if "nightly" in payload:
                    return self._preview_candidates(row, nightly=True)
                if "evening" not in payload:
                    # Pre-upgrade snapshots have no marker. Keep them stable unless
                    # their recorded listening cutoff proves they were daytime previews.
                    end = (payload.get("diagnostics") or {}).get("listening", {}).get("end")
                    if not end:
                        return self._preview_candidates(row)
                    if datetime.fromisoformat(end).astimezone(SHANGHAI).hour < self.runtime.auto_submit_hour:
                        return None
                elif not payload["evening"]:
                    return None
            return self._preview_candidates(row)

        selection_key = {
            "user": user,
            "library_key": self.library_key,
            "storefront": storefront,
            "day": current.date(),
        }
        with connection_scope():
            row = AlbumDiscoveryPreview.get_or_none(**selection_key)
        saved = cached(row)
        if saved is not None:
            return row, saved
        if not generate:
            return None, None
        key = f"album-discovery-preview/{user.id}/{self.library_key}/{storefront}/{current.date()}"
        try:
            with connection_scope(), recommendation_lease(key, ttl_seconds=3600) as acquired:
                if not acquired:
                    return None, AlbumDiscoveryCandidates(reason="preview_busy")
                row = AlbumDiscoveryPreview.get_or_none(**selection_key)
                saved = cached(row)
                if saved is not None:
                    return row, saved
                if load_album_discovery_settings(self.config).storefront != storefront:
                    raise AlbumDiscoveryError("The storefront changed. Run a new preview.")
                if storefront == DEFAULT_STOREFRONT:
                    if self.catalog is None:
                        self.catalog = _catalog_for_config(self.config)
                    discovery = discover_album_candidates(self.config, user, self.catalog, now=current)
                else:
                    discovery = discover_regional_candidates(self.config, user, storefront, now=current)
                if discovery.reason not in _STABLE_PREVIEW:
                    return None, discovery
                if any(item.album.storefront != storefront for item in discovery.candidates):
                    raise AlbumDiscoveryError("The preview contains a release from another storefront.")
                payload = discovery.to_payload()
                if row is not None:
                    # Preserve the original manual preview and its confirmation ID.
                    original = json.loads(row.payload)
                    original["nightly"] = payload
                    row.payload = _json(original)
                    row.save(only=[AlbumDiscoveryPreview.payload])
                    return row, discovery
                if regional:
                    payload["evening"] = evening
                row, created = AlbumDiscoveryPreview.get_or_create(
                    **selection_key, defaults={"payload": _json(payload)},
                )
                return row, discovery if created else self._preview_candidates(row)
        except OpenAIRecommendationError as exc:
            raise AlbumDiscoveryError(str(exc)) from exc

    def preview(
        self, user: User, *, generate: bool = False, now: Optional[datetime] = None
    ) -> AlbumDiscoveryPreviewView:
        self._check_user(user)
        current = _current_time(now)
        storefront = load_album_discovery_settings(self.config).storefront
        row, discovery = self._load_preview(user, current, generate=generate, storefront=storefront)
        assessments = tuple(self._assess(item) for item in discovery.candidates) if discovery else ()
        return AlbumDiscoveryPreviewView(
            row.id if row else None, current.date(), discovery, assessments,
            get_album_discovery_availability(self.config, self.library_key, now=current),
        )

    def _save_selection(
        self, user: User, candidate: AlbumDiscoveryCandidate, priority: int,
        inventory: AlbumReconciliation,
    ) -> None:
        release = self._save_release(candidate.album, inventory)
        locked_user = User.select(User.id).where(User.id == user.id)
        if not isinstance(db.obj, SqliteDatabase):
            locked_user = locked_user.for_update()
        if locked_user.first() is None:
            raise AlbumDiscoveryError("This account no longer exists.")
        evidence = _json([item.to_payload() for item in candidate.evidence])
        selection, created = AlbumDiscoverySelection.get_or_create(
            release=release,
            user=user,
            defaults={
                "representative_song_id": candidate.representative_song_id,
                "evidence": evidence,
                "priority": priority,
            },
        )
        if not created and selection.representative_song_id != candidate.representative_song_id:
            if AlbumDiscoveryPlacement.select().where(
                AlbumDiscoveryPlacement.selection == selection
            ).exists():
                raise AlbumDiscoveryError("This release already appeared in daily recommendations.")
            selection.representative_song_id = candidate.representative_song_id
            selection.representative_track = None
            selection.evidence = evidence
            selection.priority = priority
            selection.save(only=[
                AlbumDiscoverySelection.representative_song_id,
                AlbumDiscoverySelection.representative_track,
                AlbumDiscoverySelection.evidence,
                AlbumDiscoverySelection.priority,
            ])

    def _save_inventory(
        self, release: AlbumDiscoveryRelease, inventory: AlbumReconciliation
    ) -> bool:
        payload = inventory.to_payload()
        matched = {
            track["song_id"]: UUID(track["track_id"])
            for track in payload["tracks"]
            if inventory.ready and track.get("track_id")
        }
        checked = datetime.now()
        with connection_scope(), db.atomic():
            updated = AlbumDiscoveryRelease.update(
                reconciliation=_json(payload),
                checked_at=checked,
                ready_at=(release.ready_at or database_now()) if inventory.ready else None,
            ).where(
                AlbumDiscoveryRelease.id == release.id,
                AlbumDiscoveryRelease.reconciliation == release.reconciliation,
                AlbumDiscoveryRelease.checked_at == release.checked_at,
            ).execute()
            if not updated:
                return False
            for selection in AlbumDiscoverySelection.select().where(AlbumDiscoverySelection.release == release):
                local_track = matched.get(selection.representative_song_id)
                if selection.representative_track_id != local_track:
                    (AlbumDiscoverySelection.update(representative_track=local_track)
                     .where(AlbumDiscoverySelection.id == selection.id).execute())
        return True

    def _save_remote_state(
        self, release: AlbumDiscoveryRelease, remote: OracleAlbumState,
        order: Optional[AlbumDownloadOrder], *, posted: bool,
    ) -> None:
        if order and (remote.status == "absent" or (
            order.status == RESERVED and remote.status == "unknown" and not posted
        )):
            # An inconclusive GET must neither create nor clear an uncertain POST.
            return
        if order and remote.task_id:
            if order.status == RESERVED and remote.status == "submitted":
                mark_album_download_submitted(order, remote.task_id)
            elif order.status == RESERVED and remote.status == "associated":
                associate_album_download(order, remote.task_id)
            elif order.status != RESERVED and remote.task_id != order.oracle_task_id:
                update_album_download_task(order, remote.task_id)
        if order and order.status == RESERVED and remote.status == "rejected":
            release_album_download_reservation(order)
        with connection_scope():
            AlbumDiscoveryRelease.update(
                oracle_status=remote.status,
                oracle_day=order.quota_date if order else None,
                oracle_detail=remote.detail or remote.task_status or "",
            ).where(AlbumDiscoveryRelease.id == release.id).execute()

    def _live_album(self, album_id: str, storefront: str) -> Optional[CatalogAlbum]:
        try:
            if storefront == DEFAULT_STOREFRONT:
                if self.catalog is None:
                    self.catalog = _catalog_for_config(self.config)
                return self.catalog.get_release(album_id, refresh=True)
            return lookup_release(album_id, storefront)
        except CatalogError as exc:
            raise AlbumDiscoveryError("The Apple Music storefront is temporarily unavailable.") from exc

    def _recheck(self, user: User, candidate: AlbumDiscoveryCandidate) -> AlbumDiscoveryCandidate:
        album_id, storefront = candidate.album.album_id, candidate.album.storefront
        live = self._live_album(album_id, storefront)
        song_ids = {track.song_id for track in live.tracks} if live else set()
        if (live is None or live.album_id != album_id or album_url_identity(live.url) != (storefront, album_id)
                or candidate.representative_song_id not in song_ids):
            raise AlbumDiscoveryError("The selected representative is unavailable on this release.")
        verified = replace(
            candidate, album=live,
            evidence=tuple(item for item in candidate.evidence if item.song_id in song_ids),
        )
        with connection_scope():
            if not album_discovery_candidate_allowed(user, verified):
                raise AlbumDiscoveryError("The selected album no longer matches current feedback.")
        return verified

    def _confirm_one(
        self, user: User, candidate: AlbumDiscoveryCandidate,
        priority: int, *, automatic: bool, preview_day: date, now: Optional[datetime],
        measure: Optional[Callable[[], Optional[LibrarySnapshot]]] = None,
    ) -> AlbumDiscoveryConfirmation:
        verified = self._recheck(user, candidate)
        storefront = verified.album.storefront

        def persist(inventory: AlbumReconciliation) -> None:
            if _current_time(now).date() != preview_day:
                raise AlbumDiscoveryError("The Shanghai date changed. Run a new preview.")
            if load_album_discovery_settings(self.config).storefront != storefront:
                raise AlbumDiscoveryError("The storefront changed. Run a new preview.")
            self._save_selection(user, verified, priority, inventory)

        def reserve(persist_release: Callable[[], None]) -> AlbumReservationResult:
            check = None
            if load_album_discovery_settings(self.config).storage_policy.enabled:
                check = measure() if measure else snapshot(self.runtime.library_root)
            return reserve_discovered_album(
                self.config, self.library_key, verified.album.album_id, automatic=automatic,
                storefront=storefront, now=now, persist_selection=persist_release,
                album=verified.album, measured=check,
            )

        return self._confirm_release(
            verified.album, verified.representative_song_id, persist, reserve,
            now=now, automatic=automatic,
        )

    def _confirm_release(
        self, album: CatalogAlbum, song_id: str,
        persist: Callable[[AlbumReconciliation], None],
        reserve: Callable[[Callable[[], None]], AlbumReservationResult],
        *,
        now: Optional[datetime],
        can_submit: Optional[Callable[[], bool]] = None,
        dispatch_allowed: Optional[Callable[[], bool]] = None,
        automatic: bool = False,
    ) -> AlbumDiscoveryConfirmation:
        storefront, album_id = album.storefront, album.album_id
        key = self._dispatch_key(storefront, album_id)
        with connection_scope(), recommendation_lease(key) as acquired:
            if not acquired:
                return AlbumDiscoveryConfirmation(album_id, "pending")
            assessment = self._assess_release(album, song_id)

            def persist_assessment() -> None:
                persist(assessment.reconciliation)

            order = get_album_download_order(self.library_key, album_id, storefront=storefront)
            remote = assessment.remote
            posted = False
            if order and not self._get_release(album_id, storefront):
                # A normal selection cannot authorize replaying a legacy order.
                return AlbumDiscoveryConfirmation(album_id, "missing_release", order.id)
            if order or assessment.action in ("reuse_local", "reuse_oracle"):
                task_id = remote.task_id if remote and remote.status in _REUSABLE_REMOTE else None
                order = record_album_discovery_reuse(
                    self.library_key, album_id, persist_assessment, storefront=storefront,
                    oracle_task_id=task_id, now=now,
                )
            elif assessment.action == "new_order":
                if can_submit is not None and not can_submit():
                    return AlbumDiscoveryConfirmation(album_id, "submission_disabled")
                reservation = reserve(persist_assessment)
                order = reservation.order
                if order is None:
                    return AlbumDiscoveryConfirmation(album_id, reservation.status)
                if reservation.status == RESERVED and self.oracle is not None:
                    posted = True
                    if (
                        (dispatch_allowed is None or dispatch_allowed())
                        and self._dispatch_enabled(storefront, automatic=automatic)
                    ):
                        remote = self.oracle.submit(album_id, album.url, str(order.id))
                    else:
                        remote = self.oracle.close_if_unaccepted(album_id, album.url, str(order.id))
            else:
                return AlbumDiscoveryConfirmation(
                    album_id, "wait_oracle", detail=remote.detail if remote else "",
                )
            release = self._get_release(album_id, storefront)
            if remote is not None:
                self._save_remote_state(release, remote, order, posted=posted)
            inventory = self._inventory(
                album, song_id, release, remote, require_receipts=order is not None,
            )
            self._save_inventory(release, inventory)
            status = "ready" if inventory.ready else (remote.status if remote else "pending")
            if status == "absent":
                status = "pending"
            return AlbumDiscoveryConfirmation(album_id, status, order.id if order else None,
                                              remote.detail if remote else "")

    def confirm(
        self, user: User, preview_id: UUID, album_id: str, *,
        representative_song_id: Optional[str] = None, now: Optional[datetime] = None,
    ) -> AlbumDiscoveryConfirmation:
        self._check_user(user)
        current = _current_time(now)
        storefront = load_album_discovery_settings(self.config).storefront
        with connection_scope():
            row = AlbumDiscoveryPreview.get_or_none(
                AlbumDiscoveryPreview.id == preview_id,
                AlbumDiscoveryPreview.user == user,
                AlbumDiscoveryPreview.library_key == self.library_key,
                AlbumDiscoveryPreview.storefront == storefront,
                AlbumDiscoveryPreview.day == current.date(),
            )
        if row is None:
            raise AlbumDiscoveryError("Run a new preview for this account, storefront and date.")
        discovery = self._preview_candidates(row)
        for priority, candidate in enumerate(discovery.candidates):
            if candidate.album.album_id == album_id:
                chosen = representative_song_id or candidate.representative_song_id
                if chosen != candidate.representative_song_id:
                    if not any(item.selected and item.song_id == chosen for item in candidate.evidence):
                        raise AlbumDiscoveryError("The alternate representative is not in this preview.")
                    candidate = replace(candidate, representative_song_id=chosen)
                return self._confirm_one(
                    user, candidate, priority, automatic=False, preview_day=current.date(), now=now,
                )
        raise AlbumDiscoveryError("The selected release is not in this preview.")

    def restore_order_release(self, user: User, order_id: UUID) -> None:
        """Rebuild only the missing manifest. Never submit or replace an order."""
        self._check_user(user)
        storefront = self._reconciliation_storefront()
        with connection_scope():
            row = AlbumDiscoveryOrder.get_or_none(
                AlbumDiscoveryOrder.id == order_id, AlbumDiscoveryOrder.library_key == self.library_key,
                AlbumDiscoveryOrder.storefront == storefront,
            )
            if not row or self._get_release(row.album_id, storefront):
                raise AlbumDiscoveryError("No matching incomplete order in this library and storefront.")
        album_id = row.album_id
        with connection_scope(), recommendation_lease(self._dispatch_key(storefront, album_id)) as acquired:
            order = get_album_download_order(self.library_key, album_id, storefront=storefront)
            if not acquired or not order or order.id != order_id:
                raise AlbumDiscoveryError("The order is busy or changed. Refresh and try again.")
            live = self._live_album(album_id, storefront)
            if not live or album_url_identity(live.url) != (storefront, album_id) or live.album_id != album_id:
                raise AlbumDiscoveryError("Could not verify the original release. The order is unchanged.")
            try:
                album = CatalogAlbum.from_payload(live.to_payload())
            except ValueError as exc:
                raise AlbumDiscoveryError("Could not verify the original release. The order is unchanged.") from exc
            remote = self._read_oracle(album, order)
            if order.status == RESERVED:
                verified = remote and not order.oracle_task_id and (
                    remote.status in ("absent", "rejected")
                    or (remote.status in _REUSABLE_REMOTE and remote.task_id)
                )
            else:
                verified = (remote and order.status in _REUSABLE_REMOTE and remote.status == order.status
                            and order.oracle_task_id and remote.task_id == order.oracle_task_id)
            if not verified:
                raise AlbumDiscoveryError("Could not verify the original download. Check the downloader and retry.")
            inventory = self._inventory(album, album.tracks[0].song_id, None, remote, require_receipts=True)
            with locked_album_order(order) as unchanged:
                if (not unchanged or self._reconciliation_storefront() != storefront
                        or self._get_release(album_id, storefront)):
                    raise AlbumDiscoveryError("The order is busy or changed. Refresh and try again.")
                release = self._save_release(album, inventory)
                # A historical reservation has no evidence authorizing a replay.
                # Let the normal receipt path settle the original ID on its next pass.
                if order.status == RESERVED:
                    release.oracle_status = "unknown"
                    release.save(only=[AlbumDiscoveryRelease.oracle_status])

    def tracked_releases(self, user: User) -> Tuple[AlbumDiscoveryTrackedRelease, ...]:
        self._check_user(user)
        storefront = load_album_discovery_settings(self.config).storefront
        with connection_scope():
            releases = list(
                AlbumDiscoveryRelease.select().join(AlbumDiscoverySelection).where(
                    AlbumDiscoverySelection.user == user,
                    AlbumDiscoveryRelease.library_key == self.library_key,
                    AlbumDiscoveryRelease.storefront == storefront,
                ).order_by(AlbumDiscoverySelection.created_at.desc()).limit(30)
            )
        return tuple(
            AlbumDiscoveryTrackedRelease(
                _release_album(release),
                get_album_download_order(self.library_key, release.album_id, storefront=storefront),
                "ready" if release.ready_at else release.oracle_status or "pending",
                release.oracle_detail,
                AlbumReconciliation.from_payload(json.loads(release.reconciliation))
                if release.reconciliation != "{}" else None,
            )
            for release in releases
        )

    def run_nightly(self, *, now: Optional[datetime] = None) -> dict:
        current = _current_time(now)
        if current.hour < self.runtime.auto_submit_hour:
            return {"status": "waiting"}
        settings = load_album_discovery_settings(self.config)
        if not settings.auto_submit:
            return {"status": "paused"}
        with connection_scope():
            user = User.get_or_none(User.name == self.runtime.target_user)
        if user is None:
            return {"status": "target_user_missing"}
        storefront = settings.storefront
        _, discovery = self._load_preview(user, current, generate=True, storefront=storefront, nightly=True)
        if not discovery or not discovery.candidates:
            return {"status": discovery.reason if discovery else "no_candidates"}

        @lru_cache(maxsize=1)
        def measure():
            quota = get_album_download_quota(self.library_key, settings.max_albums_per_day, now=now)
            return snapshot(self.runtime.library_root) if quota.remaining else None

        counts: Dict[str, int] = {}
        for priority, candidate in enumerate(discovery.candidates):
            policy = load_album_discovery_settings(self.config)
            if (_current_time(now).date() != current.date() or policy.storefront != storefront
                    or not policy.auto_submit):
                break
            with connection_scope():
                selected_release = (AlbumDiscoveryRelease.select().join(AlbumDiscoverySelection)
                    .where(
                        AlbumDiscoverySelection.user == user,
                        AlbumDiscoveryRelease.library_key == self.library_key,
                        AlbumDiscoveryRelease.storefront == storefront,
                        AlbumDiscoveryRelease.album_id == candidate.album.album_id,
                    ).first())
            if selected_release is not None:
                order = get_album_download_order(
                    self.library_key, candidate.album.album_id, storefront=storefront,
                )
                if (
                    order is not None or selected_release.ready_at is not None
                    or selected_release.oracle_day == current.date()
                ):
                    continue
            try:
                outcome = self._confirm_one(
                    user, candidate, priority, automatic=True, preview_day=current.date(), now=now, measure=measure,
                )
            except AlbumDiscoveryError as exc:
                logger.info("Album discovery skipped album %s: %s", candidate.album.album_id, exc)
                continue
            counts[outcome.status] = counts.get(outcome.status, 0) + 1
            # Later candidates may already be local or in flight and need no new slot.
            if outcome.status == "submission_disabled":
                break
        return {"status": "complete", **counts}

    def _reconciliation_storefront(self) -> Optional[str]:
        try:
            current = load_album_discovery_runtime(self.config)
            if (current.library_key != self.library_key or current.target_user != self.runtime.target_user
                    or current.library_root != self.runtime.library_root):
                return None
            return load_album_discovery_settings(self.config, existing_only=True).storefront
        except AlbumDiscoverySettingsError:
            return None

    def reconcile_orders(self, *, now: Optional[datetime] = None) -> dict:
        storefront = self._reconciliation_storefront()
        if storefront is None:
            return {"checked": 0, "ready": 0}
        with connection_scope():
            if not User.select().where(User.name == self.runtime.target_user).exists():
                return {"checked": 0, "ready": 0}
            release_model = AlbumDiscoveryRelease
            order_model = AlbumDiscoveryOrder
            same_release = (
                (order_model.library_key == release_model.library_key)
                & (order_model.storefront == release_model.storefront)
                & (order_model.album_id == release_model.album_id)
            )
            selections = AlbumDiscoverySelection.select(AlbumDiscoverySelection.release)
            bilibili = BilibiliDiscoveryCandidate.select(BilibiliDiscoveryCandidate.release).where(
                BilibiliDiscoveryCandidate.release.is_null(False),
                BilibiliDiscoveryCandidate.apple_song_id.is_null(False),
                BilibiliDiscoveryCandidate.status.in_(("waiting_album", "ready")),
            )
            releases = list(
                release_model.select()
                .join(order_model, JOIN.LEFT_OUTER, on=same_release)
                .where(
                    release_model.library_key == self.library_key,
                    release_model.storefront == storefront,
                    release_model.ready_at.is_null(True) | (order_model.status == RESERVED),
                    order_model.id.is_null(False) | release_model.id.in_(selections)
                    | release_model.id.in_(bilibili),
                )
                .order_by(
                    AlbumDiscoveryRelease.checked_at.is_null(True).desc(),
                    AlbumDiscoveryRelease.checked_at.asc(), AlbumDiscoveryRelease.created_at.asc(),
                    AlbumDiscoveryRelease.id.asc(),
                )
                .limit(30)
            )

        @lru_cache(maxsize=1)
        def measure() -> Optional[LibrarySnapshot]:
            return snapshot(self.runtime.library_root)

        checked = ready = 0
        newly_ready = []
        for release in releases:
            key = self._dispatch_key(release.storefront, release.album_id)
            with connection_scope(), recommendation_lease(key) as acquired:
                if not acquired:
                    continue
                current = AlbumDiscoveryRelease.get_or_none(AlbumDiscoveryRelease.id == release.id)
                result = self._reconcile_release(current, now, measure) if current else None
            if result is not None:
                checked += 1
                ready += int(result)
                if result and not release.ready_at and release.storefront != "cn":
                    newly_ready.append(release.id)
        if newly_ready:
            from .album_discovery_credits import normalize_ready_artists

            try:
                normalize_ready_artists(self.config, newly_ready)
            except (KeyError, TypeError, ValueError, DatabaseError) as exc:
                logger.warning("Artist localization skipped: %s", type(exc).__name__)
        return {"checked": checked, "ready": ready}

    def _replay_allowed(
        self, order: AlbumDownloadOrder, album: CatalogAlbum, *,
        automatic: bool, linked: Sequence[BilibiliDiscoveryCandidate],
        now: Optional[datetime], measure: Callable[[], Optional[LibrarySnapshot]],
    ) -> Optional[bool]:
        """True permits the original ID, False fences it, None keeps it pending."""
        from .bilibili_discovery.orders import bilibili_recovery_allowed

        try:
            settings = load_album_discovery_settings(self.config)
            if settings.storefront != order.storefront:
                return None
            if not settings.max_albums_per_day or (automatic and not settings.auto_submit):
                return False
            if automatic and order.quota_date != _current_time(now).date():
                return False

            # Only the directory walk is shared. Never hold the quota lock over
            # a walk or a catalog lookup, and do not authorize from their inputs.
            measured = measure() if settings.storage_policy.enabled else None
            eligible = automatic or bilibili_recovery_allowed(self, album, linked, now=now)
            with locked_album_order(order) as unchanged:
                settings = load_album_discovery_settings(self.config)
                if not unchanged or settings.storefront != order.storefront:
                    return None
                current = _current_time(now)
                if not settings.max_albums_per_day or (automatic and not settings.auto_submit):
                    return False
                if automatic and order.quota_date != current.date():
                    return False
                if eligible is not True:
                    return eligible
                quota = get_album_download_quota(self.library_key, settings.max_albums_per_day, now=current)
                if order.quota_date == quota.quota_date:
                    # Count this slot once, retaining every other outstanding commitment.
                    quota = replace(quota, reserved=quota.reserved - 1)
                reason = storage_block(settings.storage_policy, measured, album, quota, replay_id=order.id)
                if reason or not quota.remaining:
                    logger.info("Discovery replay deferred: %s", reason or "limit_reached")
                    return None
                return True
        except AlbumDiscoverySettingsError as exc:
            logger.warning("Discovery replay deferred: %s", exc)
            return None

    def _reconcile_release(
        self, release: AlbumDiscoveryRelease, now: Optional[datetime],
        measure: Callable[[], Optional[LibrarySnapshot]],
    ) -> Optional[bool]:
        if release.storefront != self._reconciliation_storefront():
            return None
        try:
            album = _release_album(release)
        except (KeyError, TypeError, ValueError):
            logger.warning("Skipping invalid stored release %s/%s", release.storefront, release.album_id)
            AlbumDiscoveryRelease.update(checked_at=datetime.now()).where(
                AlbumDiscoveryRelease.id == release.id,
            ).execute()
            return None
        storefront, album_id = release.storefront, album.album_id
        selection = (AlbumDiscoverySelection.select().where(AlbumDiscoverySelection.release == release)
                     .order_by(AlbumDiscoverySelection.created_at).first())
        linked = [] if selection or storefront != DEFAULT_STOREFRONT else list(
            BilibiliDiscoveryCandidate.select().where(
                BilibiliDiscoveryCandidate.release == release,
                BilibiliDiscoveryCandidate.apple_song_id.in_([track.song_id for track in album.tracks]),
            ).order_by(BilibiliDiscoveryCandidate.created_at, BilibiliDiscoveryCandidate.id)
        )
        order = get_album_download_order(self.library_key, album_id, storefront=storefront)
        if not (selection or linked or order) or (release.ready_at and (not order or order.status != RESERVED)):
            return None

        remote = self._read_oracle(album, order) if order else None
        posted = False
        if storefront != self._reconciliation_storefront():
            return None
        if order and order.status == RESERVED and remote and remote.status == "absent":
            recovery_allowed = release.oracle_status != "unknown" and self._replay_allowed(
                order, album, automatic=bool(selection), linked=linked, now=now, measure=measure,
            )
            if storefront != self._reconciliation_storefront():
                return None
            if recovery_allowed is None:
                # We inspected this ID. Rotate deferred work behind older checks
                # without claiming an inventory result or releasing its slot.
                AlbumDiscoveryRelease.update(checked_at=datetime.now()).where(
                    AlbumDiscoveryRelease.id == release.id,
                    AlbumDiscoveryRelease.checked_at == release.checked_at,
                ).execute()
                return None
            posted = True
            if recovery_allowed:
                remote = self.oracle.submit(album_id, album.url, str(order.id))
            else:
                remote = self.oracle.close_if_unaccepted(album_id, album.url, str(order.id))
        if storefront != self._reconciliation_storefront():
            return None
        if remote:
            self._save_remote_state(release, remote, order, posted=posted)
        representative = (
            selection.representative_song_id if selection else
            linked[0].apple_song_id if linked else album.tracks[0].song_id
        )
        inventory = self._inventory(album, representative, release, remote, require_receipts=order is not None)
        if storefront != self._reconciliation_storefront():
            return None
        return self._save_inventory(release, inventory) and inventory.ready
