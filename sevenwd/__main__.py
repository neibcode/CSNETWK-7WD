"""Discover 7WD peers on the LAN and chat with an agreed room."""

import argparse
import secrets
import socket
import time
from queue import Empty, Queue
from select import select
from threading import Thread

from .lobby import Lobby, room_id
from .protocol import Packet, encode
from .session import COMMANDS, Session
from .setup import load_database
from .transport import BROADCAST, LOBBY_PORT, receive_datagram, send_datagram


def _read_commands(commands):
    try:
        while True:
            commands.put(input())
    except EOFError:
        commands.put("quit")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--name", required=True)
    parser.add_argument("--room", required=True)
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument("--both-sides", action="store_true",
                        help="derive Wonder sides A/B; all peers in the room must use this option")
    args = parser.parse_args()
    session_id = room_id(args.room)
    lobby_id = secrets.token_hex(16)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as route:
        route.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        route.connect(BROADCAST)
        host = route.getsockname()[0]
    with (socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as lobby,
          socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as game):
        lobby.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, "SO_REUSEPORT"):
            lobby.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        lobby.bind(("", LOBBY_PORT))
        game.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        game.bind(("", 0))
        port = game.getsockname()[1]
        print(f"Game endpoint {host}:{port}", flush=True)
        print(COMMANDS, flush=True)
        presence = {"lobby_peer_id": lobby_id, "display_name": args.name, "host": host, "port": port}
        commands = Queue()
        Thread(target=_read_commands, args=(commands,), daemon=True).start()
        _run(lobby, game, session_id, presence, commands, args.verbose, args.both_sides)


def _run(lobby, game, session_id, presence, commands, verbose, both_sides):
    def send(raw, endpoint):
        return send_datagram(game, raw, endpoint, verbose)

    def broadcast(kind, payload):
        send(encode(Packet(kind, 0, session_id, 0xFFFF, 0, 0, payload)), BROADCAST)

    def output(text):
        print(text, flush=True)

    discovery = Lobby(session_id, presence, broadcast, time.monotonic())
    catalog = load_database().setup_catalog()
    session = None
    output(discovery.status)

    while True:
        try:
            command = commands.get_nowait().strip()
        except Empty:
            pass
        else:
            if command == "quit":
                if session is None:
                    discovery.leave()
                else:
                    session.on_command(command)
                return
            if command in ("verbose on", "verbose off"):
                verbose = command == "verbose on"
                output(command)
            elif session is not None:
                session.on_command(command)
            elif command:
                output(discovery.status)

        now = time.monotonic()
        was_seeking = discovery.seeking
        discovery.tick(now)
        if was_seeking and not discovery.seeking:
            output(discovery.status)
        if session is not None:
            session.tick(now)
        readable, _, _ = select((lobby, game), (), (), 0.02)
        for sock in readable:
            received = receive_datagram(sock, verbose)
            if received is None:
                continue
            packet, source = received
            if packet.session_id != session_id:
                continue
            now = time.monotonic()
            if sock is lobby:
                was_seeking = discovery.seeking
                discovery.on_message(packet, source, now)
                if session is None and discovery.manifest is not None:
                    peer_id = next(i for i, member in discovery.manifest.items()
                                   if member.lobby_id == discovery.own_id)
                    session = Session(session_id, peer_id, discovery.manifest, send, output,
                                      catalog=catalog, both_sides=both_sides)
                elif was_seeking and not discovery.seeking:
                    output(discovery.status)
            elif session is not None:
                session.on_message(packet, source, now)


if __name__ == "__main__":
    main()