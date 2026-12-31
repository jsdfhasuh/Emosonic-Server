"""R6.1 wire validation. No transport, queue or account state is kept here."""

import json
import math
from typing import Optional


PROTOCOL = "3.0.0"
MAX_BYTES = 1024 * 1024
MAX_ITEMS = 4000
PAGE_SIZE = 500
CAPABILITIES = {
    "canPlay", "canPause", "canSeek", "canSetVolume", "canHandoff", "canSyncPlay",
}
COMMAND_FIELDS = {
    "playback.play": ("", ""),
    "playback.pause": ("", "offerId offerVersion"),
    "playback.next": ("", ""),
    "playback.prev": ("", ""),
    "playback.seek": ("currentItemId positionMs", ""),
    "playback.setRate": ("playbackRate", ""),
    "playback.setMode": ("", "shuffle repeatMode"),
    "queue.playNow": ("songIds startIndex", "shuffle repeatMode"),
    "queue.playItem": ("itemId", ""),
    "queue.insertNext": ("songIds", "currentItemId"),
    "queue.append": ("songIds", ""),
    "queue.remove": ("itemId", ""),
    "queue.reorder": ("itemId beforeItemId", ""),
    "queue.clear": ("queueRev mode", "currentItemId"),
    "device.volume.set": ("", "volume muted targetGroup"),
}
REQUESTS = {
    "auth.login": ("auth", "u p", ""),
    "device.register": (
        "command", "protocolVersion clientId deviceSessionId deviceName roles capabilities", "alias",
    ),
    "system.ping": ("system", "", ""),
    "device.list": ("state", "", "target queueRev offset limit"),
    "device.volume.report": ("state", "clientId deviceSessionId volume", "muted stateSeq"),
    "command.result": ("event", "commandId source success", "code snapshot"),
    "handoff.start": (
        "command", "commandId source target queueRev intentRev currentItemId",
        "targetGroup snapshot offerId offerVersion",
    ),
    "handoff.complete": (
        "event", "handoffId success playing saveResult", "itemId positionMs snapshot code",
    ),
    "sync.start": ("command", "commandId leader members", "playCommandId"),
    "sync.join": ("command", "commandId target members", ""),
    "sync.ready": ("event", "groupId membershipId success", "code"),
    "sync.stop": ("command", "commandId target", ""),
    "sync.leave": ("command", "commandId target member", ""),
    "sync.promoted": (
        "event", "operationId groupId membershipId success saveResult", "snapshot code",
    ),
    "handoff.offer.create": (
        "command", "eventId confirmedAtMs sourceClientId sourceDeviceSessionId "
        "targetClientId queueRev intentRev currentItemId", "",
    ),
    "handoff.offer.get": ("state", "", "offerId"),
    "handoff.offer.respond": (
        "command", "offerId offerVersion decision", "queueRev intentRev outputRoute targetGroup",
    ),
    "handoff.offer.cancel": ("command", "offerId offerVersion", ""),
}
for _action, (_required, _optional) in COMMAND_FIELDS.items():
    REQUESTS[_action] = ("command", "commandId target " + _required, _optional)


class Rejected(Exception):
    def __init__(self, code: str = "bad_request", **details: object) -> None:
        super().__init__(code)
        self.code = code
        self.details = details


def check(condition: object, code: str = "bad_request", **details: object) -> None:
    if not condition:
        raise Rejected(code, **details)


def fields(value: dict, required: str, optional: str = "") -> None:
    check(isinstance(value, dict))
    names = set(required.split())
    check(names <= value.keys() <= names.union(optional.split()))


def identifier(value: object) -> bool:
    return isinstance(value, str) and 0 < len(value) <= 128 and bool(value.strip())


def count(value: object, maximum: int = 2**53 - 1) -> bool:
    return type(value) is int and 0 <= value <= maximum


def valid_rate(value: object) -> bool:
    return type(value) in (int, float) and 0.5 <= value <= 2 and math.isfinite(value)


def check_size(message: dict, reserve: int = 0) -> None:
    encoded = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode()
    check(len(encoded) + reserve <= MAX_BYTES, "too_large")


def device(value: dict, member: bool = False) -> dict:
    fields(value, "clientId deviceSessionId", "membershipId" if member else "")
    check(all(identifier(item) for item in value.values()))
    return value


