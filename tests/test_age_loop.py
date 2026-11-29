"""End-to-end tests for Task 12: full 3-Age (18-turn) loop, turn 6 set-aside, and race staging."""

import unittest
from collections import deque

from sevenwd.lobby import Member, room_id
from sevenwd.protocol import MessageType as M, Packet, decode, encode
from sevenwd.rules import legal_actions
from sevenwd.session import Session, card_commitment
from sevenwd.setup import load_database
from sevenwd.transport import ACK_DELAY


class FakeMesh:
    """Routes encoded UDP datagrams between real Session instances with controllable delays."""

    def __init__(self):
        self.now = 0.0
        self.sessions = {}
        self.endpoints = {}
        self.queue = deque()
        self.sent_packets = []
        self.delayed = []  # list of (predicate, raw_tuple)

    def clock(self):
        return self.now

    def make_emit(self, sender_id):
        source = self.endpoints[sender_id]

        def emit(raw, endpoint):
            packet = decode(raw)
            self.sent_packets.append((sender_id, endpoint, packet))
            target_id = next(pid for pid, ep in self.endpoints.items() if ep == endpoint)
            for pred in list(self.delayed):
                if pred(sender_id, target_id, packet):
                    self.delayed_packets.append((source, endpoint, raw))
                    return True
            self.queue.append((source, endpoint, raw))
            return True

        self.delayed_packets = []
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
            self.now += ACK_DELAY
            for sess in self.sessions.values():
                sess.tick(self.now)

    def release_delayed(self):
        self.delayed.clear()
        while self.delayed_packets:
            self.queue.append(self.delayed_packets.pop(0))
        self.flush()


