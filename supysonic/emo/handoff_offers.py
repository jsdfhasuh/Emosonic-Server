"""Short-lived departure invitations. Only a real handoff survives a restart."""

import threading
import uuid
from dataclasses import dataclass, replace


PENDING = {"waiting", "ready", "prompt"}


def event_offer_id(user, event_id):
    # Repeated delivery of an HA event, including after restart, looks up the
    # same durable handoff. Authorization always checks the registered user.
    return uuid.uuid5(uuid.NAMESPACE_URL, repr((user, event_id))).hex


def bound_handoff_id(offer_id, automatic):
    return f"handoff-{'auto' if automatic else 'user'}-{offer_id}"


@dataclass(frozen=True)
class DepartureOffer:
    user: str
    wire: dict
    source_binding: tuple = ()
    target_nonce: str = ""
    automatic: bool = False

    @property
    def status(self):
        return self.wire["status"]

    def change(self, status, **fields):
        wire = dict(self.wire)
        for key in ("readyUntilMs", "reason"):
            wire.pop(key, None)
        if status == "prompt":
            wire.pop("targetDeviceSessionId", None)
            wire.pop("handoffId", None)
        wire.update(status=status, offerVersion=wire["offerVersion"] + 1, **fields)
        return replace(self, wire=wire)

    def advance(self, now):
        if self.status in PENDING and now >= self.wire["expiresAtMs"]:
            return self.change("expired")
        if self.status == "waiting" and now >= self.wire["autoUntilMs"]:
            return self.change("prompt", reason="auto_timeout")
        if self.status == "ready" and now >= self.wire["readyUntilMs"]:
            return self.change("prompt", reason="ready_timeout")
        return self

    def respond(self, decision, generation, now):
        if (self.status, decision) in {("waiting", "prompt"), ("ready", "withdraw")}:
            return self.change("prompt", reason=decision)
        if (self.status, decision) not in {("waiting", "auto"), ("prompt", "user")}:
            raise ValueError("Invalid departure offer decision for current status")
        deadline = self.wire["autoUntilMs" if decision == "auto" else "expiresAtMs"]
        ready = self.change(
            "ready",
            targetDeviceSessionId=generation["deviceSessionId"],
            readyUntilMs=min(now + 5000, deadline),
        )
        return replace(
            ready,
            target_nonce=generation["connectionNonce"],
            automatic=decision == "auto",
        )

    def settle(self, handoff, now):
        if self.status != "started" or handoff["handoffId"] != self.wire["handoffId"]:
            return self
        status = handoff["status"]
        if status == "completed":
            return self.change("completed")
        if status in {"cancelled", "canceled"}:
            return self.change("cancelled")
        if status in {"failed", "aborted", "superseded", "timed_out"}:
            reason = handoff.get("errorCode") or status
            # A negative prepare is safe to prompt for. An ambiguous commit
            # must never trigger a second playback command.
            if (
                self.automatic
                and not handoff.get("completeExpiresAtMs")
                and reason in {"prepare_failed", "prepare_timeout", "target_disconnected"}
                and now < self.wire["expiresAtMs"]
            ):
                return self.change("prompt", reason=reason)
            return self.change("failed", reason=reason)
        return self


class DepartureOffers:
    """No I/O while holding this lock. Admission uses the physical device locks."""

    def __init__(self):
        self._lock = threading.Lock()
        self._items = {}

    def clear(self):
        with self._lock:
            self._items.clear()

    def get(self, user, offer_id=None, target=None):
        with self._lock:
            if offer_id:
                item = self._items.get(offer_id)
                return item if item and item.user == user else None
            return next((
                item for item in reversed(self._items.values())
                if item.user == user and item.wire["targetClientId"] == target
                and item.status in PENDING
            ), None)

    def create(self, user, controller_id, payload, source_binding, now):
        confirmed = payload["confirmedAtMs"]
        if not 0 <= now - confirmed <= 30000:
            raise ValueError("Departure confirmation must be within the last 30 seconds")
        offer_id = event_offer_id(user, payload["eventId"])
        wire = dict(payload)
        del wire["confirmedAtMs"]
        wire.update(
            offerId=offer_id,
            offerVersion=1,
            controllerClientId=controller_id,
            createdAtMs=confirmed,
            autoUntilMs=confirmed + 20000,
            expiresAtMs=confirmed + 120000,
            status="waiting" if now < confirmed + 20000 else "prompt",
        )
        item = DepartureOffer(user, wire, source_binding)
        with self._lock:
            if offer_id in self._items or any(
                other.user == user and other.status in PENDING | {"started"}
                and now < other.wire["expiresAtMs"]
                and (
                    other.wire["targetClientId"] == wire["targetClientId"]
                    or other.wire["playbackContextId"] == wire["playbackContextId"]
                )
                for other in self._items.values()
            ):
                raise ValueError("Departure offer already exists")
            self._items[offer_id] = item
        return item

    def update(self, before, after):
        with self._lock:
            key = before.wire["offerId"]
            if self._items.get(key) is not before:
                return False
            self._items[key] = after
            return True

    def disconnected(self, generation):
        changed = []
        with self._lock:
            for key, item in self._items.items():
                if item.user != generation["userName"] or item.status not in PENDING:
                    continue
                if (
                    item.wire["sourceClientId"] == generation["clientId"]
                    and item.source_binding[0] == generation["connectionNonce"]
                ):
                    updated = item.change("cancelled", reason="source_disconnected")
                elif (
                    item.status == "ready"
                    and item.wire["targetClientId"] == generation["clientId"]
                    and item.target_nonce == generation["connectionNonce"]
                ):
                    updated = item.change("prompt", reason="connection_changed")
                else:
                    continue
                self._items[key] = updated
                changed.append(updated)
        return changed

    def forget(self, user, offer_id, expires):
        with self._lock:
            item = self._items.get(offer_id)
            if item and item.user == user and item.wire["expiresAtMs"] == expires:
                del self._items[offer_id]
