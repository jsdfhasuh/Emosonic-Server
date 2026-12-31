"""One registered account's V3 devices, authoritative snapshots and command ordering."""

import time
from collections import deque
from dataclasses import dataclass, field
from typing import Callable, Optional

from .strict_v2_runtime import request_fingerprint
from .v3_contract import COMMAND_FIELDS, PAGE_SIZE, Rejected, check, snapshot
from .v3_handoff import Transfers
from .v3_sync import Groups, Plan, basis


def identity(item: dict) -> dict:
    return {key: item[key] for key in ("clientId", "deviceSessionId")}


@dataclass(eq=False)
class Client:
    sid: str
    profile: dict
    state: Optional[dict] = None
    reported: float = 0
    progress_at: float = -1
    volume: dict = field(default_factory=dict)
    last_play: Optional[tuple] = None
    unclaimed_start: Optional[tuple] = None
    relation_epoch: int = 0
    reported_epoch: int = -1

    @property
    def name(self) -> str:
        return self.profile["clientId"]

    @property
    def ref(self) -> dict:
        return identity(self.profile)

    @property
    def target(self) -> dict:
        return dict(self.ref, kind="device")

    def role(self, name: str) -> bool:
        return name in self.profile["roles"]

    def supports(self, capability: str) -> bool:
        return self.role("player") and self.profile["capabilities"][capability]

    def summary(self, full: bool = False) -> dict:
        state = dict(self.state or {})
        if self.state is not None:
            queue = state["queue"]
            state["queueSize"] = len(queue)
            state["currentSongId"] = queue[state["currentIndex"]]["songId"] if queue else None
            if not full:
                del state["queue"], state["originalItemIds"]
        state.update(self.volume)
        if self.state is not None:
            state.setdefault("volume", None)
        return dict(self.profile, state=state)


@dataclass
class Ticket:
    actor: Client
    command_id: str
    fingerprint: str
    created: float
    reply: dict = field(default_factory=dict)
    result: Optional[dict] = None
    error: Optional[Rejected] = None
    cancelled_at: Optional[Client] = None


@dataclass
class Command:
    ticket: Ticket
    action: str
    payload: dict
    recipient: Client
    expires: float
    merge_key: Optional[tuple] = None
    sent: bool = False
    relation_epoch: int = 0
    prior_intent: int = -1
    plan: Optional[Plan] = None


