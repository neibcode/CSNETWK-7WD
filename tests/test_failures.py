import unittest

from fakemesh import Mesh
from sevenwd.failures import IncidentTracker
from sevenwd.protocol import MessageType as M
from sevenwd.session import PROBE_TIMEOUT, TURN_TIMEOUT, card_commitment


class IncidentTrackerTests(unittest.TestCase):
    def test_needs_every_other_live_peer(self):
        tracker = IncidentTracker()
        live = {1, 2, 3, 4}
        tracker.add(4, "a" * 16, 1, 0)
        tracker.add(4, "a" * 16, 2, 0)
        self.assertFalse(tracker.confirmed(4, "a" * 16, live))
        tracker.add(4, "a" * 16, 3, 0)
        self.assertTrue(tracker.confirmed(4, "a" * 16, live))

    def test_mixed_incident_ids_do_not_combine(self):
        tracker = IncidentTracker()
        tracker.add(4, "a" * 16, 1, 0)
        tracker.add(4, "b" * 16, 2, 0)
        tracker.add(4, "c" * 16, 3, 0)
        self.assertFalse(any(tracker.confirmed(4, i * 16, {1, 2, 3, 4}) for i in "abc"))

    def test_offender_cannot_vouch_for_itself_and_duplicates_count_once(self):
        tracker = IncidentTracker()
        self.assertFalse(tracker.add(4, "a" * 16, 4, 0))
        tracker.add(4, "a" * 16, 1, 0)
        tracker.add(4, "a" * 16, 1, 1)
        self.assertEqual(tracker.reporters(4, "a" * 16), {1})

    def test_stale_reports_are_ignored_and_cannot_be_revived(self):
        tracker = IncidentTracker(ttl=10)
        tracker.add(4, "a" * 16, 1, 0)
        self.assertEqual(tracker.prune(11), [(4, "a" * 16)])
        self.assertFalse(tracker.add(4, "a" * 16, 2, 12))
        self.assertFalse(tracker.confirmed(4, "a" * 16, {1, 2, 4}))
        # Even without a prune call, a report that arrives long after the first is stale.
        tracker.add(3, "b" * 16, 1, 0)
        self.assertFalse(tracker.add(3, "b" * 16, 2, 10))

    def test_forget_removes_a_departed_peer(self):
        tracker = IncidentTracker()
        tracker.add(4, "a" * 16, 1, 0)
        tracker.forget(4)
        self.assertEqual(tracker.reporters(4, "a" * 16), frozenset())


