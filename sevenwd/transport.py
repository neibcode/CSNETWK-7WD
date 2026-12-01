"""UDP wire I/O and peer transport."""

import socket
import time
from collections import deque
from copy import deepcopy
from dataclasses import dataclass, field, replace

from .protocol import ACK, BARE_ACK, MESSAGE_SPECS, RETRANSMIT, MessageType, Packet, decode, encode
from .protocol import split_chat, validate_payload


LOBBY_PORT = 7777
BROADCAST = ("255.255.255.255", LOBBY_PORT)
ACK_DELAY = 0.05
RTO_INIT = 0.2
RTO_MAX = 3.2
RETRY_MAX = 6
RECEIVE_WINDOW = 4


def _trace(direction, endpoint, packet):
    kind = "ACK" if packet.kind == BARE_ACK else packet.kind.name
    print(f"{direction} {endpoint[0]}:{endpoint[1]} {kind} "
          f"flags=0x{packet.flags:02x} seq={packet.seq} ack={packet.ack} "
          f"body={packet.payload!r}", flush=True)


def send_datagram(sock: socket.socket, raw, endpoint, verbose=False):
    try:
        sock.sendto(raw, endpoint)
    except OSError as exc:
        if verbose:
            print(f"TX {endpoint[0]}:{endpoint[1]} socket error: {exc}", flush=True)
        return False
    if verbose:
        _trace("TX", endpoint, decode(raw))
    return True


def receive_datagram(sock: socket.socket, verbose=False):
    try:
        raw, endpoint = sock.recvfrom(65535)
    except OSError as exc:
        if verbose:
            print(f"RX socket error: {exc}", flush=True)
        return None
    try:
        packet = decode(raw)
    except ValueError as exc:
        if verbose:
            print(f"RX {endpoint[0]}:{endpoint[1]} INVALID {len(raw)} bytes: {exc}", flush=True)
        return None
    if verbose:
        _trace("RX", endpoint, packet)
    return packet, endpoint


@dataclass
class Channel:
    endpoint: tuple[str, int]
    queue: deque = field(default_factory=deque)
    next_seq: int = 1
    received: int = 0
    buffered: dict[int, Packet] = field(default_factory=dict)
    pending: Packet | None = None
    ack_deadline: float | None = None
    retry_at: float = 0.0
    rto: float = RTO_INIT
    timeouts: int = 0
    failed: bool = False
    probe: tuple[int, float] | None = None
    rtt: float | None = None


