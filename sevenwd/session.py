"""Manifest-based HELLO discovery and chat."""

import time

from .lobby import JOIN_TIMEOUT, MIN_PLAYERS
from .protocol import MessageType as M
from .transport import Transport


COMMANDS = "Commands: peers, dm <peer-id> <text>, say <text>, verbose on|off, quit"


class Session:
    def __init__(self, session_id, peer_id, manifest, emit, output, *, clock=time.monotonic):
        self.peer_id = peer_id
        self.manifest = manifest
        self.output = output
        self.live = set(manifest)
        self.hello = set()
        self.hello_ack = set()
        self.deadline = clock() + JOIN_TIMEOUT
        self.established = False
        self.closed = False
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

    def _establish(self):
        self.established = True
        self.output("Session established. " + COMMANDS)

    def on_message(self, packet, source, now):
        if not self.established and now >= self.deadline:
            self.tick(now)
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
            elif kind in (M.DIRECT_MESSAGE, M.GROUP_MESSAGE) and sender in self.hello:
                label = "DM" if kind == M.DIRECT_MESSAGE else "Group"
                self.output(f"{label} from {sender} ({self.manifest[sender].name!r}): {body['text']!r}")
        if not self.established and self._connected() == self.live:
            self._establish()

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
                self._establish()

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
