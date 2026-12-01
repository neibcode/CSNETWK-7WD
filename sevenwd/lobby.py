"""Room-scoped presence and agreement on a local, sorted manifest."""

import hashlib
import json
from dataclasses import dataclass

from .protocol import MessageType as M


ANNOUNCE = 2
STALE = 6
QUIET = 3
TIMEOUT = 120
JOIN_TIMEOUT = 10
MIN_PLAYERS = 3
MAX_PLAYERS = 7


def room_id(code):
    return hashlib.sha256(code.encode("utf-8")).digest()[:16]


def participants_hash(ids):
    # Provisional: the RFC does not specify the list's byte representation.
    return hashlib.sha256(json.dumps(ids, separators=(",", ":")).encode("ascii")).hexdigest()


@dataclass(frozen=True)
class Member:
    lobby_id: str
    name: str
    endpoint: tuple[str, int]
    source: tuple[str, int] | None


class Lobby:
    def __init__(self, session_id, presence, emit, now, *,
                 announce=None, stale=None, quiet=None, timeout=None, join_timeout=None):
        self.session_id = session_id
        self.presence = presence
        self.emit = emit
        self.announce = ANNOUNCE if announce is None else announce
        self.stale = STALE if stale is None else stale
        self.quiet = QUIET if quiet is None else quiet
        self.timeout = TIMEOUT if timeout is None else timeout
        self.join_timeout = JOIN_TIMEOUT if join_timeout is None else join_timeout
        self.own_id = presence["lobby_peer_id"]
        self.roster = {self.own_id: self._member(presence, None)}
        self.last_seen = {}
        self.changed_at = now
        self.announce_at = now
        self.vote_at = now
        self.deadline = now + self.timeout
        self.final_until = None
        self.proposal = None
        self.proposal_since = now
        self.closed_at = None
        self.acks = set()
        self.manifest = None
        self.seeking = True
        self.status = "Searching for players..."

    @staticmethod
    def _member(body, source):
        return Member(body["lobby_peer_id"], body["display_name"], (body["host"], body["port"]), source)

    def _changed(self, now):
        self.changed_at = now
        self.proposal = None
        self.acks.clear()

    def _remove(self, lobby_id, now):
        del self.roster[lobby_id]
        del self.last_seen[lobby_id]
        self._changed(now)

    def _voter(self, source):
        # The shared wire sender is 0xffff; match observed source first, then advertised endpoint.
        matches = [m.lobby_id for m in self.roster.values() if m.source == source]
        if len(matches) == 1:
            return matches[0]
        endpoint_matches = [m.lobby_id for m in self.roster.values() if m.endpoint == source]
        return endpoint_matches[0] if len(endpoint_matches) == 1 else None

    def _ack(self, ids):
        self.emit(M.LOBBY_START_ACK, {"participants_hash": participants_hash(ids)})

    def _agree_locally(self, ids, now):
        if self.proposal != ids:
            self.proposal_since = now
        self.proposal = ids
        self.acks.add(self.own_id)
        self._ack(ids)

    def _propose(self, ids, now):
        self.emit(M.LOBBY_START_VOTE, {"participants": list(ids)})
        self._agree_locally(ids, now)
        self.vote_at = now + self.quiet

    def on_message(self, packet, source, now):
        if packet.session_id != self.session_id:
            return
        kind, body = packet.kind, packet.payload
        if self.manifest is not None:
            # We may have closed before others received our last ACK.
            if (kind == M.LOBBY_START_VOTE and tuple(body["participants"]) == self.proposal
                    and self._voter(source) is not None):
                self._ack(self.proposal)
            return
        if not self.seeking:
            return
        deadline = self.deadline if self.final_until is None else self.final_until
        if now >= deadline:
            self.tick(now)
            if not self.seeking:
                return
        if kind == M.LOBBY_PRESENCE:
            member = self._member(body, source)
            if member.lobby_id != self.own_id:
                # Allow one re-proposal before admitting a late newcomer.
                if (member.lobby_id not in self.roster and self.proposal is not None
                        and now < self.proposal_since + 2 * self.quiet):
                    return
                if self.roster.get(member.lobby_id) != member:
                    self.roster[member.lobby_id] = member
                    self._changed(now)
                self.last_seen[member.lobby_id] = now
        elif kind == M.LOBBY_LEAVE:
            lobby_id = body["lobby_peer_id"]
            voter = self._voter(source)
            if lobby_id != self.own_id and lobby_id in self.roster and (voter is None or voter == lobby_id):
                self._remove(lobby_id, now)
        elif kind == M.LOBBY_START_VOTE:
            ids = tuple(body["participants"])
            if (self._voter(source) in ids and ids == tuple(sorted(self.roster))
                    and (self.final_until is None or ids == self.proposal)):
                self._agree_locally(ids, now)
        elif kind == M.LOBBY_START_ACK and self.proposal is not None:
            voter = self._voter(source)
            if voter in self.proposal and body["participants_hash"] == participants_hash(self.proposal):
                self.acks.add(voter)
                if self.acks == set(self.proposal):
                    self.manifest = {i: self.roster[lobby_id]
                                     for i, lobby_id in enumerate(self.proposal, 1)}
                    self.seeking = False
                    self.closed_at = now

    def leave(self, status="Stopped searching."):
        if self.seeking:
            self.emit(M.LOBBY_LEAVE, {"lobby_peer_id": self.own_id})
            self.seeking = False
            self.status = status

    def tick(self, now):
        if self.closed_at is not None and now < self.closed_at + self.join_timeout:
            # A peer missing our closing ACK still needs this roster to stay fresh.
            self._announce(now)
        if not self.seeking:
            return
        for lobby_id, seen in list(self.last_seen.items()):
            if now - seen >= self.stale:
                self._remove(lobby_id, now)
        ids = tuple(sorted(self.roster))
        valid = MIN_PLAYERS <= len(ids) <= MAX_PLAYERS
        if self.final_until is not None:
            if self.proposal is None or now >= self.final_until:
                self.leave("Lobby timed out without agreement.")
        elif now >= self.deadline:
            if valid:
                self.final_until = now + self.quiet
                self._propose(ids, now)
            else:
                self.leave("Not enough players found." if len(ids) < MIN_PLAYERS
                           else "Room is full; choose a different room code.")
        elif valid and now >= max(self.changed_at + self.quiet, self.vote_at):
            self._propose(ids, now)
        if self.seeking:
            self._announce(now)

    def _announce(self, now):
        if now >= self.announce_at:
            self.emit(M.LOBBY_PRESENCE, self.presence)
            self.announce_at = now + self.announce