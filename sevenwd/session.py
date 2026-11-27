"""Manifest-based HELLO discovery and chat."""

import secrets
import time
from hashlib import sha256

from .lobby import JOIN_TIMEOUT, MIN_PLAYERS
from .protocol import MessageType as M
from .setup import build_deck, deal_age, derive_ring, derive_seed, select_guilds, wonder_assignments
from .transport import Transport


COMMANDS = "Commands: peers, dm <peer-id> <text>, say <text>, verbose on|off, quit"
SEED_TIMEOUT = 10


class Session:
    def __init__(self, session_id, peer_id, manifest, emit, output, *, clock=time.monotonic,
                 catalog=None, both_sides=False):
        self.peer_id = peer_id
        self.manifest = manifest
        self.output = output
        self.live = set(manifest)
        self.hello = set()
        self.hello_ack = set()
        self.deadline = clock() + JOIN_TIMEOUT
        self.established = False
        self.closed = False
        self.catalog = catalog
        self.both_sides = both_sides
        self.setup_phase = None
        self.setup_deadline = 0
        self.seed_messages = {kind: {} for kind in (M.SEED_COMMIT, M.SEED_REVEAL, M.RING_CONFIRM)}
        self.ring = ()
        self.hand = ()
        self.transport = Transport(session_id, peer_id, {i: m.endpoint for i, m in manifest.items()},
                                   emit, clock=clock)
        output("Manifest " + self._describe(manifest))
        output(f"Local peer {peer_id}; connecting...")
        for other in self.transport.channels:
            self.transport.send_to(other, M.HELLO, {})

    def _describe(self, ids):
        return ", ".join(f"{i}={self.manifest[i].name!r}@{self.manifest[i].endpoint[0]}:"
                         f"{self.manifest[i].endpoint[1]}" for i in sorted(ids))

    def _connected(self):
        return {self.peer_id} | (self.hello & self.hello_ack & self.live)

    def _remove(self, peer_id):
        self.live.remove(peer_id)
        self.transport.channels.pop(peer_id)
        self.output(f"Peer {peer_id} disconnected.")

    def _establish(self, now):
        self.established = True
        self.output("Session established. " + COMMANDS)
        if self.catalog is not None:
            self.nonce = secrets.token_bytes(32)
            self.setup_phase, self.setup_deadline = M.SEED_COMMIT, now + SEED_TIMEOUT
            self._broadcast_setup(M.SEED_COMMIT, {"commitment": sha256(self.nonce).hexdigest()})
            self._advance_setup(now)

    def _broadcast_setup(self, kind, body):
        self.seed_messages[kind][self.peer_id] = body
        self.transport.broadcast(kind, body)

    def _setup_error(self, code, peer_id, detail):
        self.output(f"{code} from peer {peer_id}: {detail}")
        # No seat exists during commit/reveal; use the zero-based manifest index.
        seat = self.ring.index(peer_id) if self.ring else peer_id - 1
        self.transport.broadcast(M.ERROR, {"code": code, "offending_peer": seat, "detail": detail})

    def _advance_setup(self, now):
        while not self.closed and self.setup_phase in self.seed_messages:
            kind = self.setup_phase
            messages = self.seed_messages[kind]
            if kind == M.RING_CONFIRM:
                for peer_id in sorted(self.live & messages.keys()):
                    if any(messages[peer_id][key] != value for key, value in self.wonders[peer_id].items()):
                        self._setup_error("RING_MISMATCH", peer_id, "Seat or Wonder differs from local derivation")
                        self.close("PROTOCOL_VIOLATION", "Opening deal aborted: ring mismatch.")
                        return
            missing = self.live - messages.keys()
            if missing and now < self.setup_deadline:
                return
            if kind == M.RING_CONFIRM and missing:
                for peer_id in sorted(missing):
                    self._setup_error("TIMEOUT", peer_id, "Missing RING_CONFIRM")
                self.close("TIMEOUT", "Opening deal aborted: ring confirmation timed out.")
                return
            for peer_id in sorted(missing):
                self._setup_error("TIMEOUT", peer_id, f"Missing {kind.name}")
                self._remove(peer_id)
            if kind == M.SEED_REVEAL:
                commits = self.seed_messages[M.SEED_COMMIT]
                nonces = {i: bytes.fromhex(messages[i]["nonce"]) for i in self.live}
                for peer_id, nonce in sorted(nonces.items()):
                    if sha256(nonce).hexdigest() != commits[peer_id]["commitment"]:
                        self._setup_error("COMMITMENT_MISMATCH", peer_id, "Seed reveal differs from commitment")
                        self._remove(peer_id)
            if len(self.live) < MIN_PLAYERS:
                self.close("QUORUM_LOST", "Opening deal aborted: fewer than three live peers.")
                return
            if kind == M.SEED_COMMIT:
                self.setup_phase, self.setup_deadline = M.SEED_REVEAL, now + SEED_TIMEOUT
                self._broadcast_setup(M.SEED_REVEAL, {"nonce": self.nonce.hex()})
            elif kind == M.SEED_REVEAL:
                self.seed = derive_seed({i: nonces[i] for i in self.live})
                self.ring = derive_ring(self.seed, self.live)
                boards = wonder_assignments(self.seed, self.catalog.boards, len(self.live),
                                            both_sides=self.both_sides)
                self.wonders = {i: {"seat": seat, "wonder_board": board, "wonder_side": side}
                                for seat, (i, (board, side)) in enumerate(zip(self.ring, boards, strict=True))}
                self.guilds = select_guilds(self.seed, self.catalog.guilds, len(self.live))
                self.setup_phase, self.setup_deadline = M.RING_CONFIRM, now + SEED_TIMEOUT
                self._broadcast_setup(M.RING_CONFIRM, self.wonders[self.peer_id])
            else:
                deck = build_deck(1, len(self.ring), counts=self.catalog.counts)
                self.hand = deal_age(deck, self.seed, 1)[self.ring.index(self.peer_id)]
                self.setup_phase = "ready"
                self.output("Age I hand: " + ", ".join(self.hand))

    def on_message(self, packet, source, now):
        if not self.established and now >= self.deadline:
            self.tick(now)
        if now >= self.setup_deadline:
            self._advance_setup(now)
        if self.closed:
            return
        for message in self.transport.on_packet(packet, source, now):
            sender, kind, body = message.sender_id, message.kind, message.payload
            if kind == M.HELLO:
                self.hello.add(sender)
                self.transport.send_to(sender, M.HELLO_ACK, {})
            elif kind == M.HELLO_ACK:
                self.hello_ack.add(sender)
            elif kind == M.DISCONNECT:
                self._remove(sender)
                if len(self.live) < MIN_PLAYERS:
                    self.close("QUORUM_LOST", "Session aborted: fewer than three live peers.")
                    return
                if self.setup_phase == M.RING_CONFIRM:
                    self.close("PROTOCOL_VIOLATION", "Opening deal aborted: peer left during ring confirmation.")
                    return
            elif kind in self.seed_messages and self.catalog is not None:
                self.seed_messages[kind].setdefault(sender, body)
            elif kind in (M.DIRECT_MESSAGE, M.GROUP_MESSAGE) and sender in self.hello:
                label = "DM" if kind == M.DIRECT_MESSAGE else "Group"
                self.output(f"{label} from {sender} ({self.manifest[sender].name!r}): {body['text']!r}")
        if not self.established and self._connected() == self.live:
            self._establish(now)
        self._advance_setup(now)

    def tick(self, now):
        if self.closed:
            return
        for peer_id in self.transport.tick(now):
            self.output(f"Reliable channel to peer {peer_id} failed.")
        if not self.established and now >= self.deadline:
            for peer_id in sorted(self.live - self._connected()):
                self._remove(peer_id)
            if len(self.live) < MIN_PLAYERS:
                self.close("QUORUM_LOST", "Join timed out: fewer than three live peers.")
            else:
                self._establish(now)
        self._advance_setup(now)

    def close(self, reason="USER_QUIT", status="Session closed."):
        if not self.closed:
            self.transport.broadcast(M.DISCONNECT, {"reason": reason})
            self.closed = True
            self.output(status)

    def on_command(self, command):
        parts = command.split(maxsplit=2)
        if not parts:
            return
        verb = parts[0]
        if parts == ["peers"]:
            self.output("Peers " + self._describe(self.live))
        elif parts == ["quit"]:
            self.close()
        elif verb in ("dm", "say"):
            if not self.established or self.closed:
                self.output("Chat requires an established session.")
                return
            peer_id = None
            if verb == "dm":
                if len(parts) != 3 or parts[1] not in {str(i) for i in self.transport.channels}:
                    self.output("Usage: dm <other live peer-id> <text>")
                    return
                peer_id = int(parts[1])
                text = parts[2]
            else:
                words = command.split(maxsplit=1)
                if len(words) != 2:
                    self.output("Usage: say <text>")
                    return
                text = words[1]
            if len(text.encode("utf-8", errors="surrogatepass")) > 1000:
                self.output("Chat is limited to 1000 UTF-8 bytes.")
                return
            try:
                if peer_id is None:
                    for skipped in self.transport.broadcast(M.GROUP_MESSAGE, {"text": text}):
                        self.output(f"Reliable channel to peer {skipped} failed.")
                elif not self.transport.send_to(peer_id, M.DIRECT_MESSAGE, {"text": text}):
                    self.output(f"Reliable channel to peer {peer_id} failed.")
            except ValueError:
                self.output("Chat text is not valid UTF-8.")
