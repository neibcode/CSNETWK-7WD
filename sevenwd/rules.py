"""Pure 7 Wonders rules: turn-start state, affordability, legal actions, and resolution."""

from __future__ import annotations

from collections import Counter
from copy import deepcopy
from dataclasses import dataclass, field

from .setup import Database, load_database


RESOURCES = ("WOOD", "ORE", "CLAY", "STONE", "GLASS", "PAPYRUS", "TEXTILE")
RAW_RESOURCES = ("WOOD", "ORE", "CLAY", "STONE")
MANUFACTURED_RESOURCES = ("GLASS", "PAPYRUS", "TEXTILE")
DEFAULT_TRADE_PRICE = 2
DISCARD_COINS = 3
STARTING_COINS = 3


@dataclass(frozen=True, order=True)
class ResourcePurchase:
    """One neighbor purchase line item within a build payment."""

    from_seat: int
    resource: str
    qty: int
    unit_price: int

    @property
    def coins(self) -> int:
        return self.qty * self.unit_price

    def to_wire(self) -> dict:
        return {"from_seat": self.from_seat, "resource": self.resource, "qty": self.qty}


@dataclass(frozen=True)
class PaymentPlan:
    """Payable breakdown for a BUILD or WONDER_STAGE action."""

    bank_coins: int = 0
    resources_bought: tuple[ResourcePurchase, ...] = ()
    method: str = "COST"  # "COST", "CHAIN", or "FREE_ABILITY"

    @property
    def trade_coins(self) -> int:
        return sum(item.coins for item in self.resources_bought)

    @property
    def total_coins(self) -> int:
        return self.bank_coins + self.trade_coins

    def to_cost_paid(self) -> dict:
        """Format payment for RFC ACTION_ANNOUNCE.cost_paid."""
        return {
            "coins": self.bank_coins,
            "resources_bought": [item.to_wire() for item in self.resources_bought],
        }


@dataclass(frozen=True)
class ActionChoice:
    """One legal turn action paired with its exact payment breakdown."""

    action: str  # "BUILD", "WONDER_STAGE", or "DISCARD"
    card_id: str
    payment: PaymentPlan = field(default_factory=PaymentPlan)
    stage_index: int | None = None


@dataclass
class PlayerTableau:
    """Public per-seat board state at the start of a turn (local hand stays separate)."""

    seat: int
    wonder_board: str
    wonder_side: str
    coins: int = STARTING_COINS
    built: list[str] = field(default_factory=list)
    built_colors: dict[str, str] = field(default_factory=dict)
    wonder_stages_built: int = 0
    count_vp_effects: list[dict] = field(default_factory=list)
    copied_guild: str | None = None  # For COPY_NEIGHBOR_GUILD (Olympia B)
    # Each slot is a tuple of resource names it can produce (at most 1 resource per build).
    tradable_production: list[tuple[str, ...]] = field(default_factory=list)
    private_production: list[tuple[str, ...]] = field(default_factory=list)
    # Discounts keyed by (direction, resource) -> price ("left" or "right").
    discounts: dict[tuple[str, str], int] = field(default_factory=dict)
    shields: int = 0
    science: list[str] = field(default_factory=list)
    fixed_vp: int = 0
    wonder_vp: int = 0
    abilities: set[str] = field(default_factory=set)
    free_build_used_ages: set[int] = field(default_factory=set)
    victory_tokens: list[int] = field(default_factory=list)
    defeat_tokens: int = 0

    @property
    def all_production(self) -> tuple[tuple[str, ...], ...]:
        return tuple(self.tradable_production) + tuple(self.private_production)

    def trade_price(self, direction: str, resource: str) -> int:
        return self.discounts.get((direction, resource), DEFAULT_TRADE_PRICE)

    def can_use_free_build(self, age: int) -> bool:
        return "ONE_FREE_PER_AGE" in self.abilities and age not in self.free_build_used_ages


@dataclass
class GameSnapshot:
    """Turn-start public game state shared across all seats."""

    age: int
    turn: int
    players: dict[int, PlayerTableau]
    live_seats: tuple[int, ...]
    db: Database

    def clone(self) -> GameSnapshot:
        """Return an independent copy so simultaneous turn actions read turn-start state."""
        return GameSnapshot(
            age=self.age,
            turn=self.turn,
            players=deepcopy(self.players),
            live_seats=self.live_seats,
            db=self.db,
        )