def target(value: dict) -> dict:
    check(isinstance(value, dict))
    if value.get("kind") == "device":
        fields(value, "kind clientId deviceSessionId")
        check(identifier(value["clientId"]) and identifier(value["deviceSessionId"]))
    else:
        fields(value, "kind groupId groupRev")
        check(value["kind"] == "group" and identifier(value["groupId"]) and count(value["groupRev"]))
    return value


def validate_request(message: dict) -> None:
    if (isinstance(message, dict) and message.get("action") == "device.register"
            and isinstance(message.get("payload"), dict)):
        # r22 used both another type and a timestamp. Neither may conceal a
        # version mismatch or cause a valid registered session to be replaced.
        check(message["payload"].get("protocolVersion") == PROTOCOL, "not_supported")
    fields(message, "action type payload requestId", "connectionNonce connectionEpoch")
    check(identifier(message["requestId"]) and identifier(message["action"]))
    action, p = message["action"], message["payload"]
    check(isinstance(p, dict))
    check_size(message)
    if action == "device.state.report":
        check(message["type"] == "state")
        return
    check(action in REQUESTS, "not_supported")
    kind, required, optional = REQUESTS[action]
    check(kind == message["type"])
    fields(p, required, optional)
    if action == "auth.login":
        check(all(isinstance(v, str) and v for v in p.values()))
        return
    if action == "device.register":
        roles, caps = p["roles"], p["capabilities"]
        check(isinstance(roles, list) and 1 <= len(roles) <= 2)
        check(all(r in ("controller", "player") for r in roles) and len(set(roles)) == len(roles))
        check(isinstance(caps, dict) and caps.keys() == CAPABILITIES)
        check(all(type(v) is bool for v in caps.values()))
        check("player" in roles or not any(caps.values()))
        check(caps["canPlay"] or not (caps["canSyncPlay"] or caps["canHandoff"]))
        check(identifier(p["deviceName"]) and ("alias" not in p or identifier(p["alias"])))
    for key, value in p.items():
        if key.endswith("Id"):
            if key == "beforeItemId" or (key == "currentItemId" and action == "queue.insertNext"):
                if value is None:
                    continue
            check(identifier(value))
        elif key in ("queueRev", "intentRev", "stateSeq", "positionMs", "confirmedAtMs",
                     "offerVersion", "startIndex", "offset", "limit"):
            check(count(value))
        elif key in ("shuffle", "muted", "playing", "success"):
            check(type(value) is bool)
        elif key == "repeatMode":
            check(value in ("off", "all", "one"))
        elif key == "playbackRate":
            check(valid_rate(value))
        elif key == "volume":
            check(count(value, 100) or (action == "device.volume.report" and value is None))
        elif key == "songIds":
            check(isinstance(value, list) and value and all(identifier(s) for s in value))
            check(len(value) <= MAX_ITEMS, "too_large")
        elif key == "members":
            check(isinstance(value, list) and value)
            check(len(value) <= 20, "too_large")
            check(len({device(d)["clientId"] for d in value}) == len(value))
        elif key in ("leader", "member"):
            device(value, member=key == "member")
        elif key == "target" or (key == "source" and action == "handoff.start"):
            target(value)
        elif key == "source":
            device(value)
        elif key == "targetGroup":
            fields(value, "groupId groupRev leader", "membershipId")
            check(identifier(value["groupId"]) and count(value["groupRev"]))
            device(value["leader"])
            check("membershipId" not in value or identifier(value["membershipId"]))
        elif key == "saveResult":
            check(value in ("written", "equivalent", "skipped", "failed"))
        elif key == "decision":
            check(value in ("auto", "user", "prompt", "withdraw"))
        elif key in ("outputRoute", "code"):
            check(identifier(value))
        elif key == "snapshot":
            check(isinstance(value, dict))
    if action == "playback.setMode":
        check("shuffle" in p or "repeatMode" in p)
    if action == "device.volume.set":
        check("volume" in p or "muted" in p)
    if action == "queue.clear":
        check(p["mode"] in ("keepCurrent", "all"))
        check(("currentItemId" in p) == (p["mode"] == "keepCurrent"))
    if action == "queue.playNow":
        check(p["startIndex"] < len(p["songIds"]))
    if action in ("handoff.start", "playback.pause"):
        check(("offerId" in p) == ("offerVersion" in p))


