import unittest

from sevenwd.lobby import Member
from sevenwd.protocol import MessageType as M, Packet, decode
from sevenwd.session import Session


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
