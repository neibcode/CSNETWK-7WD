"""End-to-end tests for Task 10: discard-only turn integrated into Session."""

import json
import unittest
from collections import deque

from sevenwd.lobby import Member, room_id
from sevenwd.protocol import MessageType as M, decode
from sevenwd.session import Session, card_commitment, neighbor
from sevenwd.setup import load_database
from sevenwd.transport import ACK_DELAY


class FakeMesh:
    """Routes encoded UDP datagrams between real Session instances."""

    def __init__(self):
        self.now = 0.0
        self.sessions = {}
        self.endpoints = {}
        self.queue = deque()
        self.sent_packets = []
        self.hold_hand_passes = False
        self.held_passes = []

    def clock(self):
        return self.now

    def make_emit(self, sender_id):
        source = self.endpoints[sender_id]

        def emit(raw, endpoint):
            packet = decode(raw)
            self.sent_packets.append((sender_id, endpoint, packet))
            if self.hold_hand_passes and packet.kind == M.HAND_PASS:
                self.held_passes.append((source, endpoint, raw))
                return True
            self.queue.append((source, endpoint, raw))
            return True

        return emit

    def _has_pending_acks(self):
        return any(
            ch.ack_deadline is not None
            for sess in self.sessions.values()
            for ch in sess.transport.channels.values()
        )

    def flush(self):
        while True:
            while self.queue:
                source, endpoint, raw = self.queue.popleft()
                target_id = next(pid for pid, ep in self.endpoints.items() if ep == endpoint)
                packet = decode(raw)
                self.sessions[target_id].on_message(packet, source, self.now)
            if not self._has_pending_acks():
                break
            # Advance fake clock by ACK_DELAY so stop-and-wait channels flush bare ACKs.
            self.now += ACK_DELAY
            for sess in self.sessions.values():
                sess.tick(self.now)

    def release_passes(self):
        self.hold_hand_passes = False
        while self.held_passes:
            self.queue.append(self.held_passes.pop(0))
        self.flush()


class TestDraftTurn(unittest.TestCase):
    def _setup_ready_sessions(self):
        db = load_database()
        catalog = db.setup_catalog()
        sid = room_id("draft-test")
        manifest = {
            1: Member("1" * 32, "Alice", ("127.0.0.1", 5001), None),
            2: Member("2" * 32, "Bob", ("127.0.0.1", 5002), None),
            3: Member("3" * 32, "Cara", ("127.0.0.1", 5003), None),
        }
        mesh = FakeMesh()
        mesh.endpoints = {pid: m.endpoint for pid, m in manifest.items()}
        for pid in (1, 2, 3):
            mesh.sessions[pid] = Session(
                sid,
                pid,
                manifest,
                mesh.make_emit(pid),
                lambda _msg: None,
                clock=mesh.clock,
                catalog=catalog,
                db=db,
            )
        mesh.flush()
        for pid in (1, 2, 3):
            self.assertEqual(mesh.sessions[pid].setup_phase, "ready")
            self.assertEqual(len(mesh.sessions[pid].hand), 7)
        return mesh, mesh.sessions

    def test_three_peers_discard_end_to_end(self):
        mesh, sessions = self._setup_ready_sessions()
        initial_hands_by_seat = {
            sess.seat: list(sess.hand) for sess in sessions.values()
        }
        discarded_by_seat = {}

        for sess in sessions.values():
            card = sess.hand[0]
            discarded_by_seat[sess.seat] = card
            sess.choose(card, "DISCARD")
        mesh.flush()

        # Every peer advances to turn 2, holds 6 cards, and sees 6 coins for all 3 seats.
        for sess in sessions.values():
            self.assertEqual(sess.turn, 2)
            self.assertEqual(len(sess.hand), 6)
            for seat in (0, 1, 2):
                self.assertEqual(sess.snapshot.players[seat].coins, 6)

        # In Age 1, hands pass left (seat 0 -> 2, 1 -> 0, 2 -> 1).
        by_seat = {sess.seat: sess for sess in sessions.values()}
        self.assertEqual(list(by_seat[0].hand), initial_hands_by_seat[1][1:])
        self.assertEqual(list(by_seat[1].hand), initial_hands_by_seat[2][1:])
        self.assertEqual(list(by_seat[2].hand), initial_hands_by_seat[0][1:])

        # All peers agree on identical public logs with no discarded card identities.
        self.assertEqual(sessions[1].public_log, sessions[2].public_log)
        self.assertEqual(sessions[2].public_log, sessions[3].public_log)
        self.assertEqual(len(sessions[1].public_log), 3)

        log_text = json.dumps(sessions[1].public_log)
        for card in discarded_by_seat.values():
            self.assertNotIn(card, log_text)
        for entry in sessions[1].public_log:
            self.assertEqual(entry["action"], "DISCARD")
            self.assertNotIn("card_id", entry)

    def test_enforce_hand_pass_before_next_commit(self):
        mesh, sessions = self._setup_ready_sessions()
        mesh.hold_hand_passes = True

        for sess in sessions.values():
            sess.choose(sess.hand[0], "DISCARD")
        mesh.flush()

        # Cannot commit again until inbound/outbound hand pass completes.
        with self.assertRaises(RuntimeError):
            sessions[1].choose("Altar", "DISCARD")

        mesh.release_passes()
        self.assertEqual(sessions[1].turn, 2)
        sessions[1].choose(sessions[1].hand[0], "DISCARD")

    def test_build_commitment_mismatch_emits_error(self):
        mesh, sessions = self._setup_ready_sessions()
        s1 = sessions[1]
        other_pid = 2
        real_nonce = "aa" * 32
        commit = card_commitment("Altar", "BUILD", real_nonce)

        s1.choose(s1.hand[0], "DISCARD")
        s1._on_draft_message(other_pid, M.CARD_COMMIT, {"age": 1, "turn": 1, "commitment": commit})
        s1._on_draft_message(
            other_pid,
            M.CARD_REVEAL,
            {"age": 1, "turn": 1, "action": "BUILD", "card_id": "Baths", "nonce": real_nonce},
        )
        mesh.flush()
        errors = [
            pkt for sender, _, pkt in mesh.sent_packets
            if sender == 1 and pkt.kind == M.ERROR and pkt.payload["code"] == "COMMITMENT_MISMATCH"
        ]
        self.assertTrue(errors)
        self.assertNotIn(other_pid, s1.turn_reveals)

    def test_neighbor_wraps_around_live_seats(self):
        live = (0, 2, 5)
        self.assertEqual(neighbor(0, "left", live), 5)
        self.assertEqual(neighbor(0, "right", live), 2)
        self.assertEqual(neighbor(5, "right", live), 0)


if __name__ == "__main__":
    unittest.main()
