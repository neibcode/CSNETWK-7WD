import unittest

from sevenwd.rules import create_snapshot
from sevenwd.scoring import (
    diff_categories,
    final_result,
    resolve_military,
    science_score,
    score_player,
)


def build(player, *cards):
    """Record (name, color) pairs as built without running any effects."""
    for name, color in cards:
        player.built.append(name)
        player.built_colors[name] = color


class MilitaryTests(unittest.TestCase):
    def setUp(self):
        # Ring of 3: seat 0's neighbors are seats 2 (left) and 1 (right).
        self.snap = create_snapshot({0: ("Alexandria", "A"), 1: ("Gizah", "A"), 2: ("Olympia", "A")})

    def test_wins_losses_and_ties_over_two_ages(self):
        for seat, shields in enumerate((2, 1, 0)):
            self.snap.players[seat].shields = shields
        age1 = resolve_military(self.snap, 1)
        # seat 0 beats both; seat 1 beats seat 2 but loses to seat 0; seat 2 loses twice.
        self.assertEqual({s: r["points"] for s, r in age1.items()}, {0: 2, 1: 0, 2: -2})

        for seat, shields in enumerate((3, 3, 6)):
            self.snap.players[seat].shields = shields
        age3 = resolve_military(self.snap, 3)
        # seats 0 and 1 tie each other and lose to seat 2 (-1 each); seat 2 wins twice (+5 each).
        self.assertEqual({s: r["points"] for s, r in age3.items()}, {0: -1, 1: -1, 2: 10})

        self.assertEqual([score_player(self.snap, s)["military"] for s in (0, 1, 2)], [1, -1, 8])

    def test_three_way_tie_awards_nothing(self):
        resolve_military(self.snap, 2)
        self.assertTrue(all(score_player(self.snap, s)["military"] == 0 for s in range(3)))

    def test_removed_seat_is_skipped_not_renumbered(self):
        snap = create_snapshot({s: ("Alexandria", "A") for s in range(4)})
        snap.live_seats = (0, 1, 3)  # seat 2 left the game
        snap.players[1].shields = 4
        snap.players[3].shields = 1
        result = resolve_military(snap, 1)
        # Seat 1's neighbors are now seats 0 and 3; the removed seat 2 is never compared.
        self.assertNotIn(2, result)
        self.assertEqual((result[1]["wins"], result[1]["losses"]), (2, 0))


class ScienceTests(unittest.TestCase):
    def test_set_scoring(self):
        self.assertEqual(science_score([]), 0)
        self.assertEqual(science_score(["GEAR", "GEAR"]), 4)
        self.assertEqual(science_score(["COMPASS", "GEAR", "TABLET"]), 3 + 7)

    def test_wildcard_is_assigned_optimally(self):
        # 2 compass, 1 gear, 1 tablet + wildcard: compass makes 9+1+1+7 = 18.
        self.assertEqual(science_score(["COMPASS", "COMPASS", "GEAR", "TABLET", "ANY"]), 18)
        # A lone wildcard is worth one symbol: 1.
        self.assertEqual(science_score(["ANY"]), 1)
        # Two wildcards complete a set with one real symbol: 1+1+1+7 = 10.
        self.assertEqual(science_score(["TABLET", "ANY", "ANY"]), 10)