def snapshot(p: dict, owner: dict, previous: Optional[dict] = None) -> dict:
    """Accept an entire consistent baseline or merge a same-revision progress anchor."""
    fields(
        p,
        "clientId deviceSessionId stateSeq queueRev intentRev playbackStatus "
        "currentItemId positionMs sampledAtServerMs playbackRate",
        "queue originalItemIds currentIndex shuffle repeatMode volume muted "
        "syncGroupId syncRole groupRev membershipId durationMs commandId detachedFrom",
    )
    check(all(p[k] == v for k, v in owner.items()), "target_changed")
    for name in ("stateSeq", "queueRev", "intentRev", "positionMs", "sampledAtServerMs",
                 "durationMs", "groupRev"):
        if name in p and not (name in ("durationMs", "groupRev") and p[name] is None):
            check(count(p[name]))
    check(valid_rate(p["playbackRate"]))
    check(p.get("volume") is None or count(p["volume"], 100))
    check("muted" not in p or type(p["muted"]) is bool)
    check(p.get("syncRole") in (None, "leader", "member"))
    check((p.get("syncRole") is None) == (p.get("syncGroupId") is None))
    if "detachedFrom" in p:
        old = p["detachedFrom"]
        fields(old, "groupId groupRev leader")
        check(identifier(old["groupId"]) and count(old["groupRev"]))
        check(device(old["leader"]) == owner and "queue" in p and not p.get("syncGroupId"))
    for key in ("syncGroupId", "membershipId", "commandId", "currentItemId"):
        check(p.get(key) is None or identifier(p[key]))
    if previous is not None:
        check(p["stateSeq"] > previous["stateSeq"], "target_changed")
        check(p["queueRev"] >= previous["queueRev"] and p["intentRev"] >= previous["intentRev"],
              "target_changed")
    if "queue" not in p:
        check(previous is not None and p["queueRev"] == previous["queueRev"], "target_changed")
        check("originalItemIds" not in p)
        merged = dict(previous, **p)
        if "commandId" not in p and previous["intentRev"] != p["intentRev"]:
            merged.pop("commandId", None)
        if previous["currentItemId"] != p["currentItemId"]:
            ids = [item["itemId"] for item in previous["queue"]]
            check(p["currentItemId"] in ids, "item_missing")
            merged["currentIndex"] = ids.index(p["currentItemId"])
            check(p.get("currentIndex", merged["currentIndex"]) == merged["currentIndex"])
            if "durationMs" not in p:
                merged.pop("durationMs", None)
        else:
            check(merged["currentIndex"] == previous["currentIndex"])
        p = merged
    else:
        check_size(p, 8192)
        check({"originalItemIds", "currentIndex", "shuffle", "repeatMode"} <= p.keys())
        queue, order = p["queue"], p["originalItemIds"]
        check(isinstance(queue, list) and isinstance(order, list))
        check(len(queue) <= MAX_ITEMS, "too_large")
        ids = set()
        for item in queue:
            fields(item, "itemId songId", "durationMs")
            check(identifier(item["itemId"]) and identifier(item["songId"]))
            check(item.get("durationMs") is None or count(item["durationMs"]))
            ids.add(item["itemId"])
        check(len(queue) == len(ids) == len(order) and all(identifier(i) for i in order))
        check(ids == set(order))
        if previous is not None and p["queueRev"] == previous["queueRev"]:
            check(order == previous["originalItemIds"] and
                  [(i["itemId"], i["songId"]) for i in queue] ==
                  [(i["itemId"], i["songId"]) for i in previous["queue"]], "target_changed")
    check(type(p["shuffle"]) is bool and p["repeatMode"] in ("off", "one", "all"))
    if p["queue"]:
        check(p["playbackStatus"] in ("playing", "paused", "stopped"))
        check(count(p["currentIndex"], len(p["queue"]) - 1))
        check(p["queue"][p["currentIndex"]]["itemId"] == p["currentItemId"])
    else:
        check(p["playbackStatus"] == "idle" and p["currentIndex"] == -1)
        check(p["currentItemId"] is None and p["positionMs"] == 0)
    return p
