# CSNETWK-7WD

Milestone 3 adds the shared seed ceremony, Wonder assignment, and a local Age I deal to the 7WD-1 LAN lobby and chat. Drafting and gameplay are not implemented yet. The card and Wonder data are bundled as JSON in `sevenwd/data`; neither reference PDF is needed to run the game.

## Run on Windows

Use Python 3.12; no dependencies are needed. In three terminals on the same machine, run one command in each:

```powershell
py -3.12 -m sevenwd --name Alice --room demo --verbose
py -3.12 -m sevenwd --name Bob --room demo --verbose
py -3.12 -m sevenwd --name Cara --room demo --verbose
```

Use the same room code in all three terminals. After the roster settles, all three should show the same `Manifest`, then `Session established.`, and finally a local seven-card `Age I hand:`. Wonder side A is the default; pass `--both-sides` to **every** peer to derive sides A/B from the seed. Run `peers` to see the IDs and use `dm <peer-id> <text>` to message one peer or `say <text>` to reach everyone else. Chat is limited to 1,000 UTF-8 bytes per command. Type `verbose on`, `verbose off`, or `quit` at any time.

Lobby broadcasts use UDP 7777; HELLO and chat use the advertised game endpoints. If broadcasts do not arrive, check the active IPv4 adapter and Windows Firewall's inbound UDP rules for Python.

```powershell
py -3.12 -m unittest discover -s tests -v
```

The suite launches three real peer processes and verifies agreement, HELLO, seed exchange, local dealing, and chat routing. Fake-clock tests cover lost lobby votes/ACKs, lobby and join deadlines, and transport retries.

## Protocol decisions

- Lobby broadcasts originate from the game socket. `LOBBY_START_ACK` is attributed to a unique previously observed presence source (IP and port). HELLO targets the endpoint **advertised in the payload**, not the presence source.
- `participants_hash` is SHA-256 of the sorted IDs encoded as a compact JSON array (ASCII, no spaces). A final vote has one 3-second quiet interval to receive all ACKs. During regular proposals, late newcomers are deferred for up to 6 seconds to allow one re-proposal. Closed peers announce for another 10 seconds and answer matching re-proposals so peers missing a closing ACK can catch up. The ACK attribution and hash byte format are provisional pending instructor confirmation.
- Bare ACKs use provisional type `0x00`, sequence `0`, and zero payload bytes. `test_bare_ack_has_no_json_body` pins the current wire bytes; confirm before relying on interoperability.
- The transport seeds an idle channel's RTO from twice its matching PING/PONG RTT, clamped to 200 ms–3.2 s. A successful reliable ACK resets it to 200 ms per RFC §6.3. A sending direction that exhausts its retries stays failed; it can still acknowledge received traffic and exchange best-effort probes.
- Score totals and military points accept signed integers because the game permits military penalties. The resource-timeout requirement for `ERROR.incident_id` depends on session context and will be enforced by the resource handler.

### Deterministic opening deal (Milestone 3)

- SHA-256 commitments hash the raw 32-byte nonce. The seed hashes verified nonce bytes concatenated in ascending manifest-ID order. The ring sorts by the digest of `seed || one_byte_peer_id`.
- Wonder and Guild sorts hash `seed || exact_name_as_UTF8`. Side A is the default; if both sides are agreed, the last bit of `SHA256(seed || exact_name_as_UTF8 || ASCII("side"))` selects A (0) or B (1). Hash-sort ties fall back to the original ID or name.
- Expand regular cards in exact-name order, using the count column for the current number of players. For Age III, append the selected Guilds in their digest order. Independently for each Age, shuffle backwards with Fisher–Yates. Each draw is the unsigned big-endian SHA-256 digest of `seed || ASCII("7WD-1/deal") || one_byte_age || uint64_be_counter`. Start the counter at zero and advance it for every draw, including a rejected draw. At index `i`, let `b = i+1`; reject values at or above `2^256 - (2^256 mod b)` and swap with index `draw mod b`. Slice consecutive seven-card hands in seat order. No hand is sent.
- Example: manifest IDs 1–3 use nonce bytes `01`, `02`, `03`, each repeated 32 times. The seed is `8a2e491356cfdb05a1d13785e0794d7cd163f91af79a146c976b1d2ac643b679`; the ring is `(3, 2, 1)`. The synthetic Age I deck `A` through `U` yields `BQIAERO`, `NFKDCGJ`, `MLHSPUT` in seat order.
- Before seats exist, seed errors provisionally use `manifest_id - 1` for the RFC's seat-valued `offending_peer` field. A ring mismatch or missing ring confirmation after 10 seconds aborts the opening deal; it does not trigger reseating.