def create_snapshot(
    wonders_by_seat: dict[int, tuple[str, str]],
    *,
    db: Database | None = None,
    age: int = 1,
    turn: int = 1,
) -> GameSnapshot:
    """Initialize all seats with starting coins and Wonder starting resource."""
    database = load_database() if db is None else db
    players: dict[int, PlayerTableau] = {}
    for seat in sorted(wonders_by_seat):
        board, side = wonders_by_seat[seat]
        wonder = database.wonders[board][side]
        players[seat] = PlayerTableau(
            seat=seat,
            wonder_board=board,
            wonder_side=side,
            coins=STARTING_COINS,
            tradable_production=[(wonder["resource"],)],
        )
    return GameSnapshot(
        age=age,
        turn=turn,
        players=players,
        live_seats=tuple(sorted(players)),
        db=database,
    )


def card_info(db: Database, card_id: str, age: int | None = None) -> dict:
    """Look up a card or Guild row by exact name."""
    if age is not None and card_id in db.cards.get(age, {}):
        return db.cards[age][card_id]
    if card_id in db.guilds:
        return db.guilds[card_id]
    for rows in db.cards.values():
        if card_id in rows:
            return rows[card_id]
    raise KeyError(f"unknown card: {card_id!r}")


def next_wonder_stage(snapshot: GameSnapshot, seat: int) -> tuple[int, dict] | None:
    """Return (stage_index, stage_spec) for the seat's next unbuilt Wonder stage, or None."""
    player = snapshot.players[seat]
    stages = snapshot.db.wonders[player.wonder_board][player.wonder_side]["stages"]
    if player.wonder_stages_built >= len(stages):
        return None
    idx = player.wonder_stages_built
    return idx, stages[idx]


def neighbor_seat(seat: int, direction: str, live_seats: tuple[int, ...] | list[int]) -> int | None:
    """Return the adjacent live seat ('left' = previous, 'right' = next) without renumbering."""
    ordered = tuple(sorted(live_seats))
    if seat not in ordered or len(ordered) < 2:
        return None
    pos = ordered.index(seat)
    step = -1 if direction == "left" else 1 if direction == "right" else 0
    if step == 0:
        raise ValueError(f"invalid direction: {direction!r}")
    return ordered[(pos + step) % len(ordered)]


def _expand_resource_cost(cost: dict[str, int]) -> tuple[str, ...]:
    needed: list[str] = []
    for res in RESOURCES:
        qty = cost.get(res, 0)
        if qty > 0:
            needed.extend([res] * qty)
    return tuple(needed)


def _minimal_deficits(
    needed: tuple[str, ...],
    own_slots: tuple[tuple[str, ...], ...],
) -> list[tuple[str, ...]]:
    """Return all distinct minimal uncovered resource tuples after matching own slots."""
    if not needed:
        return [()]

    relevant_slots = tuple(slot for slot in own_slots if any(r in needed for r in slot))
    deficits: set[tuple[str, ...]] = set()
    used = [False] * len(relevant_slots)
    uncovered: list[str] = []

    def backtrack(idx: int) -> None:
        if idx == len(needed):
            # Prune if any uncovered resource could still be satisfied by an unused own slot.
            for rem in uncovered:
                for s_idx, slot in enumerate(relevant_slots):
                    if not used[s_idx] and rem in slot:
                        return
            deficits.add(tuple(sorted(uncovered)))
            return

        res = needed[idx]
        matched_any = False
        tried_slot_shapes: set[tuple[str, ...]] = set()
        for s_idx, slot in enumerate(relevant_slots):
            if not used[s_idx] and res in slot and slot not in tried_slot_shapes:
                tried_slot_shapes.add(slot)
                matched_any = True
                used[s_idx] = True
                backtrack(idx + 1)
                used[s_idx] = False

        # Only leave `res` uncovered if it wasn't matched or if a flexible slot might be
        # needed for a later resource in `needed`.
        if not matched_any or any(
            not used[s_idx] and res in slot and len(slot) > 1
            for s_idx, slot in enumerate(relevant_slots)
        ):
            uncovered.append(res)
            backtrack(idx + 1)
            uncovered.pop()

    backtrack(0)
    # Remove any deficit that is a strict superset of another valid deficit.
    minimal: list[tuple[str, ...]] = []
    counters = [(d, Counter(d)) for d in sorted(deficits, key=lambda d: (len(d), d))]
    for d, c in counters:
        if not any(
            len(other_d) < len(d) and all(c[r] >= other_c[r] for r in other_c)
            for other_d, other_c in counters
        ):
            minimal.append(d)
    return minimal


