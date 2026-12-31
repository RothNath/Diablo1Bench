# Diablo1Bench Architecture Specification

## 1. Design Philosophy: Interface Over Agent

Diablo1Bench intentionally separates **agent intelligence** from **benchmark integrity**. Instead of embedding evaluation rules inside a bot or modifying game rules in DevilutionX, Diablo1Bench operates as a transparent, bump-in-the-wire **Evaluator Proxy** speaking the exact upstream **DevilutionX + DAPI** wire protocol (`NiteKat/devilutionX` PR `#7983`).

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

1. **Rule #11 Attestation & Pre-Frame Commit:** Before Frame `0` is forwarded to the agent, `IronmanEvaluatorProxy` validates and SHA-256 attests the DevilutionX executable, `DIABDAT.MPQ`, and `official_diablo.ini` (`attestation.json`), injects any server-controlled `--server-tps` (`1..255`), checks town-window single-session locks in SQLite (`LedgerStore`), and commits an `IN_PROGRESS` record (`LedgerStore.commit_run_start()`).
2. **Engine Read & Tick Striding:** Proxy reads raw `FrameUpdate` batches from DevilutionX (optionally advancing `--tick-stride` ticks per agent round-trip, interrupting early whenever HP drops, new monsters become visible, or `currlevel`/`gnDifficulty` changes).
3. **Rule Validation (`IronmanEnforcer.validate_frame`):** Checks Rules #1–#11 on the authoritative raw state, including item provenance, per-window town tick caps, and cross-difficulty SHA-256 character-state hashes (`compute_character_state_hash`).
4. **Raw Ground-Truth Telemetry (`DecayTelemetryTracker.record_frame`) & Rolling Morgue Buffer:** Records durability deltas, potion consumption context (HP%, adjacent monsters, `dPiece` doorway walls), Identify scroll consumption, permanent MaxHP/MaxMana mutations, cursed equips, 10×4 knapsack fill ratio, and hit-recovery stun-locks. When `_pmode != PM_DEATH` and `raw_to_display_hp(_pHitPoints) > 0`, maintains the rolling pre-sanitized `last_alive_frame` reference for post-mortem Morgue serialization.
5. **Watchdogs, Live Death-Clip Ring Buffer & Terminal Handling:**
   - Tracks real-world stall duration (`--stall-max-seconds`), no-progress ticks (`--stall-max-ticks`) without XP gain / new Fog-of-War `dPiece` tile reveal / floor change, total wall duration (`--max-run-wall-seconds`), and cumulative agent socket wait think time (`--max-think-time-seconds`), cleanly finalizing & scoring runs on `STALLED` or `TIMEOUT`.
   - When `--capture-display` is enabled, [`LiveRingBufferRecorder`](../src/dait/capture/ring_buffer.py) records a continuous `640x480 @ 20 FPS` MPEG-TS rolling ring buffer in `/dev/shm` (`ffmpeg -f x11grab ... -f segment -segment_time 10 -segment_wrap 5`). Live `/dev/shm` capture is used rather than post-hoc replay fast-forwarding because empirical verification (`0/5` exact replays) confirmed unmodified DevilutionX Multiplayer + DAPI forces `--demo` single-player (`Unable to open archive`) and seeds RNG with hardware `std::random_device` (`rdrand`).
   - On `VICTORY` or clean `DEATH`, delivers the sanitized terminal frame, writes `<15 KB` `death_snapshot.json` from `last_alive_frame` on `DEATH`, resets server FPS to `20` and waits `capture_post_death_seconds` (`3.0s`) on `DEATH` to transcode the final `30s + 3s` clip into `death_clip.{webm,mp4}` (without leaking frames over `agent_net`), generates `autopsy.{json,md,html}`, writes `timing_profile.json` + `.dait.gz` replay, and seals `death_snapshot_sha256` & `death_clip_sha256` into the SQLite ledger chain.
   - On `DISQUALIFIED`, abrupt disconnect (`ABORTED`), `STALLED`, `TIMEOUT`, or any exception, `finally:` tears down the `ffmpeg` recorder and deletes the run's `/dev/shm` directory immediately.
6. **Fog-of-War & Blind Identification Sanitization (`sanitize_frame`):** Deep-copies `FrameUpdate`, strips stash state (`stashItems`, `stashGold`, `ACCESSSTORAGE=12`), enforces exact `Server::isOnScreen` diamond filtering on `triggerData`, `monsterData`, `objectData`, `missileData`, `portalData`, `groundItemID`, prunes unreferenced `itemData`, and strips/zeros hidden affixes (`_iPrePower`, `_iSufPower`, `_iIName`, cursed flags, unrevealed stat modifiers) on all items with `_iIdentified == 0`.
7. **Command Gate (`IronmanEnforcer.gate_command`):** Reads agent `Command` batch; enforces the agent socket wait budget and drops (or disqualifies on) illegal commands (`SaveGame`, stash transfers, mid-descent `TownPortal`/`Warp`, ascending stair moves, town shortcuts, town vendors mid-descent, slow-mo `SetFPS` (`<20`)/`ToggleMenu` in official mode (clamping `SetFPS > 255` to `255`)) before forwarding clean commands upstream.

---

## 4. Network & Container Isolation (`docker/`)

[`docker/docker-compose.yml`](../docker/docker-compose.yml) defines two distinct Docker networks and headless official configuration:

- `engine_net` (`internal: true`): connects only `devilutionx` (running headless with `SDL_VIDEODRIVER=dummy`, `SDL_AUDIODRIVER=dummy`, `--diablo`, and read-only [`docker/official_diablo.ini`](../docker/official_diablo.ini)) and `dait-evaluator`.
- `agent_net`: connects only `dait-evaluator` and `agent`.

The agent has no route to DevilutionX's raw DAPI port, no shared volume access to save files, config, MPQ, or memory, and no ability to inspect unrevealed map state or unidentified item affixes.
