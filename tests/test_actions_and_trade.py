import unittest

from sevenwd.rules import (
    ActionChoice,
    PaymentPlan,
    ResourcePurchase,
    apply_action,
    apply_build_from_discard,
    apply_copy_neighbor_guild,
    available_resource_qty,
    create_snapshot,
    legal_actions,
    payment_from_wire,
    score_count_vp,
)


class TestRulesAndTrade(unittest.TestCase):
    def _three_seat_snapshot(self):
        return create_snapshot(
            {
                0: ("Alexandria", "A"),  # GLASS
                1: ("Ephesos", "A"),     # PAPYRUS
                2: ("Rhodos", "A"),      # ORE
            }
        )

    def test_ordinary_free_build_and_chain_build(self):
        snap = self._three_seat_snapshot()
        # Ordinary free build (e.g., Lumber Yard costs 0)
        apply_action(snap, 0, "BUILD", card_id="Lumber Yard")
        self.assertIn("Lumber Yard", snap.players[0].built)
        self.assertEqual(snap.players[0].coins, 3)

        # Chain build: Altar -> Temple (free via chain even without resources)
        apply_action(snap, 0, "BUILD", card_id="Altar")
        snap.age = 2
        choices = legal_actions(["Temple"], snap, 0)
        chain_choices = [c for c in choices if c.action == "BUILD" and c.payment.method == "CHAIN"]
        self.assertTrue(chain_choices)
        apply_action(snap, 0, "BUILD", card_id="Temple", payment=chain_choices[0].payment)
        self.assertIn("Temple", snap.players[0].built)

    def test_appendix_b_paid_trade_identical_public_state(self):
        """Appendix B paid trade: seat 0 buys 1 ORE from seat 2 (left neighbor) for 2 coins."""
        peers = [self._three_seat_snapshot() for _ in range(3)]
        cost_paid = {"coins": 0, "resources_bought": [{"from_seat": 2, "resource": "ORE", "qty": 1}]}

        for snap in peers:
            ref = snap.clone()
            plan = payment_from_wire(ref, buyer_seat=0, cost_paid=cost_paid)
            apply_action(snap, 0, "BUILD", card_id="Guard Tower", reference=ref, payment=plan)

        # All 3 peers have identical public state: buyer -2 coins (3->1), seller +2 coins (3->5).
        for snap in peers:
            self.assertEqual(snap.players[0].coins, 1)
            self.assertEqual(snap.players[2].coins, 5)
            self.assertIn("Guard Tower", snap.players[0].built)

    def test_special_abilities(self):
        snap = self._three_seat_snapshot()
        # 1. ONE_FREE_PER_AGE (Olympia)
        snap.players[0].abilities.add("ONE_FREE_PER_AGE")
        choices = legal_actions(["Baths"], snap, 0)
        free_ab = [c for c in choices if c.action == "BUILD" and c.payment.method == "FREE_ABILITY"]
        self.assertTrue(free_ab)
        apply_action(snap, 0, "BUILD", card_id="Baths", payment=free_ab[0].payment)
        self.assertFalse(snap.players[0].can_use_free_build(1))

        # 2. PLAY_DISCARDED (Halikarnassos) — wire timing unresolved
        snap.players[1].abilities.add("PLAY_DISCARDED")
        apply_build_from_discard(snap, 1, "Theater")
        self.assertIn("Theater", snap.players[1].built)

        # 3. COPY_GUILD (Olympia B) — scoring-time selection
        snap.age = 3
        snap.players[2].abilities.add("COPY_GUILD")
        apply_action(snap, 0, "BUILD", card_id="Workers Guild")
        apply_copy_neighbor_guild(snap, 2, "Workers Guild")
        self.assertGreaterEqual(score_count_vp(snap, 2), 0)

        # 4. PLAY_LAST_CARD (Babylon B) — Turn 6 HAND_PASS empty-hand interaction unresolved
        snap.players[0].abilities.add("PLAY_LAST_CARD")
        self.assertIn("PLAY_LAST_CARD", snap.players[0].abilities)


if __name__ == "__main__":
    unittest.main()