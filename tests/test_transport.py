import socket
import unittest
from contextlib import redirect_stdout
from io import StringIO

from sevenwd.protocol import ACK, BARE_ACK, RETRANSMIT, MessageType as M, Packet, decode, encode
from sevenwd.transport import Transport, receive_datagram, send_datagram


SESSION = bytes(16)
ENDPOINTS = {i: ("127.0.0.1", 10000 + i) for i in range(1, 4)}


class ReliableTransportTests(unittest.TestCase):
    def setUp(self):
        self.now = 0.0
        self.wire = []
        self.peers = {
            i: Transport(SESSION, i, ENDPOINTS, lambda raw, endpoint, n=i:
                         self.wire.append((n, endpoint, raw)), clock=lambda: self.now)
            for i in ENDPOINTS
        }

    def deliver(self, index=0):
        src, dst, raw = self.wire.pop(index)
        return self.peers[dst[1] - 10000].on_datagram(raw, ENDPOINTS[src], self.now)

    def inject(self, recipient, sender, kind, *, flags=0, seq=0, ack=0, body=None, endpoint=None):
        raw = encode(Packet(kind, flags, SESSION, sender, seq, ack, body))
        return self.peers[recipient].on_datagram(raw, endpoint or ENDPOINTS[sender], self.now)

    def tick(self, peer, now):
        self.now = now
        return self.peers[peer].tick(now)

    def test_lost_ack_delivers_once_while_other_channel_advances(self):
        a = self.peers[1]
        a.send_to(2, M.HELLO, {})
        a.send_to(2, M.HELLO_ACK, {})
        self.assertEqual(len(self.wire), 1)
        first = decode(self.wire[0][2])
        self.assertEqual((first.seq, first.flags), (1, 0))
        self.assertEqual(self.deliver(), [first])
        self.tick(2, 0.049)
        self.assertEqual(self.wire, [])
        self.tick(2, 0.050)
        self.assertEqual(decode(self.wire.pop()[2]).kind, BARE_ACK)  # Drop the ACK.

        a.send_to(3, M.HELLO, {})
        self.assertEqual([p.seq for p in self.deliver()], [1])
        self.tick(3, 0.101)
        self.assertEqual(self.deliver(), [])
        self.assertEqual(self.wire, [])
        self.tick(1, 0.200)
        retry = decode(self.wire[0][2])
        self.assertEqual((retry.seq, retry.flags), (1, RETRANSMIT))
        self.assertEqual(self.deliver(), [])
        self.tick(2, 0.251)
        self.assertEqual(decode(self.wire[0][2]).ack, 1)
        self.assertEqual(self.deliver(), [])
        self.assertEqual([p.kind for p in self.deliver()], [M.HELLO_ACK])
        self.tick(2, 0.302)
        self.assertEqual(self.deliver(), [])
        self.tick(1, 1.0)
        self.assertEqual(self.wire, [])

    def test_piggyback_acks_but_data_still_gets_its_own_ack(self):
        self.peers[1].send_to(2, M.HELLO, {})
        self.assertEqual(len(self.deliver()), 1)
        self.peers[2].send_to(1, M.HELLO_ACK, {})
        packet = decode(self.wire[0][2])
        self.assertEqual((packet.kind, packet.flags, packet.ack), (M.HELLO_ACK, ACK, 1))
        self.assertEqual(self.deliver(), [packet])
        self.tick(2, 0.05)
        self.assertEqual(self.wire, [])
        self.tick(1, 0.05)
        self.assertEqual(decode(self.wire[0][2]).kind, BARE_ACK)
        self.assertEqual(self.deliver(), [])

    def test_out_of_order_data_is_released_in_order(self):
        self.assertEqual(self.inject(1, 2, M.HELLO_ACK, seq=2, body={}), [])
        self.tick(1, 0.05)
        self.assertEqual(decode(self.wire.pop()[2]).ack, 0)
        delivered = self.inject(1, 2, M.HELLO, seq=1, body={})
        self.assertEqual([packet.seq for packet in delivered], [1, 2])
        self.tick(1, 0.10)
        self.assertEqual(decode(self.wire.pop()[2]).ack, 2)

    def test_exhaustion_is_permanent_and_only_affects_one_sending_direction(self):
        a = self.peers[1]
        a.send_to(2, M.HELLO, {})
        a.send_to(2, M.HELLO_ACK, {})
        for now in (0.201, 0.602, 1.403, 3.004, 6.205):
            self.assertEqual(self.tick(1, now), [])
        self.assertEqual(self.tick(1, 9.406), [2])
        self.assertEqual([decode(raw).flags for _, _, raw in self.wire], [0] + [RETRANSMIT] * 5)
        self.wire.clear()
        self.inject(1, 2, BARE_ACK, flags=ACK, ack=1)
        self.assertFalse(a.send_to(2, M.HELLO, {}))
        self.assertEqual(self.wire, [])
        self.assertEqual(len(self.inject(1, 2, M.HELLO, seq=1, body={})), 1)
        self.tick(1, 9.46)
        self.assertEqual(decode(self.wire.pop()[2]).kind, BARE_ACK)
        a.broadcast(M.GROUP_MESSAGE, {"text": "hi"})
        self.assertEqual([to for _, to, _ in self.wire], [ENDPOINTS[3]])

    def test_ack_must_match_pending_sequence_and_source(self):
        self.peers[1].send_to(2, M.HELLO, {})
        self.wire.clear()
        self.inject(1, 2, BARE_ACK, flags=ACK, ack=1, endpoint=ENDPOINTS[3])
        self.inject(1, 2, BARE_ACK, flags=ACK, ack=2)
        self.tick(1, 0.2)
        self.assertEqual(decode(self.wire.pop()[2]).flags, RETRANSMIT)
        self.inject(1, 2, BARE_ACK, flags=ACK, ack=1)
        self.peers[1].send_to(2, M.HELLO_ACK, {})
        self.wire.clear()
        self.tick(1, 0.401)
        self.assertEqual(decode(self.wire.pop()[2]).seq, 2)

    def test_matching_pong_seeds_rto_without_reliable_traffic(self):
        a = self.peers[1]
        a.ping(2)
        self.assertEqual(decode(self.wire[0][2]).seq, 0)
        self.now = 0.125
        self.deliver()
        self.assertEqual(decode(self.wire[0][2]).flags, 0)
        self.now = 0.25
        self.deliver()
        self.tick(2, 0.5)
        self.tick(1, 0.5)
        self.assertEqual(self.wire, [])
        a.send_to(2, M.HELLO, {})
        self.wire.clear()
        self.tick(1, 0.7)
        self.assertEqual(self.wire, [])
        self.tick(1, 1.001)
        self.assertEqual(decode(self.wire.pop()[2]).flags, RETRANSMIT)
        self.inject(1, 2, BARE_ACK, flags=ACK, ack=1)
        a.send_to(2, M.HELLO_ACK, {})
        self.wire.clear()
        self.tick(1, 1.202)
        self.assertEqual(decode(self.wire.pop()[2]).seq, 2)

    def test_broadcast_targets_each_other_peer_and_disconnect_bypasses_arq(self):
        self.peers[1].broadcast(M.GROUP_MESSAGE, {"text": "hi"})
        self.assertEqual({to for _, to, _ in self.wire}, {ENDPOINTS[2], ENDPOINTS[3]})
        self.wire.clear()
        self.peers[1].broadcast(M.DISCONNECT, {"reason": "USER_QUIT"})
        self.assertEqual([decode(raw).seq for _, _, raw in self.wire], [0, 0])
        self.assertEqual([p.kind for p in self.deliver()], [M.DISCONNECT])
        self.assertEqual([p.kind for p in self.deliver()], [M.DISCONNECT])
        self.tick(2, 0.05)
        self.tick(3, 0.05)
        self.assertEqual(self.wire, [])

    def test_send_error_does_not_block_healthy_retries(self):
        a = self.peers[1]
        emit = a.emit
        a.send_to(2, M.HELLO, {})
        a.send_to(3, M.HELLO, {})
        self.wire.clear()

        def emit_except_peer_two(raw, endpoint):
            if endpoint == ENDPOINTS[2]:
                raise OSError("local send failed")
            emit(raw, endpoint)

        a.emit = emit_except_peer_two
        self.tick(1, 0.2)
        self.assertEqual([(to, decode(raw).flags) for _, to, raw in self.wire],
                         [(ENDPOINTS[3], RETRANSMIT)])

    def test_failed_piggyback_send_keeps_delivery_and_ack(self):
        a = self.peers[1]
        emit = a.emit
        a.send_to(2, M.HELLO, {})
        a.send_to(2, M.HELLO_ACK, {})
        self.wire.clear()

        def fail(raw, endpoint):
            raise OSError("local send failed")

        a.emit = fail
        delivered = self.inject(1, 2, M.HELLO, seq=1, flags=ACK, ack=1, body={})
        self.assertEqual([packet.seq for packet in delivered], [1])
        self.tick(1, 0.05)  # Standalone ACK also fails once.
        a.emit = emit
        self.tick(1, 0.101)
        ack = decode(self.wire.pop()[2])
        self.assertEqual((ack.kind, ack.ack), (BARE_ACK, 1))

    def test_escaped_chat_is_queued_in_order(self):
        text = "\x00" * 250 + "雪"
        self.peers[1].send_to(2, M.DIRECT_MESSAGE, {"text": text})
        self.assertEqual(len(self.wire), 1)
        received = self.deliver()
        self.tick(2, 0.05)
        self.deliver()  # ACK releases the next fragment.
        received += self.deliver()
        self.assertEqual([packet.seq for packet in received], [1, 2])
        self.assertEqual("".join(packet.payload["text"] for packet in received), text)

    def test_lost_ack_retry_uses_shared_udp_logging(self):
        with (socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sa,
              socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sb,
              redirect_stdout(StringIO()) as trace):
            for sock in (sa, sb):
                sock.bind(("127.0.0.1", 0))
                sock.settimeout(2)
            endpoints = {1: sa.getsockname(), 2: sb.getsockname()}
            a = Transport(SESSION, 1, endpoints,
                          lambda raw, to: send_datagram(sa, raw, to, True), clock=lambda: 0)
            b = Transport(SESSION, 2, endpoints,
                          lambda raw, to: send_datagram(sb, raw, to, True), clock=lambda: 0)
            a.send_to(2, M.HELLO, {})
            packet, sender = receive_datagram(sb, True)
            self.assertEqual(b.on_packet(packet, sender, 0), [packet])
            b.tick(0.05)
            self.assertEqual(receive_datagram(sa, True)[0].kind, BARE_ACK)  # Drop first ACK.
            a.tick(0.2)
            packet, sender = receive_datagram(sb, True)
            self.assertEqual(b.on_packet(packet, sender, 0.2), [])
            b.tick(0.25)
            packet, sender = receive_datagram(sa, True)
            self.assertEqual(a.on_packet(packet, sender, 0.25), [])
            a.tick(1)
            sent = [line for line in trace.getvalue().splitlines() if line.startswith("TX ")]
            self.assertEqual(len(sent), 4)
            self.assertIn("HELLO flags=0x02 seq=1", sent[2])