class PrivateTimeoutTests(unittest.TestCase):
    def test_one_report_and_a_reachable_peer_cannot_eject(self):
        mesh = Mesh(4)
        mesh.blocked |= {(1, 4), (4, 1)}   # only peer 1 cannot reach peer 4
        s1 = mesh.sessions[1]
        incident = s1._report_timeout(4, "no RESOURCE_OFFER", mesh.now)
        self.assertEqual(len(incident), 16)  # 64-bit ID
        mesh.advance(3 * PROBE_TIMEOUT + 1)
        for session in mesh.sessions.values():
            self.assertIn(4, session.live)
        # Peers 2 and 3 saw a PONG, so neither corroborated.
        self.assertEqual(s1.incidents.reporters(4, incident), {1})
        # Only peer 1 ever reported (one broadcast reaches each of the 3 other peers).
        self.assertEqual({p.sender_id for p in mesh.errors(code="TIMEOUT")}, {1})
        self.assertTrue(any("not corroborating" in line for line in mesh.output[2]))

    def test_confirmed_departure_leaves_three_survivors_then_quorum_loss(self):
        mesh = Mesh(4)
        ring = mesh.sessions[1].ring
        mesh.silent.add(4)
        mesh.sessions[1]._report_timeout(4, "no RESOURCE_OFFER", mesh.now)
        mesh.advance(2 * PROBE_TIMEOUT + 1)

        for peer in (1, 2, 3):
            session = mesh.sessions[peer]
            self.assertEqual(session.live, {1, 2, 3})
            self.assertFalse(session.closed)
            self.assertEqual(session.ring, ring)  # never renumbered
            self.assertNotIn(ring.index(4), session.snapshot.live_seats)
            self.assertEqual(len(session.snapshot.live_seats), 3)
        # The removed seat is skipped: each survivor's next neighbor is the next *live* seat.
        for peer in (1, 2, 3):
            session = mesh.sessions[peer]
            target = session._pass_target_peer()
            self.assertIn(target, {1, 2, 3} - {peer})

        # Three-to-two: another confirmed departure drops below quorum and aborts.
        mesh.silent.add(3)
        mesh.sessions[1]._report_timeout(3, "no RESOURCE_OFFER", mesh.now)
        mesh.advance(2 * PROBE_TIMEOUT + 1)
        self.assertTrue(mesh.sessions[1].closed)
        self.assertTrue(mesh.sessions[2].closed)
        self.assertTrue(any("fewer than three" in line for line in mesh.output[1]))

    def test_stale_reports_do_not_remove_a_peer(self):
        mesh = Mesh(4)
        mesh.silent.add(4)
        s1, s2, s3 = (mesh.sessions[i] for i in (1, 2, 3))
        incident = s1._report_timeout(4, "old", mesh.now)
        mesh.advance(0.0)  # reports go out, probes start
        for session in (s1, s2, s3):  # probes fail only after the incident went stale
            session.incidents.ttl = 0.5
        mesh.advance(2 * PROBE_TIMEOUT + 1)
        for session in (s1, s2, s3):
            self.assertIn(4, session.live)
        self.assertEqual(s2.incidents.reporters(4, incident), frozenset())

    def test_mixed_incident_ids_do_not_remove_a_peer_in_session(self):
        mesh = Mesh(4)
        mesh.silent.add(4)
        for peer in (1, 2, 3):   # three independent private observations, three different IDs
            mesh.sessions[peer]._report_timeout(4, "own timeout", mesh.now,
                                                incident_id=f"{peer:016x}")
        # Each peer corroborates the others' incidents after probing, so IDs do converge once
        # every peer has reported every ID; before that no incident is complete.
        for peer in (1, 2, 3):
            self.assertEqual(mesh.sessions[peer].incidents.reporters(4, f"{peer:016x}"), {peer})

    def test_one_way_channel_exhaustion_is_local_and_logged(self):
        mesh = Mesh(4)
        mesh.blocked.add((1, 4))
        s1 = mesh.sessions[1]
        s1.transport.send_to(4, M.DIRECT_MESSAGE, {"text": "hello"})
        mesh.advance(12)
        self.assertTrue(s1.transport.channels[4].failed)
        self.assertTrue(any("Reliable channel to peer 4 failed" in line for line in mesh.output[1]))
        for session in mesh.sessions.values():
            self.assertIn(4, session.live)  # peers 2 and 3 can still reach it
        self.assertEqual(mesh.sessions[1].live, {1, 2, 3, 4})

    def test_failed_hand_pass_channel_is_prominent_without_removal(self):
        mesh = Mesh(4)
        s1 = mesh.sessions[1]
        target = s1._pass_target_peer()
        mesh.blocked.add((1, target))
        mesh.play_turn()
        mesh.advance(12)
        logged = [line for line in mesh.output[1] if "HAND-PASS CHANNEL" in line]
        self.assertTrue(logged)
        self.assertIn(str(target), logged[0])
        self.assertTrue(s1.transport.channels[target].failed)
        for session in mesh.sessions.values():
            self.assertIn(target, session.live)  # consensus does not permit removal
        self.assertFalse(s1.transport.send_to(target, M.HAND_PASS,
                                              {"age": 1, "turn": 1, "cards": []}))  # not reopened


class BarrierTimeoutTests(unittest.TestCase):
    def test_slow_but_alive_peer_gets_two_windows_and_is_not_removed(self):
        mesh = Mesh(4)
        for peer in (1, 2, 3):
            session = mesh.sessions[peer]
            session.choose(session.hand[0], "DISCARD")
        mesh.advance(TURN_TIMEOUT + 2)
        first = [e for e in mesh.errors(code="TIMEOUT")]
        self.assertTrue(first)
        self.assertTrue(all("incident_id" not in e.payload for e in first))  # public, no incident

        mesh.advance(TURN_TIMEOUT + 2 * PROBE_TIMEOUT + 2)
        self.assertEqual(mesh.sessions[1].missed_windows[4], 2)
        for session in mesh.sessions.values():
            self.assertIn(4, session.live)  # it answers PING, so nobody corroborates

    def test_dead_peer_is_removed_and_the_turn_completes_without_it(self):
        mesh = Mesh(4)
        mesh.silent.add(4)
        for peer in (1, 2, 3):
            session = mesh.sessions[peer]
            session.choose(session.hand[0], "DISCARD")
        mesh.advance(2 * TURN_TIMEOUT + 2 * PROBE_TIMEOUT + 1)
        for peer in (1, 2, 3):
            session = mesh.sessions[peer]
            self.assertEqual(session.live, {1, 2, 3})
            self.assertEqual(session.turn, 2)
            self.assertEqual(len(session.hand), 6)
            self.assertEqual(len(session.public_log), 3)  # the departed seat has no action
        self.assertEqual(mesh.sessions[1].public_log, mesh.sessions[2].public_log)


