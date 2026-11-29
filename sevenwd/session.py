"""Manifest-based HELLO discovery, chat, seeding, and full 3-Age draft loop."""

import inspect
import secrets
import time
from hashlib import sha256

from .lobby import JOIN_TIMEOUT, MIN_PLAYERS
from .protocol import MessageType as M
from .rules import (
    ActionChoice,
    PaymentPlan,
    apply_action,
    available_resource_qty,
    card_info,
    create_snapshot,
    legal_actions,
    neighbor_seat,
    payment_from_wire,
    purchase_options,
)
from .setup import (
    build_deck,
    deal_age,
    derive_ring,
    derive_seed,
    load_database,
    select_guilds,
    wonder_assignments,
)
from .transport import Transport


COMMANDS = "Commands: peers, dm <peer-id> <text>, say <text>, choices, play <n>, verbose on|off, quit"
SEED_TIMEOUT = 10
TRADE_QUERY_TIMEOUT = 1.0


def neighbor(seat, direction, live_seats):
    """Return the adjacent live seat ('left' or 'right') without renumbering."""
    return neighbor_seat(seat, direction, live_seats)


def card_commitment(card_id, action, nonce):
    """SHA-256(card_id || action || nonce) for CARD_COMMIT / CARD_REVEAL."""
    nonce_bytes = bytes.fromhex(nonce) if isinstance(nonce, str) else nonce
    return sha256(card_id.encode("utf-8") + action.encode("utf-8") + nonce_bytes).hexdigest()


def _pass_direction(age):
    """Ages I and III pass left; Age II passes right."""
    return "right" if age == 2 else "left"


