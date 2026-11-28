"""Manifest-based HELLO discovery, chat, seeding, and draft turns."""

import secrets
import time
from hashlib import sha256

from .lobby import JOIN_TIMEOUT, MIN_PLAYERS
from .protocol import MessageType as M
from .rules import (
    ActionChoice,
    PaymentPlan,
    ResourcePurchase,
    apply_action,
    available_resource_qty,
    create_snapshot,
    legal_actions,
    neighbor_seat,
    payment_from_wire,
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


COMMANDS = "Commands: peers, dm <peer-id> <text>, say <text>, verbose on|off, quit"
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
    return "right" if age == 2 else "left"


class Session:
    def __init__(self, session_id, peer_id, manifest, emit, output, *, clock=time.monotonic,
                 catalog=None, both_sides=False, db=None):
        self.peer_id = peer_id
        self.manifest = manifest
        self.output = output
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

        # Draft turn state (Task 10)
        self.age = 1
        self.turn = 1
        self.snapshot = None
        self.public_log = []
        self.pending_choice = None
        self.turn_commits = {}
        self.turn_reveals = {}
        self.turn_announces = {}
        self.turn_resolved = False
        self.outbound_pass_sent = False
        self.inbound_pass = None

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
        # No seat exists during commit/reveal; use the zero-based manifest index.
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
                deck = build_deck(1, len(self.ring), counts=self.catalog.counts)
                self.hand = deal_age(deck, self.seed, 1)[self.ring.index(self.peer_id)]
                self.age, self.turn = 1, 1
                self._init_draft_snapshot()
                self.setup_phase = "ready"
                self.output("Age I hand: " + ", ".join(self.hand))

    # --- Draft turn methods (Task 10) ---

    def choose(self, card, action, *, payment=None, stage_index=None):
        """Commit a private (card, action) choice for the current (age, turn)."""
        if self.closed or self.setup_phase != "ready":
            raise RuntimeError("session is not ready for drafting")
        if self.turn_resolved or self.outbound_pass_sent:
            raise RuntimeError("cannot commit before outbound and inbound hand pass complete")
        if self.pending_choice is not None:
            raise RuntimeError(f"already committed for Age {self.age} Turn {self.turn}")
        if card not in self.hand:
            raise ValueError(f"card {card!r} is not in local hand")
        if action not in ("BUILD", "WONDER_STAGE", "DISCARD"):
            raise ValueError(f"invalid action: {action!r}")

        nonce = secrets.token_bytes(32)
        commit_hash = card_commitment(card, action, nonce)
        self.pending_choice = {
            "card_id": card,
            "action": action,
            "nonce": nonce.hex(),
            "commitment": commit_hash,
            "payment": PaymentPlan() if payment is None else payment,
            "stage_index": stage_index,
        }
        body = {"age": self.age, "turn": self.turn, "commitment": commit_hash}
        self.turn_commits[self.peer_id] = body
        self.transport.broadcast(M.CARD_COMMIT, body)
        self._advance_draft()
        return body

    def _on_draft_message(self, sender, kind, body):
        if sender == self.peer_id or sender not in self.live:
            return
        if body["age"] != self.age or body["turn"] != self.turn:
            return

        if kind == M.CARD_COMMIT:
            self.turn_commits.setdefault(sender, body)
        elif kind == M.CARD_REVEAL:
            if sender in self.turn_reveals or sender not in self.turn_commits:
                return
            if body["action"] == "BUILD":
                expected = card_commitment(body["card_id"], "BUILD", body["nonce"])
                if expected != self.turn_commits[sender]["commitment"]:
                    self._setup_error("COMMITMENT_MISMATCH", sender, "BUILD reveal differs from commitment")
                    return
            self.turn_reveals[sender] = body
        elif kind == M.ACTION_ANNOUNCE:
            self.turn_announces.setdefault(sender, body)
        elif kind == M.HAND_PASS:
            expected_from_seat = neighbor(
                self.seat,
                "right" if _pass_direction(self.age) == "left" else "left",
                self.live_seats,
            )
            if expected_from_seat is not None and self.ring[expected_from_seat] == sender:
                self.inbound_pass = tuple(body["cards"])
        self._advance_draft()

    def _advance_draft(self):
        if self.closed or self.setup_phase != "ready":
            return

        # 1. Commit barrier -> reveal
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
                    bought = tuple(
                        ResourcePurchase(
                            from_seat=row["from_seat"],
                            resource=row["resource"],
                            qty=row["qty"],
                            unit_price=2,
                        )
                        for row in ann["cost_paid"]["resources_bought"]
                    )
                    payment = PaymentPlan(bank_coins=ann["cost_paid"]["coins"], resources_bought=bought)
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
            cards_to_pass = [] if self.turn == 6 else remaining
            target_seat = neighbor(self.seat, _pass_direction(self.age), self.live_seats)
            if target_seat is not None:
                self.outbound_pass_sent = True
                self.transport.send_to(
                    self.ring[target_seat],
                    M.HAND_PASS,
                    {"age": self.age, "turn": self.turn, "cards": cards_to_pass},
                )

        # 4. Complete turn only after both outbound and inbound hand passes finish
        if self.turn_resolved and self.outbound_pass_sent and self.inbound_pass is not None:
            self.hand = self.inbound_pass
            self.turn += 1
            if self.snapshot is not None:
                self.snapshot.turn = self.turn
            self.pending_choice = None
            self.turn_commits.clear()
            self.turn_reveals.clear()
            self.turn_announces.clear()
            self.turn_resolved = False
            self.outbound_pass_sent = False
            self.inbound_pass = None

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
                self.seed_messages[kind].setdefault(sender, body)
            elif kind in (M.CARD_COMMIT, M.CARD_REVEAL, M.ACTION_ANNOUNCE, M.HAND_PASS):
                self._on_draft_message(sender, kind, body)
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

    TRADE_QUERY_TIMEOUT = 1.0


    def _live_neighbors(self) -> set[int]:
        left = neighbor_seat(self.seat, "left", self.snapshot.live_seats)
        right = neighbor_seat(self.seat, "right", self.snapshot.live_seats)
        return {s for s in (left, right) if s is not None}


    def _on_trade_message(self, peer_id: int, kind: M, payload: dict, now: float) -> None:
        sender_seat = self._seat_of(peer_id)
        if sender_seat not in self._live_neighbors():
            return  # Ignore non-neighbor trade messages.

        if kind == M.RESOURCE_QUERY:
            res = payload["resource"]
            qty_avail = available_resource_qty(self._turn_snapshot, self.seat, res)
            direction = "left" if neighbor_seat(sender_seat, "left", self.snapshot.live_seats) == self.seat else "right"
            price = self._turn_snapshot.players[sender_seat].trade_price(direction, res)
            self._send_to_peer(
                peer_id,
                M.RESOURCE_OFFER,
                {"resource": res, "qty_available": qty_avail, "price_per_unit": price},
            )
            return

        if kind == M.RESOURCE_OFFER:
            res = payload["resource"]
            self._latest_offers[(sender_seat, res)] = (payload["qty_available"], payload["price_per_unit"])
            self._check_pending_trade(now)
            return

        if kind == M.RESOURCE_BUY:
            key = (sender_seat, self.seat, payload["resource"], payload["qty"])
            if key not in self._private_trades:
                self._private_trades[key] = payload["coins"]
            return


    def _start_trade_for_choice(self, choice: ActionChoice, fallback_plans: list[PaymentPlan], now: float) -> None:
        """Begin RESOURCE_QUERY -> RESOURCE_OFFER -> RESOURCE_BUY for `choice`."""
        self._pending_trade = {
            "choice": choice,
            "fallbacks": list(fallback_plans),
            "queries": {},  # (neighbor_seat, resource) -> {"qty": int, "price": int, "sent_at": float, "retries": int}
        }
        for item in choice.payment.resources_bought:
            key = (item.from_seat, item.resource)
            self._pending_trade["queries"][key] = {
                "qty": item.qty,
                "price": item.unit_price,
                "sent_at": now,
                "retries": 0,
            }
            self._send_to_seat(
                item.from_seat,
                M.RESOURCE_QUERY,
                {"resource": item.resource, "qty": item.qty},
            )


    def _check_pending_trade(self, now: float) -> None:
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
            choice: ActionChoice = trade["choice"]
            for item in choice.payment.resources_bought:
                key = (self.seat, item.from_seat, item.resource, item.qty)
                self._private_trades[key] = item.coins
                self._send_to_seat(
                    item.from_seat,
                    M.RESOURCE_BUY,
                    {"resource": item.resource, "qty": item.qty, "coins": item.coins},
                )
            self._pending_trade = None
            self._commit_choice(choice)


    def _tick_trade(self, now: float) -> None:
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
                    self._send_to_seat(
                        n_seat,
                        M.RESOURCE_QUERY,
                        {"resource": res, "qty": req["qty"]},
                    )
                else:
                    self._advance_trade_fallback(now)
                    return


    def _advance_trade_fallback(self, now: float) -> None:
        trade = self._pending_trade
        if trade is None:
            return
        choice: ActionChoice = trade["choice"]
        fallbacks: list[PaymentPlan] = trade["fallbacks"]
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
            # No eligible supplier supplied in time -> fall back to DISCARD.
            self._pending_trade = None
            self._commit_choice(ActionChoice(action="DISCARD", card_id=choice.card_id))