class TestAgeLoop(unittest.TestCase):
    def _setup_ready_sessions(self):
        db = load_database()
        catalog = db.setup_catalog()
        sid = room_id("age-loop-test")
        manifest = {
            1: Member("1" * 32, "Alice", ("127.0.0.1", 6001), None),
            2: Member("2" * 32, "Bob", ("127.0.0.1", 6002), None),
            3: Member("3" * 32, "Cara", ("127.0.0.1", 6003), None),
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

    def test_early_valid_hand_pass_cannot_trigger_early_commit(self):
        mesh, sessions = self._setup_ready_sessions()
        by_seat = {sess.seat: sess for sess in sessions.values()}

        # Simulate upstream neighbor (seat 1 in Age 1 left-pass) delivering HAND_PASS(1, 1)
        # to seat 0 BEFORE seat 0 has committed its Turn 1 choice.
        upstream = by_seat[1]
        early_cards = list(upstream.hand[1:])
        pkt = Packet(
            M.HAND_PASS,
            0,
            room_id("age-loop-test"),
            upstream.peer_id,
            99,
            0,
            {"age": 1, "turn": 1, "cards": early_cards},
        )
        # Inject directly via _on_draft_message as a valid cross-channel arrival.
        by_seat[0]._on_draft_message(upstream.peer_id, M.HAND_PASS, pkt.payload, mesh.now)

        # Seat 0 staged the pass, did NOT commit early, and stayed on Age 1 Turn 1 with 7 cards.
        self.assertEqual(by_seat[0].inbound_pass, tuple(early_cards))
        self.assertIsNone(by_seat[0].pending_choice)
        self.assertEqual(by_seat[0].turn_commits, {})
        self.assertEqual((by_seat[0].age, by_seat[0].turn), (1, 1))
        self.assertEqual(len(by_seat[0].hand), 7)

        # Seat 0 can still make its normal Turn 1 choice and complete Turn 1 cleanly.
        for seat in (0, 1, 2):
            by_seat[seat].choose(by_seat[seat].hand[0], "DISCARD")
        mesh.flush()

        for seat in (0, 1, 2):
            self.assertEqual((by_seat[seat].age, by_seat[seat].turn), (1, 2))
            self.assertEqual(len(by_seat[seat].hand), 6)

    def test_cross_channel_race_stages_next_turn_and_next_age_commits(self):
        mesh, sessions = self._setup_ready_sessions()
        by_seat = {sess.seat: sess for sess in sessions.values()}

        # Delay HAND_PASS from seat 1 -> seat 0 on Turn 1 so seat 1 & 2 enter Turn 2
        # and broadcast CARD_COMMIT(1, 2) while seat 0 is still in Turn 1!
        seat1_pid = by_seat[1].peer_id
        seat0_pid = by_seat[0].peer_id
        mesh.delayed.append(
            lambda sender, target, pkt: sender == seat1_pid
            and target == seat0_pid
            and pkt.kind == M.HAND_PASS
        )

        for seat in (0, 1, 2):
            by_seat[seat].choose(by_seat[seat].hand[0], "DISCARD")
        mesh.flush()

        # Seat 1 and Seat 2 are now on Turn 2; Seat 0 is still waiting for Turn 1 HAND_PASS.
        self.assertEqual((by_seat[1].age, by_seat[1].turn), (1, 2))
        self.assertEqual((by_seat[2].age, by_seat[2].turn), (1, 2))
        self.assertEqual((by_seat[0].age, by_seat[0].turn), (1, 1))

        # Seat 1 and Seat 2 commit Turn 2 -> their CARD_COMMIT(1, 2) messages arrive at Seat 0 early!
        by_seat[1].choose(by_seat[1].hand[0], "DISCARD")
        by_seat[2].choose(by_seat[2].hand[0], "DISCARD")
        mesh.flush()

        # Seat 0 staged those Turn 2 commits without error.
        self.assertIn((1, 2), by_seat[0].staged_draft)

        # Now release the delayed HAND_PASS(1, 1) -> Seat 0 advances to Turn 2 and drains staged commits!
        mesh.release_delayed()
        self.assertEqual((by_seat[0].age, by_seat[0].turn), (1, 2))
        self.assertIn(seat1_pid, by_seat[0].turn_commits)
        self.assertIn(by_seat[2].peer_id, by_seat[0].turn_commits)

        # Seat 0 commits Turn 2 -> Turn 2 resolves across all 3 peers!
        by_seat[0].choose(by_seat[0].hand[0], "DISCARD")
        mesh.flush()
        for seat in (0, 1, 2):
            self.assertEqual((by_seat[seat].age, by_seat[seat].turn), (1, 3))

    def test_rejects_truly_invalid_phase_and_turn_messages(self):
        mesh, sessions = self._setup_ready_sessions()
        s1 = sessions[1]
        other_pid = 2

        # 1. Future turn > next step (Age 1 Turn 4 while at Age 1 Turn 1)
        s1._on_draft_message(
            other_pid,
            M.CARD_COMMIT,
            {"age": 1, "turn": 4, "commitment": "a" * 64},
            mesh.now,
        )
        # 2. Future age > next step (Age 2 Turn 1 while at Age 1 Turn 1)
        s1._on_draft_message(
            other_pid,
            M.CARD_COMMIT,
            {"age": 2, "turn": 1, "commitment": "b" * 64},
            mesh.now,
        )
        # 3. HAND_PASS from the wrong neighbor (in Age 1 pass is left, so sender must be right neighbor)
        wrong_neighbor_seat = (s1.seat - 1) % 3
        wrong_pid = s1.ring[wrong_neighbor_seat]
        s1._on_draft_message(
            wrong_pid,
            M.HAND_PASS,
            {"age": 1, "turn": 1, "cards": ["Altar"] * 6},
            mesh.now,
        )
        mesh.flush()

        out_of_phase = [
            pkt for sender, _, pkt in mesh.sent_packets
            if sender == 1 and pkt.kind == M.ERROR and pkt.payload["code"] == "OUT_OF_PHASE"
        ]
        self.assertEqual(len(out_of_phase), 6)
        self.assertEqual(s1.staged_draft, {})
        self.assertIsNone(s1.inbound_pass)

    def test_full_18_turn_three_age_loop_and_unplayed_final_card_earns_no_coins(self):
        mesh, sessions = self._setup_ready_sessions()
        by_seat = {sess.seat: sess for sess in sessions.values()}

        # Play all 3 Ages x 6 Turns = 18 turns.
        # On Age 1, build free 0-cost structures when available (without spending coins) and discard the rest,
        # so we can verify both retained structures across Ages and exact coin totals on Turn 6!
        built_in_age1 = {0: [], 1: [], 2: []}

        for expected_age in (1, 2, 3):
            for expected_turn in range(1, 7):
                expected_hand_size = 8 - expected_turn
                for seat in (0, 1, 2):
                    sess = by_seat[seat]
                    self.assertEqual(sess.setup_phase, "ready")
                    self.assertEqual((sess.age, sess.turn), (expected_age, expected_turn))
                    self.assertEqual(len(sess.hand), expected_hand_size)

                # Verify pass directions: Age 1 left, Age 2 right, Age 3 left.
                if expected_turn < 6:
                    prev_hands = {seat: list(by_seat[seat].hand) for seat in (0, 1, 2)}

                for seat in (0, 1, 2):
                    sess = by_seat[seat]
                    # In Age 1, pick a 0-coin BUILD if legal (to test structure retention), otherwise DISCARD.
                    chosen = None
                    if expected_age == 1:
                        for ch in legal_actions(sess.hand, sess.snapshot, seat):
                            if ch.action == "BUILD" and ch.payment.total_coins == 0:
                                chosen = ch
                                built_in_age1[seat].append(ch.card_id)
                                break
                    if chosen is None:
                        sess.choose(sess.hand[0], "DISCARD")
                    else:
                        sess.choose(chosen)

                mesh.flush()

                if expected_turn < 6:
                    for seat in (0, 1, 2):
                        # Age 1 & 3 pass left: seat receives from right neighbor ((seat + 1) % 3).
                        # Age 2 passes right: seat receives from left neighbor ((seat - 1) % 3).
                        source_seat = (seat - 1) % 3 if expected_age == 2 else (seat + 1) % 3
                        expected_received = [c for c in prev_hands[source_seat] if c in by_seat[seat].hand]
                        self.assertEqual(len(by_seat[seat].hand), expected_hand_size - 1)
                        self.assertEqual(len(expected_received), expected_hand_size - 1)

        # After 18 turns, all peers finished Age III cleanly.
        for seat in (0, 1, 2):
            sess = by_seat[seat]
            self.assertEqual(sess.setup_phase, "complete")
            self.assertEqual(sess.hand, ())
            self.assertEqual(len(sess.set_aside_cards), 3)  # 1 unplayed final card per Age

            # Verify Turn 6 sent HAND_PASS with cards: [].
            t6_passes = [
                pkt for sender, _, pkt in mesh.sent_packets
                if sender == sess.peer_id and pkt.kind == M.HAND_PASS and pkt.payload["turn"] == 6
            ]
            self.assertEqual(len(t6_passes), 3)
            for pkt in t6_passes:
                self.assertEqual(pkt.payload["cards"], [])

            # Prior structures from Age 1 are retained in final snapshot on every peer!
            for target_seat in (0, 1, 2):
                for card_id in built_in_age1[target_seat]:
                    self.assertIn(card_id, sess.snapshot.players[target_seat].built)

            # Unplayed final cards earned 0 coins:
            # Starting coins (3) + 3 coins per DISCARD action (and 0 coins for 0-cost BUILDs or Turn 6 unused cards).
            num_discards = sum(
                1 for e in sess.public_log if e["seat"] == seat and e["action"] == "DISCARD"
            )
            self.assertEqual(sess.snapshot.players[seat].coins, 3 + 3 * num_discards)

        # 18-turn transcript has 54 entries (18 turns x 3 peers) and is identical on every peer.
        self.assertEqual(len(by_seat[0].public_log), 54)
        self.assertEqual(by_seat[0].public_log, by_seat[1].public_log)
        self.assertEqual(by_seat[1].public_log, by_seat[2].public_log)


if __name__ == "__main__":
    unittest.main()
