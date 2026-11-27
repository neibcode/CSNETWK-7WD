# 7WD implementation plan

**Goal:** One solo-maintained Python terminal program that plays a complete RFC 7WD-1 game among 3–7 equal peers. Demonstrate three independent processes on one Windows laptop during an online presentation. No dealer, server, manual manifest, or shared in-memory game between processes.

**Sources:** `CSNETWK MP 7WD.pdf` (rubric pp. 1–5; RFC thereafter) and `Card Database 7WD.pdf` (16-page companion). The rubric makes direct and group chat required and verbose mode a prerequisite. A GUI is optional. Track progress by checking off milestones only after their acceptance checks pass.

## Implementation shape

Use Python 3.12 and the standard library at runtime: `socket`, `struct`, `json`, `hashlib`, `secrets`, `time`, `queue`, and `threading`; `unittest` for tests. Suggested entry point: `py -3.12 -m sevenwd --name Alice --room demo --verbose`. Run the same command in two more terminals with different names. Keep keyboard input on a separate thread feeding a queue; one event loop per process owns all sockets, timers, and state. Waiting for a player's choice must not pause ACKs, chat, or incoming offers.

| Location | Responsibility |
|---|---|
| `sevenwd/__main__.py` | CLI, commands, readable hand and legal choices, verbose toggle |
| `sevenwd/protocol.py`, `sevenwd/transport.py` | Packet encoding/validation and message catalog; sockets, independent channel queues, retransmission, wire logging |
| `sevenwd/lobby.py`, `sevenwd/session.py` | Discovery and manifest; post-lobby state machine, pending messages, live peers, deadlines and incidents |
| `sevenwd/setup.py`, `sevenwd/data/` | Load reviewed static JSON tables and derive seats, boards, Guilds and decks |
| `sevenwd/rules.py`, `sevenwd/scoring.py` | Affordability, actions, trade and card effects; Age resolution and final scoring, testable without sockets |
| `tests/`, `README.md`, `README.pdf` | Deterministic rule/protocol tests, multi-process scenarios, demo instructions and submission |

Distinguish **lobby peer ID** (random 128-bit identity), **manifest peer ID** (1..k), **seat** (zero-based ring position), and **endpoint** (IP and port). Keep private hands, transport traces, and the public game log separate. Apply simultaneous actions against the same turn-start state and record results in deterministic seat order, not UDP arrival order.

## Instructor clarifications to request during milestone 1

1. **Same-laptop lobby:** How should a `LOBBY_START_ACK` identify its sender when the header is `0xFFFF` and the only required payload field is `participants_hash`? Which bytes are hashed? Proposed convention to test: transmit lobby broadcasts from each peer's advertised game endpoint to the shared lobby listener on port 7777; bind ACKs to previously observed presence endpoints. Never count duplicate packets as distinct votes. Confirm this convention before relying on it for grading.
2. **Zero payment:** How should an inherently free card, a build paid from personal production, or a Wonder-granted free build be distinguished from a chain build with the same zero `cost_paid`? Seek a ruling on testing the legitimate payment routes before declaring a violation.
3. **Special actions:** How should `PLAY_LAST_CARD` and `PLAY_DISCARDED` interact with the turn-6 empty pass, private discards, and the public announcement count? Ask how to account publicly for a Wonder-stage purchase when its announcement omits payment. Do not invent new message types to resolve these cases.
4. **Wire details:** Ask for the bare ACK's type/sequence convention and how a consensus `DISCONNECT` identifies a third-party subject when its payload contains only `reason`. Confirm negative military scores despite §8.2's unsigned-integer wording, and the winner representation if both VP and coins tie.

Record each ruling, date, and resulting regression case here or in the README. An unanswered question blocks the affected acceptance case, not unrelated work. Document any unavoidable deviation explicitly.

## Milestones

- [ ] **1. Prove the Windows packet path (§§4–6, 8, 10).** Bind a shared broadcast lobby receive port (7777) and one distinct game endpoint per process. Implement the 32-byte header, UTF-8 JSON byte lengths, 1,200-byte datagram ceiling, reserved-field handling, and message metadata for all 25 types. Log every send and receipt, including bare ACKs, duplicates, retransmissions and invalid frames, with direction, endpoint, type, sequence/ACK and payload. Support both `--verbose` and a live `verbose on|off` command. Implement one outstanding reliable send per destination; piggyback or send a bare ACK within 50 ms, re-ACK duplicates, deliver in order, and use exponential timeout backoff (200 ms initial, 3.2 s cap, six consecutive timeouts permanently fail that sending channel). PING/PONG measure RTT without ACK or retransmission; lobby traffic and best-effort DISCONNECT bypass ARQ.
  
  **Pass:** On the actual laptop, all three listeners see presence from the other two and each unique game port can receive unicast. With a dropped ACK, the game receives the message once while the wire trace shows the retry. A faulty channel does not delay healthy channels. Check multibyte lengths, malformed packets, oversized sends, and no ACK-of-ACK loop. If broadcast delivery fails on the demo network, investigate adapter, bind and firewall settings immediately; don't substitute a hidden host or static roster.

  **Milestone 1 verification (2026-11-27):** Automated tests passed on the development Windows machine, including three real peer processes on UDP 7777 and a deterministic lost-ACK run. Repeat the Windows check on the presentation laptop if it is a different machine. See [README.md](README.md) for commands and provisional protocol decisions.

