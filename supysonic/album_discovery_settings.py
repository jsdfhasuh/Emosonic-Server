"""Read the shared album discovery dispatch settings."""

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, NamedTuple, Optional, Tuple, Union

from .album_discovery_storefront import DEFAULT_STOREFRONT, validate_storefront
from .config import DefaultConfig


AlbumDiscoveryConfig = Union[DefaultConfig, Mapping[str, object]]


class AlbumDiscoverySettingsError(ValueError):
    """The settings for new album submissions could not be loaded."""


class StoragePolicyError(AlbumDiscoverySettingsError):
    """Only the storage admission rules are invalid."""


class InterestWeights(NamedTuple):
    today: int = 40
    last7Days: int = 25
    last30Days: int = 20
    last90Days: int = 15


class AlbumAllocation(NamedTuple):
    today: int = 5
    last7Days: int = 3
    longTerm: int = 2
    bilibili: int = 2
    exploration: int = 1


class BehaviorWeights(NamedTuple):
    play: int = 4
    revisit: int = 10
    starredToday: int = 14
    artistExploration: int = 9
    artistDeepExploration: int = 14


def _weights(discovery, key, defaults):
    values = discovery.get(key, {})
    if not isinstance(values, dict) or values.keys() - defaults._fields:
        raise AlbumDiscoverySettingsError(f"aiDiscovery.{key} must contain only known weight fields.")
    if any(type(value) is not int or not 0 <= value <= 10000 for value in values.values()):
        raise AlbumDiscoverySettingsError(f"aiDiscovery.{key} requires integers from 0 to 10000.")
    weights = defaults._replace(**values)
    if not any(weights) and key != "behaviorWeights":
        raise AlbumDiscoverySettingsError(f"aiDiscovery.{key} requires at least one positive weight.")
    return weights


class StoragePolicy(NamedTuple):
    enabled: bool = False
    maxLibrarySizeGB: float = 750
    minFreeSpaceGB: float = 50
    maxDownloadGBPerDay: float = 4
    maxAlbumSizeGB: float = 2
    adaptiveQuota: bool = True


def _storage_policy(discovery: dict) -> StoragePolicy:
    values = discovery.get("storagePolicy", {})
    if not isinstance(values, dict):
        raise StoragePolicyError("aiDiscovery.storagePolicy must be an object.")
    for key, value in values.items():
        if key not in StoragePolicy._fields:
            raise StoragePolicyError(f"Unknown aiDiscovery.storagePolicy field: {key!r}.")
        if key in ("enabled", "adaptiveQuota"):
            valid = type(value) is bool
        else:
            valid = type(value) in (int, float) and 0 < value <= 1000000
        if not valid:
            raise StoragePolicyError(f"Invalid aiDiscovery.storagePolicy.{key}.")
    return StoragePolicy(**values)


@dataclass(frozen=True)
class AlbumDiscoverySettings:
    max_albums_per_day: int = 1
    auto_submit: bool = False
    storefront: str = DEFAULT_STOREFRONT
    interest_weights: InterestWeights = InterestWeights()
    album_allocation: AlbumAllocation = AlbumAllocation()
    behavior_weights: BehaviorWeights = BehaviorWeights()
    daily_discovery_percent: int = 20
    daily_discovery_limit: int = 6
    storage_policy: StoragePolicy = StoragePolicy()


@dataclass(frozen=True)
class AlbumDiscoveryRuntimeSettings:
    target_user: str
    library_key: str
    library_root: Path
    auto_submit_hour: int
    oracle_url: Optional[str]


def _reject_json_constant(value: str) -> None:
    raise ValueError(value)


def _section(config: AlbumDiscoveryConfig) -> Mapping[str, object]:
    section = (
        config.get("ALBUM_DISCOVERY", {})
        if isinstance(config, Mapping)
        else getattr(config, "ALBUM_DISCOVERY", {})
    )
    if not isinstance(section, Mapping):
        raise AlbumDiscoverySettingsError("[album_discovery] must contain settings.")
    return section


def album_discovery_target_user(config: AlbumDiscoveryConfig) -> Optional[str]:
    target = _section(config).get("target_user")
    return target.strip() if isinstance(target, str) and target.strip() else None


def _text(section: Mapping[str, object], key: str, default: str = "") -> str:
    value = section.get(key)
    if value is None:
        return default
    if not isinstance(value, str):
        raise AlbumDiscoverySettingsError(f"[album_discovery] {key} must be text.")
    return value.strip()


def _secret(section: Mapping[str, object], key: str, environment: str) -> Optional[str]:
    path = _text(section, key)
    if path:
        try:
            value = Path(path).read_text(encoding="utf-8").strip()
        except (OSError, ValueError):
            raise AlbumDiscoverySettingsError(f"[album_discovery] cannot read {key}.") from None
        if not value:
            raise AlbumDiscoverySettingsError(f"[album_discovery] {key} is empty.")
        return value
    return os.environ.get(environment, "").strip() or None


def load_album_discovery_apple_token(config: AlbumDiscoveryConfig) -> Optional[str]:
    return _secret(_section(config), "apple_music_developer_token_file", "APPLE_MUSIC_DEVELOPER_TOKEN")


