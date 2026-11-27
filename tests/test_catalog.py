import unittest

from sevenwd.protocol import MESSAGE_SPECS, MessageType, Packet, decode, encode, split_chat, validate_payload


AGE_TURN = {"age": 1, "turn": 1}
HASH = "ab" * 32
IDENTITIES = [f"{i:032x}" for i in range(1, 4)]
BUILD = {**AGE_TURN, "action": "BUILD", "card_id": "Clay Pit"}


class CatalogTests(unittest.TestCase):
    def test_fixture_per_rfc_type(self):
        fixtures = [
            ("LOBBY_PRESENCE", "B", False, "lobby", dict(
                lobby_peer_id=IDENTITIES[0], display_name="Alice", host="127.0.0.1", port=49152)),
            ("LOBBY_LEAVE", "B", False, "lobby", {"lobby_peer_id": IDENTITIES[0]}),
            ("LOBBY_START_VOTE", "B", False, "lobby", {"participants": IDENTITIES}),
            ("LOBBY_START_ACK", "B", False, "lobby", {"participants_hash": HASH}),
            ("HELLO", "D", True, "discovering", {}),
            ("HELLO_ACK", "D", True, "discovering", {}),
            ("SEED_COMMIT", "B", True, "seeding", {"commitment": HASH}),
            ("SEED_REVEAL", "B", True, "seeding", {"nonce": HASH}),
            ("RING_CONFIRM", "B", True, "seeding", dict(seat=0, wonder_board="Giza", wonder_side="A")),
            ("CARD_COMMIT", "B", True, "draft", {**AGE_TURN, "commitment": HASH}),
            ("CARD_REVEAL", "B", True, "draft", {**BUILD, "nonce": HASH}),
            ("ACTION_ANNOUNCE", "B", True, "draft", {**BUILD, "cost_paid": {
                "coins": 2, "resources_bought": [{"from_seat": 1, "resource": "WOOD", "qty": 1}]}}),
            ("HAND_PASS", "D", True, "draft", dict(age=1, turn=6, cards=[])),
            ("RESOURCE_QUERY", "D", True, "draft", dict(resource="WOOD", qty=1)),
            ("RESOURCE_OFFER", "D", True, "draft", dict(resource="WOOD", qty_available=0, price_per_unit=2)),
            ("RESOURCE_BUY", "D", True, "draft", dict(resource="WOOD", qty=1, coins=2)),
            ("AGE_END", "B", True, "age_end", dict(age=3, shields=0)),
            ("SCORE_REPORT", "B", True, "scoring", dict(
                military=-1, treasury=0, wonder=0, civilian=0, scientific=0, commercial=0, guilds=0, total=-1)),
            ("GAME_END", "B", True, "scoring", dict(winner_seat=0, final_scores=[
                {"seat": i, "total": -i, "coins": 2} for i in range(3)])),
            ("ERROR", "B", True, "session", dict(
                code="TIMEOUT", offending_peer=0, detail="late offer", incident_id="01" * 8)),
            ("PING", "D", False, "session", {"sent_at_ms": 100}),
            ("PONG", "D", False, "session", {"echo_sent_at_ms": 100}),
            ("DISCONNECT", "B", False, "session", {"reason": "USER_QUIT"}),
            ("DIRECT_MESSAGE", "D", True, "established", {"text": "hi"}),
            ("GROUP_MESSAGE", "B", True, "established", {"text": "hi"}),
        ]
        self.assertEqual(len(MessageType), 25)
        for number, (name, route, reliable, phase, body) in enumerate(fixtures, 1):
            with self.subTest(name=name):
                kind = MessageType(number)
                self.assertEqual(kind.name, name)
                spec = MESSAGE_SPECS[kind]
                self.assertEqual((spec.direction, spec.reliable, spec.phase), (route, reliable, phase))
                packet = Packet(kind, 0, bytes(16), 0xFFFF if number <= 4 else 1,
                                int(reliable), 0, {**body, "future_extension": True})
                self.assertEqual(decode(encode(packet)), packet)

    def test_invalid_required_fields_and_bounds(self):
        for kind, body in (
            (MessageType.CARD_REVEAL, {**AGE_TURN, "action": "BUILD", "nonce": HASH}),
            (MessageType.ACTION_ANNOUNCE, {**AGE_TURN, "action": "BUILD",
                                          "cost_paid": {"coins": 0, "resources_bought": []}}),
            (MessageType.LOBBY_START_VOTE, {"participants": IDENTITIES[::-1]}),
            (MessageType.SEED_COMMIT, {"commitment": HASH.upper()}),
            (MessageType.HAND_PASS, dict(age=1, turn=6, cards=["Clay Pit"])),
            (MessageType.AGE_END, dict(age=True, shields=0)),
            (MessageType.RESOURCE_QUERY, dict(resource="GOLD", qty=1)),
            (MessageType.RESOURCE_OFFER, dict(resource="WOOD", qty_available=0, price_per_unit=3)),
            (MessageType.RING_CONFIRM, dict(seat=7, wonder_board="Giza", wonder_side="A")),
            (MessageType.ERROR, dict(code="RING_MISMATCH", offending_peer=2, detail="", incident_id="01" * 8)),
        ):
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                validate_payload(kind, body)
        with self.assertRaises(ValueError):
            decode(bytes.fromhex("01150000") + bytes(16) + bytes.fromhex("00010002") + bytes(8) + b"{}")

    def test_hidden_card_never_appears_on_wire(self):
        for kind, extra in ((MessageType.CARD_REVEAL, {"nonce": HASH}),
                            (MessageType.ACTION_ANNOUNCE, {})):
            for action in ("DISCARD", "WONDER_STAGE"):
                expected = {**AGE_TURN, "action": action, **extra}
                if action == "WONDER_STAGE" and kind == MessageType.ACTION_ANNOUNCE:
                    expected["stage_index"] = 1
                body = {**expected, "card_id": "Clay Pit"}
                with self.subTest(kind=kind, action=action):
                    wire = encode(Packet(kind, 0, bytes(16), 1, 1, 0, body))
                    self.assertEqual(decode(wire).payload, expected)
                    self.assertEqual(body["card_id"], "Clay Pit")

    def test_chat_byte_limit_and_escaped_splitting(self):
        kind = MessageType.GROUP_MESSAGE
        self.assertEqual(split_chat(kind, "é" * 500), [{"text": "é" * 500}])
        with self.assertRaises(ValueError):
            split_chat(kind, "é" * 501)
        text = "\x00é" * 300
        parts = split_chat(kind, text)
        self.assertGreater(len(parts), 1)
        self.assertEqual("".join(part["text"] for part in parts), text)
        for part in parts:
            self.assertLessEqual(len(encode(Packet(kind, 0, bytes(16), 1, 1, 0, part))), 1200)
