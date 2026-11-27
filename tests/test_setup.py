import unittest

from sevenwd.setup import (
    build_deck, deal_age, derive_ring, derive_seed, load_database, select_guilds, wonder_assignments,
)


class SetupTests(unittest.TestCase):
    def test_official_database_dimensions_and_decks(self):
        db = load_database()
        self.assertEqual([len(db.cards[age]) for age in (1, 2, 3)], [27, 23, 18])
        self.assertEqual(len(db.guilds), 10)
        self.assertEqual(len(db.wonders), 7)
        for sides in db.wonders.values():
            self.assertEqual(set(sides), {"A", "B"})
        for age in (2, 3):
            for row in db.cards[age].values():
                self.assertLessEqual(set(row.get("chain_from", [])), db.cards[age - 1].keys())
        for count, size in zip(range(3, 8), (16, 22, 28, 34, 40)):
            guilds = select_guilds(bytes(32), db.guilds, count)
            self.assertEqual(sum(c["counts"][count - 3] for c in db.cards[3].values()), size)
            for age in (1, 2, 3):
                self.assertEqual(len(build_deck(age, count, guilds)), 7 * count)

    def test_official_split_page_and_wonder_rows(self):
        db = load_database()
        self.assertEqual(db.cards[1]["Workshop"]["counts"], [1, 1, 1, 1, 2])
        self.assertEqual(db.cards[1]["Guard Tower"]["counts"], [1, 2, 2, 2, 2])
        self.assertEqual(db.cards[2]["Training Ground"]["counts"], [0, 1, 1, 2, 3])
        self.assertEqual(db.cards[2]["Walls"]["counts"], [1, 1, 1, 1, 2])
        self.assertEqual(db.cards[2]["Temple"]["cost"], {"WOOD": 1, "CLAY": 1, "GLASS": 1})
        self.assertEqual(db.cards[3]["Chamber of Commerce"]["counts"], [0, 1, 1, 2, 2])
        self.assertEqual(db.cards[3]["Siege Workshop"]["chain_from"], ["Laboratory"])
        self.assertEqual(db.cards[1]["Glassworks"]["counts"], [1, 1, 1, 2, 2])
        self.assertEqual(db.cards[2]["Glassworks"]["counts"], [1, 1, 2, 2, 2])
        self.assertEqual(db.cards[1]["Clay Pit"]["effects"]["production"], [["ORE", "CLAY"]])
        self.assertEqual(db.cards[2]["Foundry"]["effects"]["production"], [["ORE"], ["ORE"]])
        self.assertEqual(len(db.wonders["Gizah"]["B"]["stages"]), 4)
        self.assertEqual(db.wonders["Olympia"]["B"]["stages"][2]["effects"]["ability"], "COPY_GUILD")
        self.assertEqual(db.wonders["Rhodos"]["B"]["stages"][1]["effects"], {"vp": 4, "shields": 1, "coins": 4})

    def test_published_seed_ring_and_deal_vector(self):
        nonces = {i: bytes([i]) * 32 for i in (3, 1, 2)}
        seed = derive_seed(nonces)
        self.assertEqual(seed.hex(), "8a2e491356cfdb05a1d13785e0794d7cd163f91af79a146c976b1d2ac643b679")
        self.assertEqual(derive_ring(seed, (2, 1, 3)), (3, 2, 1))
        self.assertEqual(wonder_assignments(seed, "ABCDEFG", 3, both_sides=True),
                         (("G", "B"), ("A", "A"), ("C", "B")))
        self.assertEqual(wonder_assignments(seed, "ABCDEFG", 3),
                         (("G", "A"), ("A", "A"), ("C", "A")))
        self.assertEqual(select_guilds(seed, "abcdefghij", 3), ("c", "g", "f", "a", "j"))
        self.assertEqual(deal_age(tuple("ABCDEFGHIJKLMNOPQRSTU"), seed, 1),
                         tuple(map(tuple, ("BQIAERO", "NFKDCGJ", "MLHSPUT"))))

    def test_deck_uses_selected_player_column_and_only_age_three_gets_guilds(self):
        cards = {
            1: {"Y": [6, 8, 10, 12, 14], "X": [15, 20, 25, 30, 35]},
            3: {"Z": [16, 22, 28, 34, 40]},
        }
        for count in range(3, 8):
            guilds = tuple("abcdefghi"[:count + 2])
            self.assertEqual(build_deck(1, count, guilds, counts=cards),
                             ("X",) * (5 * count) + ("Y",) * (2 * count))
            self.assertEqual(build_deck(3, count, guilds, counts=cards),
                             ("Z",) * (6 * count - 2) + guilds)
