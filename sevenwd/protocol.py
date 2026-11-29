"""7WD-1 datagram format and payloads."""

import json
import re
from dataclasses import dataclass
from enum import IntEnum
from ipaddress import ip_address
from struct import Struct, error as StructError


HEADER = Struct("!BBBB16sHHII")
MAX_DATAGRAM = 1200
ACK = 0x01
RETRANSMIT = 0x02
FLAGS = ACK | RETRANSMIT
BARE_ACK = 0  # Provisional wire type; RFC Ã‚Â§6.2 leaves it unspecified.


class MessageType(IntEnum):
    LOBBY_PRESENCE = 0x01
    LOBBY_LEAVE = 0x02
    LOBBY_START_VOTE = 0x03
    LOBBY_START_ACK = 0x04
    HELLO = 0x05
    HELLO_ACK = 0x06
    SEED_COMMIT = 0x07
    SEED_REVEAL = 0x08
    RING_CONFIRM = 0x09
    CARD_COMMIT = 0x0A
    CARD_REVEAL = 0x0B
    ACTION_ANNOUNCE = 0x0C
    HAND_PASS = 0x0D
    RESOURCE_QUERY = 0x0E
    RESOURCE_OFFER = 0x0F
    RESOURCE_BUY = 0x10
    AGE_END = 0x11
    SCORE_REPORT = 0x12
    GAME_END = 0x13
    ERROR = 0x14
    PING = 0x15
    PONG = 0x16
    DISCONNECT = 0x17
    DIRECT_MESSAGE = 0x18
    GROUP_MESSAGE = 0x19


@dataclass(frozen=True)
class MessageSpec:
    direction: str  # B = broadcast, D = directed.
    reliable: bool
    phase: str
    fields: dict


def _uint(low=0, high=None):
    return lambda x: type(x) is int and x >= low and (high is None or x <= high)


def _hex(length):
    return lambda x: isinstance(x, str) and re.fullmatch(fr"[0-9a-f]{{{length}}}", x) is not None


def _fields(body, **fields):
    if not isinstance(body, dict):
        raise ValueError("payload must be a JSON object")
    for key, check in fields.items():
        if key not in body or not check(body[key]):
            raise ValueError(f"missing or invalid {key}")
    return True


def _text(value):
    return isinstance(value, str) and re.search(r"[\ud800-\udfff]", value) is None


def _host(value):
    if not _text(value):
        return False
    try:
        ip_address(value)
    except ValueError:
        return False
    return True


_M = MessageType
_U = _uint()
_SIGNED = lambda x: type(x) is int
_SEAT = _uint(0, 6)  # Actual roster size is checked by the session.
_ID, _HASH = _hex(32), _hex(64)
_AGE, _TURN, _QTY = _uint(1, 3), _uint(1, 6), _uint(1)
_CARD = lambda x: _text(x) and bool(x)
_RESOURCE = ("WOOD", "ORE", "CLAY", "STONE", "GLASS", "PAPYRUS", "TEXTILE").__contains__
_ACTION = ("BUILD", "WONDER_STAGE", "DISCARD").__contains__
_ERROR = ("COMMITMENT_MISMATCH", "RING_MISMATCH", "AGE_MISMATCH", "SCORE_MISMATCH",
          "MALFORMED_MESSAGE", "OUT_OF_PHASE", "TIMEOUT").__contains__
_REASON = ("USER_QUIT", "QUORUM_LOST", "PROTOCOL_VIOLATION", "TIMEOUT").__contains__
_SCORES = dict(military=_SIGNED, treasury=_U, wonder=_U, civilian=_U,
               scientific=_U, commercial=_U, guilds=_U)
_DRAFT = dict(age=_AGE, turn=_TURN)
_CHAT = dict(text=lambda x: _text(x) and len(x.encode("utf-8")) <= 1000)


