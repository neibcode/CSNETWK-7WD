import unittest
from unittest.mock import patch

from sevenwd.lobby import Member
from sevenwd.protocol import MessageType as M, Packet, decode
from sevenwd.session import Session
from sevenwd.setup import SetupCatalog


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.now = 0
        self.wire = []
        self.manifest = {i: Member(f"{i:032x}", f"Peer {i}", ("127.0.0.1", 10000 + i), None)
                         for i in range(1, 5)}
        self.output = {i: [] for i in self.manifest}

    def peer(self, peer_id, manifest=None):
        return Session(bytes(16), peer_id, manifest or self.manifest,
                       lambda raw, endpoint: self.wire.append((raw, endpoint)),
                       self.output[peer_id].append, clock=lambda: self.now)

    def drain(self, peers):
        while self.wire:
            raw, endpoint = self.wire.pop(0)
            packet = decode(raw)
            i = endpoint[1] - 10000
            if i in peers:
                peers[i].on_message(packet, self.manifest[packet.sender_id].endpoint, self.now)

    def advance(self, peers, now):
        self.now = now
        for peer in peers.values():
            peer.tick(now)
        self.drain(peers)

    def test_timeout_aborts_below_quorum_and_announces_disconnect(self):
        peers = {i: self.peer(i) for i in (1, 2)}
        self.drain(peers)
        self.advance(peers, 0.05)
        self.assertFalse(peers[1].established)
        peers[1].on_command("say too early")
        self.assertEqual(self.wire, [])
        self.now = 10
        peers[1].tick(self.now)
        self.assertTrue(peers[1].closed)
        self.assertIn(M.DISCONNECT, [decode(raw).kind for raw, _ in self.wire])

    def test_timeout_keeps_three_live_peers_without_renumbering(self):
        peers = {i: self.peer(i) for i in (1, 3, 4)}
        self.drain(peers)
        self.advance(peers, 0.05)
        self.assertFalse(any(peer.established for peer in peers.values()))
        self.advance(peers, 10)
        for peer in peers.values():
            self.assertTrue(peer.established)
            self.assertEqual(peer.live, {1, 3, 4})
        peers[1].on_command("say hello")
        self.assertEqual({endpoint for _, endpoint in self.wire},
                         {self.manifest[i].endpoint for i in (3, 4)})

    def test_join_ack_must_arrive_before_deadline(self):
        manifest = {i: self.manifest[i] for i in (1, 2, 3)}
        for at in (9.99, 10):
            with self.subTest(at=at):
                self.now = 0
                a = self.peer(1, manifest)
                for sender in (2, 3):
                    endpoint = manifest[sender].endpoint
                    a.on_message(Packet(M.HELLO, 0, bytes(16), sender, 1, 0, {}), endpoint, 1)
                    a.on_message(Packet(M.HELLO_ACK, 0, bytes(16), sender, 2, 0, {}),
                                 endpoint, at if sender == 3 else 1)
                self.assertEqual(a.established, at < 10)
                self.assertEqual(a.closed, at >= 10)

    def test_chat_uses_established_channels_and_does_not_change_membership(self):
        manifest = {i: self.manifest[i] for i in (1, 2, 3)}
        peers = {i: self.peer(i, manifest) for i in manifest}
        self.drain(peers)
        self.advance(peers, 0.05)
        self.assertTrue(all(p.established for p in peers.values()))
        peers[1].on_command("dm 2 only Bob")
        peers[1].on_command("say for everyone")
        self.drain(peers)
        self.advance(peers, 0.101)
        self.advance(peers, 0.152)
        self.advance(peers, 0.203)
        self.assertIn("DM from 1 ('Peer 1'): 'only Bob'", self.output[2])
        self.assertFalse(any("only Bob" in line for line in self.output[3]))
        for i in (2, 3):
            self.assertIn("Group from 1 ('Peer 1'): 'for everyone'", self.output[i])
            self.assertEqual(peers[i].live, {1, 2, 3})
        peers[1].on_command("say " + "雪" * 334)
        self.assertEqual(self.wire, [])
        self.assertIn("Chat is limited to 1000 UTF-8 bytes.", self.output[1])

    def test_group_chat_reports_skipped_failed_channel(self):
        manifest = {i: self.manifest[i] for i in (1, 2, 3)}
        peers = {i: self.peer(i, manifest) for i in manifest}
        self.drain(peers)
        self.advance(peers, 0.05)
        self.advance(peers, 0.101)
        self.advance(peers, 0.152)
        a = peers[1]
        a.on_command("dm 2 lost")
        self.wire.clear()
        for now in (0.36, 0.77, 1.58, 3.19, 6.40, 9.61):
            self.now = now
            a.tick(now)
        self.wire.clear()
        self.output[1].clear()
        a.on_command("say still reaching peer three")
        self.assertEqual([to for _, to in self.wire], [manifest[3].endpoint])
        self.assertIn("Reliable channel to peer 2 failed.", self.output[1])


