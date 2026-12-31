"""One-shot transfers and departure offers. Only group membership decisions persist."""

from copy import deepcopy
from dataclasses import dataclass, field, replace
from typing import Optional, TYPE_CHECKING
from uuid import uuid4

from .handoff_offers import DepartureOffer, event_offer_id, PENDING
from .v3_contract import Rejected, check, snapshot

if TYPE_CHECKING:
    from .v3_runtime import Account, Client, Ticket


def versions(p: dict) -> tuple:
    return p["queueRev"], p["intentRev"]


def same_queue(left: dict, right: dict) -> bool:
    return all(left[k] == right[k] for k in
               ("originalItemIds", "shuffle", "repeatMode", "playbackRate")) and (
        [(i["itemId"], i["songId"]) for i in left["queue"]] ==
        [(i["itemId"], i["songId"]) for i in right["queue"]]
    )


@dataclass
class Move:
    operation: str
    source: "Client"
    target: "Client"
    request: dict
    tickets: list
    source_scope: Optional[dict]
    target_scope: Optional[dict]
    baseline: Optional[tuple]
    expires: float
    promotion: bool = False
    dispatched: Optional[dict] = None
    before_leadership: Optional[dict] = None
    detached: bool = False
    requested: set = field(default_factory=set)
    epochs: tuple = field(init=False)

    def __post_init__(self) -> None:
        self.epochs = (self.source.relation_epoch, self.target.relation_epoch)

    @property
    def authorization(self) -> tuple:
        return self.request.get("offerId"), self.request.get("offerVersion")


@dataclass
class Invitation:
    item: DepartureOffer
    owner: "Client"
    source: "Client"
    source_epoch: int
    recipient: Optional["Client"] = None
    recipient_epoch: Optional[int] = None
    baseline: Optional[tuple] = None
    paused: bool = False


