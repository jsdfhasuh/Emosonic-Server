"""Durable current memberships and the one unacknowledged decision per recipient."""

import json
from collections import deque
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Optional, TYPE_CHECKING
from uuid import uuid4

from peewee import DatabaseError

from ..db import EmoSyncState, connection_scope
from .v3_contract import Rejected, check, device, fields, identifier

if TYPE_CHECKING:
    from .v3_runtime import Account, Client, Ticket


class SyncStore:
    """One atomic row. Never store handoff requests, audio queues or exit history."""

    @staticmethod
    def load(user: str) -> tuple:
        with connection_scope(reuse=True):
            row = EmoSyncState.get_or_none(EmoSyncState.user_name == user)
            if row is None:
                return 0, {}, {}
            data = json.loads(row.relations)
            groups, retained = data["groups"], data["retained"]
            # A partial or damaged baseline must never be advertised as a full exit.
            seen = set()
            for gid, group in groups.items():
                check(group["groupId"] == gid and group["groupRev"] > 0 and
                      1 <= len(group["members"]) <= 20, "storage_failed")
                for ref in [group["leader"], *group["members"]]:
                    device(ref, member=ref is not group["leader"])
                    check(ref["clientId"] not in seen, "storage_failed")
                    if ref is not group["leader"]:
                        check(identifier(ref.get("membershipId")), "storage_failed")
                    seen.add(ref["clientId"])
            for key, item in retained.items():
                fields(item, "clientId membershipId groupId operationId")
                check(key == item["clientId"] and all(identifier(v) for v in item.values()),
                      "storage_failed")
            return row.revision, groups, retained

    @staticmethod
    def save(user: str, revision: int, groups: dict, retained: dict) -> None:
        data = json.dumps({"groups": groups, "retained": retained}, separators=(",", ":"))
        try:
            with connection_scope(reuse=True) as db, db.atomic():
                if revision == 0:
                    EmoSyncState.create(user_name=user, revision=1, relations=data)
                else:
                    affected = (EmoSyncState.update(revision=revision + 1, relations=data)
                                .where((EmoSyncState.user_name == user) &
                                       (EmoSyncState.revision == revision)).execute())
                    check(affected == 1, "storage_failed")
        except DatabaseError as exc:
            raise Rejected("storage_failed") from exc


@dataclass
class Preparation:
    ticket: "Ticket"
    leader: "Client"
    group_id: str
    baseline: Optional[dict]
    expires: float
    leader_epoch: int
    waiting: dict = field(default_factory=dict)
    follower_epochs: dict = field(default_factory=dict)
    joined: list = field(default_factory=list)
    failed: list = field(default_factory=list)


@dataclass
class Plan:
    group: dict
    fields: dict
    preview: dict
    due: float
    connections: tuple
    cancelled: bool = False


def basis(state: dict) -> dict:
    return {key: state[key] for key in ("queueRev", "intentRev", "currentItemId")}