class OpeningDealTests(unittest.TestCase):
    def setUp(self):
        self.now = 0
        self.wire = []
        self.sent = []
        self.manifest = {i: Member(f"{i:032x}", f"Peer {i}", ("127.0.0.1", 10000 + i), None)
                         for i in range(1, 5)}
        counts = dict.fromkeys("ABCDEFGHIJKLMNOPQRSTU", (1,) * 5)
        counts["V"] = (0, 7, 14, 21, 28)
        self.catalog = SetupCatalog({1: counts}, tuple("ABCDEFG"), tuple("abcdefghij"))

    def make_peers(self, count):
        manifest = {i: self.manifest[i] for i in range(1, count + 1)}

        def emit(raw, endpoint):
            item = (decode(raw), endpoint[1] - 10000)
            self.wire.append(item)
            self.sent.append(item)

        peers = {}
        for i in manifest:
            # Draw the nonce when the session enters the ceremony, not on construction.
            peers[i] = Session(bytes(16), i, manifest, emit, lambda text: None,
                               clock=lambda: self.now, catalog=self.catalog)
        return peers

    def exchange(self, peers, *, reverse=False, exclude=None):
        for step in range(12):
            while self.wire:
                packet, dest = self.wire.pop(-1 if reverse else 0)
                if exclude is None or not exclude(packet):
                    with patch("sevenwd.session.secrets.token_bytes", return_value=bytes([dest]) * 32):
                        peers[dest].on_message(packet, self.manifest[packet.sender_id].endpoint, self.now)
            self.now += 0.06
            for peer in peers.values():
                peer.tick(self.now)

    def test_three_peers_deal_the_same_fixture_with_different_delivery_orders(self):
        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                peers = self.make_peers(3)
                self.exchange(peers, reverse=reverse)
                self.assertEqual({i: "".join(p.hand) for i, p in peers.items()},
                                 {1: "MLHSPUT", 2: "NFKDCGJ", 3: "BQIAERO"})
                self.assertEqual({p.ring for p in peers.values()}, {(3, 2, 1)})
                allowed = {0, M.HELLO, M.HELLO_ACK, M.SEED_COMMIT, M.SEED_REVEAL, M.RING_CONFIRM}
                self.assertLessEqual({p.kind for p, _ in self.sent}, allowed)

    def test_missing_commit_expires_without_revealing_below_quorum(self):
        peers = self.make_peers(3)
        self.exchange(peers, exclude=lambda p: p.sender_id == 3 and p.kind == M.SEED_COMMIT)
        before = {p.kind for p, _ in self.sent if p.sender_id == 1}
        self.assertNotIn(M.SEED_REVEAL, before)
        for peer in peers.values():
            peer.tick(11)
        self.assertTrue(peers[1].closed)
        self.assertEqual(peers[1].hand, ())

    def test_bad_reveal_emits_commitment_mismatch(self):
        peers = self.make_peers(3)
        self.exchange(peers, exclude=lambda p: p.sender_id == 3 and p.kind == M.SEED_REVEAL)
        for target in (1, 2):
            peers[target].on_message(Packet(M.SEED_REVEAL, 0, bytes(16), 3, 4, 0,
                                             {"nonce": "00" * 32}), self.manifest[3].endpoint, self.now)
        self.assertTrue(peers[1].closed)
        self.assertIn("COMMITMENT_MISMATCH",
                      [p.payload["code"] for p, _ in self.sent if p.kind == M.ERROR])

    def test_wrong_ring_confirmation_stops_dealing(self):
        peers = self.make_peers(3)
        self.exchange(peers, exclude=lambda p: p.sender_id == 3 and p.kind == M.RING_CONFIRM)
        peers[1].on_message(Packet(M.RING_CONFIRM, 0, bytes(16), 3, 5, 0,
                                   {"seat": 0, "wonder_board": "F", "wonder_side": "A"}),
                            self.manifest[3].endpoint, self.now)
        self.assertTrue(peers[1].closed)
        self.assertEqual(peers[1].hand, ())
        self.assertIn("RING_MISMATCH", [p.payload["code"] for p, _ in self.sent if p.kind == M.ERROR])

    def test_ring_mismatch_reported_without_waiting_for_other_confirmations(self):
        peers = self.make_peers(4)
        self.exchange(peers, exclude=lambda p: p.kind == M.RING_CONFIRM and p.sender_id in (3, 4))
        peers[1].on_message(Packet(M.RING_CONFIRM, 0, bytes(16), 3, 5, 0,
                                   {"seat": 6, "wonder_board": "F", "wonder_side": "A"}),
                            self.manifest[3].endpoint, self.now)
        self.assertTrue(peers[1].closed)
        self.assertIn("RING_MISMATCH", [p.payload["code"] for p, _ in self.sent if p.kind == M.ERROR])

    def test_reveal_timeout_keeps_three_contributors(self):
        peers = self.make_peers(4)
        self.exchange(peers, exclude=lambda p: p.sender_id == 4 and p.kind == M.SEED_REVEAL)
        self.assertFalse(peers[1].ring)
        self.now = 11
        for i in (1, 2, 3):
            peers[i].tick(self.now)
        self.exchange(peers, exclude=lambda p: p.sender_id == 4)
        for i in (1, 2, 3):
            self.assertEqual(peers[i].live, {1, 2, 3})
            self.assertEqual(peers[i].ring, (3, 2, 1))
            self.assertEqual(len(peers[i].hand), 7)
