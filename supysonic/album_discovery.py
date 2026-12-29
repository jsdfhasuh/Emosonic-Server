from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Optional, Tuple

from .album_discovery_catalog import CatalogAlbum
from .album_discovery_storage import LibrarySnapshot, storage_block
from .album_discovery_quota import (
    AlbumDownloadQuota,
    AlbumReservationResult,
    get_album_download_quota,
    reserve_album_download,
)
from .album_discovery_settings import (
    AlbumDiscoveryConfig,
    AlbumDiscoverySettingsError,
    load_album_discovery_settings,
)
from .album_discovery_storefront import DEFAULT_STOREFRONT, validate_storefront


@dataclass(frozen=True)
class AlbumDiscoveryAvailability:
    quota: AlbumDownloadQuota
    auto_submit: bool
    settings_error: Optional[str] = None


def get_album_discovery_availability(
    config: AlbumDiscoveryConfig, library_key: str, *, now: Optional[datetime] = None
) -> AlbumDiscoveryAvailability:
    """Read the quota for a preview without reserving a slot."""
    try:
        settings = load_album_discovery_settings(config)
    except AlbumDiscoverySettingsError as exc:
        return AlbumDiscoveryAvailability(
            get_album_download_quota(library_key, 0, now=now), False, str(exc)
        )
    return AlbumDiscoveryAvailability(
        get_album_download_quota(library_key, settings.max_albums_per_day, now=now),
        settings.auto_submit,
    )


def reserve_discovered_album(
    config: AlbumDiscoveryConfig,
    library_key: str,
    album_id: str,
    *,
    automatic: bool,
    storefront: str = DEFAULT_STOREFRONT,
    now: Optional[datetime] = None,
    persist_selection: Optional[Callable[[], None]] = None,
    album: Optional[CatalogAlbum] = None,
    measured: Optional[LibrarySnapshot] = None,
) -> AlbumReservationResult:
    """Reload settings and reserve a slot before submitting a verified album.

    Only a result with status ``reserved`` permits a new Oracle request.
    Invalid settings or a storefront change leave the quota intact.
    """
    validate_storefront(storefront)

    storage = None

    def load_policy() -> Tuple[int, bool]:
        nonlocal storage
        settings = load_album_discovery_settings(config)
        storage = settings.storage_policy
        if settings.storefront != storefront:
            raise AlbumDiscoverySettingsError("Album discovery storefront changed.")
        return settings.max_albums_per_day, not automatic or settings.auto_submit

    return reserve_album_download(
        library_key, album_id, load_policy, storefront=storefront, now=now,
        persist_selection=persist_selection,
        check_storage=lambda quota: storage_block(storage, measured, album, quota),
    )