def purchase_options(cost: dict[str, int], snapshot: GameSnapshot, seat: int) -> list[PaymentPlan]:
    """Return all distinct affordable PaymentPlans for `cost` using turn-start production."""
    player = snapshot.players[seat]
    bank_coins = cost.get("coins", 0)
    if bank_coins > player.coins:
        return []

    needed = _expand_resource_cost(cost)
    if not needed:
        return [PaymentPlan(bank_coins=bank_coins, resources_bought=(), method="COST")]

    deficits = _minimal_deficits(needed, player.all_production)
    if () in deficits:
        return [PaymentPlan(bank_coins=bank_coins, resources_bought=(), method="COST")]

    left_seat = neighbor_seat(seat, "left", snapshot.live_seats)
    right_seat = neighbor_seat(seat, "right", snapshot.live_seats)

    # Build neighbor slot pool: (direction, neighbor_seat, slot_options)
    neighbor_slots: list[tuple[str, int, tuple[str, ...]]] = []
    if left_seat is not None:
        for slot in snapshot.players[left_seat].tradable_production:
            neighbor_slots.append(("left", left_seat, slot))
    if right_seat is not None and right_seat != left_seat:
        for slot in snapshot.players[right_seat].tradable_production:
            neighbor_slots.append(("right", right_seat, slot))

    plans_by_key: dict[tuple[tuple[int, str, int, int], ...], PaymentPlan] = {}
    max_trade_coins = player.coins - bank_coins

    for deficit in deficits:
        usable = [
            (direction, n_seat, slot)
            for direction, n_seat, slot in neighbor_slots
            if any(r in deficit for r in slot)
        ]
        used = [False] * len(usable)
        chosen: list[tuple[int, str, int]] = []  # (from_seat, resource, unit_price)

        def assign(idx: int, spent: int) -> None:
            if spent > max_trade_coins:
                return
            if idx == len(deficit):
                grouped: dict[tuple[int, str, int], int] = Counter(chosen)
                items = tuple(
                    ResourcePurchase(from_seat=s, resource=r, qty=q, unit_price=p)
                    for (s, r, p), q in sorted(grouped.items())
                )
                key = tuple((i.from_seat, i.resource, i.qty, i.unit_price) for i in items)
                if key not in plans_by_key:
                    plans_by_key[key] = PaymentPlan(
                        bank_coins=bank_coins,
                        resources_bought=items,
                        method="COST",
                    )
                return

            res = deficit[idx]
            tried: set[tuple[str, int, tuple[str, ...]]] = set()
            for s_idx, entry in enumerate(usable):
                if used[s_idx]:
                    continue
                direction, n_seat, slot = entry
                if res not in slot or entry in tried:
                    continue
                price = player.trade_price(direction, res)
                if spent + price > max_trade_coins:
                    continue
                tried.add(entry)
                used[s_idx] = True
                chosen.append((n_seat, res, price))
                assign(idx + 1, spent + price)
                chosen.pop()
                used[s_idx] = False

        assign(0, 0)

    return sorted(
        plans_by_key.values(),
        key=lambda p: (p.total_coins, len(p.resources_bought), p.resources_bought),
    )