class Session:
    def __init__(self, session_id, peer_id, manifest, emit, output, *, clock=time.monotonic,
                 catalog=None, both_sides=False, db=None):
        self.peer_id = peer_id
        self.manifest = manifest
        self.output = output
        self.clock = clock
        self.live = set(manifest)
        self.hello = set()
        self.hello_ack = set()
        self.deadline = clock() + JOIN_TIMEOUT
        self.established = False
        self.closed = False
        self.catalog = catalog
        self.both_sides = both_sides
        self.db = db
        self.setup_phase = None
        self.setup_deadline = 0
        self.seed_messages = {kind: {} for kind in (M.SEED_COMMIT, M.SEED_REVEAL, M.RING_CONFIRM)}
        self.ring = ()
        self.hand = ()

        # Full 3-Age draft state (Tasks 10-12)
        self.age = 1
        self.turn = 1
        self.snapshot = None
        self.public_log = []
        self.set_aside_cards = []
        self.pending_choice = None
        self.turn_commits = {}
        self.turn_reveals = {}
        self.turn_announces = {}
        self.turn_resolved = False
        self.outbound_pass_sent = False
        self.inbound_pass = None
        self.staged_draft = {}

        # Neighbor trade state (Task 11)
        self._latest_offers = {}
        self._private_trades = {}
        self.private_trade_log = []
        self._pending_trade = None
        self._current_choices = []

        self.transport = Transport(session_id, peer_id, {i: m.endpoint for i, m in manifest.items()},
                                   emit, clock=clock)
        output("Manifest " + self._describe(manifest))
        output(f"Local peer {peer_id}; connecting...")
        for other in self.transport.channels:
            self.transport.send_to(other, M.HELLO, {})

    @property
    def seat(self):
        return self.ring.index(self.peer_id) if self.ring else None

    @property
    def live_seats(self):
        return tuple(idx for idx, pid in enumerate(self.ring) if pid in self.live)

    def _seat_of(self, peer_id):
        return self.ring.index(peer_id) if peer_id in self.ring else None

    def _live_neighbors(self):
        if self.seat is None:
            return set()
        left = neighbor_seat(self.seat, "left", self.live_seats)
        right = neighbor_seat(self.seat, "right", self.live_seats)
        return {s for s in (left, right) if s is not None}

    def _describe(self, ids):
        return ", ".join(f"{i}={self.manifest[i].name!r}@{self.manifest[i].endpoint[0]}:"
                         f"{self.manifest[i].endpoint[1]}" for i in sorted(ids))

    def _connected(self):
        return {self.peer_id} | (self.hello & self.hello_ack & self.live)

    def _remove(self, peer_id):
        self.live.remove(peer_id)
        self.transport.channels.pop(peer_id)
        if self.snapshot is not None:
            self.snapshot.live_seats = self.live_seats
        self.output(f"Peer {peer_id} disconnected.")

    def _establish(self, now):
        self.established = True
        self.output("Session established. " + COMMANDS)
        if self.catalog is not None:
            self.nonce = secrets.token_bytes(32)
            self.setup_phase, self.setup_deadline = M.SEED_COMMIT, now + SEED_TIMEOUT
            self._broadcast_setup(M.SEED_COMMIT, {"commitment": sha256(self.nonce).hexdigest()})
            self._advance_setup(now)

    def _broadcast_setup(self, kind, body):
        self.seed_messages[kind][self.peer_id] = body
        self.transport.broadcast(kind, body)

    def _setup_error(self, code, peer_id, detail):
        self.output(f"{code} from peer {peer_id}: {detail}")
        seat = self.ring.index(peer_id) if self.ring else peer_id - 1
        self.transport.broadcast(M.ERROR, {"code": code, "offending_peer": seat, "detail": detail})

    def _init_draft_snapshot(self):
        db = self.db
        if db is None:
            try:
                db = load_database()
            except OSError:
                return
        wonders_by_seat = {
            info["seat"]: (info["wonder_board"], info["wonder_side"])
            for info in self.wonders.values()
        }
        if all(board in db.wonders and side in db.wonders[board]
               for board, side in wonders_by_seat.values()):
            self.db = db
            self.snapshot = create_snapshot(wonders_by_seat, db=db, age=self.age, turn=self.turn)

    def _build_age_deck(self, age):
        params = inspect.signature(build_deck).parameters
        if "guilds" in params:
            guilds = getattr(self, "guilds", ()) if age == 3 else ()
            return build_deck(age, len(self.ring), counts=self.catalog.counts, guilds=guilds)
        return build_deck(age, len(self.ring), counts=self.catalog.counts)

    def _refresh_choices(self):
        if self.snapshot is not None and self.hand and self.seat is not None:
            self._current_choices = legal_actions(self.hand, self.snapshot, self.seat)
        else:
            self._current_choices = [ActionChoice("DISCARD", c) for c in self.hand]

    def format_choices(self):
        """Return a numbered string of affordable actions for the current hand."""
        self._refresh_choices()
        lines = [f"Age {self.age} Turn {self.turn} choices:"]
        for idx, ch in enumerate(self._current_choices, start=1):
            if ch.action == "DISCARD":
                lines.append(f"  {idx}. DISCARD {ch.card_id} (+3 coins)")
            elif ch.action == "WONDER_STAGE":
                lines.append(
                    f"  {idx}. WONDER_STAGE {ch.stage_index + 1} with {ch.card_id} "
                    f"(cost {ch.payment.total_coins} coins)"
                )
            else:
                lines.append(
                    f"  {idx}. BUILD {ch.card_id} [{ch.payment.method}] "
                    f"(cost {ch.payment.total_coins} coins)"
                )
        return "\n".join(lines)

    def _advance_setup(self, now):
        while not self.closed and self.setup_phase in self.seed_messages:
            kind = self.setup_phase
            messages = self.seed_messages[kind]
            if kind == M.RING_CONFIRM:
                for peer_id in sorted(self.live & messages.keys()):
                    if any(messages[peer_id][key] != value for key, value in self.wonders[peer_id].items()):
                        self._setup_error("RING_MISMATCH", peer_id, "Seat or Wonder differs from local derivation")
                        self.close("PROTOCOL_VIOLATION", "Opening deal aborted: ring mismatch.")
                        return
            missing = self.live - messages.keys()
            if missing and now < self.setup_deadline:
                return
            if kind == M.RING_CONFIRM and missing:
                for peer_id in sorted(missing):
                    self._setup_error("TIMEOUT", peer_id, "Missing RING_CONFIRM")
                self.close("TIMEOUT", "Opening deal aborted: ring confirmation timed out.")
                return
            for peer_id in sorted(missing):
                self._setup_error("TIMEOUT", peer_id, f"Missing {kind.name}")
                self._remove(peer_id)
            if kind == M.SEED_REVEAL:
                commits = self.seed_messages[M.SEED_COMMIT]
                nonces = {i: bytes.fromhex(messages[i]["nonce"]) for i in self.live}
                for peer_id, nonce in sorted(nonces.items()):
                    if sha256(nonce).hexdigest() != commits[peer_id]["commitment"]:
                        self._setup_error("COMMITMENT_MISMATCH", peer_id, "Seed reveal differs from commitment")
                        self._remove(peer_id)
            if len(self.live) < MIN_PLAYERS:
                self.close("QUORUM_LOST", "Opening deal aborted: fewer than three live peers.")
                return
            if kind == M.SEED_COMMIT:
                self.setup_phase, self.setup_deadline = M.SEED_REVEAL, now + SEED_TIMEOUT
                self._broadcast_setup(M.SEED_REVEAL, {"nonce": self.nonce.hex()})
            elif kind == M.SEED_REVEAL:
                self.seed = derive_seed({i: nonces[i] for i in self.live})
                self.ring = derive_ring(self.seed, self.live)
                boards = wonder_assignments(self.seed, self.catalog.boards, len(self.live),
                                            both_sides=self.both_sides)
                self.wonders = {i: {"seat": seat, "wonder_board": board, "wonder_side": side}
                                for seat, (i, (board, side)) in enumerate(zip(self.ring, boards, strict=True))}
                self.guilds = select_guilds(self.seed, self.catalog.guilds, len(self.live))
                self.setup_phase, self.setup_deadline = M.RING_CONFIRM, now + SEED_TIMEOUT
                self._broadcast_setup(M.RING_CONFIRM, self.wonders[self.peer_id])
            else:
                deck = self._build_age_deck(1)
                self.hand = deal_age(deck, self.seed, 1)[self.ring.index(self.peer_id)]
                self.age, self.turn = 1, 1
                self._init_draft_snapshot()
                self.setup_phase = "ready"
                self._refresh_choices()
                self.output("Age I hand: " + ", ".join(self.hand))
                self._drain_staged_draft()
                self._advance_draft()

    # --- Neighbor commerce (Task 11) ---

    def _on_trade_message(self, peer_id, kind, body, now):
        if self.setup_phase != "ready" or self.snapshot is None:
            self._setup_error("OUT_OF_PHASE", peer_id, f"Unexpected {kind.name} outside active draft")
            return
        sender_seat = self._seat_of(peer_id)
        if sender_seat not in self._live_neighbors():
            self._setup_error("OUT_OF_PHASE", peer_id, f"Trade message from non-neighbor seat {sender_seat}")
            return

        if kind == M.RESOURCE_QUERY:
            res = body["resource"]
            qty_avail = available_resource_qty(self.snapshot, self.seat, res)
            direction = "left" if neighbor_seat(sender_seat, "left", self.live_seats) == self.seat else "right"
            price = self.snapshot.players[sender_seat].trade_price(direction, res)
            self.transport.send_to(
                peer_id,
                M.RESOURCE_OFFER,
                {"resource": res, "qty_available": qty_avail, "price_per_unit": price},
            )
            return

        if kind == M.RESOURCE_OFFER:
            res = body["resource"]
            self._latest_offers[(sender_seat, res)] = (body["qty_available"], body["price_per_unit"])
            self._check_pending_trade(now)
            return

        if kind == M.RESOURCE_BUY:
            key = (sender_seat, self.seat, body["resource"], body["qty"])
            if key not in self._private_trades:
                self._private_trades[key] = body["coins"]
                self.private_trade_log.append(
                    {
                        "age": self.age,
                        "turn": self.turn,
                        "buyer_seat": sender_seat,
                        "seller_seat": self.seat,
                        "resource": body["resource"],
                        "qty": body["qty"],
                        "coins": body["coins"],
                    }
                )

    def _start_trade_for_choice(self, choice, fallback_plans, now):
        self._pending_trade = {
            "choice": choice,
            "fallbacks": list(fallback_plans),
            "queries": {},
        }
        for item in choice.payment.resources_bought:
            key = (item.from_seat, item.resource)
            self._pending_trade["queries"][key] = {
                "qty": item.qty,
                "price": item.unit_price,
                "sent_at": now,
                "retries": 0,
            }
            self.transport.send_to(
                self.ring[item.from_seat],
                M.RESOURCE_QUERY,
                {"resource": item.resource, "qty": item.qty},
            )

    def _check_pending_trade(self, now):
        trade = self._pending_trade
        if trade is None:
            return
        all_ready = True
        for (n_seat, res), req in trade["queries"].items():
            offer = self._latest_offers.get((n_seat, res))
            if offer is None:
                all_ready = False
                continue
            qty_avail, price = offer
            if qty_avail < req["qty"] or price > req["price"]:
                self._advance_trade_fallback(now)
                return
        if all_ready:
            choice = trade["choice"]
            for item in choice.payment.resources_bought:
                key = (self.seat, item.from_seat, item.resource, item.qty)
                self._private_trades[key] = item.coins
                self.transport.send_to(
                    self.ring[item.from_seat],
                    M.RESOURCE_BUY,
                    {"resource": item.resource, "qty": item.qty, "coins": item.coins},
                )
            self._pending_trade = None
            self._commit_choice(choice)

    def _tick_trade(self, now):
        trade = self._pending_trade
        if trade is None:
            return
        for (n_seat, res), req in trade["queries"].items():
            if (n_seat, res) in self._latest_offers:
                continue
            if now - req["sent_at"] >= TRADE_QUERY_TIMEOUT:
                if req["retries"] == 0:
                    req["retries"] = 1
                    req["sent_at"] = now
                    self.transport.send_to(
                        self.ring[n_seat],
                        M.RESOURCE_QUERY,
                        {"resource": res, "qty": req["qty"]},
                    )
                else:
                    self._advance_trade_fallback(now)
                    return

    def _advance_trade_fallback(self, now):
        trade = self._pending_trade
        if trade is None:
            return
        choice = trade["choice"]
        fallbacks = trade["fallbacks"]
        if fallbacks:
            next_plan = fallbacks.pop(0)
            next_choice = ActionChoice(
                action=choice.action,
                card_id=choice.card_id,
                payment=next_plan,
                stage_index=choice.stage_index,
            )
            if next_plan.resources_bought:
                self._start_trade_for_choice(next_choice, fallbacks, now)
            else:
                self._pending_trade = None
                self._commit_choice(next_choice)
        else:
            self._pending_trade = None
            self._commit_choice(ActionChoice(action="DISCARD", card_id=choice.card_id))

    # --- Draft turn & full 3-Age loop (Tasks 10-12) ---

    def choose(self, card_or_choice, action=None, *, payment=None, stage_index=None, now=None):
        """Commit a private (card, action) or ActionChoice for the current (age, turn)."""
        if self.closed or self.setup_phase != "ready":
            raise RuntimeError("session is not ready for drafting")
        if self.turn_resolved or self.outbound_pass_sent:
            raise RuntimeError("cannot commit before outbound and inbound hand pass complete")
        if self.pending_choice is not None or self._pending_trade is not None:
            raise RuntimeError(f"already committed for Age {self.age} Turn {self.turn}")

        if isinstance(card_or_choice, ActionChoice):
            choice = card_or_choice
        else:
            if action is None:
                raise ValueError("action is required when passing card_id")
            plan = PaymentPlan() if payment is None else payment
            choice = ActionChoice(
                action=action,
                card_id=card_or_choice,
                payment=plan,
                stage_index=stage_index,
            )

        if choice.card_id not in self.hand:
            raise ValueError(f"card {choice.card_id!r} is not in local hand")
        if choice.action not in ("BUILD", "WONDER_STAGE", "DISCARD"):
            raise ValueError(f"invalid action: {choice.action!r}")

        if choice.payment.resources_bought:
            fallbacks = []
            if self.snapshot is not None:
                if choice.action == "BUILD":
                    spec = card_info(self.snapshot.db, choice.card_id, self.age)
                    all_plans = purchase_options(spec.get("cost", {}), self.snapshot, self.seat)
                else:
                    stages = self.snapshot.db.wonders[self.snapshot.players[self.seat].wonder_board][
                        self.snapshot.players[self.seat].wonder_side
                    ]["stages"]
                    idx = self.snapshot.players[self.seat].wonder_stages_built
                    all_plans = purchase_options(stages[idx].get("cost", {}), self.snapshot, self.seat)
                fallbacks = [p for p in all_plans if p != choice.payment]
            cur_now = self.clock() if now is None else now
            self._start_trade_for_choice(choice, fallbacks, cur_now)
            return None

        return self._commit_choice(choice)

    def _commit_choice(self, choice):
        nonce = secrets.token_bytes(32)
        commit_hash = card_commitment(choice.card_id, choice.action, nonce)
        self.pending_choice = {
            "card_id": choice.card_id,
            "action": choice.action,
            "nonce": nonce.hex(),
            "commitment": commit_hash,
            "payment": choice.payment,
            "stage_index": choice.stage_index,
        }
        body = {"age": self.age, "turn": self.turn, "commitment": commit_hash}
        self.turn_commits[self.peer_id] = body
        self.transport.broadcast(M.CARD_COMMIT, body)
        self._drain_staged_draft()
        self._advance_draft()
        return body

    def _next_step(self):
        if self.setup_phase == M.RING_CONFIRM:
            return None
        if self.turn < 6:
            return (self.age, self.turn + 1)
        if self.age < 3:
            return (self.age + 1, 1)
        return None

    def _on_draft_message(self, sender, kind, body, now=None):
        now = self.clock() if now is None else now
        if sender == self.peer_id or sender not in self.live:
            return

        if kind in (M.RESOURCE_QUERY, M.RESOURCE_OFFER, M.RESOURCE_BUY):
            self._on_trade_message(sender, kind, body, now)
            return

        # Only accept or stage draft turn messages when ring exists or draft is active.
        if self.setup_phase not in ("ready", M.RING_CONFIRM) or not self.ring:
            self._setup_error("OUT_OF_PHASE", sender, f"Draft message {kind.name} in phase {self.setup_phase}")
            return

        cur = (1, 1) if self.setup_phase == M.RING_CONFIRM else (self.age, self.turn)
        nxt = self._next_step()
        target = (body["age"], body["turn"])

        if target != cur and target != nxt:
            self._setup_error(
                "OUT_OF_PHASE",
                sender,
                f"{kind.name} for Age {target[0]} Turn {target[1]} outside active window {cur}",
            )
            return

        if kind == M.HAND_PASS:
            if target != cur:
                self._setup_error("OUT_OF_PHASE", sender, "HAND_PASS for non-current turn")
                return
            expected_from_seat = neighbor(
                self.seat,
                "right" if _pass_direction(body["age"]) == "left" else "left",
                self.live_seats,
            )
            if expected_from_seat is None or self.ring[expected_from_seat] != sender:
                self._setup_error("OUT_OF_PHASE", sender, "HAND_PASS from unexpected neighbor")
                return
            if body["turn"] == 6 and body["cards"]:
                self._setup_error("MALFORMED_MESSAGE", sender, "Turn 6 HAND_PASS must be empty")
                return

        self.staged_draft.setdefault(target, []).append((sender, kind, body))
        if self.setup_phase == "ready" and target == (self.age, self.turn):
            self._drain_staged_draft()
            self._advance_draft()

    def _drain_staged_draft(self):
        """Apply staged messages that match the current (age, turn) in protocol dependency order."""
        if self.setup_phase != "ready":
            return
        key = (self.age, self.turn)
        queue = self.staged_draft.get(key)
        if not queue:
            return

        progressed = True
        while progressed and queue:
            progressed = False
            deferred = []
            for sender, kind, body in queue:
                if sender not in self.live:
                    progressed = True
                    continue
                if kind == M.CARD_COMMIT:
                    if sender not in self.turn_commits:
                        self.turn_commits[sender] = body
                    progressed = True
                elif kind == M.CARD_REVEAL:
                    if sender not in self.turn_commits:
                        deferred.append((sender, kind, body))
                        continue
                    progressed = True
                    if sender in self.turn_reveals:
                        continue
                    if body["action"] == "BUILD":
                        expected = card_commitment(body["card_id"], "BUILD", body["nonce"])
                        if expected != self.turn_commits[sender]["commitment"]:
                            self._setup_error("COMMITMENT_MISMATCH", sender, "BUILD reveal differs from commitment")
                            continue
                    self.turn_reveals[sender] = body
                elif kind == M.ACTION_ANNOUNCE:
                    if sender not in self.turn_reveals:
                        deferred.append((sender, kind, body))
                        continue
                    progressed = True
                    if sender in self.turn_announces:
                        continue
                    reveal = self.turn_reveals[sender]
                    if body["action"] != reveal["action"] or (
                        body["action"] == "BUILD" and body.get("card_id") != reveal.get("card_id")
                    ):
                        self._setup_error("COMMITMENT_MISMATCH", sender, "ACTION_ANNOUNCE differs from CARD_REVEAL")
                        continue
                    self.turn_announces[sender] = body
                elif kind == M.HAND_PASS:
                    # Staging inbound_pass never triggers an early commit or early turn advance.
                    self.inbound_pass = tuple(body["cards"])
                    progressed = True
            queue[:] = deferred

        if not queue:
            self.staged_draft.pop(key, None)

    def _advance_draft(self):
        while not self.closed and self.setup_phase == "ready":
            self._drain_staged_draft()

            # 1. Commit barrier -> reveal (requires local pending_choice; early HAND_PASS cannot trigger this)
            if (self.pending_choice is not None
                    and self.peer_id not in self.turn_reveals
                    and self.live <= self.turn_commits.keys()):
                action = self.pending_choice["action"]
                reveal_body = {
                    "age": self.age,
                    "turn": self.turn,
                    "action": action,
                    "nonce": self.pending_choice["nonce"],
                }
                if action == "BUILD":
                    reveal_body["card_id"] = self.pending_choice["card_id"]
                self.turn_reveals[self.peer_id] = reveal_body
                self.transport.broadcast(M.CARD_REVEAL, reveal_body)

            # 2. Reveal barrier -> announce
            if (self.pending_choice is not None
                    and self.peer_id not in self.turn_announces
                    and self.live <= self.turn_reveals.keys()):
                action = self.pending_choice["action"]
                ann_body = {"age": self.age, "turn": self.turn, "action": action}
                if action == "BUILD":
                    ann_body["card_id"] = self.pending_choice["card_id"]
                    ann_body["cost_paid"] = self.pending_choice["payment"].to_cost_paid()
                elif action == "WONDER_STAGE":
                    ann_body["stage_index"] = self.pending_choice["stage_index"]
                self.turn_announces[self.peer_id] = ann_body
                self.transport.broadcast(M.ACTION_ANNOUNCE, ann_body)

            # 3. Announce barrier -> apply public actions in stable seat order & pass hand
            if not self.turn_resolved and self.live <= self.turn_announces.keys():
                self.turn_resolved = True
                turn_start = self.snapshot.clone() if self.snapshot is not None else None
                for seat in sorted(self.live_seats):
                    pid = self.ring[seat]
                    ann = self.turn_announces[pid]
                    action = ann["action"]
                    card_id = ann.get("card_id") if action == "BUILD" else None
                    payment = None
                    if action == "BUILD" and "cost_paid" in ann:
                        if turn_start is not None:
                            payment = payment_from_wire(turn_start, seat, ann["cost_paid"])
                        else:
                            payment = PaymentPlan(bank_coins=ann["cost_paid"]["coins"])
                    elif action == "WONDER_STAGE" and seat == self.seat and self.pending_choice is not None:
                        payment = self.pending_choice["payment"]
                    if self.snapshot is not None:
                        apply_action(
                            self.snapshot,
                            seat,
                            action,
                            reference=turn_start,
                            card_id=card_id,
                            payment=payment,
                            stage_index=ann.get("stage_index"),
                        )
                    entry = {"age": self.age, "turn": self.turn, "seat": seat, "action": action}
                    if action == "BUILD":
                        entry["card_id"] = card_id
                        entry["cost_paid"] = ann["cost_paid"]
                    elif action == "WONDER_STAGE":
                        entry["stage_index"] = ann["stage_index"]
                    self.public_log.append(entry)

                remaining = list(self.hand)
                remaining.remove(self.pending_choice["card_id"])
                self.hand = ()
                if self.turn == 6:
                    # On ordinary turn 6, silently set aside the unused final card (0 coins).
                    if remaining:
                        self.set_aside_cards.append((self.age, remaining[0]))
                    cards_to_pass = []
                else:
                    cards_to_pass = remaining
                target_seat = neighbor(self.seat, _pass_direction(self.age), self.live_seats)
                if target_seat is not None:
                    self.outbound_pass_sent = True
                    self.transport.send_to(
                        self.ring[target_seat],
                        M.HAND_PASS,
                        {"age": self.age, "turn": self.turn, "cards": cards_to_pass},
                    )

            # 4. Complete turn only after both outbound and inbound hand passes finish
            if not (self.turn_resolved and self.outbound_pass_sent and self.inbound_pass is not None):
                return

            completed_age = self.age
            completed_turn = self.turn
            inbound_cards = self.inbound_pass

            self.staged_draft.pop((completed_age, completed_turn), None)
            self.pending_choice = None
            self.turn_commits.clear()
            self.turn_reveals.clear()
            self.turn_announces.clear()
            self.turn_resolved = False
            self.outbound_pass_sent = False
            self.inbound_pass = None
            self._latest_offers.clear()
            self._private_trades.clear()
            self._pending_trade = None

            if completed_turn < 6:
                self.hand = inbound_cards
                self.turn = completed_turn + 1
                if self.snapshot is not None:
                    self.snapshot.turn = self.turn
                self._refresh_choices()
            elif completed_age < 3:
                self.age = completed_age + 1
                self.turn = 1
                if self.snapshot is not None:
                    self.snapshot.age = self.age
                    self.snapshot.turn = 1
                if self.catalog is not None and hasattr(self, "seed"):
                    deck = self._build_age_deck(self.age)
                    self.hand = deal_age(deck, self.seed, self.age)[self.seat]
                else:
                    self.hand = ()
                self._refresh_choices()
                label = "II" if self.age == 2 else "III"
                self.output(f"Age {label} hand: " + ", ".join(self.hand))
            else:
                self.hand = ()
                self._current_choices = []
                self.setup_phase = "complete"
                self.output("Age III complete.")
                return

            # Loop again if messages for the newly entered (age, turn) were already staged.
            if (self.age, self.turn) not in self.staged_draft:
                return

    def on_message(self, packet, source, now):
        if not self.established and now >= self.deadline:
            self.tick(now)
        if now >= self.setup_deadline:
            self._advance_setup(now)
        if self.closed:
            return
        for message in self.transport.on_packet(packet, source, now):
            sender, kind, body = message.sender_id, message.kind, message.payload
            if kind == M.HELLO:
                self.hello.add(sender)
                self.transport.send_to(sender, M.HELLO_ACK, {})
            elif kind == M.HELLO_ACK:
                self.hello_ack.add(sender)
            elif kind == M.DISCONNECT:
                self._remove(sender)
                if len(self.live) < MIN_PLAYERS:
                    self.close("QUORUM_LOST", "Session aborted: fewer than three live peers.")
                    return
                if self.setup_phase == M.RING_CONFIRM:
                    self.close("PROTOCOL_VIOLATION", "Opening deal aborted: peer left during ring confirmation.")
                    return
            elif kind in self.seed_messages and self.catalog is not None:
                if self.setup_phase in ("ready", "complete"):
                    self._setup_error("OUT_OF_PHASE", sender, f"Unexpected {kind.name} after setup")
                    continue
                self.seed_messages[kind].setdefault(sender, body)
            elif kind in (
                M.CARD_COMMIT,
                M.CARD_REVEAL,
                M.ACTION_ANNOUNCE,
                M.HAND_PASS,
                M.RESOURCE_QUERY,
                M.RESOURCE_OFFER,
                M.RESOURCE_BUY,
            ):
                self._on_draft_message(sender, kind, body, now)
            elif kind in (M.DIRECT_MESSAGE, M.GROUP_MESSAGE) and sender in self.hello:
                label = "DM" if kind == M.DIRECT_MESSAGE else "Group"
                self.output(f"{label} from {sender} ({self.manifest[sender].name!r}): {body['text']!r}")
        if not self.established and self._connected() == self.live:
            self._establish(now)
        self._advance_setup(now)

    def tick(self, now):
        if self.closed:
            return
        for peer_id in self.transport.tick(now):
            self.output(f"Reliable channel to peer {peer_id} failed.")
        if not self.established and now >= self.deadline:
            for peer_id in sorted(self.live - self._connected()):
                self._remove(peer_id)
            if len(self.live) < MIN_PLAYERS:
                self.close("QUORUM_LOST", "Join timed out: fewer than three live peers.")
            else:
                self._establish(now)
        self._advance_setup(now)
        self._tick_trade(now)

    def close(self, reason="USER_QUIT", status="Session closed."):
        if not self.closed:
            self.transport.broadcast(M.DISCONNECT, {"reason": reason})
            self.closed = True
            self.output(status)

    def on_command(self, command):
        parts = command.split(maxsplit=2)
        if not parts:
            return
        verb = parts[0]
        if parts == ["peers"]:
            self.output("Peers " + self._describe(self.live))
        elif parts == ["quit"]:
            self.close()
        elif parts == ["choices"]:
            if self.setup_phase != "ready":
                self.output("Draft is not active.")
            else:
                self.output(self.format_choices())
        elif verb == "play" and len(parts) == 2 and parts[1].isdigit():
            if self.setup_phase != "ready":
                self.output("Draft is not active.")
                return
            self._refresh_choices()
            idx = int(parts[1]) - 1
            if not (0 <= idx < len(self._current_choices)):
                self.output(f"Choice must be between 1 and {len(self._current_choices)}.")
                return
            try:
                self.choose(self._current_choices[idx])
                self.output(f"Committed choice {idx + 1}.")
            except (RuntimeError, ValueError) as exc:
                self.output(str(exc))
        elif verb in ("dm", "say"):
            if not self.established or self.closed:
                self.output("Chat requires an established session.")
                return
            peer_id = None
            if verb == "dm":
                if len(parts) != 3 or parts[1] not in {str(i) for i in self.transport.channels}:
                    self.output("Usage: dm <other live peer-id> <text>")
                    return
                peer_id = int(parts[1])
                text = parts[2]
            else:
                words = command.split(maxsplit=1)
                if len(words) != 2:
                    self.output("Usage: say <text>")
                    return
                text = words[1]
            if len(text.encode("utf-8", errors="surrogatepass")) > 1000:
                self.output("Chat is limited to 1000 UTF-8 bytes.")
                return
            try:
                if peer_id is None:
                    for skipped in self.transport.broadcast(M.GROUP_MESSAGE, {"text": text}):
                        self.output(f"Reliable channel to peer {skipped} failed.")
                elif not self.transport.send_to(peer_id, M.DIRECT_MESSAGE, {"text": text}):
                    self.output(f"Reliable channel to peer {peer_id} failed.")
            except ValueError:
                self.output("Chat text is not valid UTF-8.")