MESSAGE_SPECS = {
    _M.LOBBY_PRESENCE: MessageSpec("B", False, "lobby", dict(
        lobby_peer_id=_ID, display_name=_text, host=_host, port=_uint(1, 65535))),
    _M.LOBBY_LEAVE: MessageSpec("B", False, "lobby", dict(lobby_peer_id=_ID)),
    _M.LOBBY_START_VOTE: MessageSpec("B", False, "lobby", dict(participants=lambda x:
        isinstance(x, list) and 3 <= len(x) <= 7 and all(map(_ID, x)) and x == sorted(set(x)))),
    _M.LOBBY_START_ACK: MessageSpec("B", False, "lobby", dict(participants_hash=_HASH)),
    _M.HELLO: MessageSpec("D", True, "discovering", {}),
    _M.HELLO_ACK: MessageSpec("D", True, "discovering", {}),
    _M.SEED_COMMIT: MessageSpec("B", True, "seeding", dict(commitment=_HASH)),
    _M.SEED_REVEAL: MessageSpec("B", True, "seeding", dict(nonce=_HASH)),
    _M.RING_CONFIRM: MessageSpec("B", True, "seeding", dict(
        seat=_SEAT, wonder_board=_CARD, wonder_side=("A", "B").__contains__)),
    _M.CARD_COMMIT: MessageSpec("B", True, "draft", dict(**_DRAFT, commitment=_HASH)),
    _M.CARD_REVEAL: MessageSpec("B", True, "draft", dict(**_DRAFT, action=_ACTION, nonce=_HASH)),
    _M.ACTION_ANNOUNCE: MessageSpec("B", True, "draft", dict(**_DRAFT, action=_ACTION)),
    _M.HAND_PASS: MessageSpec("D", True, "draft", dict(**_DRAFT, cards=lambda x:
        isinstance(x, list) and len(x) <= 7 and all(map(_CARD, x)))),
    _M.RESOURCE_QUERY: MessageSpec("D", True, "draft", dict(resource=_RESOURCE, qty=_QTY)),
    _M.RESOURCE_OFFER: MessageSpec("D", True, "draft", dict(
        resource=_RESOURCE, qty_available=_U, price_per_unit=_uint(1, 2))),
    _M.RESOURCE_BUY: MessageSpec("D", True, "draft", dict(resource=_RESOURCE, qty=_QTY, coins=_U)),
    _M.AGE_END: MessageSpec("B", True, "age_end", dict(age=_AGE, shields=_U)),
    _M.SCORE_REPORT: MessageSpec("B", True, "scoring", dict(**_SCORES, total=_SIGNED)),
    _M.GAME_END: MessageSpec("B", True, "scoring", dict(winner_seat=_SEAT, final_scores=lambda x:
        isinstance(x, list) and 1 <= len(x) <= 7
        and all(_fields(row, seat=_SEAT, total=_SIGNED, coins=_U) for row in x))),
    _M.ERROR: MessageSpec("B", True, "session", dict(code=_ERROR, offending_peer=_SEAT, detail=_text)),
    _M.PING: MessageSpec("D", False, "session", dict(sent_at_ms=_U)),
    _M.PONG: MessageSpec("D", False, "session", dict(echo_sent_at_ms=_U)),
    _M.DISCONNECT: MessageSpec("B", False, "session", dict(reason=_REASON)),
    _M.DIRECT_MESSAGE: MessageSpec("D", True, "established", _CHAT),
    _M.GROUP_MESSAGE: MessageSpec("B", True, "established", _CHAT),
}


def _bought(value):
    return isinstance(value, list) and all(
        _fields(row, from_seat=_SEAT, resource=_RESOURCE, qty=_QTY) for row in value)


def _hidden_fields(kind, body):
    action = body.get("action")
    if kind == _M.CARD_REVEAL and action in ("DISCARD", "WONDER_STAGE"):
        return ("card_id",)
    if kind == _M.ACTION_ANNOUNCE:
        return {
            "BUILD": ("stage_index",),
            "DISCARD": ("card_id", "cost_paid", "stage_index"),
            "WONDER_STAGE": ("card_id", "cost_paid"),
        }.get(action, ()) if isinstance(action, str) else ()
    return ()