def legal_actions(hand: tuple[str, ...] | list[str], snapshot: GameSnapshot, seat: int) -> list[ActionChoice]:
    """Return all legal BUILD, WONDER_STAGE, and DISCARD actions for `hand`."""
    player = snapshot.players[seat]
    choices: list[ActionChoice] = []
    stage_info = next_wonder_stage(snapshot, seat)

    for card_id in hand:
        # 1. BUILD
        if card_id not in player.built:
            spec = card_info(snapshot.db, card_id, snapshot.age)
            chain_prereqs = spec.get("chain_from", ())
            if any(prereq in player.built for prereq in chain_prereqs):
                choices.append(
                    ActionChoice(
                        action="BUILD",
                        card_id=card_id,
                        payment=PaymentPlan(bank_coins=0, resources_bought=(), method="CHAIN"),
                    )
                )
            else:
                paid_options = purchase_options(spec.get("cost", {}), snapshot, seat)
                for plan in paid_options:
                    choices.append(ActionChoice(action="BUILD", card_id=card_id, payment=plan))
                is_already_free = any(p.total_coins == 0 for p in paid_options)
                if player.can_use_free_build(snapshot.age) and not is_already_free:
                    choices.append(
                        ActionChoice(
                            action="BUILD",
                            card_id=card_id,
                            payment=PaymentPlan(
                                bank_coins=0,
                                resources_bought=(),
                                method="FREE_ABILITY",
                            ),
                        )
                    )

        # 2. WONDER_STAGE
        if stage_info is not None:
            stage_index, stage_spec = stage_info
            for plan in purchase_options(stage_spec.get("cost", {}), snapshot, seat):
                choices.append(
                    ActionChoice(
                        action="WONDER_STAGE",
                        card_id=card_id,
                        payment=plan,
                        stage_index=stage_index,
                    )
                )

        # 3. DISCARD (always legal)
        choices.append(ActionChoice(action="DISCARD", card_id=card_id))

    return choices


def _count_per_effect(per_spec: dict, reference: GameSnapshot, seat: int, *, include_self_color: str | None = None) -> int:
    """Count matching cards, Wonder stages, or defeat tokens across specified boards."""
    boards = per_spec.get("boards", [])
    target_seats: list[int] = []
    for board_ref in boards:
        if board_ref == "self":
            target_seats.append(seat)
        elif board_ref in ("left", "right"):
            n_seat = neighbor_seat(seat, board_ref, reference.live_seats)
            if n_seat is not None:
                target_seats.append(n_seat)

    total = 0
    colors = set(per_spec.get("colors", ()))
    for t_seat in target_seats:
        tableau = reference.players[t_seat]
        if colors:
            total += sum(1 for c in tableau.built_colors.values() if c in colors)
            if t_seat == seat and include_self_color in colors:
                total += 1
        elif per_spec.get("wonder_stages"):
            total += tableau.wonder_stages_built
        elif per_spec.get("defeat_tokens"):
            total += tableau.defeat_tokens
    return total


def _apply_effects(
    player: PlayerTableau,
    effects: dict,
    reference: GameSnapshot,
    *,
    is_wonder: bool = False,
    card_color: str | None = None,
) -> list[str]:
    """Apply immediate card or Wonder stage effects; return any triggered special abilities."""
    triggered_abilities: list[str] = []

    if "production" in effects:
        slots = [tuple(slot) for slot in effects["production"]]
        if effects.get("tradable", True):
            player.tradable_production.extend(slots)
        else:
            player.private_production.extend(slots)

    if "discount" in effects:
        disc = effects["discount"]
        price = disc["price"]
        for direction in disc["neighbors"]:
            for res in disc["resources"]:
                current = player.discounts.get((direction, res), DEFAULT_TRADE_PRICE)
                player.discounts[(direction, res)] = min(current, price)

    if "coins" in effects:
        player.coins += effects["coins"]

    if "shields" in effects:
        player.shields += effects["shields"]

    if "science" in effects:
        player.science.append(effects["science"])

    if "vp" in effects:
        if is_wonder:
            player.wonder_vp += effects["vp"]
        else:
            player.fixed_vp += effects["vp"]

    if "per" in effects and "coins" in effects["per"]:
        count = _count_per_effect(
            effects["per"],
            reference,
            player.seat,
            include_self_color=card_color,
        )
        player.coins += count * effects["per"]["coins"]

    if "per" in effects and "vp" in effects["per"]:
        player.count_vp_effects.append(deepcopy(effects["per"]))

    if "ability" in effects:
        ability = effects["ability"]
        player.abilities.add(ability)
        triggered_abilities.append(ability)

    return triggered_abilities


