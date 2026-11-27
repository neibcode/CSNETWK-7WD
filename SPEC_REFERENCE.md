# 7WD v1 — agent sanity check

**Authority:** [`CSNETWK MP 7WD.pdf`](./CSNETWK%20MP%207WD.pdf) pp. 1–5 = course requirements; pp. 6–28 = RFC 7WD-1. [`Card Database 7WD.pdf`](./Card%20Database%207WD.pdf) = exact card/board names, effects, costs, chains and counts. Section numbers below refer to the RFC. This is a lookup sheet; consult §8.3 for exact JSON schemas. Implementation choices live in [the roadmap](./IMPLEMENTATION_PLAN.md), not in the spec.

## Grading gates

- **Verbose mode is a prerequisite:** each peer must support enabling/disabling it and print **all** sent/received messages to its console with readable labels. Enable it during checking or the MP is not checked.
- All **25 message types** are graded on trigger, direction, reliability and payload. Both chat types are required by the course despite §7.12 saying MAY. Full card and Wonder effects are expected; a GUI is optional.
- Submit all peer source and a **README PDF** with build/run/verbose instructions, actual work distribution matrix, AI usage and known RFC deviations. Members must be able to explain socket and protocol behavior.

## Wire invariants (§§4–6, 8)

- 3–7 equal peers. No host, dealer, bank, referee or manually distributed manifest. Lobby uses LAN broadcast on UDP **7777** by default. Game traffic uses **one separate game socket per peer** with independent channels to every other peer. Send HELLO to the endpoint advertised in presence, not to its lobby source port.
- A game broadcast reaches all other peers. Support `N−1` unicasts; §4 recommends a single local broadcast where feasible, still with per-recipient ACKs and unicast fallback. A directed message has exactly one recipient.
- **32-byte header**, in field order: version `u8=1`, type `u8`, flags `u8`, reserved `u8`, session ID `16 bytes`, sender peer ID `u16`, payload byte length `u16`, sequence `u32`, ACK number `u32`. Then UTF-8 JSON. Bare transport ACK has zero payload bytes; HELLO and HELLO_ACK carry `{}`. Entire datagram **≤1,200 bytes**; split oversized sends into messages, not IP fragments.
- Flags: bit 0 ACK, bit 1 RETRANSMIT. Zero reserved bits/byte on send; ignore them on receipt. Ignore unknown JSON extension fields. Hex strings are lowercase without `0x`. Chat length is in **UTF-8 bytes**, not characters.
- **IDs are not interchangeable:** session ID = first 16 bytes of SHA-256(room code), unchanged from first presence through GAME_END. Lobby identity = random 128 bits; lobby header sender = `0xFFFF`. Manifest IDs = `1..k` in sorted lobby-ID order; never assign `0`. Seats = `0..k−1` derived later from the seed.
- Per-channel sequence starts at 1; cumulative ACK is highest contiguous consumed sequence, initially 0. Stop-and-wait suffices; optionally up to four in flight. Buffer out-of-order arrivals; deliver once, in order. Re-ACK duplicates. Piggyback or send a delayed bare ACK. Retry with RETRANSMIT and exponential backoff; successful ACK resets RTO. Exhausting retries permanently fails **that sending channel**, not the whole peer. No automatic reopen. Lobby, PING/PONG and best-effort DISCONNECT are outside reliable ARQ.

## Message lookup (§8.1–8.3)

`B` = broadcast; `D` = directed; `R` = reliable. Rows group related messages; IDs and fields appear in matching order. A transport ACK is distinct from LOBBY_START_ACK and HELLO_ACK.

