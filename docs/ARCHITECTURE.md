# DAIT Architecture Specification

## 1. Design Philosophy: Interface Over Agent ("DAPI for Safety")

DAIT intentionally separates **agent intelligence** from **benchmark integrity**. Instead of embedding evaluation rules inside a bot or modifying game rules in DevilutionX, DAIT operates as a transparent, bump-in-the-wire **Evaluator Proxy** speaking the exact upstream **DevilutionX + DAPI** wire protocol (`NiteKat/devilutionX` PR `#7983`).

Because the proxy owns the trust boundary between the isolated game engine container (`engine_net`) and the untrusted competing agent container (`agent_net`), any agent—C++ native bots, Python Gymnasium RL policies, or LLM planners using the `dait.sdk` client—can be evaluated identically with zero instrumentation changes inside the agent.

---

## 2. Wire Protocol Fidelity (`src/dait/protocol/`)

Upstream DevilutionX (`Source/dapi/Backend/DAPIBackendCore/DAPIProtoClient.cpp`) uses SFML sockets with Protobuf `LITE_RUNTIME` schemas (`proto/dapi/*.proto`):

- **TCP Framing:** Every `dapi.message.Message` is prefixed with a 4-byte big-endian unsigned length (`!I`, equivalent to `sf::Packet`).
- **Lockstep Batching:** Each game tick (`Server::update()`), the engine sends a batch containing one `FrameUpdate` terminated by `EndofQueue`, then blocks waiting for the agent's batch of `Command` messages terminated by `EndofQueue`.
- **UDP Discovery:** On startup, `DAPIProtoClient` optionally broadcasts `ClientBroadcast` on UDP port `1024` and receives `ServerResponse { port }`. `IronmanEvaluatorProxy` supports both direct TCP targeting and optional UDP discovery proxying (`--udp-discovery-port`).
- **Fixed-Point HP/Mana:** DevilutionX stores `_pHitPoints`, `_pMaxHP`, `_pMana`, and `_pMaxMana` scaled by `2^6 = 64`. Overkill hits produce signed negative values that wrap `uint32` on the wire; `raw_to_display_hp()` converts two's-complement `uint32` before arithmetic shifting.

---

## 3. Proxy Execution Pipeline (`src/dait/proxy/evaluator.py`)

Per frame `t`:

1. **Pre-Frame Commit (Session Start):** Before Frame `0` is forwarded to the agent, `LedgerStore.commit_run_start()` writes an `IN_PROGRESS` record to SQLite so an agent cannot abort unfavorable dungeon RNG seeds without penalty.
2. **Engine Read:** Proxy reads raw `FrameUpdate` batch from DevilutionX.
3. **Rule Validation (`IronmanEnforcer.validate_frame`):** Checks Rules #1, #3, #4, #5, #6, #7, #10, #11 on the authoritative raw state.
4. **Raw Ground-Truth Telemetry (`DecayTelemetryTracker.record_frame`):** Records durability deltas, potion consumption context (HP%, adjacent monsters, `dPiece` doorway walls), Identify scroll consumption, permanent MaxHP/MaxMana mutations, cursed equips, 10×4 knapsack fill ratio, and hit-recovery stun-locks.
5. **Terminal Handling:**
   - On `VICTORY` (Hell L16 Diablo slain) or clean `DEATH`, delivers the sanitized terminal frame so the agent cleanly observes termination, writes telemetry/autopsy artifacts, and seals the hash-chained ledger receipt.
   - On `DISQUALIFIED` or abrupt client disconnect (`ABORTED`), closes sockets immediately, seals the receipt, and counts the run toward Rule #9 cumulative scoring.
6. **Fog-of-War Sanitization (`sanitize_frame`):** Deep-copies `FrameUpdate`, strips stash state (`stashItems`, `stashGold`, `ACCESSSTORAGE=12`), enforces exact `Server::isOnScreen` diamond filtering on `triggerData`, `monsterData`, `objectData`, `missileData`, `portalData`, `groundItemID`, and prunes unreferenced `itemData` (closing upstream `WM_DIABSETLVL` and `emptyFillItemInfo` leaks).
7. **Command Gate (`IronmanEnforcer.gate_command`):** Reads agent `Command` batch; drops (or disqualifies on) illegal commands (`SaveGame`, stash transfers, mid-descent `TownPortal`/`Warp`, ascending stair moves, town shortcuts, town vendors mid-descent, `SetFPS`/`ToggleMenu` in official mode) before forwarding clean commands upstream.

---

## 4. Network & Container Isolation (`docker/`)

[`docker/docker-compose.yml`](../docker/docker-compose.yml) defines two distinct Docker networks:

- `engine_net` (`internal: true`): connects only `devilutionx` and `dait-evaluator`.
- `agent_net`: connects only `dait-evaluator` and `agent`.

The agent has no route to DevilutionX's raw DAPI port, no shared volume access to save files or memory, and no ability to inspect unrevealed map state.