def apply_action(
    target: GameSnapshot,
    seat: int,
    action: str,
    *,
    reference: GameSnapshot | None = None,
    card_id: str | None = None,
    payment: PaymentPlan | None = None,
    settle_payments: bool = True,
    stage_index: int | None = None,
) -> list[str]:
    """Apply one validated public action to `target`, using `reference` for turn-start lookups.

    Returns a list of any special Wonder abilities triggered by this action.
    """
    ref = target if reference is None else reference
    player = target.players[seat]
    plan = PaymentPlan() if payment is None else payment

    if action == "DISCARD":
        player.coins += DISCARD_COINS
        return []

    if action not in ("BUILD", "WONDER_STAGE"):
        raise ValueError(f"unknown action: {action!r}")

    # Settle bank and neighbor trade coins.
    if settle_payments:
        if plan.total_coins > player.coins:
            raise ValueError(f"seat {seat} lacks coins for payment ({plan.total_coins} > {player.coins})")
        player.coins -= plan.total_coins
        for purchase in plan.resources_bought:
            target.players[purchase.from_seat].coins += purchase.coins

    if action == "BUILD":
        if card_id is None:
            raise ValueError("BUILD requires card_id")
        if card_id in player.built:
            raise ValueError(f"seat {seat} already built {card_id!r}")
        spec = card_info(target.db, card_id, target.age)
        if plan.method == "FREE_ABILITY":
            if not player.can_use_free_build(target.age):
                raise ValueError(f"seat {seat} cannot use ONE_FREE_PER_AGE in Age {target.age}")
            player.free_build_used_ages.add(target.age)
        player.built.append(card_id)
        player.built_colors[card_id] = spec["color"]
        return _apply_effects(
            player,
            spec.get("effects", {}),
            ref,
            is_wonder=False,
            card_color=spec["color"],
        )

    stages = target.db.wonders[player.wonder_board][player.wonder_side]["stages"]
    expected_idx = player.wonder_stages_built
    idx = expected_idx if stage_index is None else stage_index
    if idx != expected_idx or idx >= len(stages):
        raise ValueError(f"invalid Wonder stage_index {idx} for seat {seat}")
    player.wonder_stages_built += 1
    return _apply_effects(
        player,
        stages[idx].get("effects", {}),
        ref,
        is_wonder=True,
    )


def resolve_turn_payment(
    turn_start: GameSnapshot,
    seat: int,
    action: str,
    *,
    card_id: str | None = None,
    cost_paid: dict | None = None,
    stage_index: int | None = None,
) -> PaymentPlan:
    """Validate public BUILD / WONDER_STAGE legality (including chain_from & affordability) and return PaymentPlan."""
    if action == "DISCARD":
        return PaymentPlan()
    player = turn_start.players[seat]

    if action == "BUILD":
        if card_id is None:
            raise ValueError("BUILD requires card_id")
        if card_id in player.built:
            raise ValueError(f"seat {seat} already built {card_id!r}")
        spec = card_info(turn_start.db, card_id, turn_start.age)
        wire_cost = {"coins": 0, "resources_bought": []} if cost_paid is None else cost_paid
        plan = payment_from_wire(turn_start, seat, wire_cost)
        if len(plan.resources_bought) != len({(i.from_seat, i.resource) for i in plan.resources_bought}):
            raise ValueError(f"duplicate neighbor resource lines in cost_paid for {card_id!r}")

        valid_plans = purchase_options(spec.get("cost", {}), turn_start, seat)
        if plan.total_coins == 0:
            if any(p.total_coins == 0 for p in valid_plans):
                return PaymentPlan(bank_coins=0, resources_bought=(), method="COST")
            if any(prereq in player.built for prereq in spec.get("chain_from", ())):
                return PaymentPlan(bank_coins=0, resources_bought=(), method="CHAIN")
            if player.can_use_free_build(turn_start.age):
                return PaymentPlan(bank_coins=0, resources_bought=(), method="FREE_ABILITY")
            raise ValueError(
                f"zero-cost BUILD of {card_id!r} by seat {seat} has no valid chain_from or free-build ability"
            )

        norm_bought = tuple(sorted(plan.resources_bought))
        if not any(
            p.bank_coins == plan.bank_coins and tuple(sorted(p.resources_bought)) == norm_bought
            for p in valid_plans
        ):
            raise ValueError(f"unaffordable or invalid cost_paid for BUILD {card_id!r} by seat {seat}")
        return plan

    if action == "WONDER_STAGE":
        stages = turn_start.db.wonders[player.wonder_board][player.wonder_side]["stages"]
        expected_idx = player.wonder_stages_built
        idx = expected_idx if stage_index is None else stage_index
        if idx != expected_idx or idx >= len(stages):
            raise ValueError(f"invalid Wonder stage_index {idx} for seat {seat}")
        valid_plans = purchase_options(stages[idx].get("cost", {}), turn_start, seat)
        if not valid_plans:
            raise ValueError(f"seat {seat} cannot afford Wonder stage {idx}")
        return valid_plans[0]

    raise ValueError(f"unknown action: {action!r}")