- [x] **2. Form a session and chat (§§7.1–7.5, 7.12).** Hash the room code once; use that session ID throughout. Announce every 2 s, prune stale entries after 6 s, remove voluntary leavers, propose after 3 s of roster stability, and re-propose on lost votes/ACKs. Implement the 120 s final-vote-or-leave deadline. Require matching votes acknowledged by every proposed participant including self; derive manifest IDs by sorted lobby IDs. Exchange HELLO/HELLO_ACK over advertised endpoints. Apply join timeout and the three-player minimum. Support reliable DM and group chat only on established game channels; cap text at 1,000 UTF-8 bytes and respect the encoded packet ceiling.

  **Pass:** Three terminals independently print the same manifest and complete the mesh. A duplicate lobby ACK cannot close a lobby early. Test two-player timeout, mismatched room, leave, and lost-vote recovery. A DM reaches one recipient; group chat reaches both; neither satisfies a barrier or enters the public log.

  **Milestone 2 verification:** Three real Windows peers agreed on the same manifest and exchanged chat over the advertised endpoints. Fake-clock tests cover lobby loss recovery and deadlines, and the join timeout with and without quorum. See [README.md](README.md) for demo commands and provisional interoperability conventions.

- [x] **3. Load data and derive the opening deal (§§7.6–7.7).** Transcribe the companion as reviewed static data; no runtime PDF parsing. Join split card and count columns by row: Age I pp. 3–6, II pp. 7–10, III pp. 11–12; Guilds p. 13; Wonders pp. 14–16. Preserve exact names, age-specific rows, costs, production choices, chains, counts and all stage effects. Use fresh 32-byte nonces, wait for every live commitment before revealing, verify reveals, and hash surviving nonces in manifest-ID order. Derive ring, boards and k+2 Guilds using §7.6 sorts; support both board sides. Document initial deck order, PRNG, seed encoding, shuffle and deal in reproducible fixed-input examples. Slice hands locally; no DEAL packet.

  **Pass:** Validate 27/23/18 regular card rows, 10 Guilds and seven two-sided boards. For k=3..7 each final deck has 7k cards; before Guilds, Age III counts are 16/22/28/34/40. Fixed nonces give identical seats, boards and hands across processes regardless of arrival order. Verify seed timeout, bad reveal and inconsistent RING_CONFIRM.

  **Milestone 3 verification:** All 68 regular-card names and count rows matched the companion PDF. Tests validate deck totals for 3–7 players and exercise fixed-input derivation, seed failures, and three real Windows peers independently dealing seven cards each from the bundled catalog.

- [ ] **4. Play a complete turn, then all three Ages (§§7.8–7.9).** Implement commit, barrier, reveal, private resolution, public announcement and directed hand pass. Validate affordability before binding a choice; verify BUILD reveals against commitments; omit card identity for Wonder and discard unless voluntarily disclosed in a dispute. Handle production alternatives, buyer-side discounts, resource query/offer/buy, available quantities, coin transfers and discard fallback. Handle chains, duplicate structure restrictions, both Wonder sides, and each special effect per the companion and rulings. Pass left/right/left across the Ages; require outbound and inbound pass before the next commit. On ordinary turn 6 play one card, silently set the other aside and pass `[]`.

  **Pass:** Reproduce Appendix B with a paid trade. Compare public logs after every turn under different arrival orders. Test a chain, a naturally free card, directional discount, special Wonder actions, insufficient funds, and no double-charging a retransmitted purchase. All peers complete 18 turns without exposing private hands to unrelated peers.

- [ ] **5. Resolve Ages and finish by agreement (§§7.10–7.11).** Verify AGE_END shields; award +1/+3/+5 for Age wins, −1 for losses, zero for ties. Compute all seven score categories, including optimizing science wildcards, counting Guild effects on the specified boards, and treasury rounded down. Cross-check every category and total of every live report; apply the coin tiebreak, score timeout and quorum rules. Broadcast GAME_END once per surviving peer only after agreement.

  **Pass:** Independently hand-score a fixture with a military loss, wildcard, Guild and coin tiebreak. All processes match that result. A wrong category with an otherwise plausible total blocks closure; a duplicate report never triggers a second GAME_END.

- [ ] **6. Exercise failures and consensus (§§10–12).** Implement error handling with each preceding phase; use this milestone for end-to-end evidence covering all seven ERROR codes. Distinguish single missed seed/score barriers from two consecutive missed turn barriers. On a private resource timeout retry once, try another eligible neighbor if available, and discard for three coins if the purchase cannot complete. Correlate timeout reports by offender and the same 64-bit incident ID. Each other live observer probes independently with PING and one retry; require corroboration from every non-offending live peer before global removal. Skip a disconnected seat without reseating. Abort below three live peers. Log a permanently failed hand-pass channel prominently (§12.4); never silently reopen it.

  **Pass:** In four processes, exercise uncorroborated private failure, confirmed departure with three survivors, stale incident reports, and quorum loss. Assert who remains live, which neighbor receives the next hand, and whether the peer continues or aborts. Use a controllable monotonic clock for unit tests instead of sleeping through RFC timeouts.

- [ ] **7. Rehearse and submit.** Run `py -3.12 -m unittest discover -s tests`; rehearse a full three-process game on the presentation laptop with verbose mode active. Script input to two ordinary peer processes for repeatable rehearsal, using the same legal-action path as the human. Include a seven-player run to exercise maximum mesh size. Maintain a checklist keyed by §8.1 (0x01–0x19): trigger, recipients, reliability, expected payload, and test or demo step. Keep a short trace showing discovery, retransmission, trading, both chat modes, and final agreement. Export `README.pdf` with setup/run commands, controls, verbose instructions, actual solo work distribution, AI usage and sources, plus limitations/deviations.

  **Pass:** Starting only from the README, launch three named terminals in one room, play to identical results, and explain from the logs why one retransmitted message was applied once and why a private timeout alone cannot eject a peer.

**Interoperability footnote:** Cross-group testing is deferred. Preserve RFC spellings and wire formats and publish deterministic packet/hash/shuffle examples. Agreement among copies of our own program does not establish compatibility with another implementation.
