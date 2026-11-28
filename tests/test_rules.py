import unittest

from sevenwd.rules import (
    PaymentPlan,
    apply_action,
    create_snapshot,
    legal_actions,
    purchase_options,
)


class TestRules(unittest.TestCase):
    def setUp(self):
        # 3-player circle: seat 0's left neighbor is seat 2, right neighbor is seat 1.
        self.snap = create_snapshot(
            {
                0: ("Alexandria", "A"),  # starts with GLASS
                1: ("Gizah", "A"),       # starts with STONE
                2: ("Olympia", "A"),     # starts with WOOD
            }
        )

    def test_flexible_slot_cannot_pay_two_costs(self):
        self.snap.players[0].tradable_production.append(("WOOD", "STONE"))
        self.snap.players[0].coins = 0  # cannot buy from neighbors
        self.assertEqual(purchase_options({"WOOD": 1, "STONE": 1}, self.snap, 0), [])

    def test_west_trading_post_discounts_left_neighbor_only(self):
        # Give seat 1 (right) WOOD so both neighbors have WOOD.
        self.snap.players[1].tradable_production.append(("WOOD",))
        apply_action(self.snap, 0, "BUILD", card_id="West Trading Post")

        plans = purchase_options({"WOOD": 1}, self.snap, 0)
        prices_by_seller = {p.resources_bought[0].from_seat: p.total_coins for p in plans}
        self.assertEqual(prices_by_seller, {2: 1, 1: 2})

    def test_cannot_afford_trade_exceeding_coins(self):
        self.snap.players[0].coins = 1  # STONE from seat 1 costs 2
        self.assertEqual(purchase_options({"STONE": 1}, self.snap, 0), [])

    def test_chain_build_is_free_and_duplicates_are_blocked(self):
        self.snap.age = 2
        self.snap.players[0].built.append("Baths")
        self.snap.players[0].coins = 0

        actions = legal_actions(["Aqueduct", "Baths"], self.snap, 0)
        aqueduct = [a for a in actions if a.action == "BUILD" and a.card_id == "Aqueduct"]
        baths = [a for a in actions if a.action == "BUILD" and a.card_id == "Baths"]

        self.assertEqual(len(aqueduct), 1)
        self.assertEqual(aqueduct[0].payment.method, "CHAIN")
        self.assertEqual(aqueduct[0].payment.total_coins, 0)
        self.assertEqual(baths, [])

    def test_private_production_is_not_tradable(self):
        self.snap.age = 2
        self.snap.players[1].built.append("Marketplace")
        apply_action(
            self.snap,
            1,
            "BUILD",
            card_id="Caravansery",
            payment=PaymentPlan(method="CHAIN"),
        )
        # Seat 0 cannot buy CLAY from seat 1's Caravansery, but seat 1 can use it.
        self.assertEqual(purchase_options({"CLAY": 1}, self.snap, 0), [])
        self.assertEqual(len(purchase_options({"CLAY": 1}, self.snap, 1)), 1)

    def test_discard_and_trade_coin_transfer(self):
        apply_action(self.snap, 0, "DISCARD")
        self.assertEqual(self.snap.players[0].coins, 6)

        plan = purchase_options({"STONE": 1}, self.snap, 0)[0]
        apply_action(self.snap, 0, "BUILD", card_id="Baths", payment=plan)
        self.assertEqual(self.snap.players[0].coins, 4)  # 6 - 2
        self.assertEqual(self.snap.players[1].coins, 5)  # 3 + 2


if __name__ == "__main__":
    unittest.main()