class Account:
    """Invoked serially inside the Socket.IO boundary. Never waits for player I/O."""

    def __init__(self, name: str, emit: Callable, store: object,
                 clock: Callable = time.monotonic, wall: Callable = time.time) -> None:
        self.name = name
        self.emit = emit
        self.clock = clock
        self.wall = wall
        self.devices: dict[str, Client] = {}
        self.tickets: dict[tuple, Ticket] = {}
        self.commands: dict[Client, deque] = {}
        self.last_queued = None
        self.groups = Groups(self, store)
        self.transfers = Transfers(self)
        self.revision = self.groups.revision

    def now(self) -> int:
        return int(self.wall() * 1000)

    def send(self, client: Client, action: str, payload: dict, kind: str = "state") -> None:
        if self.current(client):
            self.emit(client.sid, kind, action, payload)

    def current(self, client: Client) -> bool:
        return self.devices.get(client.name) is client

    def player(self, ref: dict, capability: str = "canPlay") -> Client:
        client = self.devices.get(ref["clientId"])
        check(client is not None, "not_found")
        check(client.ref == identity(ref), "target_changed")
        check(client.supports(capability), "capability_unavailable")
        return client

    def attach(self, client: Client) -> None:
        previous = self.devices.get(client.name)
        if previous is not None:
            self.detach(previous, notify=False)
        self.devices[client.name] = client

    def detach(self, client: Client, notify: bool = True) -> None:
        if not self.current(client):
            return
        del self.devices[client.name]
        self.transfers.disconnected(client)
        self.groups.disconnected(client)
        for recipient, queue in list(self.commands.items()):
            for cmd in list(queue):
                # Already delivered work may still finish after its controller
                # disconnects. Do not overtake it or redirect the result.
                if recipient is client or (cmd.ticket.actor is client and not cmd.sent):
                    queue.remove(cmd)
                    if cmd.plan:
                        self.groups.cancel(cmd.plan)
                    self.finish(cmd.ticket, False, "target_changed")
            self._advance(recipient)
        if notify:
            self.changed()

    def listing(self, client: Optional[Client] = None, full: bool = False) -> dict:
        visible = client is None or client.role("controller")
        keep = self.groups.retained.get(client.name) if client else None
        pending = self.transfers.pending_for(client) if client else []
        if client:
            pending.extend(mid for mid, batch in self.groups.preparing.items()
                           if batch.waiting.get(mid) is client)
        return {
            "devices": [c.summary(full) for c in self.devices.values() if visible or c is client],
            "groups": [g for g in self.groups.active.values()
                       if visible or self.groups.member(g, client.name)],
            "retentions": [keep] if keep else [],
            "pending": pending,
            "complete": True,
            "revision": self.revision,
        }

    def changed(self) -> None:
        self.revision += 1
        revision = self.revision
        # Socket.IO can call on_disconnect synchronously inside emit. The
        # nested changed() then owns delivery of the newer list.
        for c in tuple(self.devices.values()):
            if revision != self.revision:
                return
            self.send(c, "device.list.changed", self.listing(c))
        for c, queue in list(self.commands.items()):
            if not queue or not queue[0].sent:
                self._advance(c)

    def query(self, client: Client, payload: dict) -> dict:
        if not payload:
            return self.listing(client)
        check("target" in payload)
        ref = payload["target"]
        if ref["kind"] == "group":
            group = self.groups.resolve(ref)
            check(client.role("controller") or self.groups.member(group, client.name), "forbidden")
            ref = group["leader"]
        else:
            check(client.role("controller") or client.ref == identity(ref), "forbidden")
        target = self.player(ref)
        if payload["target"]["kind"] == "group":
            check(not self.transfers.isolated(target), "target_changed")
        if target.state is None:
            self.send(target, "device.state.request", {"target": target.target})
            raise Rejected("not_found")
        snap = dict(target.state)
        check(payload.get("queueRev", snap["queueRev"]) == snap["queueRev"], "target_changed")
        total = len(snap["queue"])
        offset = payload.get("offset", 0)
        if "offset" in payload or "limit" in payload:
            limit = payload.get("limit", PAGE_SIZE)
            check("queueRev" in payload and limit > 0 and offset <= total)
            check(limit <= PAGE_SIZE, "too_large")
            for key in ("queue", "originalItemIds"):
                snap[key] = snap[key][offset:offset + limit]
        return dict(snapshot=snap, offset=offset, total=total, complete=offset + len(snap["queue"]) == total)

    def _new_baseline(self, client: Client, p: dict) -> bool:
        if (not client.role("player") or client.reported_epoch == client.relation_epoch or
                "queue" not in p or any(p.get(k) != v for k, v in client.ref.items())):
            return False
        group = self.groups.find(client.name)
        if not group:
            return not p.get("syncGroupId") and not p.get("syncRole")
        member = self.groups.member(group, client.name)
        role = "member" if "membershipId" in member else "leader"
        return (member["deviceSessionId"] == client.ref["deviceSessionId"]
                and p.get("syncGroupId") == group["groupId"] and p.get("syncRole") == role
                and p.get("groupRev") == group["groupRev"]
                and p.get("membershipId") == member.get("membershipId"))

    @staticmethod
    def _start_key(client: Client, p: dict) -> tuple:
        return (client.relation_epoch, p.get("queueRev"), p.get("intentRev"), p.get("currentItemId"))

    @staticmethod
    def _started(prior: dict, p: dict) -> bool:
        if p["intentRev"] != prior["intentRev"]:
            return p["intentRev"] > prior["intentRev"]
        if prior["playbackStatus"] == "idle":
            return p["queueRev"] > prior["queueRev"]
        return (prior["playbackStatus"] == "stopped" and p["queueRev"] == prior["queueRev"]
                and p.get("currentItemId") == prior["currentItemId"])

    def _local_start(self, client: Client, p: dict) -> bool:
        # Playback events can beat the controller's confirmation. The first
        # matching proof still belongs to the same start, not to a heartbeat.
        if (not client.state or not client.role("controller") or not client.role("player")
                or not p.get("commandId") or not p.get("queue") or p.get("playbackStatus") != "playing"
                or p.get("syncGroupId") or self.groups.find(client.name)
                or any(p.get(k) != v for k, v in client.ref.items())
                or type(p.get("intentRev")) is not int or type(p.get("queueRev")) is not int):
            return False
        return (self._started(client.state, p) or
                client.unclaimed_start == self._start_key(client, p))

    def rate_class(self, client: Client, action: str, p: dict) -> Optional[str]:
        """Classify using the current connection and the accepted playback state."""
        now = self.clock()
        if action == "device.state.report":
            keep = self.groups.retained.get(client.name)
            if self._new_baseline(client, p) or (keep and keep == p.get("retentionAck")):
                return "baselines"
            if self._local_start(client, p):
                return "local_play"
        elif action == "command.result":
            queue = self.commands.get(client)
            if (queue and queue[0].sent and queue[0].expires > now and
                    queue[0].ticket.command_id == p["commandId"] and
                    queue[0].ticket.actor.ref == p["source"]):
                return "receipts"
            release = self.transfers.releases.get((client, p["commandId"], p["source"]["clientId"]))
            if release and release[0] == p["source"] and release[1] > now:
                return "receipts"
        elif action == "sync.ready":
            batch = self.groups.preparing.get(p["membershipId"])
            if (batch and batch.expires > now and batch.group_id == p["groupId"] and
                    batch.waiting.get(p["membershipId"]) is client):
                return "receipts"
        elif action in ("handoff.complete", "sync.promoted"):
            promotion = action == "sync.promoted"
            move = self.transfers.moves.get(p["operationId" if promotion else "handoffId"])
            if (move and move.dispatched and move.target is client and move.expires > now and
                    move.promotion == promotion and (not promotion or
                    (p["membershipId"] == move.target_scope["membershipId"] and
                     p["groupId"] == move.target_scope["groupId"]))):
                return "receipts"
        return None

    def report(self, client: Client, payload: dict, *, direct: bool = False) -> dict:
        check(client.role("player"), "forbidden")
        p = dict(payload)
        ack = p.pop("retentionAck", None)
        before = client.state
        try:
            updated = snapshot(p, client.ref, before)
        except Rejected:
            if "queue" not in p and (not before or p.get("queueRev") != before["queueRev"]):
                self.send(client, "device.state.request", {"target": client.target})
            raise
        if ack is not None:
            self.groups.confirm(client, ack)
        if not updated["sampledAtServerMs"]:
            updated = dict(updated, sampledAtServerMs=self.now())
            p["sampledAtServerMs"] = updated["sampledAtServerMs"]
        local_start = direct and self._local_start(client, p)
        start_key = self._start_key(client, updated)
        if (not direct or not before or not updated["queue"]
                or updated.get("syncGroupId") or self.groups.find(client.name) or self.commands.get(client)):
            client.unclaimed_start = None
        elif local_start:
            client.last_play = (client.sid, p["commandId"], updated["intentRev"])
            client.unclaimed_start = None
        elif (not p.get("commandId") and (
                (updated["playbackStatus"] == "playing" and self._started(before, updated))
                or (before["playbackStatus"] == "idle" and updated["queueRev"] > before["queueRev"]))):
            # A native load can briefly report stopped and paused before
            # playing. Keep the same occurrence only while its intent survives.
            client.unclaimed_start = start_key
        elif client.unclaimed_start != start_key:
            client.unclaimed_start = None
        client.state = updated
        client.reported = self.clock()
        commands = self.commands.get(client)
        if direct and commands and commands[0].plan:
            cmd = commands[0]
            if (self.clock() < cmd.plan.due and p.get("commandId") != cmd.ticket.command_id
                    and basis(updated) != cmd.plan.fields["basis"]):
                self._cancel_plan(client, "target_changed")
        if self._new_baseline(client, p):
            client.reported_epoch = client.relation_epoch
        # Quarantine an independently started leader before it can publish the
        # new queue to the old group, including on the very first full report.
        self.transfers.report(client)
        if client.last_play and client.last_play[-1] != updated["intentRev"]:
            client.last_play = None
        progress = "queue" not in p and before is not None and all(
            updated.get(key) == before.get(key) for key in (
                "intentRev", "currentItemId", "playbackStatus", "playbackRate",
                "syncGroupId", "syncRole", "groupRev", "membershipId",
            )
        )
        if not progress or client.reported - client.progress_at >= 1:
            if progress:
                client.progress_at = client.reported
            for observer in tuple(self.devices.values()):
                if not self.current(client):
                    break
                if observer.role("controller") and observer is not client:
                    self.send(observer, "device.state.changed", p)
            if self.current(client):
                self.groups.report(client, p, progress)
                if "queue" in p:
                    self.transfers.leader_report(client)
        if commands is not None and (not commands or not commands[0].sent):
            self._advance(client)
        return {"stateSeq": updated["stateSeq"]}

    def volume(self, client: Client, p: dict) -> dict:
        check(client.supports("canSetVolume"), "capability_unavailable")
        check(client.ref == identity(p), "target_changed")
        seq = p.get("stateSeq", client.volume.get("volumeSeq", -1) + 1)
        check(seq > client.volume.get("volumeSeq", -1), "target_changed")
        client.volume.update(volume=p["volume"], volumeSeq=seq, volumeMeasuredAtMs=self.now())
        if "muted" in p:
            client.volume["muted"] = p["muted"]
        for observer in tuple(self.devices.values()):
            if not self.current(client):
                break
            if observer.role("controller"):
                self.send(observer, "device.volume.report",
                          dict(p, stateSeq=seq, volumeMeasuredAtMs=client.volume["volumeMeasuredAtMs"]))
        return {"stateSeq": seq}

    def handle(self, client: Client, action: str, p: dict) -> dict:
        check(self.current(client), "unauthorized")
        self.tick()
        if action == "device.list":
            return self.query(client, p)
        if action == "device.state.report":
            return self.report(client, p, direct=True)
        if action == "device.volume.report":
            return self.volume(client, p)
        if action == "command.result":
            return self.result(client, p)
        if action == "sync.ready":
            return self.groups.ready(client, p)
        if action in ("handoff.complete", "sync.promoted"):
            return self.transfers.complete(client, action, p)
        if action.startswith("handoff.offer."):
            return self.transfers.offer(client, action, p)
        check(client.role("controller") or (
            action == "sync.leave" and client.role("player") and
            (identity(p["member"]) == client.ref or
             (p["member"]["clientId"] == client.name and "membershipId" in p["member"]))
        ), "forbidden")
        key = (client.name, client.ref["deviceSessionId"], p["commandId"])
        fingerprint = request_fingerprint("command", action, p)
        old = self.tickets.get(key)
        if old:
            check(old.fingerprint == fingerprint)
            if old.error:
                raise old.error
            if old.result is not None:
                self.send(client, "command.result", old.result, "event")
            return old.reply
        ticket = Ticket(client, p["commandId"], fingerprint, self.clock())
        self.tickets[key] = ticket
        try:
            if action in COMMAND_FIELDS:
                reply = self.enqueue(ticket, action, p)
            else:
                self.last_queued = None
                if action == "handoff.start":
                    reply = self.transfers.start(ticket, p)
                else:
                    reply = self.groups.control(ticket, action, p)
            ticket.reply = dict(reply, commandId=ticket.command_id)
            return ticket.reply
        except Rejected as exc:
            ticket.error = exc
            raise

    def finish(self, ticket: Ticket, success: bool, code: Optional[str] = None, **data: object) -> None:
        if ticket.result is not None:
            return
        result = dict(data, source=ticket.actor.ref, commandId=ticket.command_id, success=success)
        if code:
            result["code"] = code
        ticket.result = result
        self.send(ticket.actor, "command.result", result, "event")

    def receiver(self, actor: Client, action: str, p: dict) -> Client:
        ref = p["target"]
        if action == "device.volume.set":
            check(ref["kind"] == "device")
            recipient = self.player(ref, "canSetVolume")
            check(p.get("targetGroup") == self.groups.scope(recipient), "target_changed")
            return recipient
        if ref["kind"] == "group":
            group = self.groups.resolve(ref, actor, action)
            recipient = self.player(group["leader"])
            check(not self.transfers.isolated(recipient), "target_changed")
        else:
            recipient = self.player(ref)
            check(not self.groups.find(recipient.name), "target_changed")
        cap = {"playback.seek": "canSeek", "playback.pause": "canPause"}.get(action, "canPlay")
        check(recipient.supports(cap), "capability_unavailable")
        if "offerId" in p:
            self.transfers.check_pause(actor, recipient, p)
        state = recipient.state
        if action == "queue.clear":
            check(state and p["queueRev"] == state["queueRev"], "target_changed")
        if "currentItemId" in p or action == "queue.insertNext":
            check(state and p.get("currentItemId") == state["currentItemId"], "item_missing")
        if "itemId" in p:
            ids = {i["itemId"] for i in state["queue"]} if state else set()
            check(p["itemId"] in ids and (p.get("beforeItemId") is None or
                  p["beforeItemId"] in ids), "item_missing")
        if action == "playback.play":
            check(state and state["queue"], "item_missing")
        return recipient

    def enqueue(self, ticket: Ticket, action: str, p: dict) -> dict:
        recipient = self.receiver(ticket.actor, action, p)
        cmd = Command(ticket, action, p, recipient, self.clock() + 12)
        cmd.relation_epoch = recipient.relation_epoch
        if action in ("playback.seek", "playback.setRate", "playback.setMode", "device.volume.set"):
            cmd.merge_key = (action, p["target"], p.keys(), p.get("currentItemId"), p.get("targetGroup"))
        queue = self.commands.setdefault(recipient, deque())
        if (queue and queue[0].plan and self.clock() < queue[0].plan.due
                and queue[0].action in ("playback.play", "queue.playItem")
                and action in ("playback.pause", "playback.seek", "playback.next", "playback.prev",
                               "queue.playItem", "queue.playNow", "queue.clear")):
            # A pending start must not reappear after the user changes their
            # mind. Relative steps themselves always stay ordered in the FIFO.
            self._cancel_plan(recipient, "superseded")
        if (len(queue) > 1 and cmd.merge_key and queue[-1] is self.last_queued and
                queue[-1].merge_key == cmd.merge_key):
            self.finish(queue.pop().ticket, False, "superseded")
        queue.append(cmd)
        self.last_queued = cmd
        if not queue[0].sent:
            self._advance(recipient)
        return {"status": "routed" if len(queue) == 1 else "queued"}

    def _cancel_plan(self, recipient: Client, code: str) -> None:
        cmd = self.commands[recipient].popleft()
        self.groups.cancel(cmd.plan)
        cmd.ticket.cancelled_at = recipient
        self.finish(cmd.ticket, False, code, target=cmd.payload["target"])

    def cancel_group_plan(self, group: dict) -> None:
        leader = self.devices.get(group["leader"]["clientId"])
        queue = self.commands.get(leader)
        if queue and queue[0].plan and queue[0].plan.group == group:
            self._cancel_plan(leader, "target_changed")

    def _advance(self, recipient: Client) -> None:
        queue = self.commands.get(recipient)
        while queue:
            cmd = queue[0]
            if cmd.sent:
                return
            try:
                check(self.current(cmd.ticket.actor) and self.current(recipient), "target_changed")
                if cmd.payload["target"]["kind"] == "device":
                    check(cmd.relation_epoch == recipient.relation_epoch, "target_changed")
                check(self.receiver(cmd.ticket.actor, cmd.action, cmd.payload) is recipient, "target_changed")
                routed = dict(cmd.payload, source=cmd.ticket.actor.ref)
                if cmd.payload["target"]["kind"] == "group":
                    group = self.groups.resolve(cmd.payload["target"], cmd.ticket.actor, cmd.action)
                    routed["target"] = dict(cmd.payload["target"], groupRev=group["groupRev"])
                    cmd.plan = self.groups.plan(group, recipient, cmd.action, routed)
                    if cmd.plan:
                        routed.update(cmd.plan.fields)
                if "offerId" in routed:
                    self.transfers.bind_pause(routed)
                cmd.sent = True
                if recipient.state:
                    cmd.prior_intent = recipient.state["intentRev"]
                cmd.expires = self.clock() + 12
                self.send(recipient, cmd.action, routed, "command")
                if cmd.plan:
                    self.groups.push(cmd.plan.group, cmd.plan.preview, plan=cmd.plan)
                return
            except Rejected as exc:
                queue.popleft()
                self.finish(cmd.ticket, False, exc.code)
        self.commands.pop(recipient, None)

    def result(self, client: Client, p: dict) -> dict:
        queue = self.commands.get(client)
        if not queue or queue[0].ticket.command_id != p["commandId"] or queue[0].ticket.actor.ref != p["source"]:
            cancelled = self.tickets.get((p["source"]["clientId"], p["source"]["deviceSessionId"],
                                          p["commandId"]))
            if cancelled and cancelled.cancelled_at is client:
                return {"commandId": p["commandId"]}
            return self.transfers.released(client, p)
        cmd = queue[0]
        if cmd.plan and not p["success"]:
            self.groups.cancel(cmd.plan)
        if cmd.plan and "snapshot" not in p:
            self.send(client, "device.state.request", {"target": client.target})
        cmd.plan = None
        fresh = False
        if "snapshot" in p:
            actual = snapshot(p["snapshot"], client.ref)
            if not client.state or actual["stateSeq"] > client.state["stateSeq"]:
                self.report(client, actual)
            fresh = (actual["stateSeq"] == client.state["stateSeq"] and
                     actual["queueRev"] == client.state["queueRev"] and
                     actual["intentRev"] == client.state["intentRev"])
        if not queue or queue[0] is not cmd:
            # A synchronous disconnect while publishing the result already
            # removed this ticket and notified the controller.
            return {"commandId": p["commandId"]}
        if (p["success"] and cmd.action == "queue.playNow" and client.state and
                client.state["playbackStatus"] == "playing" and
                client.state["intentRev"] > cmd.prior_intent and
                (fresh or client.state.get("commandId") == p["commandId"])):
            client.last_play = (cmd.ticket.actor.sid, p["commandId"], client.state["intentRev"])
        queue.popleft()
        self.finish(cmd.ticket, p["success"], p.get("code"), target=cmd.payload["target"],
                    **({"snapshot": client.state} if fresh else {}))
        self._advance(client)
        return {"commandId": p["commandId"]}

    def tick(self) -> None:
        now = self.clock()
        self.groups.tick(now)
        self.transfers.tick(now)
        for client, queue in list(self.commands.items()):
            if queue and queue[0].expires <= now:
                expired = queue.popleft()
                if expired.plan:
                    self.groups.cancel(expired.plan)
                self.finish(expired.ticket, False, "timeout")
                self.send(client, "device.state.request", {"target": client.target})
                self._advance(client)
        for key, ticket in list(self.tickets.items()):
            if now - ticket.created >= 120 and (ticket.result is not None or ticket.error):
                del self.tickets[key]