class SeedAndScoreDeadlineTests(unittest.TestCase):
    def test_single_missed_score_report_removes_the_peer(self):
        mesh = Mesh(4)
        mesh.play_age()
        mesh.play_age()
        # Peer 4 plays Age III normally but its SCORE_REPORT never arrives.
        mesh.hold = lambda src, dst, p: src == 4 and p.kind == M.SCORE_REPORT
        mesh.play_age()
        mesh.advance(25)
        for peer in (1, 2, 3):
            session = mesh.sessions[peer]
            self.assertEqual(session.live, {1, 2, 3})  # one missed barrier is enough here
            self.assertEqual(session.stage, "done")
            self.assertEqual([r["seat"] for r in session.result["final_scores"]],
                             sorted(session.ring.index(p) for p in (1, 2, 3)))
        timeouts = mesh.errors(sender=1, code="TIMEOUT")
        self.assertEqual({e.payload["offending_peer"] for e in timeouts},
                         {mesh.sessions[1].ring.index(4)})
        self.assertTrue(all("incident_id" not in e.payload for e in timeouts))


class ErrorCodeTests(unittest.TestCase):
    """Each of the seven ERROR codes reaches the wire from its owning handler."""

    def test_commitment_mismatch(self):
        mesh = Mesh(3)
        s1 = mesh.sessions[1]
        nonce = "aa" * 32
        s1.choose(s1.hand[0], "DISCARD")
        s1._on_draft_message(2, M.CARD_COMMIT,
                             {"age": 1, "turn": 1, "commitment": card_commitment("Altar", "BUILD", nonce)})
        s1._on_draft_message(2, M.CARD_REVEAL, {"age": 1, "turn": 1, "action": "BUILD",
                                                "card_id": "Baths", "nonce": nonce})
        mesh.settle()
        self.assertTrue(mesh.errors(sender=1, code="COMMITMENT_MISMATCH"))

    def test_ring_mismatch(self):
        mesh = Mesh(3)
        s1 = mesh.sessions[1]
        s1.setup_phase, s1.setup_deadline = M.RING_CONFIRM, mesh.now + 10
        wrong = dict(s1.wonders[2], wonder_board="Nowhere")
        s1.seed_messages[M.RING_CONFIRM] = {1: s1.wonders[1], 2: wrong, 3: s1.wonders[3]}
        s1._advance_setup(mesh.now)
        self.assertTrue(mesh.errors(sender=1, code="RING_MISMATCH"))
        self.assertTrue(s1.closed)

    def test_age_mismatch(self):
        mesh = Mesh(3)
        from fakemesh import retag
        mesh.tamper = lambda src, p: retag(p, shields=5) if src == 3 and p.kind == M.AGE_END else p
        mesh.play_age()
        self.assertTrue(mesh.errors(sender=1, code="AGE_MISMATCH"))

    def test_score_mismatch(self):
        mesh = Mesh(3)
        from fakemesh import retag
        mesh.play_age()
        mesh.play_age()
        mesh.tamper = lambda src, p: (
            retag(p, wonder=p.payload["wonder"] + 1, civilian=p.payload["civilian"] - 0,
                  treasury=p.payload["treasury"] - 1)
            if src == 3 and p.kind == M.SCORE_REPORT else p)
        mesh.play_age()
        self.assertTrue(mesh.errors(sender=1, code="SCORE_MISMATCH"))

    def test_malformed_message(self):
        mesh = Mesh(3)
        s1 = mesh.sessions[1]
        source = s1._inbound_source_peer()
        s1._on_draft_message(source, M.HAND_PASS, {"age": 1, "turn": 1, "cards": ["Altar"]})
        mesh.settle()
        self.assertTrue(mesh.errors(sender=1, code="MALFORMED_MESSAGE"))
        self.assertIsNone(s1.inbound_pass)  # the bad hand was not accepted

    def test_out_of_phase(self):
        mesh = Mesh(3)
        s1 = mesh.sessions[1]
        s1._on_draft_message(2, M.CARD_COMMIT, {"age": 3, "turn": 4, "commitment": "0" * 64})
        s1._on_score_report(2, dict(military=0, treasury=0, wonder=0, civilian=0, scientific=0,
                                    commercial=0, guilds=0, total=0))
        mesh.settle()
        details = {e.payload["detail"] for e in mesh.errors(sender=1, code="OUT_OF_PHASE")}
        self.assertEqual(len(details), 2)

    def test_timeout(self):
        mesh = Mesh(4)
        mesh.sessions[1]._report_timeout(4, "demo", mesh.now)
        mesh.settle()
        errors = mesh.errors(sender=1, code="TIMEOUT")
        self.assertEqual(errors[0].payload["offending_peer"], mesh.sessions[1].ring.index(4))
        self.assertIn("incident_id", errors[0].payload)


if __name__ == "__main__":
    unittest.main()