def load_oracle_access_token(config: AlbumDiscoveryConfig) -> Optional[str]:
    return _secret(_section(config), "oracle_access_token_file", "ALBUM_DISCOVERY_ORACLE_ACCESS_TOKEN")


def load_album_discovery_oracle_tokens(
    config: AlbumDiscoveryConfig,
) -> Tuple[Optional[str], Optional[str]]:
    section = _section(config)
    return (
        load_oracle_access_token(config),
        _secret(section, "oracle_delivery_token_file", "ALBUM_DISCOVERY_ORACLE_DELIVERY_TOKEN"),
    )


def album_discovery_library_key(config: AlbumDiscoveryConfig) -> str:
    library_key = _text(_section(config), "library_key", "main")
    if not 1 <= len(library_key) <= 128 or "\0" in library_key:
        raise AlbumDiscoverySettingsError("[album_discovery] invalid library_key.")
    return library_key


def load_album_discovery_runtime(config: AlbumDiscoveryConfig) -> AlbumDiscoveryRuntimeSettings:
    section = _section(config)
    user = album_discovery_target_user(config)
    if not user:
        raise AlbumDiscoverySettingsError("[album_discovery] target_user is required.")
    library_key = album_discovery_library_key(config)
    library_root = Path(_text(section, "library_root"))
    if not library_root.is_absolute():
        raise AlbumDiscoverySettingsError("[album_discovery] library_root must be an absolute path.")
    hour = section.get("auto_submit_hour", 20)
    if type(hour) is not int or not 0 <= hour <= 23:
        raise AlbumDiscoverySettingsError("[album_discovery] auto_submit_hour must be 0–23.")
    return AlbumDiscoveryRuntimeSettings(
        target_user=user,
        library_key=library_key,
        library_root=library_root,
        auto_submit_hour=hour,
        oracle_url=_text(section, "oracle_url") or None,
    )


def load_album_discovery_settings(
    config: AlbumDiscoveryConfig, *, existing_only: bool = False,
) -> AlbumDiscoverySettings:
    """Read current settings. Existing work never needs storage admission."""
    settings_file = _section(config).get("settings_file")
    defaults = AlbumDiscoverySettings(max_albums_per_day=0) if existing_only else AlbumDiscoverySettings()
    if settings_file is None:
        return defaults
    if not isinstance(settings_file, str) or not settings_file.strip():
        raise AlbumDiscoverySettingsError(
            "[album_discovery] settings_file must be a nonempty path."
        )

    try:
        contents = Path(settings_file).read_text(encoding="utf-8-sig")
    except (OSError, ValueError):
        raise AlbumDiscoverySettingsError(
            f"Cannot read album discovery settings file: {settings_file}"
        ) from None
    try:
        root = json.loads(contents, parse_constant=_reject_json_constant)
    except (ValueError, RecursionError):
        raise AlbumDiscoverySettingsError(
            f"Invalid JSON in album discovery settings file: {settings_file}"
        ) from None

    if not isinstance(root, dict):
        raise AlbumDiscoverySettingsError(
            "Album discovery settings must be a JSON object."
        )
    discovery = root.get("aiDiscovery", {})
    if not isinstance(discovery, dict):
        raise AlbumDiscoverySettingsError("aiDiscovery must be a JSON object.")

    max_albums = discovery.get("maxAlbumsPerDay", defaults.max_albums_per_day)
    if type(max_albums) is not int or max_albums < 0:
        raise AlbumDiscoverySettingsError(
            "aiDiscovery.maxAlbumsPerDay must be a nonnegative integer."
        )
    percent = discovery.get("dailyDiscoveryPercent", defaults.daily_discovery_percent)
    limit = discovery.get("dailyDiscoveryLimit", defaults.daily_discovery_limit)
    if type(percent) is not int or not 0 <= percent <= 100:
        raise AlbumDiscoverySettingsError("aiDiscovery.dailyDiscoveryPercent must be 0–100.")
    if type(limit) is not int or not 0 <= limit <= 6:
        raise AlbumDiscoverySettingsError("aiDiscovery.dailyDiscoveryLimit must be 0–6.")
    auto_submit = discovery.get("autoSubmit", defaults.auto_submit)
    if not isinstance(auto_submit, bool):
        raise AlbumDiscoverySettingsError("aiDiscovery.autoSubmit must be a boolean.")
    try:
        storefront = validate_storefront(discovery.get("storefront", defaults.storefront))
    except ValueError as exc:
        raise AlbumDiscoverySettingsError(f"aiDiscovery.{exc}") from None
    # A read-only policy cannot accidentally be used to admit a download.
    if existing_only:
        max_albums, auto_submit = 0, False
    return AlbumDiscoverySettings(
        max_albums, auto_submit, storefront,
        _weights(discovery, "interestWeights", defaults.interest_weights),
        _weights(discovery, "albumAllocation", defaults.album_allocation),
        _weights(discovery, "behaviorWeights", defaults.behavior_weights),
        percent, limit, defaults.storage_policy if existing_only else _storage_policy(discovery),
    )
