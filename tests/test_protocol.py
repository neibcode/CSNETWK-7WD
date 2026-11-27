import unittest

from sevenwd.protocol import Packet, decode, encode


SESSION = bytes(range(16))
HELLO = bytes.fromhex(
    "01050000 000102030405060708090a0b0c0d0e0f 00010002 00000001 00000000 7b7d"
)


class PacketTests(unittest.TestCase):
    def test_hello_matches_independent_wire_bytes(self):
        packet = Packet(5, 0, SESSION, 1, 1, 0, {})
        self.assertEqual(encode(packet), HELLO)
        self.assertEqual(decode(HELLO), packet)

    def test_reserved_fields_are_ignored_on_input_and_cleared_on_output(self):
        wire = bytearray(HELLO)
        wire[2:4] = b"\xfc\xff"
        self.assertEqual(encode(decode(wire)), HELLO)
        self.assertEqual(encode(Packet(5, 0xFC, SESSION, 1, 1, 0, {})), HELLO)

    def test_malformed_frames_are_rejected(self):
        for frame in (HELLO[:31], HELLO[:-1], HELLO + b" ", HELLO[:-2] + b"[]",
                      HELLO[:-2] + b"??", HELLO[:-2] + b"\xff\xff",
                      b"\x02" + HELLO[1:], b"\x01\xff" + HELLO[2:]):
            with self.subTest(frame=frame), self.assertRaises(ValueError):
                decode(frame)

    def test_header_counts_utf8_bytes(self):
        wire = encode(Packet(5, 0, SESSION, 1, 1, 0, {"extra": "é"}))
        self.assertEqual(wire[22:24], b"\x00\x0e")
        self.assertEqual(wire[32:], '{"extra":"é"}'.encode())

    def test_wire_ceiling_applies_both_ways(self):
        packet = Packet(5, 0, SESSION, 1, 1, 0, {"x": "a" * 1160})
        wire = encode(packet)
        self.assertEqual(len(wire), 1200)
        packet.payload["x"] += "a"
        with self.assertRaises(ValueError):
            encode(packet)
        with self.assertRaises(ValueError):
            decode(wire + b"x")

    def test_bare_ack_has_no_json_body(self):
        wire = bytes.fromhex(
            "01000100 000102030405060708090a0b0c0d0e0f 00020000 00000000 00000001"
        )
        self.assertEqual(decode(wire), Packet(0, 1, SESSION, 2, 0, 1, None))
        self.assertEqual(encode(decode(wire)), wire)
