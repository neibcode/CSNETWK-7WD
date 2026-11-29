import unittest

from fakemesh import Mesh, retag
from sevenwd.protocol import MessageType as M


class FullGameTests(unittest.TestCase):
    def test_discard_only_game_ends_with_identical_results(self):
        mesh = Mesh(3)
        for _ in range(3):
            mesh.play_age()
        sessions = list(mesh.sessions.values())

        self.assertTrue(all(s.stage == "done" and not s.closed for s in sessions))
        self.assertEqual(sessions[0].public_log, sessions[1].public_log)
        self.assertEqual(sessions[1].public_log, sessions[2].public_log)
        self.assertEqual(len(sessions[0].public_log), 3 * 18)

        # 3 start coins + 54 discards * 3... per player: 3 + 18 * 3 = 57 coins -> 19 VP, no shields.
        for s in sessions:
            self.assertEqual(s.result["final_scores"],
                             [{"seat": seat, "total": 19, "coins": 57} for seat in range(3)])
            self.assertEqual(s.result["winner_seat"], 0)  # full tie -> lowest seat (provisional)
        self.assertEqual(sessions[0].result, sessions[1].result)

    def test_game_end_is_broadcast_exactly_once_per_peer(self):
        mesh = Mesh(3)
        for _ in range(3):
            mesh.play_age()
        for peer in mesh.sessions:
            self.assertEqual(len(mesh.sent_kinds(M.GAME_END, sender=peer)), 2)  # one per other peer
        session = mesh.sessions[1]
        # Duplicate or late SCORE_REPORTs after agreement cannot trigger a second GAME_END.
        session._advance_scoring(mesh.now)
        session._advance_game(mesh.now)
        mesh.drain()
        self.assertEqual(len(mesh.sent_kinds(M.GAME_END, sender=1)), 2)

    def test_agreement_requires_every_live_report(self):
        mesh = Mesh(3)
        mesh.play_age()
        mesh.play_age()
        # Peer 3's SCORE_REPORT never leaves; nobody may send GAME_END.
        mesh.hold = lambda src, dst, p: src == 3 and p.kind == M.SCORE_REPORT
        mesh.play_age()
        self.assertEqual(mesh.sent_kinds(M.GAME_END), [])
        self.assertEqual(mesh.sessions[1].stage, "scoring")

    def test_wrong_category_with_plausible_total_blocks_closure(self):
        mesh = Mesh(3)
        mesh.play_age()
        mesh.play_age()
        # Peer 3 moves one point from treasury to guilds: the total still adds up.
        mesh.tamper = lambda src, p: (
            retag(p, treasury=p.payload["treasury"] - 1, guilds=p.payload["guilds"] + 1)
            if src == 3 and p.kind == M.SCORE_REPORT else p)
        mesh.play_age()
        for peer in (1, 2):
            self.assertTrue(mesh.sessions[peer].closed)
            self.assertNotEqual(mesh.sessions[peer].stage, "done")
        self.assertTrue(mesh.errors(sender=1, code="SCORE_MISMATCH"))
        self.assertEqual([p for p in mesh.sent_kinds(M.GAME_END, sender=1)], [])

    def test_shield_mismatch_is_an_age_error(self):
        mesh = Mesh(3)
        mesh.tamper = lambda src, p: (
            retag(p, shields=9) if src == 3 and p.kind == M.AGE_END else p)
        mesh.play_age()
        offending = mesh.sessions[1].ring.index(3)
        errors = mesh.errors(sender=1, code="AGE_MISMATCH")
        self.assertEqual([e.payload["offending_peer"] for e in errors], [offending])
        self.assertTrue(mesh.sessions[1].closed)

    def test_early_next_age_commit_is_staged_not_dropped(self):
        mesh = Mesh(3)
        # Peer 1 does not see peer 2's AGE_END yet, but peer 3 does and starts Age II first.
        mesh.hold = lambda src, dst, p: (src, dst) == (2, 1) and p.kind == M.AGE_END
        mesh.play_age()
        self.assertEqual(mesh.sessions[1].stage, "age_end")
        self.assertEqual(mesh.sessions[3].age, 2)
        mesh.play_turn(peers=[3, 2])
        self.assertTrue(mesh.sessions[1].future)  # staged, no OUT_OF_PHASE error
        self.assertEqual(mesh.errors(code="OUT_OF_PHASE"), [])

        mesh.release()
        self.assertEqual((mesh.sessions[1].age, mesh.sessions[1].turn), (2, 1))
        self.assertIn(3, mesh.sessions[1].turn_commits)
        mesh.play_turn(peers=[1])
        self.assertTrue(all(s.turn == 2 for s in mesh.sessions.values()))


if __name__ == "__main__":
    unittest.main()
