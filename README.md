# CSNETWK-7WD

Milestone 2 implements 7WD-1 LAN lobby agreement, session discovery, and reliable direct and group chat. Card dealing and gameplay are not implemented yet.

## Run on Windows

Use Python 3.12; no dependencies are needed. In three terminals on the same machine, run one command in each:

```powershell
py -3.12 -m sevenwd --name Alice --room demo --verbose
py -3.12 -m sevenwd --name Bob --room demo --verbose
py -3.12 -m sevenwd --name Cara --room demo --verbose
```

Use the same room code in all three terminals. After the roster settles, all three should show the same `Manifest` and then `Session established.` Run `peers` to see the IDs and use `dm <peer-id> <text>` to message one peer or `say <text>` to reach everyone else. Chat is limited to 1,000 UTF-8 bytes per command. Type `verbose on`, `verbose off`, or `quit` at any time.

Lobby broadcasts use UDP 7777; HELLO and chat use the advertised game endpoints. If broadcasts do not arrive, check the active IPv4 adapter and Windows Firewall's inbound UDP rules for Python.

```powershell
py -3.12 -m unittest discover -s tests -v
```

The suite launches three real peer processes and verifies agreement, HELLO, and chat routing. Fake-clock tests cover lost lobby votes/ACKs, lobby and join deadlines, and transport retries.

## Protocol decisions

- Lobby broadcasts originate from the game socket. `LOBBY_START_ACK` is attributed to a unique previously observed presence source (IP and port). HELLO targets the endpoint **advertised in the payload**, not the presence source.
- `participants_hash` is SHA-256 of the sorted IDs encoded as a compact JSON array (ASCII, no spaces). A final vote has one 3-second quiet interval to receive all ACKs. During regular proposals, late newcomers are deferred for up to 6 seconds to allow one re-proposal. Closed peers announce for another 10 seconds and answer matching re-proposals so peers missing a closing ACK can catch up. The ACK attribution and hash byte format are provisional pending instructor confirmation.
- Bare ACKs use provisional type `0x00`, sequence `0`, and zero payload bytes. `test_bare_ack_has_no_json_body` pins the current wire bytes; confirm before relying on interoperability.
- The transport seeds an idle channel's RTO from twice its matching PING/PONG RTT, clamped to 200 ms–3.2 s. A successful reliable ACK resets it to 200 ms per RFC §6.3. A sending direction that exhausts its retries stays failed; it can still acknowledge received traffic and exchange best-effort probes.
- Score totals and military points accept signed integers because the game permits military penalties. The resource-timeout requirement for `ERROR.incident_id` depends on session context and will be enforced by the resource handler.