class FinalScoringTests(unittest.TestCase):
    def setUp(self):
        self.snap = create_snapshot({0: ("Alexandria", "A"), 1: ("Gizah", "A"), 2: ("Olympia", "A")})

    def test_every_category_for_one_seat_by_hand(self):
        me, right, left = self.snap.players[0], self.snap.players[1], self.snap.players[2]
        me.victory_tokens, me.defeat_tokens = [1, 1], 1          # military +2 -1 = 1
        me.coins = 10                                            # treasury 10 // 3 = 3
        me.wonder_vp = 10                                        # wonder 10
        me.fixed_vp = 11                                         # civilian 11
        me.science = ["COMPASS", "COMPASS", "GEAR", "TABLET", "ANY"]  # scientific 18
        build(me, ("Haven", "YELLOW"), ("Lumber Yard", "BROWN"), ("Clay Pool", "BROWN"),
              ("Workers Guild", "PURPLE"))
        # Haven: 1 VP per BROWN on own board (2) -> commercial 2.
        # Workers Guild: 1 VP per BROWN on both neighbors (1 right + 2 left) -> guilds 3.
        build(right, ("Stone Pit", "BROWN"))
        build(left, ("Ore Vein", "BROWN"), ("Timber Yard", "BROWN"))

        self.assertEqual(score_player(self.snap, 0), {
            "military": 1, "treasury": 3, "wonder": 10, "civilian": 11,
            "scientific": 18, "commercial": 2, "guilds": 3, "total": 48,
        })

    def test_neighbor_guilds_defeat_tokens_and_wonder_stages(self):
        me, right, left = self.snap.players[0], self.snap.players[1], self.snap.players[2]
        build(me, ("Strategists Guild", "PURPLE"), ("Builders Guild", "PURPLE"))
        right.defeat_tokens, left.defeat_tokens = 2, 1   # Strategists: 1 VP each -> 3
        me.wonder_stages_built, right.wonder_stages_built, left.wonder_stages_built = 2, 1, 3
        # Builders: stages on left, self and right = 6 VP.
        score = score_player(self.snap, 0)
        self.assertEqual(score["guilds"], 3 + 6)
        self.assertEqual(score["military"], 0)  # neighbors' tokens do not touch my military

    def test_commercial_cards_count_themselves(self):
        me = self.snap.players[0]
        build(me, ("Lighthouse", "YELLOW"), ("Marketplace", "YELLOW"), ("Bazar", "YELLOW"))
        # Lighthouse: 1 VP per yellow card on own board, itself included -> 3. Others give coins only.
        self.assertEqual(score_player(self.snap, 0)["commercial"], 3)

    def test_olympia_b_copies_best_neighbor_guild(self):
        me, right, left = self.snap.players[0], self.snap.players[1], self.snap.players[2]
        me.abilities.add("COPY_GUILD")
        build(right, ("Workers Guild", "PURPLE"), ("Stone Pit", "BROWN"))
        build(left, ("Ore Vein", "BROWN"), ("Timber Yard", "BROWN"), ("Magistrates Guild", "PURPLE"))
        # Workers Guild on my board: browns on neighbors = 1 + 2 = 3.
        # Magistrates Guild on my board: blue on neighbors = 0.  Best copy is 3.
        self.assertEqual(score_player(self.snap, 0)["guilds"], 3)

    def test_coin_tiebreak_and_full_tie(self):
        # Seat 0: 9 coins -> 3 VP + 4 civilian = 7.  Seat 1: 12 coins -> 4 VP + 3 civilian = 7.
        self.snap.players[0].coins, self.snap.players[0].fixed_vp = 9, 4
        self.snap.players[1].coins, self.snap.players[1].fixed_vp = 12, 3
        self.snap.players[2].coins, self.snap.players[2].fixed_vp = 0, 0
        result = final_result(self.snap)
        self.assertEqual(result["winner_seat"], 1)
        self.assertEqual(result["tied_seats"], [1])
        self.assertEqual(result["final_scores"], [
            {"seat": 0, "total": 7, "coins": 9},
            {"seat": 1, "total": 7, "coins": 12},
            {"seat": 2, "total": 0, "coins": 0},
        ])
        self.snap.players[0].coins, self.snap.players[0].fixed_vp = 12, 3
        result = final_result(self.snap)
        self.assertEqual(result["tied_seats"], [0, 1])
        self.assertEqual(result["winner_seat"], 0)  # provisional: lowest seat

    def test_ranking_can_exclude_a_departed_seat(self):
        self.snap.players[0].fixed_vp = 20
        self.snap.players[1].fixed_vp = 5
        result = final_result(self.snap, seats=[1, 2])
        self.assertEqual(result["winner_seat"], 1)
        self.assertEqual([r["seat"] for r in result["final_scores"]], [1, 2])


class DiffTests(unittest.TestCase):
    def test_matching_total_with_wrong_category_is_a_mismatch(self):
        expected = dict(military=1, treasury=3, wonder=10, civilian=11,
                        scientific=18, commercial=2, guilds=3, total=48)
        shifted = dict(expected, treasury=2, guilds=4)   # same total, two wrong categories
        self.assertEqual(sum(v for k, v in shifted.items() if k != "total"), 48)
        self.assertEqual(diff_categories(expected, shifted), ["treasury", "guilds"])
        self.assertEqual(diff_categories(expected, dict(expected)), [])


if __name__ == "__main__":
    unittest.main()