def validate_payload(kind, body):
    """Validate wire shape; the game checks roster and phase-dependent rules."""
    if kind not in MESSAGE_SPECS:
        raise ValueError("unknown message type")
    _fields(body, **MESSAGE_SPECS[kind].fields)
    if any(key in body for key in _hidden_fields(kind, body)):
        raise ValueError("unexpected field for action")
    if kind in (_M.CARD_REVEAL, _M.ACTION_ANNOUNCE) and body["action"] == "BUILD":
        _fields(body, card_id=_CARD)
        if kind == _M.ACTION_ANNOUNCE:
            _fields(body, cost_paid=lambda x: _fields(x, coins=_U, resources_bought=_bought))
    if kind == _M.ACTION_ANNOUNCE and body["action"] == "WONDER_STAGE":
        _fields(body, stage_index=_U)
    if kind == _M.HAND_PASS and body["turn"] == 6 and body["cards"]:
        raise ValueError("turn 6 must pass an empty hand")
    if kind == _M.SCORE_REPORT and sum(body[key] for key in _SCORES) != body["total"]:
        raise ValueError("score total does not match category sum")
    if kind == _M.GAME_END:
        seats = {row["seat"] for row in body["final_scores"]}
        if len(seats) != len(body["final_scores"]) or body["winner_seat"] not in seats:
            raise ValueError("invalid final score seats")
    if kind == _M.ERROR and "incident_id" in body:
        if body["code"] != "TIMEOUT":
            raise ValueError("incident_id is only for TIMEOUT")
        _fields(body, incident_id=_hex(16))


def _json(body):
    return json.dumps(body, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def split_chat(kind, text):
    """Keep the 1000-byte chat limit, splitting only to fit JSON wire overhead."""
    if kind not in (_M.DIRECT_MESSAGE, _M.GROUP_MESSAGE):
        raise ValueError("not a chat message")
    validate_payload(kind, {"text": text})
    limit = MAX_DATAGRAM - HEADER.size - len(_json({"text": ""}))
    parts, start, length = [], 0, 0
    for index, character in enumerate(text):
        size = len(_json(character)) - 2
        if length + size > limit:
            parts.append({"text": text[start:index]})
            start, length = index, 0
        length += size
    parts.append({"text": text[start:]})
    return parts


@dataclass(frozen=True)
class Packet:
    kind: int
    flags: int
    session_id: bytes
    sender_id: int
    seq: int
    ack: int
    payload: dict | None


def _check_frame(kind, flags, sender, seq, length):
    if kind != BARE_ACK and kind not in MESSAGE_SPECS:
        raise ValueError("unknown message type")
    lobby = kind != BARE_ACK and MESSAGE_SPECS[kind].phase == "lobby"
    if not (sender == 0xFFFF if lobby else 1 <= sender <= 7):
        raise ValueError("invalid sender ID")
    if kind == BARE_ACK:
        if flags != ACK or seq != 0 or length != 0:
            raise ValueError("invalid bare ACK")
    elif length == 0:
        raise ValueError("missing JSON body")


def _reject_constant(value):
    raise ValueError(f"{value} is not JSON")


def encode(packet: Packet) -> bytes:
    if len(packet.session_id) != 16:
        raise ValueError("session ID must be 16 bytes")
    payload = packet.payload
    if packet.kind != BARE_ACK:
        if isinstance(payload, dict):
            hidden = _hidden_fields(packet.kind, payload)
            if hidden:
                payload = {key: value for key, value in payload.items() if key not in hidden}
        validate_payload(packet.kind, payload)
    try:
        body = b"" if payload is None else _json(payload)
    except (TypeError, RecursionError) as exc:
        raise ValueError("payload is not JSON serializable") from exc
    if HEADER.size + len(body) > MAX_DATAGRAM:
        raise ValueError("datagram exceeds 1200 bytes")
    flags = packet.flags & FLAGS
    _check_frame(packet.kind, flags, packet.sender_id, packet.seq, len(body))
    try:
        header = HEADER.pack(1, packet.kind, flags, 0, packet.session_id,
                             packet.sender_id, len(body), packet.seq, packet.ack)
    except StructError as exc:
        raise ValueError("invalid header field") from exc
    return header + body


def decode(raw: bytes) -> Packet:
    if not HEADER.size <= len(raw) <= MAX_DATAGRAM:
        raise ValueError("invalid datagram size")
    version, kind, flags, _, session, sender, length, seq, ack = HEADER.unpack_from(raw)
    if version != 1 or len(raw) != HEADER.size + length:
        raise ValueError("wrong version or payload length")
    flags &= FLAGS
    _check_frame(kind, flags, sender, seq, length)
    body = None
    if length:
        try:
            body = json.loads(raw[HEADER.size:].decode("utf-8"), parse_constant=_reject_constant)
        except (ValueError, RecursionError) as exc:
            raise ValueError("invalid UTF-8 JSON body") from exc
        validate_payload(kind, body)
    return Packet(MessageType(kind) if kind else BARE_ACK, flags, session, sender, seq, ack, body)