class Transport:
    """ARQ for manifest peers. emit(raw, endpoint) returns False or raises OSError on send failure."""

    def __init__(self, session_id, sender_id, endpoints, emit, *, clock=time.monotonic,
                 ack_delay=None, rto_init=None, rto_max=None, retry_max=None):
        self.session_id = session_id
        self.sender_id = sender_id
        self.ack_delay = ACK_DELAY if ack_delay is None else ack_delay
        self.rto_init = RTO_INIT if rto_init is None else rto_init
        self.rto_max = RTO_MAX if rto_max is None else rto_max
        self.retry_max = RETRY_MAX if retry_max is None else retry_max
        self.channels = {peer: Channel(endpoint, rto=self.rto_init) for peer, endpoint in endpoints.items()
                         if peer != sender_id}
        self.emit = emit
        self.clock = clock
        self._last_ping = -1

    def _packet(self, kind, body, seq=0, flags=0, ack=0):
        return Packet(kind, flags, self.session_id, self.sender_id, seq, ack, body)

    def _emit(self, raw, endpoint):
        try:
            return self.emit(raw, endpoint) is not False
        except OSError:
            return False

    def _send_data(self, channel, packet):
        if channel.ack_deadline is not None:
            packet = replace(packet, flags=packet.flags | ACK, ack=channel.received)
        if self._emit(encode(packet), channel.endpoint):
            channel.ack_deadline = None

    def _start_next(self, channel, now):
        if channel.failed or channel.pending is not None or not channel.queue:
            return
        packet = replace(channel.queue.popleft(), seq=channel.next_seq)
        channel.next_seq += 1
        channel.pending = packet
        channel.retry_at = now + channel.rto
        self._send_data(channel, packet)

    def send_to(self, peer_id, kind, body):
        """Queue reliable data or send a best-effort game packet immediately."""
        spec = MESSAGE_SPECS[kind]
        if spec.phase == "lobby":
            raise ValueError("lobby traffic uses the broadcast socket path")
        channel = self.channels[peer_id]
        if channel.failed and spec.reliable:
            return False
        now = self.clock()
        if spec.reliable:
            bodies = [body]
            if kind in (MessageType.DIRECT_MESSAGE, MessageType.GROUP_MESSAGE):
                validate_payload(kind, body)
                bodies = [body | part for part in split_chat(kind, body["text"])]
            packets = [self._packet(kind, deepcopy(part)) for part in bodies]
            for packet in packets:
                encode(packet)  # Validate every fragment before queuing any.
            channel.queue.extend(packets)
            self._start_next(channel, now)
        else:
            raw = encode(self._packet(kind, body))
            if not self._emit(raw, channel.endpoint):
                return False
            if kind == MessageType.PING:
                channel.probe = (body["sent_at_ms"], now)
        return True

    def broadcast(self, kind, body):
        if MESSAGE_SPECS[kind].direction != "B":
            raise ValueError("not a broadcast message")
        return [peer_id for peer_id in self.channels if not self.send_to(peer_id, kind, body)]

    def ping(self, peer_id):
        self._last_ping = max(self._last_ping + 1, int(self.clock() * 1000))
        self.send_to(peer_id, MessageType.PING, {"sent_at_ms": self._last_ping})

    def on_datagram(self, raw, endpoint, now):
        try:
            packet = decode(raw)
        except ValueError:
            return []
        return self.on_packet(packet, endpoint, now)

    def on_packet(self, packet, endpoint, now):
        """Return newly deliverable packets from an already decoded datagram."""
        channel = self.channels.get(packet.sender_id)
        if (packet.session_id != self.session_id or channel is None
                or channel.endpoint != endpoint):
            return []
        kind = packet.kind
        if kind != BARE_ACK and not MESSAGE_SPECS[kind].reliable:
            if kind == MessageType.PING:
                pong = self._packet(MessageType.PONG, {"echo_sent_at_ms": packet.payload["sent_at_ms"]})
                self._emit(encode(pong), endpoint)
            elif kind == MessageType.PONG:
                if channel.probe is not None and packet.payload["echo_sent_at_ms"] == channel.probe[0]:
                    channel.rtt = now - channel.probe[1]
                    channel.probe = None
                    if channel.pending is None:
                        channel.rto = min(self.rto_max, max(self.rto_init, 2 * channel.rtt))
            return [packet]

        delivered = []
        if kind != BARE_ACK:
            if packet.seq == 0:
                return []
            if channel.received < packet.seq <= channel.received + RECEIVE_WINDOW:
                channel.buffered.setdefault(packet.seq, packet)
                while channel.received + 1 in channel.buffered:
                    channel.received += 1
                    delivered.append(channel.buffered.pop(channel.received))
            if channel.ack_deadline is None:
                channel.ack_deadline = now + self.ack_delay

        if (packet.flags & ACK and channel.pending is not None
                and packet.ack == channel.pending.seq):
            channel.pending = None
            channel.timeouts = 0
            channel.rto = self.rto_init
            self._start_next(channel, now)
        return delivered

    def tick(self, now):
        """Advance timers and return newly failed local sending directions."""
        failed = []
        for peer_id, channel in self.channels.items():
            if channel.pending is not None and now >= channel.retry_at:
                channel.timeouts += 1
                if channel.timeouts == self.retry_max:
                    channel.failed = True
                    channel.pending = None
                    channel.queue.clear()
                    failed.append(peer_id)
                else:
                    channel.rto = min(self.rto_max, 2 * channel.rto)
                    channel.retry_at = now + channel.rto
                    self._send_data(channel, replace(channel.pending, flags=RETRANSMIT))
            if channel.ack_deadline is not None and now >= channel.ack_deadline:
                ack = self._packet(BARE_ACK, None, flags=ACK, ack=channel.received)
                sent = self._emit(encode(ack), channel.endpoint)
                channel.ack_deadline = None if sent else now + self.ack_delay
        return failed