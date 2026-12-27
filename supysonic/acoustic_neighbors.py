"""Look up precomputed audio neighbours without loading embeddings into the server."""
from contextlib import closing
from dataclasses import dataclass
import logging
import os
from pathlib import Path
import sqlite3
from typing import Dict
from uuid import UUID

from .db import Track


logger = logging.getLogger(__name__)
DEFAULT_INDEX = "/runtime/emosonic-library-v1/sound-neighbors.sqlite3"
MAX_NEIGHBORS = 64


@dataclass(frozen=True)
class Neighbor:
    modified: int
    seconds: int
    path_hash: bytes
    strength: float

    def matches(self, track: Track) -> bool:
        return (
            self.modified == getattr(track, "last_modification", None)
            and self.seconds == getattr(track, "duration", None)
            and self.path_hash == getattr(track, "_path_hash", None)
        )


def neighbors_for(track: Track) -> Dict[UUID, Neighbor]:
    """Read at most 64 matches from an atomically published, immutable snapshot."""
    if not isinstance(track.id, UUID):
        return {}
    path = Path(os.getenv("EMOSONIC_ACOUSTIC_INDEX", DEFAULT_INDEX))
    try:
        if not path.is_absolute() or not path.is_file():
            return {}
        uri = path.as_uri() + "?mode=ro&immutable=1"
        with closing(sqlite3.connect(uri, uri=True, timeout=0)) as index:
            index.execute("PRAGMA trusted_schema=OFF")
            index.execute("PRAGMA cache_size=-512")
            if index.execute("PRAGMA user_version").fetchone() != (1,):
                return {}
            seed = index.execute(
                "SELECT i,modified,seconds,path_hash FROM recording WHERE track=?",
                (track.id.hex,),
            ).fetchone()
            if not seed or not Neighbor(*seed[1:], 1).matches(track):
                return {}
            results = {}
            for key, stamp, seconds, signature, strength in index.execute(
                """SELECT r.track,r.modified,r.seconds,r.path_hash,n.strength
                   FROM neighbor n JOIN recording r ON r.i=n.target
                   WHERE n.seed=? LIMIT ?""", (seed[0], MAX_NEIGHBORS)
            ):
                if not isinstance(key, str) or type(strength) is not int or not 1 <= strength <= 1000:
                    continue
                target = UUID(key)
                if target != track.id:
                    results[target] = Neighbor(stamp, seconds, signature, strength / 1000)
            return results
    except (OSError, sqlite3.Error, ValueError):
        logger.warning("Acoustic index unavailable, retaining baseline ranking")
        return {}