| Hex | Message | Route | Trigger / payload sanity check |
|---|---|---|---|
| 01 | LOBBY_PRESENCE | B | Periodic: `lobby_peer_id, display_name, host, port`. |
| 02 | LOBBY_LEAVE | B | Stop seeking: `lobby_peer_id`. |
| 03 / 04 | LOBBY_START_VOTE / LOBBY_START_ACK | B | Sorted `participants` / matching `participants_hash`. Retry by re-proposal, not ARQ. |
| 05 / 06 | HELLO / HELLO_ACK | D/R | Establish each manifest channel / answer matching HELLO. |
| 07 / 08 | SEED_COMMIT / SEED_REVEAL | B/R | `commitment` / `nonce` after all live commits. |
| 09 | RING_CONFIRM | B/R | `seat, wonder_board, wonder_side`; verify locally. No Guild list on wire. |
| 0A / 0B | CARD_COMMIT / CARD_REVEAL | B/R | Both: `age, turn`. Commit: `commitment`. Reveal: `action, nonce`; include `card_id` only for BUILD. |
| 0C | ACTION_ANNOUNCE | B/R | `age, turn, action`. BUILD adds `card_id, cost_paid:{coins,resources_bought:[{from_seat,resource,qty}]}`; WONDER_STAGE adds `stage_index`; DISCARD adds nothing. |
| 0D | HAND_PASS | D/R | `age, turn, cards` to passing neighbor; ordinary turn 6 sends `[]`. |
| 0E / 0F / 10 | RESOURCE_QUERY / RESOURCE_OFFER / RESOURCE_BUY | D/R | `resource, qty` / `resource, qty_available, price_per_unit` / `resource, qty, coins`. |
| 11 | AGE_END | B/R | `age, shields`; verify shield count, derive tokens locally. |
| 12 | SCORE_REPORT | B/R | Seven category values plus `total`; cross-check each category. |
| 13 | GAME_END | B/R | Once per peer after agreement: `winner_seat, final_scores:[{seat,total,coins}]`. |
| 14 | ERROR | B/R | `code, offending_peer, detail`; offender is a **seat**. `incident_id` required for §7.9 timeout reports. |
| 15 / 16 | PING / PONG | D | `sent_at_ms` / unchanged `echo_sent_at_ms`; no ACK or transport retransmission. |
| 17 | DISCONNECT | B, best effort | `reason`: USER_QUIT, QUORUM_LOST, PROTOCOL_VIOLATION or TIMEOUT. |
| 18 / 19 | DIRECT_MESSAGE / GROUP_MESSAGE | D/R, B/R | `text` ≤1,000 bytes; established channels only. Never satisfies a barrier or enters the Public Log. |

## Phase checks (§§7, 9)

