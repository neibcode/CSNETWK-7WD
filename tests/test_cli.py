import socket
import subprocess
import sys
import time
import unittest
from collections import Counter
from queue import Empty, Queue
from threading import Thread
from uuid import uuid4

from sevenwd.setup import build_deck


class WindowsPacketPathTests(unittest.TestCase):
    def test_three_peers_agree_on_manifest_join_and_exchange_chat(self):
        room = uuid4().hex
        peers = {}
        for name in ("Alice", "Bob", "Cara"):
            peers[name] = self._start(name, room)

        endpoints = {}
        traces = {}
        for name, (_, lines) in peers.items():
            trace = traces[name] = []
            self._wait_for(lines, trace, lambda line: line.startswith("Game endpoint "))
            endpoints[name] = trace[-1].split()[-1]
        self.assertEqual(len(set(endpoints.values())), 3)
        manifests = set()
        ids = {}
        for name, (_, lines) in peers.items():
            trace = traces[name]
            self._wait_for(lines, trace, lambda line: line.startswith("Session established."))
            manifests.update(line for line in trace if line.startswith("Manifest "))
            ids[name] = next(line.split()[2].rstrip(";") for line in trace if line.startswith("Local peer "))
            for other in peers.keys() - {name}:
                for kind in ("LOBBY_PRESENCE", "HELLO", "HELLO_ACK"):
                    with self.subTest(name=name, other=other, kind=kind):
                        self._wait_for(lines, traces[name], lambda line: line.startswith(
                            f"RX {endpoints[other]} {kind} "))
                host, port = endpoints[other].split(":")
                self.assertTrue(any(
                    line.startswith(f"RX {endpoints[other]} LOBBY_PRESENCE ")
                    and f"'host': {host!r}, 'port': {port}" in line for line in traces[name]
                ))
        self.assertEqual(len(manifests), 1)
        self.assertEqual(set(ids.values()), {"1", "2", "3"})
        dealt = Counter()
        for name, (_, lines) in peers.items():
            trace = traces[name]
            self._wait_for(lines, trace, lambda line: line.startswith("Age I hand: "))
            hand = next(line.removeprefix("Age I hand: ").split(", ")
                        for line in trace if line.startswith("Age I hand: "))
            self.assertEqual(len(hand), 7)
            dealt.update(hand)
            for kind in ("SEED_COMMIT", "SEED_REVEAL", "RING_CONFIRM"):
                for other in peers.keys() - {name}:
                    self.assertTrue(any(line.startswith(f"RX {endpoints[other]} {kind} ")
                                        for line in trace))
            self.assertFalse(any(" HAND_PASS " in line for line in trace))
        self.assertEqual(dealt, Counter(build_deck(1, 3)))

        alice, alice_lines = peers["Alice"]
        alice.stdin.write(f"dm {ids['Bob']} just for Bob\nsay hello everyone\npeers\n")
        alice.stdin.flush()
        for name in ("Bob", "Cara"):
            self._wait_for(peers[name][1], traces[name], lambda line:
                           line == f"Group from {ids['Alice']} ('Alice'): 'hello everyone'")
        self.assertIn(f"DM from {ids['Alice']} ('Alice'): 'just for Bob'", traces["Bob"])
        self.assertFalse(any("just for Bob" in line for line in traces["Cara"]))
        self._wait_for(alice_lines, traces["Alice"],
                       lambda line: line == next(iter(manifests)).replace("Manifest ", "Peers ", 1))
        alice.stdin.write("quit\n")
        alice.stdin.flush()
        self.assertEqual(alice.wait(3), 0)
        for name in ("Bob", "Cara"):
            self._wait_for(peers[name][1], traces[name],
                           lambda line: line == "Session aborted: fewer than three live peers.")

    def test_live_verbose_logs_bad_packet_and_accepts_quit(self):
        peer, lines = self._start("Alice", uuid4().hex, verbose=False)
        trace = []
        self._wait_for(lines, trace, lambda line: line.startswith("Game endpoint "))
        host, port = trace[-1].split()[-1].split(":")
        for cmd in ("verbose on", "verbose off", "verbose on"):
            trace.clear()
            peer.stdin.write(cmd + "\n")
            peer.stdin.flush()
            self._wait_for(lines, trace, lambda line: line == cmd)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
            sender.sendto(b"short", (host, int(port)))
        self._wait_for(lines, trace, lambda line: line.startswith("RX ") and " INVALID 5 bytes:" in line)
        peer.stdin.write("quit\n")
        peer.stdin.flush()
        self.assertEqual(peer.wait(3), 0)

    def _start(self, name, room, verbose=True):
        command = [sys.executable, "-X", "utf8", "-m", "sevenwd", "--name", name, "--room", room]
        if verbose:
            command.append("--verbose")
        peer = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, encoding="utf-8")
        self.addCleanup(peer.stdout.close)
        self.addCleanup(peer.stdin.close)
        self.addCleanup(peer.wait, 3)
        self.addCleanup(peer.terminate)
        lines = Queue()
        Thread(target=self._collect, args=(peer, lines), daemon=True).start()
        return peer, lines

    @staticmethod
    def _collect(peer, lines):
        for line in peer.stdout:
            lines.put(line.rstrip())
        lines.put(None)

    def _wait_for(self, lines, trace, matches):
        deadline = time.monotonic() + 8
        while not any(map(matches, trace)):
            try:
                line = lines.get(timeout=max(0, deadline - time.monotonic()))
            except Empty:
                self.fail("Expected packet not seen:\n" + "\n".join(trace))
            if line is None:
                self.fail("Peer exited before expected output:\n" + "\n".join(trace))
            trace.append(line)