class Transfers:
    def __init__(self, account: "Account") -> None:
        self.a = account
        self.moves: dict[str, Move] = {}
        self.finished: dict[str, tuple] = {}
        self.releases: dict[tuple, tuple] = {}
        self.offers: dict[str, Invitation] = {}

    def pending_for(self, client: "Client") -> list:
        return [m.operation for m in self.moves.values() if m.target is client]

    def pending_detach(self, client: "Client") -> bool:
        return any(m.target is client and m.detached for m in self.moves.values())

    def isolated(self, client: "Client") -> bool:
        if self.pending_detach(client):
            return True
        # Expiry removes an operation, not evidence that this leader is playing
        # independently. Keep the old group out of its queue until a new full
        # report resolves the relationship.
        detached = client.state and client.state.get("detachedFrom")
        group = self.a.groups.find(client.name) if detached else None
        return bool(group and group["groupId"] == detached["groupId"] and
                    group["leader"] == client.ref)

    def start(self, ticket: "Ticket", p: dict) -> dict:
        a = self.a
        check(p["target"]["kind"] == "device")
        if p["source"]["kind"] == "group":
            source = a.player(a.groups.resolve(p["source"])["leader"], "canHandoff")
        else:
            source = a.player(p["source"], "canHandoff")
            check(not a.groups.find(source.name), "target_changed")
        target = a.player(p["target"], "canHandoff")
        check(target is not source and not self.isolated(source), "target_changed")
        s_scope, t_scope = a.groups.scope(source), a.groups.scope(target)
        check(p.get("targetGroup") == t_scope, "target_changed")
        if "snapshot" in p:
            check(ticket.actor is source, "forbidden")
            if not source.state or p["snapshot"].get("stateSeq") != source.state["stateSeq"]:
                a.report(source, p["snapshot"])
        if source.state is not None:
            check(versions(p) == versions(source.state) and source.state["queue"], "target_changed")
            check(any(i["itemId"] == p["currentItemId"] for i in source.state["queue"]), "item_missing")
        baseline = versions(target.state) if target.state is not None else None
        if "offerId" in p:
            offer = self.offers.get(p["offerId"])
            check(offer and offer.owner is ticket.actor, "not_found")
        for move in self.moves.values():
            if (move.source is source and move.source_scope == s_scope and
                    versions(move.request) == versions(p)):
                check(not move.promotion and move.target is target and move.target_scope == t_scope and
                      move.authorization == (p.get("offerId"), p.get("offerVersion")),
                      "busy", target=move.target.target)
                move.tickets.append(ticket)
                return {"handoffId": move.operation, "status": "merged"}
        if "offerId" in p:
            baseline = self._authorized(ticket.actor, p, source, target).baseline
        move = Move(uuid4().hex, source, target, p, [ticket], s_scope, t_scope,
                    baseline, a.clock() + 5)
        self.moves[move.operation] = move
        try:
            self._dispatch(move)
        except Rejected:
            del self.moves[move.operation]
            raise
        return {"handoffId": move.operation, "status": "sent" if move.dispatched else "waiting"}

    def promote(self, ticket: "Ticket", group: dict) -> dict:
        a = self.a
        leader = a.player(group["leader"], "canSyncPlay")
        check(leader.state and leader.state["queue"] and not self.isolated(leader), "target_changed")
        for move in self.moves.values():
            if move.source is leader and move.source_scope == a.groups.scope(leader):
                check(versions(move.request) != versions(leader.state), "busy", target=move.target.target)
        for member in group["members"]:
            candidate = a.devices.get(member["clientId"])
            if (candidate and candidate.supports("canSyncPlay") and
                    candidate.ref["deviceSessionId"] == member["deviceSessionId"]):
                break
        else:
            raise Rejected("capability_unavailable")
        request = dict(queueRev=leader.state["queueRev"], intentRev=leader.state["intentRev"])
        op = uuid4().hex
        scope = a.groups.scope(candidate)
        move = Move(op, leader, candidate, request, [ticket], a.groups.scope(leader),
                    scope, versions(candidate.state) if candidate.state else None,
                    a.clock() + 12, promotion=True)
        self.moves[op] = move
        if self._leader_report(move):
            self._promote(move)
        else:
            # sync.ready can win the race with the leader applying its new
            # membership. Pin this candidate and wait for the actual group
            # anchor instead of sending the old independent playback intent.
            move.before_leadership = leader.state
            a.send(leader, "device.state.request", {"target": leader.target})
        a.changed()
        return {"status": "preparing", "groupId": group["groupId"], "operationId": op}

    def _leader_report(self, m: Move) -> bool:
        return self.a.groups.confirmed(m.source_scope, m.source)

    def _promote(self, m: Move) -> None:
        self._scope(m)
        m.dispatched = m.source.state
        m.before_leadership = None
        self.a.send(m.target, "sync.promote", dict(
            m.target_scope, operationId=m.operation, snapshot=m.dispatched,
            effectiveAtServerMs=self.a.now() + 300,
        ), "command")

    def leader_report(self, client: "Client") -> None:
        for m in list(self.moves.values()):
            old = m.before_leadership
            if not old or client is not m.source or not self._leader_report(m):
                continue
            new = client.state
            # Only the first transition from independent playback can account
            # for one additional intent. A new song, command or seek wins.
            elapsed = max(0, new["sampledAtServerMs"] - old["sampledAtServerMs"])
            advance = elapsed * old["playbackRate"] + 1000 if old["playbackStatus"] == "playing" else 0
            try:
                check(new["queueRev"] == old["queueRev"] and same_queue(new, old)
                      and new["currentItemId"] == old["currentItemId"]
                      and new["playbackStatus"] == old["playbackStatus"]
                      and 0 <= new["positionMs"] - old["positionMs"] <= advance
                      and (not new.get("commandId") or new["commandId"] == old.get("commandId"))
                      and (new["intentRev"] == old["intentRev"] or
                           (not old.get("syncGroupId") and new["intentRev"] == old["intentRev"] + 1)),
                      "target_changed")
                m.request["intentRev"] = new["intentRev"]
                self._promote(m)
            except Rejected as exc:
                self._settle(m, False, exc.code)

    def _scope(self, m: Move) -> None:
        a = self.a
        check(a.current(m.source) and a.current(m.target), "target_changed")
        check(m.epochs == (m.source.relation_epoch, m.target.relation_epoch), "target_changed")
        check(m.source_scope == a.groups.scope(m.source) and
              m.target_scope == a.groups.scope(m.target), "target_changed")
        if m.source.state:
            check(versions(m.request) == versions(m.source.state) and m.source.state["queue"],
                  "target_changed")

    def _dispatch(self, m: Move) -> None:
        self._scope(m)
        a = self.a
        src, dest, p = m.source, m.target, m.request
        waiting = []
        if not src.state or (src.state["playbackStatus"] == "playing" and a.clock() - src.reported > 5):
            waiting.append(src)
        if not dest.state:
            waiting.append(dest)
        elif m.baseline is None:
            m.baseline = versions(dest.state)
        if waiting:
            for client in waiting:
                if client not in m.requested:
                    m.requested.add(client)
                    a.send(client, "device.state.request", {"target": client.target})
            return
        check(versions(dest.state) == m.baseline, "target_changed")
        check(any(i["itemId"] == p["currentItemId"] for i in src.state["queue"]), "item_missing")
        payload = {
            "handoffId": m.operation, "commandId": m.tickets[0].command_id,
            "source": p["source"], "target": dest.target, "snapshot": src.state,
            "targetQueueRev": m.baseline[0], "targetIntentRev": m.baseline[1],
        }
        if m.target_scope:
            payload["targetGroup"] = m.target_scope
        if "offerId" in p:
            invite = self._authorized(m.tickets[0].actor, p, src, dest)
            payload.update(offerId=p["offerId"], offerVersion=p["offerVersion"],
                           expiresAtMs=invite.item.wire["expiresAtMs"])
            self._change(invite, invite.item.change("started", handoffId=m.operation))
        m.dispatched = src.state
        m.expires = a.clock() + 12
        a.send(dest, "handoff.play", payload, "command")
        if m.target_scope:
            a.changed()

    def report(self, client: "Client") -> None:
        for m in list(self.moves.values()):
            if client not in (m.source, m.target):
                continue
            if m.dispatched is None and not m.promotion:
                try:
                    self._dispatch(m)
                except Rejected as exc:
                    self._settle(m, False, exc.code)
            elif client is m.target and m.target_scope and not m.promotion:
                if (not client.state.get("syncGroupId") and versions(client.state) != m.baseline
                        and same_queue(m.dispatched, client.state)):
                    m.detached = True

    def _check_continuation(self, m: Move, item_id: str) -> None:
        """Reject an impossible occurrence, without estimating a target's start time."""
        anchor = m.dispatched
        if item_id == anchor["currentItemId"]:
            return
        check(anchor["playbackStatus"] == "playing" and anchor["repeatMode"] != "one",
              "item_missing")
        index = anchor["currentIndex"]
        sequence = anchor["queue"][index:]
        if anchor["repeatMode"] == "all":
            sequence += anchor["queue"][:index]
        check(any(i["itemId"] == item_id for i in sequence), "item_missing")
        if m.source.state["currentItemId"] == item_id:
            return
        # The interval through receipt is an upper bound, never a start gate.
        # With unknown durations only the player has enough metadata to project.
        budget = anchor["positionMs"] + max(
            self.a.now() - anchor["sampledAtServerMs"], 0
        ) * anchor["playbackRate"]
        for item in sequence:
            if item["itemId"] == item_id:
                return
            duration = item.get("durationMs")
            if not duration:
                return
            budget -= duration
            check(budget >= 0, "item_missing")

    def _validate_success(self, m: Move, p: dict) -> Optional[dict]:
        check(p["saveResult"] in ("written", "equivalent"), "storage_failed")
        anchor = m.dispatched
        if not m.promotion:
            check(p["playing"] and "positionMs" in p and "itemId" in p, "prepare_failed")
            self._check_continuation(m, p["itemId"])
        before = m.target.state
        if "snapshot" in p:
            state = snapshot(p["snapshot"], m.target.ref)
            if before and state["stateSeq"] <= before["stateSeq"]:
                # A retry can follow newer progress. Accept proof of the same
                # adoption without writing its earlier position back.
                check(versions(state) == versions(before) and same_queue(state, before)
                      and state["currentItemId"] == before["currentItemId"]
                      and state["playbackStatus"] == before["playbackStatus"], "target_changed")
                state = before
            elif before:
                state = snapshot(state, m.target.ref, before)
            check(same_queue(anchor, state), "target_changed")
            if m.baseline is not None:
                check(state["intentRev"] > m.baseline[1], "target_changed")
            if m.promotion:
                self._check_continuation(m, state["currentItemId"])
                check((state["playbackStatus"] == "playing") ==
                      (anchor["playbackStatus"] == "playing"), "target_changed")
            else:
                check(state["playbackStatus"] == "playing" and
                      state["currentItemId"] == p["itemId"], "target_changed")
            return state
        check(not m.promotion, "prepare_failed")
        if before and m.baseline and versions(before) != m.baseline:
            check(same_queue(anchor, before) and before["intentRev"] == m.baseline[1] + 1,
                  "target_changed")
        return None

    def _adopt(self, m: Move) -> None:
        gs = self.a.groups
        groups = deepcopy(gs.active)
        keep = dict(gs.retained)
        # A newly saved adoption supersedes an older choice on this recipient.
        # It says nothing about whether the source received its earlier decision.
        keep.pop(m.target.name, None)
        if m.source_scope:
            gid = m.source_scope["groupId"]
            if m.promotion and len(groups[gid]["members"]) > 1:
                gs.remove(groups, gid, m.target.name)
                groups[gid]["leader"] = m.target.ref
            else:
                del groups[gid]
        if m.target_scope:
            scope = m.target_scope
            gid = scope["groupId"]
            if not m.promotion and gid in groups:
                gs.remove(groups, gid, m.target.name)
            if "membershipId" in scope:
                keep[m.target.name] = {
                    "clientId": m.target.name, "groupId": gid,
                    "membershipId": scope["membershipId"], "operationId": m.operation,
                }
        gs.commit(groups, keep, notify=False)

    def complete(self, client: "Client", action: str, p: dict) -> dict:
        promotion = action == "sync.promoted"
        op = p["operationId" if promotion else "handoffId"]
        if op in self.finished:
            recipient, _, response = self.finished[op]
            check(recipient is client, "not_found")
            return response
        m = self.moves.get(op)
        check(m and m.target is client and m.dispatched and m.promotion == promotion, "not_found")
        if promotion:
            check(p["groupId"] == m.target_scope["groupId"] and
                  p["membershipId"] == m.target_scope["membershipId"], "target_changed")
        if not p["success"]:
            return self._settle(m, False, p.get("code", "prepare_failed"))
        try:
            self._scope(m)
            if m.authorization[0]:
                invitation = self.offers.get(m.authorization[0])
                check(invitation and invitation.item.status == "started" and
                      invitation.item.wire["handoffId"] == op, "target_changed")
            accepted = self._validate_success(m, p)
            self._adopt(m)
        except Rejected as exc:
            self._settle(m, False, exc.code)
            raise
        if accepted:
            client.state = (accepted if accepted["sampledAtServerMs"]
                            else dict(accepted, sampledAtServerMs=self.a.now()))
            client.reported = self.a.clock()
        result = self._settle(m, True)
        release = dict(handoffId=op, commandId=m.tickets[0].command_id, target=m.source.target,
                       queueRev=m.request["queueRev"], intentRev=m.request["intentRev"],
                       source=client.ref)
        if m.source_scope:
            release["sourceGroup"] = m.source_scope
        self.releases[(m.source, release["commandId"], client.name)] = (
            client.ref, self.a.clock() + 12, self.a.groups.retained.get(m.source.name),
        )
        self.a.send(m.source, "handoff.release", release, "command")
        return result

    def released(self, client: "Client", p: dict) -> dict:
        key = (client, p["commandId"], p["source"]["clientId"])
        release = self.releases.get(key)
        check(release and release[0] == p["source"], "not_found")
        if "snapshot" in p:
            actual = snapshot(p["snapshot"], client.ref)
            if not client.state or actual["stateSeq"] > client.state["stateSeq"]:
                self.a.report(client, actual)
            if (release[2] and p["success"] and not actual["queue"] and
                    not client.state["queue"] and versions(actual) == versions(client.state)):
                self.a.groups.confirm(client, release[2])
        del self.releases[key]
        return {"commandId": p["commandId"]}

    def _settle(self, m: Move, success: bool, code: Optional[str] = None) -> dict:
        if self.moves.pop(m.operation, None) is None:
            return self.finished[m.operation][2]
        info = {"target": m.target.target}
        if m.promotion:
            info.update(operationId=m.operation, groupId=m.source_scope["groupId"])
        else:
            info.update(handoffId=m.operation)
        result = dict(info, success=success)
        if code:
            result["code"] = code
        self.finished[m.operation] = (m.target, self.a.clock() + 120, result)
        if m.authorization[0]:
            invite = self.offers.get(m.authorization[0])
            if invite and invite.item.status == "started":
                self._change(invite, invite.item.change("completed" if success else "failed"))
        if success or m.target_scope:
            self.a.changed()
        for ticket in m.tickets:
            self.a.finish(ticket, success, code, **info)
        if not success and (m.dispatched or code == "timeout"):
            self.a.send(m.target, "device.state.request", {"target": m.target.target})
            if m.target_scope and "membershipId" in m.target_scope:
                self.a.groups.resume(m.target, m.target_scope["membershipId"])
        return result

    def disconnected(self, client: "Client") -> None:
        for m in list(self.moves.values()):
            if client in (m.source, m.target):
                self._settle(m, False, "target_changed")
        for invite in self.offers.values():
            if invite.item.status not in PENDING:
                continue
            if invite.source is client:
                self._change(invite, invite.item.change("cancelled", reason="source_disconnected"))
            elif invite.recipient is client and invite.item.status == "ready":
                self._change(invite, invite.item.change("prompt", reason="connection_changed"))

    def tick(self, now: float) -> None:
        for m in list(self.moves.values()):
            if m.expires < now:
                self._settle(m, False, "timeout")
        for op, (_, end, _) in list(self.finished.items()):
            if end < now:
                del self.finished[op]
        for key, (_, end, _) in list(self.releases.items()):
            if end < now:
                del self.releases[key]
        wall = self.a.now()
        for oid, invite in list(self.offers.items()):
            if wall >= invite.item.wire["expiresAtMs"] + 120000:
                del self.offers[oid]
                continue
            item = invite.item.advance(wall)
            if item.status == "started" and wall >= item.wire["expiresAtMs"]:
                self._change(invite, item.change("expired"))
                move = self.moves.get(item.wire["handoffId"])
                if move:
                    self._settle(move, False, "timeout")
                continue
            if item is not invite.item:
                self._change(invite, item)

    def _change(self, invite: Invitation, item: DepartureOffer) -> None:
        invite.item = item
        a = self.a
        for key in ("controllerClientId", "targetClientId"):
            c = a.devices.get(item.wire[key])
            role = "controller" if key == "controllerClientId" else "player"
            if c and c.role(role):
                a.send(c, "handoff.offer.changed", {"offer": item.wire})

    def _source_ok(self, src: "Client", wire: dict) -> None:
        check(self.a.current(src) and src.ref["deviceSessionId"] == wire["sourceDeviceSessionId"]
              and src.name == wire["sourceClientId"] and not self.a.groups.find(src.name)
              and src.state and src.state["playbackStatus"] == "playing"
              and versions(src.state) == versions(wire)
              and src.state["currentItemId"] == wire["currentItemId"], "target_changed")

    def _authorized(self, actor: "Client", p: dict, src: "Client", dest: "Client") -> Invitation:
        invite = self.offers.get(p["offerId"])
        check(invite and invite.owner is actor, "not_found")
        item = invite.item
        check(item.status == "ready" and p["offerVersion"] == item.wire["offerVersion"]
              and self.a.now() < item.wire["readyUntilMs"] and invite.source is src
              and invite.source_epoch == src.relation_epoch and invite.recipient_epoch == dest.relation_epoch
              and invite.recipient is dest and dest.state and versions(dest.state) == invite.baseline
              and item.wire.get("targetGroup") == self.a.groups.scope(dest), "target_changed")
        self._source_ok(src, item.wire)
        return invite

    def check_pause(self, actor: "Client", recipient: "Client", p: dict) -> None:
        invite = self.offers.get(p["offerId"])
        check(invite and (actor is invite.owner or actor.name == invite.item.wire["targetClientId"]),
              "not_found")
        wire = invite.item.wire
        check(wire["status"] == "cancelled" and wire["offerVersion"] == p["offerVersion"]
              and "handoffId" not in wire and invite.source is recipient
              and invite.source_epoch == recipient.relation_epoch
              and not invite.paused and self.a.now() < wire["expiresAtMs"], "target_changed")
        self._source_ok(recipient, wire)

    def bind_pause(self, payload: dict) -> None:
        invite = self.offers[payload["offerId"]]
        invite.paused = True
        for key in ("queueRev", "intentRev", "currentItemId"):
            payload[key] = invite.item.wire[key]

    def offer(self, client: "Client", action: str, p: dict) -> dict:
        a = self.a
        now = a.now()
        if action == "handoff.offer.create":
            check(client.role("controller"), "forbidden")
            oid = event_offer_id(a.name, p["eventId"])
            existing = self.offers.get(oid)
            if existing:
                check(existing.owner.name == client.name, "not_found")
                return {"offer": existing.item.wire}
            check(0 <= now - p["confirmedAtMs"] <= 30000, "target_changed")
            check(p["targetClientId"] != p["sourceClientId"])
            source = a.devices.get(p["sourceClientId"])
            check(source and source.supports("canHandoff"), "not_found")
            self._source_ok(source, p)
            check(not any(i.item.status in PENDING | {"started"} and (
                i.source is source or i.item.wire["targetClientId"] == p["targetClientId"]
            ) for i in self.offers.values()), "busy")
            wire = dict(p)
            start = wire.pop("confirmedAtMs")
            wire.update(offerId=oid, offerVersion=1, controllerClientId=client.name,
                        createdAtMs=start, autoUntilMs=start + 20000, expiresAtMs=start + 120000,
                        status="waiting" if now < start + 20000 else "prompt")
            invite = Invitation(DepartureOffer(a.name, wire), client, source, source.relation_epoch)
            self.offers[oid] = invite
            self._change(invite, invite.item)
            return {"offer": wire}
        if "offerId" in p:
            invite = self.offers.get(p["offerId"])
        else:
            invite = next((i for i in reversed(self.offers.values()) if
                           i.item.wire["targetClientId"] == client.name and i.item.status in PENDING), None)
        if invite is None and action == "handoff.offer.get":
            return {"offer": None}
        check(invite is not None, "not_found")
        item = invite.item
        target = client.name == item.wire["targetClientId"] and client.role("player")
        check(target or (invite.owner.name == client.name and client.role("controller")), "not_found")
        if action == "handoff.offer.get":
            return {"offer": item.wire}
        check(item.wire["offerVersion"] == p["offerVersion"], "target_changed")
        if action == "handoff.offer.cancel":
            check(item.status in PENDING | {"started"}, "target_changed")
            updated = item.change("cancelled")
            self._change(invite, updated)
            if item.status == "started":
                move = self.moves.get(item.wire["handoffId"])
                if move:
                    self._settle(move, False, "target_changed")
            return {"offer": updated.wire}
        check(target and client.supports("canHandoff"), "forbidden")
        decision = p["decision"]
        if decision in ("auto", "user"):
            check(invite.source_epoch == invite.source.relation_epoch, "target_changed")
            self._source_ok(invite.source, item.wire)
            check(client.state and "queueRev" in p and "intentRev" in p and "outputRoute" in p
                  and versions(p) == versions(client.state)
                  and a.groups.scope(client) == p.get("targetGroup"), "target_changed")
            check(p["outputRoute"] in ("trustedBluetooth", "bluetooth", "speaker", "headphones"))
            if decision == "auto":
                check(not a.groups.find(client.name) and client.state["playbackStatus"] != "playing"
                      and p["outputRoute"] == "trustedBluetooth"
                      and now < item.wire["autoUntilMs"], "target_changed")
            if decision == "user" and item.status == "waiting":
                # Explicit approval is one transition. Reuse the inherited r22
                # prompt logic without publishing an intermediate version.
                item = replace(item, wire=dict(item.wire, status="prompt"))
        try:
            updated = item.respond(decision, dict(client.ref, connectionNonce=client.sid), now)
        except ValueError as exc:
            raise Rejected("target_changed") from exc
        if decision in ("auto", "user"):
            invite.baseline = versions(client.state)
            invite.recipient = client
            invite.recipient_epoch = client.relation_epoch
            if p.get("targetGroup"):
                updated.wire["targetGroup"] = p["targetGroup"]
            else:
                updated.wire.pop("targetGroup", None)
        self._change(invite, updated)
        return {"offer": updated.wire}