class Groups:
    def __init__(self, account: "Account", store: SyncStore) -> None:
        self.account = account
        self.store = store
        self.revision, self.active, self.retained = store.load(account.name)
        self.preparing: dict[str, Preparation] = {}
        self.previous = deque(maxlen=128)

    @staticmethod
    def member(group: dict, name: str) -> Optional[dict]:
        if group["leader"]["clientId"] == name:
            return group["leader"]
        return next((m for m in group["members"] if m["clientId"] == name), None)

    def find(self, name: str) -> Optional[dict]:
        return next((g for g in self.active.values() if self.member(g, name)), None)

    def scope(self, client: "Client") -> Optional[dict]:
        group = self.find(client.name)
        if not group:
            return None
        member = self.member(group, client.name)
        check(member["deviceSessionId"] == client.ref["deviceSessionId"], "target_changed")
        scope = {k: group[k] for k in ("groupId", "groupRev", "leader")}
        if "membershipId" in member:
            scope["membershipId"] = member["membershipId"]
        return scope

    def resolve(self, ref: dict, actor: Optional["Client"] = None, action: str = "") -> dict:
        check(ref["kind"] == "group")
        group = self.active.get(ref["groupId"])
        check(group, "target_changed")
        if ref["groupRev"] == group["groupRev"]:
            return group
        check(action in ("playback.play", "playback.pause") and actor, "target_changed")
        # Prove continuity across *every* intervening revision. A leave/rejoin or
        # two successive promotions cannot restore authority for an old action.
        versions = [g for g in self.previous if g["groupId"] == group["groupId"] and
                    g["groupRev"] >= ref["groupRev"]]
        check(len(versions) == group["groupRev"] - ref["groupRev"], "target_changed")
        for old in versions:
            check(old["leader"] == group["leader"] and
                  self.member(old, actor.name) == self.member(group, actor.name), "target_changed")
        member = self.member(group, actor.name)
        check(not member or member["deviceSessionId"] == actor.ref["deviceSessionId"],
              "target_changed")
        return group

    def commit(self, groups: dict, retained: dict, notify: bool = True) -> None:
        if groups == self.active and retained == self.retained:
            return
        self.store.save(self.account.name, self.revision, groups, retained)
        for client in self.account.devices.values():
            previous = self.find(client.name)
            current = next((g for g in groups.values() if self.member(g, client.name)), None)
            if previous != current:
                client.relation_epoch += 1
                client.last_play = client.unclaimed_start = None
        changed = []
        for gid, old in self.active.items():
            if groups.get(gid) != old:
                self.previous.append(old)
                changed.append(old)
        self.revision += 1
        self.active, self.retained = groups, retained
        for old in changed:
            self.account.cancel_group_plan(old)
        if notify:
            self.account.changed()

    def confirm(self, client: "Client", ack: dict) -> None:
        fields(ack, "clientId membershipId groupId operationId")
        check(ack["clientId"] == client.name and all(identifier(k) for k in ack.values()))
        if self.retained.get(client.name) == ack:
            keep = dict(self.retained)
            del keep[client.name]
            self.commit(self.active, keep)

    def control(self, ticket: "Ticket", action: str, p: dict) -> dict:
        if action in ("sync.start", "sync.join"):
            return self.prepare(ticket, p)
        ref = p["target"]
        check(ref["kind"] == "group")
        member = p.get("member")
        if member and member["clientId"] == ticket.actor.name and "membershipId" in member:
            # An offline follower may report only its old, exact membership,
            # even if other devices joined in the meantime.
            group = self.active.get(ref["groupId"])
            check(group and self.member(group, ticket.actor.name) == member, "target_changed")
        else:
            group = self.resolve(ref)
        groups = deepcopy(self.active)
        gid = group["groupId"]
        if action == "sync.stop":
            del groups[gid]
        else:
            check(self.member(group, member["clientId"]) == member, "target_changed")
            if member == group["leader"]:
                return self.account.transfers.promote(ticket, group)
            self.remove(groups, gid, member["clientId"])
        self.commit(groups, self.retained)
        self.account.finish(ticket, True, groupId=gid, target=ref)
        return {"status": "completed", "groupId": gid}

    @staticmethod
    def remove(groups: dict, gid: str, name: str) -> None:
        g = groups[gid]
        if name == g["leader"]["clientId"] or len(g["members"]) == 1:
            del groups[gid]
        else:
            g["members"] = [m for m in g["members"] if m["clientId"] != name]
            g["groupRev"] += 1

    def prepare(self, ticket: "Ticket", p: dict) -> dict:
        a = self.account
        existing = self.resolve(p["target"]) if "target" in p else None
        leader = a.player(existing["leader"] if existing else p["leader"], "canSyncPlay")
        check(self.find(leader.name) == existing and not a.transfers.isolated(leader), "target_changed")
        check(leader.state and leader.state["queue"], "item_missing")
        if "playCommandId" in p:
            check(leader.state["playbackStatus"] == "playing" and
                  leader.last_play == (ticket.actor.sid, p["playCommandId"], leader.state["intentRev"]),
                  "target_changed")
        gid = existing["groupId"] if existing else uuid4().hex
        batch = Preparation(ticket, leader, gid, existing, a.clock() + 12, leader.relation_epoch)
        for ref in p["members"]:
            try:
                follower = a.player(ref, "canSyncPlay")
                check(follower != leader and not self.find(follower.name), "target_changed")
                check(not any(follower in b.waiting.values() for b in self.preparing.values()), "busy")
                check(len(batch.waiting) + (len(existing["members"]) if existing else 0) < 20,
                      "too_large")
            except Rejected as exc:
                batch.failed.append(dict(ref, code=exc.code))
                continue
            mid = uuid4().hex
            batch.waiting[mid] = follower
            batch.follower_epochs[mid] = follower.relation_epoch
            self.preparing[mid] = batch
            a.send(follower, "sync.prepare", {
                "groupId": gid, "groupRev": existing["groupRev"] + 1 if existing else 1,
                "leader": leader.ref, "membershipId": mid, "snapshot": leader.state,
                "effectiveAtServerMs": a.now() + 300,
            }, "command")
        self._finish(batch)
        return {"groupId": gid, "status": "preparing" if batch.waiting else "failed"}

    def _finish(self, batch: Preparation) -> None:
        if not batch.waiting:
            self.account.finish(batch.ticket, bool(batch.joined),
                                None if batch.joined else "prepare_failed", groupId=batch.group_id,
                                joined=batch.joined, failed=batch.failed)

    def ready(self, client: "Client", p: dict) -> dict:
        mid = p["membershipId"]
        batch = self.preparing.get(mid)
        check(batch and batch.waiting[mid] is client and batch.group_id == p["groupId"],
              "target_changed")
        leader, gid = batch.leader, batch.group_id
        if p["success"]:
            if not (
                self.account.current(leader) and self.account.current(batch.ticket.actor) and
                leader.relation_epoch == batch.leader_epoch and
                client.relation_epoch == batch.follower_epochs[mid] and
                self.find(leader.name) == batch.baseline and not self.find(client.name) and
                leader.state and leader.state["queue"] and not self.account.transfers.isolated(leader)
            ):
                self._expire(mid, batch, "target_changed")
                raise Rejected("target_changed")
            groups = deepcopy(self.active)
            group = groups.setdefault(gid, {"groupId": gid, "groupRev": 0,
                                            "leader": leader.ref, "members": []})
            member = dict(client.ref, membershipId=mid)
            group["members"].append(member)
            group["groupRev"] += 1
            keep = dict(self.retained)
            keep.pop(client.name, None)
            try:
                self.commit(groups, keep, notify=False)
            except Rejected as exc:
                self._expire(mid, batch, exc.code)
                raise
            batch.baseline = group
            batch.leader_epoch = leader.relation_epoch
            batch.joined.append(member)
        else:
            batch.failed.append(dict(client.ref, code=p.get("code", "prepare_failed")))
        del batch.waiting[mid], self.preparing[mid]
        self.account.changed()
        if p["success"]:
            self.push(group, leader.state, only=client)
        self._finish(batch)
        return {"membershipId": mid, "groupId": gid, "success": p["success"]}

    @staticmethod
    def confirmed(group: dict, leader: "Client") -> bool:
        s = leader.state
        return bool(s and leader.reported_epoch == leader.relation_epoch
                    and s.get("syncGroupId") == group["groupId"]
                    and s.get("syncRole") == "leader" and s.get("groupRev") == group["groupRev"])

    def plan(self, group: dict, leader: "Client", action: str, p: dict) -> Optional[Plan]:
        """Preview only deterministic operations on a confirmed leader queue."""
        s = leader.state
        if not self.confirmed(group, leader) or not s["queue"] or self.account.transfers.isolated(leader):
            return None
        now = self.account.now()
        effective = now + 300
        preview = dict(s, sampledAtServerMs=effective, intentRev=s["intentRev"] + 1)
        preview.pop("commandId", None)
        playing = s["playbackStatus"] == "playing"
        position = s["positionMs"]
        if playing:
            position += round(max(0, effective - s["sampledAtServerMs"]) * s["playbackRate"])
            duration = s["queue"][s["currentIndex"]].get("durationMs") or s.get("durationMs")
            if not duration or position >= duration or self.account.clock() - leader.reported > 5:
                # A completion or stale anchor can change which item is acted
                # on. Let the leader act first and route only its actual state.
                return None
        preview["positionMs"] = position
        if action in ("playback.play", "playback.pause"):
            preview["playbackStatus"] = "playing" if action == "playback.play" else "paused"
        elif action == "playback.seek":
            preview["positionMs"] = p["positionMs"]
        elif action == "playback.setRate":
            preview["playbackRate"] = p["playbackRate"]
        elif action in ("playback.next", "playback.prev", "queue.playItem"):
            if action == "queue.playItem":
                index = next(i for i, row in enumerate(s["queue"]) if row["itemId"] == p["itemId"])
                preview["playbackStatus"] = "playing"
            else:
                if not playing:
                    # Players differ on whether an explicit relative step
                    # resumes a paused queue. Use the leader's actual decision.
                    return None
                index = s["currentIndex"] + (1 if action == "playback.next" else -1)
                if not 0 <= index < len(s["queue"]) and s["repeatMode"] != "all":
                    return None
                index %= len(s["queue"])
            item = s["queue"][index]
            preview.update(currentIndex=index, currentItemId=item["itemId"], positionMs=0)
            preview.pop("durationMs", None)
            if item.get("durationMs"):
                preview["durationMs"] = item["durationMs"]
        else:
            return None
        peers = tuple(self.account.devices.get(ref["clientId"])
                      for ref in [group["leader"], *group["members"]])
        return Plan(group, dict(planId=uuid4().hex, basis=basis(s), effectiveAtServerMs=effective),
                    preview, self.account.clock() + 0.3, peers)

    def cancel(self, plan: Plan) -> None:
        if plan.cancelled:
            return
        plan.cancelled = True
        group = plan.group
        for ref, c in zip([group["leader"], *group["members"]], plan.connections):
            if not c or c.ref["deviceSessionId"] != ref["deviceSessionId"]:
                continue
            payload = {k: group[k] for k in ("groupId", "groupRev", "leader")}
            if "membershipId" in ref:
                payload["membershipId"] = ref["membershipId"]
            self.account.send(c, "sync.plan.cancel", dict(payload, planId=plan.fields["planId"]))

    def push(self, group: dict, anchor: dict, only: Optional["Client"] = None,
             plan: Optional[Plan] = None) -> None:
        # Only a joining follower needs preparation time for an already
        # running source. Ordinary authoritative observations apply now.
        timing = plan.fields if plan else {"effectiveAtServerMs": self.account.now() + (300 if only else 0)}
        for index, member in enumerate(group["members"], start=1):
            # A disconnect inside emit can cancel the plan midway through
            # this loop. Never send a preview after its cancellation.
            if plan and plan.cancelled:
                return
            c = plan.connections[index] if plan else self.account.devices.get(member["clientId"])
            if (c is None or (only and only is not c) or
                    c.ref["deviceSessionId"] != member["deviceSessionId"]):
                continue
            self.account.send(c, "sync.state.push", {
                "groupId": group["groupId"], "groupRev": group["groupRev"],
                "leader": group["leader"], "membershipId": member["membershipId"],
                "snapshot": anchor, **timing,
            })

    def resume(self, client: "Client", membership_id: Optional[str] = None) -> None:
        """Give a returning follower a baseline after its complete membership list."""
        if not self.account.current(client) or not client.supports("canSyncPlay"):
            return
        group = self.find(client.name)
        if not group:
            return
        ref = self.member(group, client.name)
        if ("membershipId" not in ref or ref["deviceSessionId"] != client.ref["deviceSessionId"]
                or (membership_id is not None and ref["membershipId"] != membership_id)):
            return
        leader = self.account.devices.get(group["leader"]["clientId"])
        if (not leader or leader.ref != group["leader"] or not leader.supports("canSyncPlay")
                or self.account.transfers.isolated(leader)):
            return
        if not self.confirmed(group, leader) or not leader.state["queue"]:
            self.account.send(leader, "device.state.request", {"target": leader.target})
            return
        self.push(group, leader.state, only=client)

    def report(self, client: "Client", p: dict, progress: bool) -> None:
        group = self.find(client.name)
        if not group or group["leader"] != client.ref:
            return
        if self.account.transfers.pending_detach(client):
            return
        if "detachedFrom" in p:
            if p["detachedFrom"] == self.scope(client) and p.get("queue") and not p.get("syncGroupId"):
                self.stop(group)
            return
        if not self.confirmed(group, client):
            return
        if not client.state["queue"]:
            self.stop(group)
        elif not progress:
            self.push(group, client.state)
        else:
            self.push(group, p)

    def stop(self, group: dict) -> None:
        groups = dict(self.active)
        if groups.get(group["groupId"]) == group:
            del groups[group["groupId"]]
            self.commit(groups, self.retained)

    def disconnected(self, client: "Client") -> None:
        for mid, b in list(self.preparing.items()):
            if b.leader is client or b.ticket.actor is client or b.waiting[mid] is client:
                self._expire(mid, b, "target_changed")

    def _expire(self, mid: str, batch: Preparation, code: str) -> None:
        follower = batch.waiting.pop(mid)
        del self.preparing[mid]
        batch.failed.append(dict(follower.ref, code=code))
        self._finish(batch)
        self.account.changed()

    def tick(self, now: float) -> None:
        for mid, b in list(self.preparing.items()):
            if b.expires <= now:
                self._expire(mid, b, "timeout")
