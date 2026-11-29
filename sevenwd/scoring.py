"""Age resolution and final scoring (RFC Ã‚Â§Ã‚Â§7.10-7.11). Pure rules; no sockets."""

from __future__ import annotations

from collections import Counter
from itertools import combinations_with_replacement

from .rules import GameSnapshot, PlayerTableau, _count_per_effect, card_info, neighbor_seat


AGE_VICTORY_POINTS = {1: 1, 2: 3, 3: 5}
DEFEAT_POINTS = 1
SCIENCE_SYMBOLS = ("COMPASS", "GEAR", "TABLET")
SCORE_FIELDS = ("military", "treasury", "wonder", "civilian", "scientific", "commercial", "guilds")
COPY_GUILD_ABILITIES = {"COPY_GUILD", "COPY_NEIGHBOR_GUILD"}


def age_shields(snapshot: GameSnapshot, seat: int) -> int:
    """Shields to announce in AGE_END: the seat's cumulative total at Age end."""
    return snapshot.players[seat].shields


def _live_neighbors(snapshot: GameSnapshot, seat: int) -> set[int]:
    found = {neighbor_seat(seat, d, snapshot.live_seats) for d in ("left", "right")}
    found.discard(None)
    found.discard(seat)
    return found


def resolve_military(snapshot: GameSnapshot, age: int) -> dict[int, dict[str, int]]:
    """Compare shields with both live neighbors and award tokens (mutates `snapshot`).

    A win earns the Age's victory token (+1/+3/+5), a loss earns a -1 defeat token and a tie
    nothing. Every comparison reads end-of-Age shields, so seat order cannot matter. Callers
    must call this once per Age; the function is not idempotent.
    """
    if age not in AGE_VICTORY_POINTS:
        raise ValueError(f"invalid age: {age!r}")
    results: dict[int, dict[str, int]] = {}
    for seat in sorted(snapshot.live_seats):
        mine = snapshot.players[seat].shields
        wins = losses = 0
        for other in sorted(_live_neighbors(snapshot, seat)):
            theirs = snapshot.players[other].shields
            wins += mine > theirs
            losses += mine < theirs
        results[seat] = {"wins": wins, "losses": losses,
                         "points": wins * AGE_VICTORY_POINTS[age] - losses * DEFEAT_POINTS}
    for seat, row in results.items():
        player = snapshot.players[seat]
        player.victory_tokens.extend([AGE_VICTORY_POINTS[age]] * row["wins"])
        player.defeat_tokens += row["losses"]
    return results


def military_score(player: PlayerTableau) -> int:
    """May be negative; the wire accepts signed values for this field."""
    return sum(player.victory_tokens) - DEFEAT_POINTS * player.defeat_tokens


def science_score(symbols) -> int:
    """Best science total, assigning each wildcard ("ANY") to the most valuable symbol."""
    base = Counter(s for s in symbols if s in SCIENCE_SYMBOLS)
    wild = sum(1 for s in symbols if s == "ANY")
    best = 0
    for extra in combinations_with_replacement(SCIENCE_SYMBOLS, wild):
        total = base + Counter(extra)
        counts = [total[s] for s in SCIENCE_SYMBOLS]
        best = max(best, sum(n * n for n in counts) + 7 * min(counts))
    return best


def _per_vp(snapshot: GameSnapshot, seat: int, card_id: str) -> int:
    per = card_info(snapshot.db, card_id).get("effects", {}).get("per")
    if not per or "vp" not in per:
        return 0
    return _count_per_effect(per, snapshot, seat) * per["vp"]


def _built_vp(snapshot: GameSnapshot, seat: int, color: str) -> int:
    return sum(_per_vp(snapshot, seat, card_id)
               for card_id in snapshot.players[seat].built
               if card_info(snapshot.db, card_id)["color"] == color)


def _copied_guild_vp(snapshot: GameSnapshot, seat: int) -> int:
    """Olympia B copies one Guild built by a live neighbor, evaluated on the copier's board.

    The RFC has no message for choosing which Guild, so unless one was recorded in
    `copied_guild` we deterministically take the best-scoring one (ties by name). Every peer
    derives the same answer.
    """
    player = snapshot.players[seat]
    if not COPY_GUILD_ABILITIES & player.abilities:
        return 0
    if player.copied_guild is not None:
        return _per_vp(snapshot, seat, player.copied_guild)
    options = {card_id
               for other in _live_neighbors(snapshot, seat)
               for card_id, color in snapshot.players[other].built_colors.items()
               if color == "PURPLE"}
    return max((_per_vp(snapshot, seat, card_id) for card_id in sorted(options)), default=0)


def score_player(snapshot: GameSnapshot, seat: int) -> dict[str, int]:
    """Return the seven Ã‚Â§7.11 categories plus `total`, evaluated on final boards."""
    player = snapshot.players[seat]
    scores = {
        "military": military_score(player),
        "treasury": player.coins // 3,
        "wonder": player.wonder_vp,
        "civilian": player.fixed_vp,
        "scientific": science_score(player.science),
        "commercial": _built_vp(snapshot, seat, "YELLOW"),
        "guilds": _built_vp(snapshot, seat, "PURPLE") + _copied_guild_vp(snapshot, seat),
    }
    scores["total"] = sum(scores[key] for key in SCORE_FIELDS)
    return scores


def final_result(snapshot: GameSnapshot, seats=None) -> dict:
    """Score seats and pick a winner: total VP, then coins, then lowest seat.

    Boards are always evaluated with `snapshot.live_seats` as the neighbor topology; `seats`
    (default: all of them) limits who is ranked, e.g. to peers still live after scoring began.
    The lowest-seat fallback for a full tie is provisional (open instructor question).
    """
    seats = sorted(snapshot.live_seats if seats is None else seats)
    categories = {seat: score_player(snapshot, seat) for seat in seats}
    coins = {seat: snapshot.players[seat].coins for seat in seats}
    ranking = sorted(seats, key=lambda s: (-categories[s]["total"], -coins[s], s))
    top = (categories[ranking[0]]["total"], coins[ranking[0]])
    return {
        "winner_seat": ranking[0],
        "tied_seats": [s for s in ranking if (categories[s]["total"], coins[s]) == top],
        "final_scores": [{"seat": s, "total": categories[s]["total"], "coins": coins[s]}
                         for s in seats],
        "categories": categories,
    }


def diff_categories(expected: dict, reported: dict) -> list[str]:
    """Names of every category (or the total) where a report disagrees with local scoring."""
    return [key for key in (*SCORE_FIELDS, "total") if expected[key] != reported.get(key)]