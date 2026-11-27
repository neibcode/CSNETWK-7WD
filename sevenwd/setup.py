"""Deterministic deck composition, ring assignment and local dealing."""

import json
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path


DATA = Path(__file__).with_name("data")


@dataclass(frozen=True)
class SetupCatalog:
    counts: dict
    boards: tuple[str, ...]
    guilds: tuple[str, ...]


@dataclass(frozen=True)
class Database:
    cards: dict
    guilds: dict
    wonders: dict

    def setup_catalog(self):
        counts = {age: {name: row["counts"] for name, row in rows.items()}
                  for age, rows in self.cards.items()}
        return SetupCatalog(counts, tuple(self.wonders), tuple(self.guilds))


def load_database():
    """Load the bundled companion data; PDFs are not needed at runtime."""
    def load(name):
        return json.loads((DATA / name).read_text(encoding="utf-8"))

    raw = load("cards.json")
    db = Database({age: raw[str(age)] for age in (1, 2, 3)}, raw["guilds"], load("wonders.json"))
    if [len(rows) for rows in db.cards.values()] != [27, 23, 18] or len(db.guilds) != 10:
        raise ValueError("unexpected card database row counts")
    if len(db.wonders) != 7 or any(set(sides) != {"A", "B"} for sides in db.wonders.values()):
        raise ValueError("expected seven two-sided Wonder boards")
    for age, rows in db.cards.items():
        for name, row in rows.items():
            copies = row["counts"]
            if len(copies) != 5 or any(type(n) is not int or n < 0 for n in copies):
                raise ValueError(f"invalid counts for Age {age}: {name}")
            if not set(row.get("chain_from", ())) <= db.cards.get(age - 1, {}).keys():
                raise ValueError(f"invalid chain for Age {age}: {name}")
        actual = [sum(row["counts"][i] for row in rows.values()) for i in range(5)]
        expected = [7 * n if age != 3 else 6 * n - 2 for n in range(3, 8)]
        if actual != expected:
            raise ValueError(f"invalid deck totals for Age {age}: {actual}")
    return db


def derive_seed(nonces_by_peer):
    return sha256(b"".join(nonces_by_peer[i] for i in sorted(nonces_by_peer))).digest()


def derive_ring(seed, live_ids):
    return tuple(sorted(live_ids, key=lambda i: (sha256(seed + bytes([i])).digest(), i)))


def _ordered_names(seed, names):
    return sorted(names, key=lambda name: (sha256(seed + name.encode("utf-8")).digest(), name))


def wonder_assignments(seed, boards, player_count, *, both_sides=False):
    return tuple((name, "B" if both_sides and sha256(seed + name.encode("utf-8") + b"side")
                  .digest()[-1] & 1 else "A") for name in _ordered_names(seed, boards)[:player_count])


def select_guilds(seed, guild_names, player_count):
    return tuple(_ordered_names(seed, guild_names)[:player_count + 2])


def build_deck(age, player_count, guilds=(), *, counts=None):
    """Counts are indexed in order from three through seven players."""
    if age not in (1, 2, 3) or not 3 <= player_count <= 7:
        raise ValueError("invalid age or player count")
    if counts is None:
        catalog = load_database().setup_catalog()
        counts = catalog.counts
        if age == 3 and not set(guilds) <= set(catalog.guilds):
            raise ValueError("unknown Guild")
    deck = tuple(name for name, copies in sorted(counts[age].items())
                 for _ in range(copies[player_count - 3]))
    if age == 3:
        if len(guilds) != player_count + 2 or len(set(guilds)) != len(guilds):
            raise ValueError("invalid Age III Guild selection")
        deck += tuple(guilds)
    if len(deck) != 7 * player_count:
        raise ValueError("invalid deck size")
    return deck


def deal_age(deck, seed, age):
    """Shuffle with an age-specific SHA-256 counter stream, then slice by seat."""
    cards = list(deck)
    if age not in (1, 2, 3) or len(cards) not in range(21, 50, 7):
        raise ValueError("invalid age or deck size")
    prefix = seed + b"7WD-1/deal" + bytes([age])
    counter, span = 0, 1 << 256
    for i in range(len(cards) - 1, 0, -1):
        bound = i + 1
        while True:
            value = int.from_bytes(sha256(prefix + counter.to_bytes(8, "big")).digest(), "big")
            counter += 1
            if value < span - span % bound:
                break
        j = value % bound
        cards[i], cards[j] = cards[j], cards[i]
    return tuple(tuple(cards[i:i + 7]) for i in range(0, len(cards), 7))