def available_resource_qty(snapshot: GameSnapshot, seat: int, resource: str) -> int:
    """Count turn-start tradable production slots of `seat` that can supply `resource`."""
    player = snapshot.players[seat]
    return sum(1 for slot in player.tradable_production if resource in slot)


def payment_from_wire(
    snapshot: GameSnapshot,
    buyer_seat: int,
    cost_paid: dict,
    *,
    method: str = "COST",
) -> PaymentPlan:
    """Reconstruct a PaymentPlan from RFC ACTION_ANNOUNCE.cost_paid using turn-start prices."""
    buyer = snapshot.players[buyer_seat]
    left_seat = neighbor_seat(buyer_seat, "left", snapshot.live_seats)
    right_seat = neighbor_seat(buyer_seat, "right", snapshot.live_seats)

    items: list[ResourcePurchase] = []
    for row in cost_paid.get("resources_bought", ()):
        from_seat = row["from_seat"]
        res = row["resource"]
        qty = row["qty"]
        if from_seat == left_seat:
            direction = "left"
        elif from_seat == right_seat:
            direction = "right"
        else:
            raise ValueError(f"seat {from_seat} is not a live neighbor of seat {buyer_seat}")
        unit_price = buyer.trade_price(direction, res)
        items.append(ResourcePurchase(from_seat=from_seat, resource=res, qty=qty, unit_price=unit_price))

    return PaymentPlan(
        bank_coins=cost_paid.get("coins", 0),
        resources_bought=tuple(items),
        method=method,
    )


def score_count_vp(snapshot: GameSnapshot, seat: int) -> int:
    """Evaluate all count-based VP effects (commercial cards, Guilds, copied Guild)."""
    player = snapshot.players[seat]
    total = 0
    for per_spec in player.count_vp_effects:
        total += _count_per_effect(per_spec, snapshot, seat) * per_spec["vp"]
    if player.copied_guild is not None:
        spec = card_info(snapshot.db, player.copied_guild)
        per_spec = spec.get("effects", {}).get("per")
        if per_spec and "vp" in per_spec:
            total += _count_per_effect(per_spec, snapshot, seat) * per_spec["vp"]
    return total


def apply_build_from_discard(target: GameSnapshot, seat: int, card_id: str) -> list[str]:
    """Resolve Halikarnassos PLAY_DISCARDED: build a discarded card for free."""
    player = target.players[seat]
    if not ({"PLAY_DISCARDED", "BUILD_FROM_DISCARD"} & player.abilities):
        raise ValueError(f"seat {seat} does not have PLAY_DISCARDED")
    return apply_action(
        target,
        seat,
        "BUILD",
        card_id=card_id,
        payment=PaymentPlan(bank_coins=0, resources_bought=(), method="DISCARD_ABILITY"),
    )


def apply_copy_neighbor_guild(target: GameSnapshot, seat: int, guild_id: str) -> None:
    """Resolve Olympia B COPY_GUILD at end-of-game scoring."""
    player = target.players[seat]
    if not ({"COPY_GUILD", "COPY_NEIGHBOR_GUILD"} & player.abilities):
        raise ValueError(f"seat {seat} does not have COPY_GUILD")
    left = neighbor_seat(seat, "left", target.live_seats)
    right = neighbor_seat(seat, "right", target.live_seats)
    neighbor_guilds = set()
    for n_seat in (left, right):
        if n_seat is not None:
            neighbor_guilds.update(
                cid for cid, color in target.players[n_seat].built_colors.items()
                if color.upper() == "PURPLE"
            )
    if guild_id not in neighbor_guilds:
        raise ValueError(f"guild {guild_id!r} not built by a live neighbor of seat {seat}")
    player.copied_guild = guild_id