1. **Lobby:** Only gossip for the matching room; refresh presence, prune stale peers. Propose a stable 3–7 roster. ACK only an identical roster. Close only after matching ACKs from **every proposed participant including self**, not a majority. At the local search deadline: leave if fewer than three, else one final proposal; leave if it fails. No indefinite restart.
2. **Discovery and setup:** Exchange HELLO/HELLO_ACK with all manifest peers. At join timeout drop unheard peers; abort below three. Commit `SHA256(nonce)` for a fresh 32-byte nonce. After the commit barrier reveal, verify, then hash surviving nonce bytes concatenated in ascending manifest-ID order. Omit invalid/missing contributors; retain quorum.
3. **Derivation and deal:** Sort live peers by `SHA256(seed || peer_id_as_one_byte)` for seats; left = previous, right = next, wrapping around. Sort boards and Guilds separately by `SHA256(seed || exact_database_name)`; first `k` boards in seat order, first `k+2` Guilds for Age III. If both sides agreed, use the low bit of the specified `"side"` hash (§7.6). Use the same documented PRNG and shuffle conventions at every peer. Deal seven-card slices by seat locally; **no deal packet**.
4. **Draft:** Three Ages, six simultaneous turns per Age. Check affordability **before** committing. Commit `SHA256(card_id || action || nonce)`, wait for all live commits or timeout, then reveal. Verify BUILD; tucked/discarded identity stays private unless voluntarily disclosed in a dispute. Resolve privately, announce publicly, then pass left/right/left in Ages I/II/III. Both outbound and inbound passes must occur before the next commit. On ordinary turn 6 play one of two cards, silently set aside the other (no coins, VP or reveal), and pass an empty hand. An explicit DISCARD gains three coins.
5. **Trading:** Query eligible neighbors based on public production. Default price 2 coins/unit; qualifying **buyer** discounts reduce to 1, never lower. West Trading Post = raw from left; East = raw from right; Marketplace = manufactured from either; Olympia B stage 1 = raw from either. BUY quantity ≤ latest offered quantity and coins = quantity × offered price. Seller cannot refuse a matching buy. On offer timeout retry once; try an eligible alternate if available. If nobody supplies in time, announce DISCARD for three coins. This fallback is distinct from committing an already unaffordable BUILD (violation).
6. **Age and scoring:** Compare shields with both live neighbors: win +1/+3/+5 by Age, loss −1, tie 0. Final categories: `military`, `treasury` (coins // 3), `wonder`, `civilian`, `scientific`, `commercial`, `guilds`. Science = `t²+c²+g²+7×min(t,c,g)`; maximize over wildcard assignments. Evaluate commercial/Guild effects against their specified final boards. Check totals **and** categories. Timeout excludes missing score reports; resolve discrepancies before closing. Break score ties by remaining coins.

## Timeouts and failures (§§10–12)

| RFC defaults | Values |
|---|---|
| Delayed ACK / initial RTO / RTO cap / retry limit | 50 ms / 200 ms / 3.2 s / 6 consecutive timeouts. Measure RTT via PING/PONG to seed per-channel RTO. |
| Lobby announce / stale / quiet / total search | 2 s / 6 s / 3 s / 120 s |
| Join / each seed barrier / turn commit / resource reply / score | 10 s / 10 s / 8 s / 5 s / 10 s |

- ERROR codes: `COMMITMENT_MISMATCH`, `RING_MISMATCH`, `AGE_MISMATCH`, `SCORE_MISMATCH`, `MALFORMED_MESSAGE`, `OUT_OF_PHASE`, `TIMEOUT`. Broadcast specified violations and handle received reports without crashing.
- Missing a seed or score barrier once, or failing seed verification, is publicly observable. Draft commit disconnection requires **two consecutive** missed turn barriers. Failure on every remaining channel to a peer can establish disconnection; one failed channel cannot.
- A **private trade timeout** needs independent corroboration. Originator reports a fresh 64-bit `incident_id` (16 hex characters); each other non-offending live peer probes the offender, retries once after the resource timeout, and echoes the same incident only if both probes go unanswered. Never combine incidents or count a responding observer as corroboration. Require all surviving non-offenders' agreement.
- Skip a disconnected seat without reseating; exclude it from subsequent comparisons. Broadcast DISCONNECT and abort below three. A permanently failed HAND_PASS channel can stall without global disconnection: log the condition (§12.4).

## Companion data and unresolved edges

- Card PDF pages: Age I **3–6** (27 regular rows); II **7–10** (23); III **11–12** (18); Guilds **13** (10); Wonders **14–16** (7 boards, both sides). Counts are **copies at N players**, not incremental additions. Each Age has `7k` cards after adding Age III Guilds. Use exact names as wire identifiers. Resource enums: `WOOD, ORE, CLAY, STONE, GLASS, PAPYRUS, TEXTILE`.
- The companion defines `ONE_FREE_PER_AGE`, `PLAY_DISCARDED`, `PLAY_LAST_CARD`, and `COPY_GUILD`. Do not silently drop these or invent extra wire messages for them.
- **Check for instructor rulings** in the [roadmap](./IMPLEMENTATION_PLAN.md#instructor-clarifications-to-request-during-milestone-1) before treating an interpretation as normative. Key ambiguities: same-host lobby ACK attribution and roster-hash bytes; bare-ACK encoding; zero-payment chain check versus naturally free/self-produced builds; special Wonder actions versus private discards/turn 6; stage-trade accounting; third-party DISCONNECT attribution; negative military scores versus unsigned JSON wording; fully tied winners. The single-laptop demo and Python CLI are project decisions, not RFC requirements.
