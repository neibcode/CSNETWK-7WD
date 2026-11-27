import hashlib
import unittest

from sevenwd.lobby import Lobby, room_id
from sevenwd.protocol import MessageType as M, Packet


ROOM = room_id("test")
IDS = [f"{i:032x}" for i in range(1, 5)]
SOURCES = [("127.0.0.1", 10000 + i) for i in range(4)]


def presence(i):
    return dict(lobby_peer_id=IDS[i], display_name=f"Peer {i}", host="127.0.0.1", port=11000 + i)


def ack(ids):
    wire = ('["' + '","'.join(ids) + '"]').encode()
    return {"participants_hash": hashlib.sha256(wire).hexdigest()}


class LobbyTests(unittest.TestCase):
    def setUp(self):
        self.sent = []
        self.lobby = Lobby(ROOM, presence(0), lambda *msg: self.sent.append(msg), 0)

    def send(self, i, kind, body, now, room=ROOM):
        self.lobby.on_message(Packet(kind, 0, room, 65535, 0, 0, body), SOURCES[i], now)

    def populate(self, now=0):
        for i in (1, 2):
            self.send(i, M.LOBBY_PRESENCE, presence(i), now)

    def test_refresh_does_not_restart_quiet_timer_and_duplicate_ack_cannot_close(self):
        self.assertEqual(ROOM, hashlib.sha256(b"test").digest()[:16])
        self.populate()
        self.populate(2)
        self.lobby.tick(2.99)
        self.assertNotIn(M.LOBBY_START_VOTE, [kind for kind, _ in self.sent])
        self.lobby.tick(3)
        self.assertIn((M.LOBBY_START_VOTE, {"participants": IDS[:3]}), self.sent)
        for sender in (1, 1, 3):
            self.send(sender, M.LOBBY_START_ACK, ack(IDS[:3]), 3)
        self.assertIsNone(self.lobby.manifest)
        self.send(2, M.LOBBY_START_ACK, ack(IDS[:3]), 3)
        manifest = self.lobby.manifest
        self.assertEqual(list(manifest), [1, 2, 3])
        self.assertEqual(manifest[2].endpoint, ("127.0.0.1", 11001))

    def test_matching_vote_is_reacknowledged_even_after_local_close(self):
        self.populate()
        vote = {"participants": IDS[:3]}
        self.send(1, M.LOBBY_START_VOTE, vote, 3)
        self.assertIn((M.LOBBY_START_ACK, ack(IDS[:3])), self.sent)
        self.lobby.tick(3)
        self.populate(5)
        self.lobby.tick(6)
        self.assertEqual(self.sent.count((M.LOBBY_START_VOTE, vote)), 2)
        for i in (1, 2):
            self.send(i, M.LOBBY_START_ACK, ack(IDS[:3]), 6)
        self.assertIsNotNone(self.lobby.manifest)
        self.sent.clear()
        self.send(1, M.LOBBY_START_VOTE, vote, 7)
        self.assertEqual(self.sent, [(M.LOBBY_START_ACK, ack(IDS[:3]))])

    def test_all_peers_converge_after_lost_vote_and_ack(self):
        wire = []
        peers = [Lobby(ROOM, presence(i), lambda kind, body, i=i: wire.append((i, kind, body)), 0)
                 for i in range(3)]

        def round_at(now):
            for peer in peers:
                peer.tick(now)
            while wire:
                sender, kind, body = wire.pop(0)
                for i, peer in enumerate(peers):
                    if i == sender or (now == 3 and sender == 2 and i == 0 and
                                       kind in (M.LOBBY_START_VOTE, M.LOBBY_START_ACK)):
                        continue
                    peer.on_message(Packet(kind, 0, ROOM, 65535, 0, 0, body), SOURCES[sender], now)

        for now in (0, 2, 3):
            round_at(now)
        self.assertIsNone(peers[0].manifest)
        self.assertIsNotNone(peers[1].manifest)
        self.assertIsNotNone(peers[2].manifest)
        round_at(6)
        for peer in peers:
            self.assertEqual([m.lobby_id for m in peer.manifest.values()], IDS[:3])

    def test_closing_roster_recovers_with_late_arrival_and_missed_refresh(self):
        wire = []
        peers = [Lobby(ROOM, presence(i), lambda kind, body, i=i: wire.append((i, kind, body)), 0)
                 for i in range(3)]

        def exchange(now):
            for peer in peers:
                peer.tick(now)
            while wire:
                sender, kind, body = wire.pop(0)
                for i, peer in enumerate(peers):
                    if i == sender or (i == 0 and sender == 2 and now in (2, 3)):
                        continue
                    peer.on_message(Packet(kind, 0, ROOM, 65535, 0, 0, body), SOURCES[sender], now)

        for now in (0, 2, 3):
            exchange(now)
        self.assertIsNone(peers[0].manifest)
        self.assertTrue(all(peer.manifest is not None for peer in peers[1:]))
        peers[0].on_message(Packet(M.LOBBY_PRESENCE, 0, ROOM, 65535, 0, 0, presence(3)),
                            SOURCES[3], 3.5)
        for now in (4, 6):
            exchange(now)
        for peer in peers:
            self.assertIsNotNone(peer.manifest)
            self.assertEqual([m.lobby_id for m in peer.manifest.values()], IDS[:3])

    def test_membership_change_invalidates_acks_and_mismatched_vote_is_ignored(self):
        self.populate()
        self.lobby.tick(3)
        self.send(1, M.LOBBY_START_ACK, ack(IDS[:3]), 3)
        self.send(2, M.LOBBY_LEAVE, {"lobby_peer_id": IDS[2]}, 3.1)
        self.sent.clear()
        self.send(1, M.LOBBY_START_VOTE, {"participants": IDS[:3]}, 3.2)
        self.assertEqual(self.sent, [])
        self.populate(4)
        self.lobby.tick(7)
        self.send(2, M.LOBBY_START_ACK, ack(IDS[:3]), 7)
        self.assertIsNone(self.lobby.manifest)

    def test_stale_entries_and_other_rooms_do_not_count(self):
        self.populate()
        self.send(1, M.LOBBY_PRESENCE, presence(1), 6)
        self.lobby.tick(6)
        self.send(2, M.LOBBY_PRESENCE, presence(2), 6, room_id("other"))
        self.lobby.tick(9)
        self.assertNotIn(M.LOBBY_START_VOTE, [kind for kind, _ in self.sent])

    def test_two_peers_return_to_idle_at_timeout(self):
        for i in (0, 1):
            with self.subTest(i=i):
                sent = []
                lobby = Lobby(ROOM, presence(i), lambda *msg: sent.append(msg), 0)
                other = 1 - i
                lobby.on_message(Packet(M.LOBBY_PRESENCE, 0, ROOM, 65535, 0, 0, presence(other)),
                                 SOURCES[other], 119)
                lobby.tick(120)
                self.assertFalse(lobby.seeking)
                self.assertIsNone(lobby.manifest)
                self.assertEqual(sent[-1], (M.LOBBY_LEAVE, {"lobby_peer_id": IDS[i]}))

    def test_deadline_forces_one_vote_without_quiet_time(self):
        self.populate(119)
        self.lobby.tick(120)
        self.assertTrue(self.lobby.seeking)
        self.assertIn((M.LOBBY_START_VOTE, {"participants": IDS[:3]}), self.sent)
        self.lobby.tick(123)
        self.assertFalse(self.lobby.seeking)
        self.assertEqual(self.sent.count((M.LOBBY_START_VOTE, {"participants": IDS[:3]})), 1)

    def test_final_ack_must_arrive_before_deadline(self):
        for at in (122.99, 123):
            with self.subTest(at=at):
                self.setUp()
                self.populate(119)
                self.lobby.tick(120)
                self.send(1, M.LOBBY_START_ACK, ack(IDS[:3]), 122)
                self.send(2, M.LOBBY_START_ACK, ack(IDS[:3]), at)
                self.assertEqual(self.lobby.manifest is not None, at < 123)
