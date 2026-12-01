"""Manifest-based HELLO discovery, chat, seeding, 3-Age draft, commerce, scoring, and fault recovery."""

import inspect
import secrets
import time
from hashlib import sha256

from .failures import IncidentTracker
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
    resolve_turn_payment,
)
from .scoring import (
    age_shields,
    diff_categories,
    final_result,
    resolve_military,
    score_player,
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
TRADE_QUERY_TIMEOUT = 5.0
AGE_END_TIMEOUT = 10
SCORE_TIMEOUT = 10
TURN_TIMEOUT = 8       # RFC Â§10: 8 s barrier window; two consecutive misses -> DISCONNECTED
PROBE_TIMEOUT = 0.25   # per PING; at most two PINGs per incident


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
                 catalog=None, both_sides=False, db=None,
                 join_timeout=None, seed_timeout=None, turn_timeout=None,
                 resource_timeout=None, score_timeout=None, age_end_timeout=None,
                 probe_timeout=None, transport_timings=None):
        self.peer_id = peer_id
        self.manifest = manifest
        self.output = output
        self.clock = clock
        self.now = clock()
        self.join_timeout = JOIN_TIMEOUT if join_timeout is None else join_timeout
        self.seed_timeout = SEED_TIMEOUT if seed_timeout is None else seed_timeout
        self.turn_timeout = TURN_TIMEOUT if turn_timeout is None else turn_timeout
        self.resource_timeout = TRADE_QUERY_TIMEOUT if resource_timeout is None else resource_timeout
        self.score_timeout = SCORE_TIMEOUT if score_timeout is None else score_timeout
        self.age_end_timeout = AGE_END_TIMEOUT if age_end_timeout is None else age_end_timeout
        self.probe_timeout = PROBE_TIMEOUT if probe_timeout is None else probe_timeout
        self.live = set(manifest)
        self.hello = set()
        self.hello_ack = set()
        self.deadline = self.now + self.join_timeout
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

        # Neighbor trade & CLI choice state (Task 11)
        self._latest_offers = {}
        self._private_trades = {}
        self.private_trade_log = []
        self._pending_trade = None
        self._current_choices = []

        # Age end, scoring and failure state (Tasks 13-14)
        self.stage = "draft"  # draft -> age_end -> scoring -> ending -> done
        self.stage_deadline = None
        self.turn_started = None
        self.missed_windows = {}
        self.age_end = {}
        self.military_resolved = set()
        self.scoring_snapshot = None
        self.score_expected = {}
        self.score_reports = {}
        self.game_ends = {}
        self.result = None
        self.game_end_sent = False
        self.incidents = IncidentTracker()
        self.own_incident = {}
        self.probes = {}
        self.alive_incidents = set()
        self.failed_channels = set()

        self.transport = Transport(session_id, peer_id, {i: m.endpoint for i, m in manifest.items()},
                                   emit, clock=clock, **(transport_timings or {}))
        output("Manifest " + self._describe(manifest))
        output(f"Local peer {peer_id}; connecting...")
        for other in self.transport.channels:
            self.transport.send_to(other, M.HELLO, {})

    @property
    def seat(self):
        return self.ring.index(self.peer_id) if self.ring else None

    @property
    def future(self):
        """Staged messages waiting for a future turn or Age."""
        cur = (1, 1) if self.setup_phase == M.RING_CONFIRM else (self.age, self.turn)
        return [
            item
            for key, items in self.staged_draft.items()
            if key != cur or self.setup_phase != "ready"
            for item in items
        ]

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
        """Global removal. The seat is skipped, never renumbered."""
        if peer_id not in self.live:
            return
        self.live.remove(peer_id)
        self.transport.channels.pop(peer_id, None)
        self.incidents.forget(peer_id)
        for key in [k for k in self.probes if k[0] == peer_id]:
            del self.probes[key]
        self.missed_windows.pop(peer_id, None)
        if self.snapshot is not None:
            self.snapshot.live_seats = self.live_seats
        self.output(f"Peer {peer_id} disconnected.")

    def _after_removal(self, now):
        """Abort below quorum; otherwise let every barrier re-check against the smaller live set."""
        if self.closed:
            return
        if len(self.live) < MIN_PLAYERS:
            self.close("QUORUM_LOST", "Session aborted: fewer than three live peers.")
            return
        if self.setup_phase == M.RING_CONFIRM:
            self.close("PROTOCOL_VIOLATION", "Opening deal aborted: peer left during ring confirmation.")
            return
        self._drain_staged_draft()
        self._advance_draft()
        self._advance_game(now)

    def _establish(self, now):
        self.established = True
        self.output("Session established. " + COMMANDS)
        if self.catalog is not None:
            self.nonce = secrets.token_bytes(32)
            self.setup_phase, self.setup_deadline = M.SEED_COMMIT, now + self.seed_timeout
            self._broadcast_setup(M.SEED_COMMIT, {"commitment": sha256(self.nonce).hexdigest()})
            self._advance_setup(now)

    def _broadcast_setup(self, kind, body):
        self.seed_messages[kind][self.peer_id] = body
        self.transport.broadcast(kind, body)

    def _emit_error(self, code, peer_id, detail, incident_id=None):
        """Single point that logs and broadcasts every ERROR (all seven RFC codes)."""
        self.output(f"{code} from peer {peer_id}: {detail}")
        # No seat exists during commit/reveal; use the zero-based manifest index.
        seat = self.ring.index(peer_id) if self.ring else peer_id - 1
        body = {"code": code, "offending_peer": seat, "detail": detail}
        if incident_id is not None:
            body["incident_id"] = incident_id
        self.transport.broadcast(M.ERROR, body)

    _setup_error = _emit_error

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
                        self._emit_error("RING_MISMATCH", peer_id, "Seat or Wonder differs from local derivation")
                        self.close("PROTOCOL_VIOLATION", "Opening deal aborted: ring mismatch.")
                        return
            missing = self.live - messages.keys()
            if missing and now < self.setup_deadline:
                return
            if kind == M.RING_CONFIRM and missing:
                for peer_id in sorted(missing):
                    self._emit_error("TIMEOUT", peer_id, "Missing RING_CONFIRM")
                self.close("TIMEOUT", "Opening deal aborted: ring confirmation timed out.")
                return
            for peer_id in sorted(missing):
                self._emit_error("TIMEOUT", peer_id, f"Missing {kind.name}")
                self._remove(peer_id)
            if kind == M.SEED_REVEAL:
                commits = self.seed_messages[M.SEED_COMMIT]
                nonces = {i: bytes.fromhex(messages[i]["nonce"]) for i in self.live}
                for peer_id, nonce in sorted(nonces.items()):
                    if sha256(nonce).hexdigest() != commits[peer_id]["commitment"]:
                        self._emit_error("COMMITMENT_MISMATCH", peer_id, "Seed reveal differs from commitment")
                        self._remove(peer_id)
            if len(self.live) < MIN_PLAYERS:
                self.close("QUORUM_LOST", "Opening deal aborted: fewer than three live peers.")
                return
            if kind == M.SEED_COMMIT:
                self.setup_phase, self.setup_deadline = M.SEED_REVEAL, now + self.seed_timeout
                self._broadcast_setup(M.SEED_REVEAL, {"nonce": self.nonce.hex()})
            elif kind == M.SEED_REVEAL:
                self.seed = derive_seed({i: nonces[i] for i in self.live})
                self.ring = derive_ring(self.seed, self.live)
                boards = wonder_assignments(self.seed, self.catalog.boards, len(self.live),
                                            both_sides=self.both_sides)
                self.wonders = {i: {"seat": seat, "wonder_board": board, "wonder_side": side}
                                for seat, (i, (board, side)) in enumerate(zip(self.ring, boards, strict=True))}
                self.guilds = select_guilds(self.seed, self.catalog.guilds, len(self.live))
                self.setup_phase, self.setup_deadline = M.RING_CONFIRM, now + self.seed_timeout
                self._broadcast_setup(M.RING_CONFIRM, self.wonders[self.peer_id])
            else:
                deck = self._build_age_deck(1)
                self.hand = deal_age(deck, self.seed, 1)[self.ring.index(self.peer_id)]
                self.age, self.turn = 1, 1
                self._init_draft_snapshot()
                self.setup_phase = "ready"
                self.stage = "draft"
                self.turn_started = now
                self._refresh_choices()
                self.output("Age I hand: " + ", ".join(self.hand))
                self._drain_staged_draft()
                self._advance_draft()
                self._advance_game(now)

    # --- Neighbor commerce (Task 11) ---

    def _on_trade_message(self, peer_id, kind, body, now):
        if self.setup_phase != "ready" or self.stage != "draft" or self.snapshot is None:
            self._emit_error("OUT_OF_PHASE", peer_id, f"Unexpected {kind.name} outside active draft")
            return
        sender_seat = self._seat_of(peer_id)
        if sender_seat not in self._live_neighbors():
            self._emit_error("OUT_OF_PHASE", peer_id, f"Trade message from non-neighbor seat {sender_seat}")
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
        """Begin RESOURCE_QUERY -> RESOURCE_OFFER -> RESOURCE_BUY for `choice`."""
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

    def _fallback_plans_for(self, choice):
        """Compute alternative turn-start PaymentPlans if a neighbor fails to supply resources."""
        if self.snapshot is None or self.seat is None:
            return []
        if choice.action == "BUILD":
            spec = card_info(self.snapshot.db, choice.card_id, self.age)
            all_plans = purchase_options(spec.get("cost", {}), self.snapshot, self.seat)
        elif choice.action == "WONDER_STAGE":
            stages = self.snapshot.db.wonders[self.snapshot.players[self.seat].wonder_board][
                self.snapshot.players[self.seat].wonder_side
            ]["stages"]
            idx = self.snapshot.players[self.seat].wonder_stages_built
            all_plans = purchase_options(stages[idx].get("cost", {}), self.snapshot, self.seat)
        else:
            return []
        return [p for p in all_plans if p != choice.payment]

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
            self.pending_choice["payment"] = choice.payment
            self.pending_choice["trade_done"] = True
            self._advance_draft()
            self._advance_game(now)

    def _tick_trade(self, now):
        trade = self._pending_trade
        if trade is None:
            return
        for (n_seat, res), req in list(trade["queries"].items()):
            if n_seat >= len(self.ring) or self.ring[n_seat] not in self.live:
                self._advance_trade_fallback(now)
                return
            if (n_seat, res) in self._latest_offers:
                continue
            if now - req["sent_at"] >= self.resource_timeout:
                if req["retries"] == 0:
                    req["retries"] = 1
                    req["sent_at"] = now
                    self.transport.send_to(
                        self.ring[n_seat],
                        M.RESOURCE_QUERY,
                        {"resource": res, "qty": req["qty"]},
                    )
                else:
                    # Private observation only: report it so other peers can corroborate.
                    self._report_timeout(self.ring[n_seat], f"no RESOURCE_OFFER for {res}", now)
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
            self.pending_choice["payment"] = next_plan
            if next_plan.resources_bought:
                self._start_trade_for_choice(next_choice, fallbacks, now)
            else:
                self._pending_trade = None
                self.pending_choice["trade_done"] = True
                self._advance_draft()
                self._advance_game(now)
        elif choice.action == "BUILD":
            # RFC Â§7.9: committed BUILD with unresponsive suppliers falls back to DISCARD (+3 coins).
            self._pending_trade = None
            self.pending_choice["action"] = "DISCARD"
            self.pending_choice["payment"] = PaymentPlan()
            self.pending_choice["trade_done"] = True
            self.pending_choice["voluntary_disclose"] = True
            self._advance_draft()
            self._advance_game(now)
        else:
            # RFC Â§7.9 defines the DISCARD fallback only for BUILD, not WONDER_STAGE.
            self._pending_trade = None
            self._emit_error("OUT_OF_PHASE", self.peer_id, "WONDER_STAGE resource trade failed")
            self.close("PROTOCOL_VIOLATION", "Draft aborted: WONDER_STAGE resource unavailable.")

    # --- Draft turn & full 3-Age loop (Tasks 10-12) ---

    def choose(self, card_or_choice, action=None, *, payment=None, stage_index=None, now=None):
        """Commit a private (card, action) or ActionChoice for the current (age, turn)."""
        if self.closed or self.setup_phase != "ready":
            raise RuntimeError("session is not ready for drafting")
        if self.stage != "draft":
            raise RuntimeError(f"cannot commit during {self.stage}")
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

        cur_now = self.clock() if now is None else now
        self.now = cur_now
        # Step 1 (COMMIT): always broadcast CARD_COMMIT before trading in Step 4 (RESOLVE).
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
        self._advance_game(self.now)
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
        if self.setup_phase not in ("ready", M.RING_CONFIRM) or not self.ring or self.stage == "done":
            self._emit_error("OUT_OF_PHASE", sender, f"Draft message {kind.name} in phase {self.setup_phase}")
            return

        cur = (1, 1) if self.setup_phase == M.RING_CONFIRM else (self.age, self.turn)
        nxt = self._next_step()
        target = (body["age"], body["turn"])

        if target != cur and target != nxt:
            self._emit_error(
                "OUT_OF_PHASE",
                sender,
                f"{kind.name} for Age {target[0]} Turn {target[1]} outside active window {cur}",
            )
            return

        if target == cur and self.setup_phase == "ready" and self.stage != "draft":
            self._emit_error("OUT_OF_PHASE", sender, f"{kind.name} after Age {self.age} ended")
            return

        if kind == M.HAND_PASS:
            if target != cur:
                self._emit_error("OUT_OF_PHASE", sender, "HAND_PASS for non-current turn")
                return
            expected_from_seat = neighbor(
                self.seat,
                "right" if _pass_direction(body["age"]) == "left" else "left",
                self.live_seats,
            )
            if expected_from_seat is None or self.ring[expected_from_seat] != sender:
                self._emit_error("OUT_OF_PHASE", sender, "HAND_PASS from unexpected neighbor")
                return
            expected_cards = 7 - body["turn"] if body["turn"] < 6 else 0
            if len(body["cards"]) != expected_cards:
                self._emit_error(
                    "MALFORMED_MESSAGE",
                    sender,
                    f"HAND_PASS carries {len(body['cards'])} cards on turn {body['turn']}",
                )
                return

        self.staged_draft.setdefault(target, []).append((sender, kind, body))
        if self.setup_phase == "ready" and self.stage == "draft" and target == (self.age, self.turn):
            self._drain_staged_draft()
            self._advance_draft()

    def _drain_staged_draft(self):
        """Apply staged messages that match the current (age, turn) in protocol dependency order."""
        if self.setup_phase != "ready" or self.stage != "draft":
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
                            self._emit_error("COMMITMENT_MISMATCH", sender, "BUILD reveal differs from commitment")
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
                    is_trade_fallback_discard = (
                        reveal["action"] == "BUILD" and body["action"] == "DISCARD"
                    )
                    if not is_trade_fallback_discard and (
                        body["action"] != reveal["action"]
                        or (body["action"] == "BUILD" and body.get("card_id") != reveal.get("card_id"))
                    ):
                        self._emit_error("COMMITMENT_MISMATCH", sender, "ACTION_ANNOUNCE differs from CARD_REVEAL")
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
        while not self.closed and self.setup_phase == "ready" and self.stage == "draft":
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

            # 2. Reveal barrier -> Step 4 RESOLVE (Resource Trading) -> Step 5 ANNOUNCE
            if (self.pending_choice is not None
                    and self.peer_id not in self.turn_announces
                    and self.live <= self.turn_reveals.keys()):
                if self._pending_trade is not None:
                    return  # Wait for RESOURCE_OFFERs or T_RESOURCE_TIMEOUT
                if (self.pending_choice["payment"].resources_bought
                        and not self.pending_choice.get("trade_done")):
                    choice = ActionChoice(
                        action=self.pending_choice["action"],
                        card_id=self.pending_choice["card_id"],
                        payment=self.pending_choice["payment"],
                        stage_index=self.pending_choice["stage_index"],
                    )
                    self._start_trade_for_choice(choice, self._fallback_plans_for(choice), self.now)
                    return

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
                    try:
                        if self.snapshot is not None:
                            if action == "WONDER_STAGE" and seat == self.seat and self.pending_choice is not None:
                                payment = self.pending_choice["payment"]
                            else:
                                payment = resolve_turn_payment(
                                    turn_start,
                                    seat,
                                    action,
                                    card_id=card_id,
                                    cost_paid=ann.get("cost_paid"),
                                    stage_index=ann.get("stage_index"),
                                )
                            apply_action(
                                self.snapshot,
                                seat,
                                action,
                                reference=turn_start,
                                card_id=card_id,
                                payment=payment,
                                stage_index=ann.get("stage_index"),
                            )
                        elif action == "BUILD" and "cost_paid" in ann:
                            payment = PaymentPlan(bank_coins=ann["cost_paid"]["coins"])
                    except ValueError as exc:
                        self._emit_error("MALFORMED_MESSAGE", pid, str(exc))
                        self.close("PROTOCOL_VIOLATION", f"Draft aborted: invalid action from peer {pid}.")
                        return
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
                    if not self.transport.send_to(
                        self.ring[target_seat],
                        M.HAND_PASS,
                        {"age": self.age, "turn": self.turn, "cards": cards_to_pass},
                    ):
                        self._hand_pass_failed(self.ring[target_seat])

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
            self.missed_windows.clear()  # every live peer completed this turn
            self.turn_started = self.now

            if completed_turn == 6:
                self.hand = ()
                self._current_choices = []
                self._begin_age_end()
                return

            self.hand = inbound_cards
            self.turn = completed_turn + 1
            if self.snapshot is not None:
                self.snapshot.turn = self.turn
            self._refresh_choices()

            if (self.age, self.turn) not in self.staged_draft:
                return

    # --- Age end, scoring and agreement (Task 13) ---

    def _begin_age_end(self):
        self.stage = "age_end"
        self.stage_deadline = self.now + self.age_end_timeout
        shields = age_shields(self.snapshot, self.seat) if self.snapshot is not None else 0
        body = {"age": self.age, "shields": shields}
        self.age_end[self.peer_id] = body
        self.transport.broadcast(M.AGE_END, body)

    def _on_age_end(self, sender, body):
        if sender not in self.live:
            return
        racing = self.stage == "draft" and self.turn == 6  # peer finished turn 6 first
        if body["age"] != self.age or not (self.stage == "age_end" or racing):
            self._emit_error("OUT_OF_PHASE", sender, f"AGE_END for Age {body['age']} during "
                             f"Age {self.age} ({self.stage})")
            return
        self.age_end.setdefault(sender, body)

    def _on_score_report(self, sender, body):
        if sender not in self.live:
            return
        if not (self.age == 3 and self.stage in ("age_end", "scoring", "ending")):
            self._emit_error("OUT_OF_PHASE", sender, "SCORE_REPORT before Age III ended")
            return
        self.score_reports.setdefault(sender, body)

    def _on_game_end(self, sender, body):
        if sender not in self.live:
            return
        if self.stage not in ("scoring", "ending", "done"):
            self._emit_error("OUT_OF_PHASE", sender, "GAME_END before scores were reported")
            return
        if any(row["seat"] >= len(self.ring) for row in body["final_scores"]):
            self._emit_error("MALFORMED_MESSAGE", sender, "GAME_END names a seat outside the ring")
            return
        self.game_ends.setdefault(sender, body)

    def _advance_game(self, now):
        if self.closed or self.setup_phase != "ready":
            return
        if self.stage == "age_end":
            self._advance_age_end(now)
        if self.stage == "scoring" and not self.closed:
            self._advance_scoring(now)
        if self.stage == "ending" and not self.closed:
            self._advance_ending(now)

    def _drop_missing(self, missing, what):
        """Single missed barrier (seed, AGE_END, score): public TIMEOUT, then removal."""
        for peer_id in sorted(missing):
            self._emit_error("TIMEOUT", peer_id, f"Missing {what}")
            self._remove(peer_id)
        if len(self.live) < MIN_PLAYERS:
            self.close("QUORUM_LOST", "Session aborted: fewer than three live peers.")
            return False
        return True

    def _advance_age_end(self, now):
        missing = self.live - self.age_end.keys()
        if missing:
            if now < self.stage_deadline:
                return
            if not self._drop_missing(missing, f"AGE_END for Age {self.age}"):
                return
        if self.snapshot is not None:
            for peer_id in sorted(self.live):
                expected = age_shields(self.snapshot, self.ring.index(peer_id))
                if self.age_end[peer_id]["shields"] != expected:
                    self._emit_error("AGE_MISMATCH", peer_id,
                                     f"announced {self.age_end[peer_id]['shields']} shields, "
                                     f"public state gives {expected}")
                    self.close("PROTOCOL_VIOLATION", "Age end aborted: shield totals disagree.")
                    return
            if self.age not in self.military_resolved:
                self.military_resolved.add(self.age)
                for seat, row in resolve_military(self.snapshot, self.age).items():
                    self.output(f"Age {self.age} military: seat {seat} {row['wins']}W {row['losses']}L "
                                f"({row['points']:+d})")
        self.age_end.clear()
        if self.age < 3:
            self._start_age(self.age + 1)
        elif self.snapshot is not None:
            self._start_scoring()
        else:
            self.stage = "done"
            self.setup_phase = "complete"
            self.output("Age III complete.")

    def _start_age(self, age):
        self.age, self.turn = age, 1
        if self.snapshot is not None:
            self.snapshot.age, self.snapshot.turn = age, 1
        if self.catalog is not None and hasattr(self, "seed"):
            deck = self._build_age_deck(age)
            self.hand = deal_age(deck, self.seed, age)[self.seat]
        else:
            self.hand = ()
        self.stage, self.stage_deadline, self.turn_started = "draft", None, self.now
        self._refresh_choices()
        label = "II" if age == 2 else ("III" if age == 3 else str(age))
        self.output(f"Age {label} hand: " + ", ".join(self.hand))
        self._drain_staged_draft()
        self._advance_draft()

    def _start_scoring(self):
        self.stage = "scoring"
        self.stage_deadline = self.now + self.score_timeout
        # Freeze the neighbor topology so a later removal cannot change anyone's Guild counts.
        self.scoring_snapshot = self.snapshot.clone()
        self.score_expected = {self.ring[seat]: score_player(self.scoring_snapshot, seat)
                               for seat in self.scoring_snapshot.live_seats}
        own = dict(self.score_expected[self.peer_id])
        self.score_reports[self.peer_id] = own
        self.transport.broadcast(M.SCORE_REPORT, own)

    def _advance_scoring(self, now):
        missing = self.live - self.score_reports.keys()
        if missing:
            if now < self.stage_deadline:
                return
            if not self._drop_missing(missing, "SCORE_REPORT"):
                return
        for peer_id in sorted(self.live):
            wrong = diff_categories(self.score_expected[peer_id], self.score_reports[peer_id])
            if wrong:  # a matching total is not enough: every category must agree
                self._emit_error("SCORE_MISMATCH", peer_id, "categories differ: " + ", ".join(wrong))
                self.close("PROTOCOL_VIOLATION", "Scoring aborted: reports disagree.")
                return
        live_seats = [self.ring.index(p) for p in self.live]
        self.result = final_result(self.scoring_snapshot, live_seats)
        if not self.game_end_sent:  # GAME_END goes out exactly once
            self.game_end_sent = True
            body = {"winner_seat": self.result["winner_seat"],
                    "final_scores": self.result["final_scores"]}
            self.game_ends[self.peer_id] = body
            self.transport.broadcast(M.GAME_END, body)
        self.stage, self.stage_deadline = "ending", now + self.score_timeout

    def _advance_ending(self, now):
        missing = self.live - self.game_ends.keys()
        if missing and now < self.stage_deadline:
            return
        mine = {r["seat"]: (r["total"], r["coins"]) for r in self.result["final_scores"]}
        for peer_id in sorted(self.live & self.game_ends.keys()):
            theirs = {r["seat"]: (r["total"], r["coins"]) for r in self.game_ends[peer_id]["final_scores"]}
            if theirs != mine or self.game_ends[peer_id]["winner_seat"] != self.result["winner_seat"]:
                self._emit_error("SCORE_MISMATCH", peer_id, "GAME_END differs from local result")
                self.close("PROTOCOL_VIOLATION", "Game end aborted: results disagree.")
                return
        for peer_id in sorted(missing):
            self.output(f"No GAME_END from peer {peer_id}; finishing with the agreed scores.")
        self.stage = "done"
        self.setup_phase = "complete"
        self._print_results()

    def _print_results(self):
        self.output("Final scores:")
        for row in self.result["final_scores"]:
            seat = row["seat"]
            cats = self.result["categories"][seat]
            name = self.manifest[self.ring[seat]].name
            self.output(f"  Seat {seat} {name!r}: "
                        + ", ".join(f"{k} {cats[k]}" for k in cats if k != "total")
                        + f" = {row['total']} VP, {row['coins']} coins")
        winner = self.result["winner_seat"]
        self.output(f"Winner: seat {winner} ({self.manifest[self.ring[winner]].name!r})")

    # --- Failure detection and consensus removal (Task 14) ---

    def _pass_target_peer(self):
        if self.seat is None:
            return None
        seat = neighbor(self.seat, _pass_direction(self.age), self.live_seats)
        return None if seat is None else self.ring[seat]

    def _inbound_source_peer(self):
        if self.seat is None:
            return None
        side = "right" if _pass_direction(self.age) == "left" else "left"
        seat = neighbor(self.seat, side, self.live_seats)
        return None if seat is None else self.ring[seat]

    def _hand_pass_failed(self, peer_id):
        self.output(f"*** HAND-PASS CHANNEL TO PEER {peer_id} FAILED PERMANENTLY (RFC 12.4); "
                    "it will not be reopened. ***")
        self._report_timeout(peer_id, "hand-pass channel failed", self.now)

    def _on_channel_failed(self, peer_id, now):
        """A local sending direction ran out of retries: an observation, not a removal."""
        self.failed_channels.add(peer_id)
        self.output(f"Reliable channel to peer {peer_id} failed.")
        if self.stage == "done" or peer_id not in self.live or not self.ring:
            return
        if self.stage == "draft" and self._pass_target_peer() == peer_id:
            self.output(f"*** HAND-PASS CHANNEL TO PEER {peer_id} FAILED PERMANENTLY (RFC 12.4); "
                        "it will not be reopened. ***")
        self._report_timeout(peer_id, "reliable channel exhausted retries", now)

    def _barrier_incident_id(self, offender, window):
        """Every peer derives the same ID for the same missed barrier so reports correlate."""
        seat = self.ring.index(offender)
        return sha256(bytes([seat, self.age, self.turn, window]) + b"7WD-1/barrier").digest()[:8].hex()

    def _report_timeout(self, offender, detail, now, incident_id=None):
        """Broadcast one independent TIMEOUT report about `offender` (idempotent per incident)."""
        if not self.ring or offender not in self.live or offender == self.peer_id:
            return None
        if incident_id is None:
            cached = self.own_incident.get(offender)
            if cached and now - cached[1] < self.incidents.ttl / 2:
                incident_id = cached[0]
            else:
                incident_id = secrets.token_hex(8)  # 64-bit incident ID
                self.own_incident[offender] = (incident_id, now)
        if self.peer_id in self.incidents.reporters(offender, incident_id):
            return incident_id
        if not self.incidents.add(offender, incident_id, self.peer_id, now):
            return None
        self._emit_error("TIMEOUT", offender, detail, incident_id)
        self._check_incident(offender, incident_id, now)
        return incident_id

    def _investigate(self, offender, incident_id, now):
        """Probe independently with PING (at most twice) before corroborating anyone's report."""
        key = (offender, incident_id)
        if (offender not in self.live or offender == self.peer_id or key in self.probes
                or key in self.alive_incidents
                or self.peer_id in self.incidents.reporters(offender, incident_id)):
            return
        self.probes[key] = {"pings": [], "attempts": 0, "deadline": now}
        self._send_probe(key, now)

    def _send_probe(self, key, now):
        probe = self.probes[key]
        probe["attempts"] += 1
        probe["deadline"] = now + self.probe_timeout
        self.transport.ping(key[0])
        probe["pings"].append(self.transport._last_ping)

    def _tick_probes(self, now):
        for key, probe in list(self.probes.items()):
            if key not in self.probes or now < probe["deadline"]:
                continue
            if probe["attempts"] < 2:
                self._send_probe(key, now)
            else:
                del self.probes[key]
                self._report_timeout(key[0], "no PONG after two probes", now, incident_id=key[1])

    def _on_pong(self, sender, body):
        for key, probe in list(self.probes.items()):
            if key[0] == sender and body["echo_sent_at_ms"] in probe["pings"]:
                del self.probes[key]
                self.alive_incidents.add(key)  # reachable from here: never corroborate this report
                self.output(f"Peer {sender} answered PING; not corroborating incident {key[1]}.")

    def _on_error(self, sender, body, now):
        seat, code = body["offending_peer"], body["code"]
        if self.ring and seat >= len(self.ring):
            self._emit_error("MALFORMED_MESSAGE", sender, f"ERROR names seat {seat} outside the ring")
            return
        self.output(f"ERROR {code} from peer {sender} about seat {seat}: {body['detail']}")
        if code != "TIMEOUT" or "incident_id" not in body or not self.ring:
            return
        offender = self.ring[seat]
        if offender == sender:
            return
        if offender == self.peer_id:
            self.output(f"Peer {sender} reports that this peer timed out.")
            return
        if offender not in self.live:
            return
        if not self.incidents.add(offender, body["incident_id"], sender, now):
            return  # stale or self-reported
        self._investigate(offender, body["incident_id"], now)
        self._check_incident(offender, body["incident_id"], now)

    def _check_incident(self, offender, incident_id, now):
        if offender in self.live and self.incidents.confirmed(offender, incident_id, self.live):
            self.output(f"Peer {offender} confirmed unreachable by every other live peer "
                        f"(incident {incident_id}).")
            self._remove(offender)
            self._after_removal(now)

    def _turn_missing(self):
        """Peers whose message this peer is blocked on in the current turn barrier."""
        if not self.turn_resolved:
            if self.pending_choice is None:
                return set()  # we have not committed yet; nobody else is late
            for received in (self.turn_commits, self.turn_reveals, self.turn_announces):
                if not self.live <= received.keys():
                    return self.live - received.keys()
            return set()
        source = self._inbound_source_peer()
        return {source} if self.inbound_pass is None and source in self.live else set()

    def _check_turn_timeout(self, now):
        """Two consecutive missed barrier windows make a peer a removal candidate."""
        if self.stage != "draft" or self.setup_phase != "ready" or self.snapshot is None:
            return
        if self.turn_started is None:
            self.turn_started = now
            return
        if now < self.turn_started + self.turn_timeout:
            return
        self.turn_started = now
        for peer_id in sorted(self._turn_missing()):
            windows = self.missed_windows[peer_id] = self.missed_windows.get(peer_id, 0) + 1
            if windows == 1:
                self._emit_error("TIMEOUT", peer_id, f"Missed Age {self.age} Turn {self.turn} barrier")
            else:
                # Window number is fixed at 2 so every peer derives the same incident ID.
                self._report_timeout(
                    peer_id,
                    f"Missed Age {self.age} Turn {self.turn} barrier twice",
                    now,
                    incident_id=self._barrier_incident_id(peer_id, 2),
                )

    def on_message(self, packet, source, now):
        self.now = now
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
                if self.stage != "done":
                    self._after_removal(now)
                if self.closed:
                    return
            elif kind in self.seed_messages and self.catalog is not None:
                if self.setup_phase in ("ready", "complete") or self.stage == "done":
                    self._emit_error("OUT_OF_PHASE", sender, f"Unexpected {kind.name} after setup")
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
            elif kind == M.AGE_END:
                self._on_age_end(sender, body)
            elif kind == M.SCORE_REPORT:
                self._on_score_report(sender, body)
            elif kind == M.GAME_END:
                self._on_game_end(sender, body)
            elif kind == M.ERROR:
                self._on_error(sender, body, now)
            elif kind == M.PONG:
                self._on_pong(sender, body)
            elif kind in (M.DIRECT_MESSAGE, M.GROUP_MESSAGE) and sender in self.hello:
                label = "DM" if kind == M.DIRECT_MESSAGE else "Group"
                self.output(f"{label} from {sender} ({self.manifest[sender].name!r}): {body['text']!r}")
        if not self.established and self._connected() == self.live:
            self._establish(now)
        self._advance_setup(now)
        self._advance_game(now)

    def tick(self, now):
        if self.closed:
            return
        self.now = now
        for peer_id in self.transport.tick(now):
            self._on_channel_failed(peer_id, now)
        if not self.established and now >= self.deadline:
            for peer_id in sorted(self.live - self._connected()):
                self._remove(peer_id)
            if len(self.live) < MIN_PLAYERS:
                self.close("QUORUM_LOST", "Join timed out: fewer than three live peers.")
            else:
                self._establish(now)
        self._advance_setup(now)
        self._advance_game(now)
        self._check_turn_timeout(now)
        self._tick_trade(now)
        self._tick_probes(now)
        self.incidents.prune(now)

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
            if self.setup_phase != "ready" or self.stage != "draft":
                self.output("Draft is not active.")
            else:
                self.output(self.format_choices())
        elif verb == "play" and len(parts) == 2 and parts[1].isdigit():
            if self.setup_phase != "ready" or self.stage != "draft":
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