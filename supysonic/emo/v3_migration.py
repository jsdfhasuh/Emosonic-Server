"""Offline cutover helpers. No calls from the Socket.IO entry point.

Use only with an operator-selected isolated database and exported recovery
files. Do not load a server configuration, connect to devices, or edit live data.
"""

import argparse
from hashlib import sha256
import json
from pathlib import Path
import re
from typing import Optional


def inventory_v2() -> list[dict]:
    """Read only identities and lifecycle states, never connection credentials."""
    from ..db import (
        connection_scope,
        EmoBroadcast, EmoFollowSafetyLease, EmoPlaybackContext, EmoPlaybackHandoff,
        EmoBroadcastParticipant, EmoBroadcastTerminalRecovery, EmoBroadcastFence,
        EmoPlaybackPrepareTransaction, EmoPlaybackControlTransaction,
        EmoDevicePlaybackState,
        EmoPlaybackControlReconciliation, EmoCoreStartupRecovery, EmoPlaybackLocalIntent,
        EmoBroadcastIntentOutcome, EmoBroadcastRevision, EmoBroadcastDelivery,
        EmoBroadcastFeedbackSettlement, EmoBroadcastRecoveryAbandon,
        EmoPermanentDeviceDecommission,
    )

    sources = (
        (EmoPlaybackContext, "playback_context_id", "authority_client_id",
         "authority_device_session_id", "lifecycle"),
        (EmoPlaybackHandoff, "handoff_id", "target_client_id",
         "target_device_session_id", "status"),
        (EmoFollowSafetyLease, "source_playback_context_id", "follower_client_id",
         "follower_device_session_id", "phase"),
        (EmoBroadcast, "broadcast_id", "authority_client_id",
         "authority_device_session_id", "lifecycle_state"),
        (EmoBroadcastParticipant, "broadcast_id", "client_id",
         "device_session_id", "sync_status"),
        (EmoBroadcastTerminalRecovery, "broadcast_id", "client_id",
         "device_session_id", "terminal_broadcast_revision"),
        (EmoBroadcastFence, "broadcast_id", "client_id", "device_session_id", "phase"),
        (EmoPlaybackPrepareTransaction, "intent_id", "authority_client_id",
         "authority_device_session_id", "status"),
        (EmoPlaybackControlTransaction, "id", "authority_client_id",
         "authority_device_session_id", "status"),
        (EmoDevicePlaybackState, "playback_context_id", "owner_client_id",
         "device_session_id", "state"),
        (EmoPlaybackControlReconciliation, "playback_context_id", None, None,
         "reconciliation_control_version"),
        (EmoCoreStartupRecovery, "id", None, None, "status"),
        (EmoPlaybackLocalIntent, "intent_id", "authority_client_id",
         "authority_device_session_id", "control_version"),
        (EmoBroadcastIntentOutcome, "intent_id", "authority_client_id",
         "authority_device_session_id", "terminal_broadcast_revision"),
        (EmoBroadcastRevision, "broadcast_id", None, None, "broadcast_revision"),
        (EmoBroadcastDelivery, "broadcast_id", "client_id", "device_session_id",
         "delivery_status"),
        (EmoBroadcastFeedbackSettlement, "broadcast_id", "client_id",
         "device_session_id", "client_seq"),
        (EmoBroadcastRecoveryAbandon, "broadcast_id", "client_id",
         "device_session_id", "obligation_kind"),
        (EmoPermanentDeviceDecommission, "broadcast_id", "client_id",
         "device_session_id", "decommissioned_at_ms"),
    )
    result = []
    with connection_scope(reuse=True):
        for model, record, client, session, state in sources:
            extra = ()
            if model is EmoBroadcastParticipant:
                extra = ("restore_pending", "terminal_confirmed", "suspended_playback_context_id")
            elif model is EmoPlaybackHandoff:
                extra = ("source_client_id", "source_device_session_id", "playback_context_id")
            elif model is EmoFollowSafetyLease:
                extra = ("source_authority_client_id", "source_authority_device_session_id",
                         "suspended_playback_context_id")
            fields = ["id", record, client, session, state, *extra]
            if hasattr(model, "user_name"):
                fields.append("user_name")
            query = model.select(*(getattr(model, k) for k in dict.fromkeys(fields) if k))
            for row in query.dicts().iterator():
                # A revision, feedback settlement or startup audit row may not
                # contain its own owner. Never infer it from a reused device id.
                result.append({
                    "table": model._meta.table_name, "row": str(row["id"]),
                    "account": row.get("user_name"),
                    "record": str(row[record]) if row[record] is not None else None,
                    "client": row.get(client), "session": row.get(session), "state": row[state],
                    **{k: row[k] for k in extra},
                })
    return result


# Each source directory is an explicit, single-device export. A backup cannot
# be a second copy of the application config or an unrestricted directory dump.
V2_FILES = (
    "handoff.json", "follow.json", "broadcast.json", "handoff_v1.json",
    "broadcast_start_intent.json", "outbox.json", "web-recovery.json",
    "departure-offer.json",
)
V3_FILES = ("queue.json", "pre-sync.json", "relations.json", "pending-leave.json")


def archive_export(source: Path, archive: Path, *, version: int,
                   scope: str, session: str) -> list[dict]:
    """Archive without consuming the original or importing uncertain playback."""
    if not scope.strip() or not session.strip() or version not in (2, 3):
        raise ValueError("explicit scope, session and version required")
    source = source.resolve(strict=True)
    if not source.is_dir() or source == archive.resolve():
        raise ValueError("a separate exported recovery directory is required")
    archive.mkdir(mode=0o700, parents=True, exist_ok=False)
    records = []
    names = V2_FILES if version == 2 else V3_FILES
    if version == 3 and re.fullmatch("[0-9a-f]{64}", scope):
        names += (f"queue-v3-{scope}.json",)
    for name in names:
        original = source / name
        if not original.is_file():
            continue
        if original.is_symlink() or original.resolve().parent != source:
            raise ValueError("unexpected export link")
        data = original.read_bytes()
        try:
            decoded = json.loads(data)
        except (ValueError, UnicodeError):
            decoded = None
        matched = False
        if isinstance(decoded, dict):
            bound = decoded.get("bound")
            pair = bound[3] if isinstance(bound, list) and len(bound) == 4 else None
            matched = (decoded.get("scope") == scope and
                       decoded.get("localSession", pair) == session)
            if name.startswith("queue-v3-"):
                matched = decoded.get("deviceSessionId") == session
        output = archive / name
        with output.open("xb") as fp:
            fp.write(data)
        output.chmod(0o400)
        digest = sha256(data).hexdigest()
        if sha256(output.read_bytes()).hexdigest() != digest:
            raise OSError("archive copy verification failed")
        records.append({"name": name, "sha256": digest, "bytes": len(data),
                        "disposition": "archived" if matched else "review"})
    manifest = archive / "manifest.json"
    with manifest.open("x", encoding="utf-8") as fp:
        json.dump({"version": version, "scope": scope, "session": session,
                   "files": records}, fp, ensure_ascii=False, indent=2)
    manifest.chmod(0o400)
    return records


def main(argv: Optional[list[str]] = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--version", required=True, type=int, choices=(2, 3))
    parser.add_argument("--scope", required=True)
    parser.add_argument("--session", required=True)
    args = parser.parse_args(argv)
    rows = archive_export(**vars(args))
    print(f"copied={len(rows)} review={sum(r['disposition'] == 'review' for r in rows)}")


if __name__ == "__main__":
    main()
