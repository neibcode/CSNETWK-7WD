"""Fake-clock mesh of real Session objects, with fault injection."""

from collections import deque
from dataclasses import replace

from sevenwd.lobby import Member, room_id
from sevenwd.protocol import decode, encode
from sevenwd.session import Session
from sevenwd.setup import load_database


class Mesh:
    def __init__(self, count=3, name="mesh-test"):
        self.now = 0.0
        self.count = count
        self.sessions = {}
        self.output = {i: [] for i in range(1, count + 1)}
        self.queue = deque()
        self.sent = []          # (sender_id, dest_endpoint, packet)
        self.silent = set()     # peers that neither send nor receive
        self.blocked = set()    # one-way (src, dst) links that drop everything
        self.tamper = None      # fn(sender_id, packet) -> packet | None
        self.hold = None        # fn(sender_id, dest_id, packet) -> bool
        self.held = []
        db = load_database()
        catalog = db.setup_catalog()
        manifest = {i: Member(f"{i:032x}", f"P{i}", ("127.0.0.1", 5000 + i), None)
                    for i in range(1, count + 1)}
        self.endpoints = {i: m.endpoint for i, m in manifest.items()}
        sid = room_id(name)
        for i in manifest:
            self.sessions[i] = Session(sid, i, manifest, self._emitter(i),
                                       self.output[i].append, clock=lambda: self.now,
                                       catalog=catalog, db=db)
        self.settle()

    def _dest(self, endpoint):
        return next(i for i, ep in self.endpoints.items() if ep == endpoint)

    def _emitter(self, sender):
        def emit(raw, endpoint):
            packet = decode(raw)
            if self.tamper is not None:
                changed = self.tamper(sender, packet)
                if changed is not packet:
                    packet = changed
                    raw = encode(packet)
            dest = self._dest(endpoint)
            self.sent.append((sender, endpoint, packet))
            if sender in self.silent or dest in self.silent or (sender, dest) in self.blocked:
                return True
            if self.hold is not None and self.hold(sender, dest, packet):
                self.held.append((sender, dest, raw))
                return True
            self.queue.append((sender, dest, raw))
            return True
        return emit

    def drain(self):
        while self.queue:
            sender, dest, raw = self.queue.popleft()
            if dest in self.silent:
                continue
            self.sessions[dest].on_message(decode(raw), self.endpoints[sender], self.now)

    def advance(self, seconds, step=0.05):
        end = self.now + seconds
        self.drain()
        while self.now < end - 1e-9:
            self.now += step
            for i, session in self.sessions.items():
                if i not in self.silent:
                    session.tick(self.now)
            self.drain()

    def settle(self, seconds=1.0):
        self.advance(seconds)

    def release(self):
        self.hold = None
        while self.held:
            sender, dest, raw = self.held.pop(0)
            self.queue.append((sender, dest, raw))
        self.settle()

    def play_turn(self, peers=None):
        for i in peers or self.sessions:
            session = self.sessions[i]
            session.choose(session.hand[0], "DISCARD")
        self.settle()

    def play_age(self):
        for _ in range(6):
            self.play_turn()

    def errors(self, sender=None, code=None):
        from sevenwd.protocol import MessageType as M
        return [p for s, _, p in self.sent
                if p.kind == M.ERROR and sender in (None, s) and not p.flags & 0x02  # skip retransmits
                and code in (None, p.payload["code"])]

    def sent_kinds(self, kind, sender=None):
        return [p for s, _, p in self.sent if p.kind == kind and sender in (None, s)]


def retag(packet, **payload):
    """Copy of `packet` with payload fields replaced (for tampering)."""
    return replace(packet, payload={**packet.payload, **payload})
