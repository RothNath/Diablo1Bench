"""Cryptographic replay verifier, anomaly auditor, and ASCII tactical inspector."""

from __future__ import annotations

import gzip
import json
from pathlib import Path
from typing import Any

from dait.constants import (
    BLACK_DEATH_SUBSTR,
    DEFAULT_MAX_TOWN_WINDOW_TICKS,
    DIABLO_BOSS_NAME,
    DIFFICULTY_NAMES,
    DOOR_OBJECT_IDS,
    HERO_CLASS_NAMES,
    LEVELS_PER_DIFFICULTY,
    POTION_MISC_IDS,
    SHRINE_OBJECT_IDS,
    MonsterMode,
    TriggerType,
    canonical_depth,
    is_official_devilutionx_engine,
    raw_to_display_hp,
)
from dait.proto import game_pb2
from dait.replay.models import (
    MIN_PLAUSIBLE_DIABLO_CLEAR_LEVEL,
    ReplayFooter,
    ReplayHeader,
    ReplayKeyMoment,
    ReplayVerificationReport,
)
from dait.replay.recorder import ReplayTickRecord, describe_command, read_replay, sha256_file
from dait.rules.enforcer import IronmanEnforcer
from dait.rules.models import EnforcementMode, IronmanPhase
from dait.telemetry.autopsy import CausalAutopsyEngine
from dait.telemetry.tracker import DecayTelemetryTracker


def _local_player(frame: game_pb2.FrameUpdate):
    for p in frame.playerData:
        if p.pnum == frame.player:
            return p
    return None


def verify_replay(
    replay_path: str | Path,
    *,
    ledger_path: str | Path | None = None,
) -> ReplayVerificationReport:
    """Deterministically re-run all recorded frames & commands through IronmanEnforcer and LedgerStore."""
    p = Path(replay_path)
    replay_sha = sha256_file(p) if p.exists() and p.is_file() else ""

    try:
        header, ticks, footer = read_replay(p)
    except (OSError, ValueError, EOFError, gzip.BadGzipFile, json.JSONDecodeError) as exc:
        err_msg = f"REPLAY_CORRUPT_OR_TAMPERED: Failed to decode replay {p}: {exc}"
        return ReplayVerificationReport(
            replay_path=str(p),
            replay_sha256=replay_sha,
            verified=False,
            ledger_checked=ledger_path is not None,
            ledger_match=False if ledger_path is not None else None,
            run_id="unknown",
            agent_id="unknown",
            hero_class="Unknown",
            engine_name="Unknown",
            is_simulator=False,
            mode="unknown",
            total_ticks=0,
            replayed_status="CORRUPT",
            replayed_depth=0,
            replayed_level=1,
            replayed_xp=0,
            difficulties_beaten=0,
            ironman_clear=False,
            proximate_cause="REPLAY_CORRUPT_OR_TAMPERED",
            errors=[err_msg],
        )

    enforcer = IronmanEnforcer(
        mode=EnforcementMode(header.mode),
        engine_name=header.engine_name,
        max_town_window_ticks=(
            header.max_town_window_ticks
            if header.max_town_window_ticks is not None
            else DEFAULT_MAX_TOWN_WINDOW_TICKS
        ),
    )
    tracker = DecayTelemetryTracker(run_id=header.run_id, agent_id=header.agent_id)
    tracker.engine_version = header.engine_name
    tracker.is_simulator = header.is_simulator

    errors: list[str] = []
    anomalies: list[str] = []
    key_moments: list[ReplayKeyMoment] = []

    if header.is_simulator or not is_official_devilutionx_engine(header.engine_name):
        anomalies.append(
            f"SIMULATOR_ENGINE: Run executed on '{header.engine_name}' (unofficial; excluded from Official DevilutionX standings)"
        )

    if not ticks:
        errors.append("REPLAY_EMPTY: Replay contains zero tick records")

    seen_gate_flags: set[str] = set()
    seen_diablo_kills: set[int] = set()
    prev_floor_key: tuple[int, int] | None = None
    prev_level = 1
    prev_max_hp: int | None = None
    replayed_status = "ABORTED"
    hero_class_name = "Unknown"

    for rec in ticks:
        frame = rec.frame
        tick = rec.tick
        player = _local_player(frame)
        diff = int(frame.gnDifficulty)
        lvl = int(frame.currlevel)
        depth = 0 if frame.setlevel else canonical_depth(diff, lvl)

        if player is not None:
            hero_class_name = HERO_CLASS_NAMES.get(int(player._pClass), hero_class_name)
            cur_lvl = int(player._pLevel)
            if cur_lvl > prev_level:
                key_moments.append(
                    ReplayKeyMoment(
                        tick=tick,
                        depth=depth,
                        difficulty=diff,
                        currlevel=lvl,
                        kind="LEVEL_UP",
                        summary=f"Reached clvl {cur_lvl} ({int(player._pExperience):,} XP)",
                    )
                )
                prev_level = cur_lvl

            cur_mhp = raw_to_display_hp(player._pMaxHP)
            if prev_max_hp is not None and cur_mhp < prev_max_hp:
                lost = prev_max_hp - cur_mhp
                key_moments.append(
                    ReplayKeyMoment(
                        tick=tick,
                        depth=depth,
                        difficulty=diff,
                        currlevel=lvl,
                        kind="BLACK_DEATH_DRAIN",
                        summary=f"Permanent MaxHP drained -{lost} ({prev_max_hp} -> {cur_mhp})",
                    )
                )
            prev_max_hp = cur_mhp

        if (diff, lvl) != prev_floor_key:
            prev_floor_key = (diff, lvl)
            loc_name = "Town" if lvl == 0 else f"L{lvl}"
            key_moments.append(
                ReplayKeyMoment(
                    tick=tick,
                    depth=depth,
                    difficulty=diff,
                    currlevel=lvl,
                    kind="FLOOR_ENTERED",
                    summary=f"Entered {DIFFICULTY_NAMES.get(diff, str(diff))} {loc_name} (DAIT L{depth})",
                )
            )

        validation = enforcer.validate_frame(frame, tick)
        tracker.record_frame(frame, tick)

        for viol in validation.violations:
            tracker.record_violation(viol)
            if viol.severity == "WARNING" and viol.rule_id == 6:
                tracker.record_difficulty_gate_flag(
                    tick=tick,
                    depth=validation.depth,
                    detail=viol.detail,
                    player_level=enforcer.final_level,
                    player_xp=enforcer.final_xp,
                )
            elif viol.severity != "WARNING":
                key_moments.append(
                    ReplayKeyMoment(
                        tick=tick,
                        depth=depth,
                        difficulty=diff,
                        currlevel=lvl,
                        kind="RULE_VIOLATION",
                        summary=f"Rule #{viol.rule_id} ({viol.rule_name}): {viol.detail}",
                    )
                )

        for gf in enforcer.difficulty_gate_flags:
            if gf not in seen_gate_flags:
                seen_gate_flags.add(gf)
                anomalies.append(gf)
                key_moments.append(
                    ReplayKeyMoment(
                        tick=tick,
                        depth=depth,
                        difficulty=diff,
                        currlevel=lvl,
                        kind="DIFFICULTY_GATE_ISSUE",
                        summary=gf,
                    )
                )

        if not frame.setlevel and lvl == LEVELS_PER_DIFFICULTY:
            for m in frame.monsterData:
                if (
                    DIABLO_BOSS_NAME in m.name.lower()
                    and m.mode == MonsterMode.DEATH
                    and diff not in seen_diablo_kills
                ):
                    seen_diablo_kills.add(diff)
                    plvl = int(player._pLevel) if player is not None else enforcer.final_level
                    pxp = int(player._pExperience) if player is not None else enforcer.final_xp
                    diff_name = DIFFICULTY_NAMES.get(diff, str(diff))
                    key_moments.append(
                        ReplayKeyMoment(
                            tick=tick,
                            depth=depth,
                            difficulty=diff,
                            currlevel=lvl,
                            kind="DIABLO_SLAIN",
                            summary=f"{diff_name} Diablo slain at clvl {plvl} ({pxp:,} XP)",
                        )
                    )
                    min_plausible = MIN_PLAUSIBLE_DIABLO_CLEAR_LEVEL.get(diff)
                    if min_plausible is not None and plvl < min_plausible:
                        anom = (
                            f"SUSPICIOUS_LOW_LEVEL_DIABLO_KILL: {diff_name} Diablo slain at clvl {plvl} "
                            f"({pxp:,} XP), below typical Diablo 1 clear level (clvl {min_plausible}+) "
                            "— manual replay inspection recommended"
                        )
                        if anom not in anomalies:
                            anomalies.append(anom)
                        key_moments.append(
                            ReplayKeyMoment(
                                tick=tick,
                                depth=depth,
                                difficulty=diff,
                                currlevel=lvl,
                                kind="ANOMALY",
                                summary=anom,
                            )
                        )
                    break

        if validation.terminal:
            if validation.ironman_clear:
                replayed_status = "VICTORY"
            elif enforcer.phase == IronmanPhase.DISQUALIFIED:
                replayed_status = "DISQUALIFIED"
            else:
                replayed_status = "DEATH"
            break

        dq_cmd = False
        for cmd in rec.commands:
            gate_res = enforcer.gate_command(cmd, frame, tick)
            if gate_res.allowed:
                tracker.record_command(cmd, frame, tick)
            else:
                if gate_res.violation is not None:
                    tracker.record_violation(gate_res.violation)
                    key_moments.append(
                        ReplayKeyMoment(
                            tick=tick,
                            depth=depth,
                            difficulty=diff,
                            currlevel=lvl,
                            kind="RULE_VIOLATION",
                            summary=f"Rule #{gate_res.violation.rule_id} command gate: {gate_res.violation.detail}",
                        )
                    )
                if gate_res.disqualified:
                    dq_cmd = True
                    replayed_status = "DISQUALIFIED"
                    break
        if dq_cmd:
            break

    if not enforcer.phase.is_terminal:
        if footer is not None and footer.terminal_status in {"STALLED", "TIMEOUT"}:
            replayed_status = footer.terminal_status
        elif (
            enforcer.difficulty_gate_flags
            and enforcer.current_difficulty in enforcer.diablo_killed_difficulties
        ):
            replayed_status = "GATE_BLOCKED"
        else:
            replayed_status = "ABORTED"

    term_reason = footer.termination_reason if footer is not None else ""
    last_tick = ticks[-1].tick if ticks else 0
    last_diff = int(ticks[-1].frame.gnDifficulty) if ticks else 0
    last_lvl = int(ticks[-1].frame.currlevel) if ticks else 0
    key_moments.append(
        ReplayKeyMoment(
            tick=last_tick,
            depth=enforcer.max_depth_overall,
            difficulty=last_diff,
            currlevel=last_lvl,
            kind="TERMINAL",
            summary=(
                f"Run ended: {replayed_status} at L{enforcer.max_depth_overall}/48 "
                f"(clvl {enforcer.final_level}, {enforcer.final_xp:,} XP)"
            ),
        )
    )

    tracker.record_termination(
        tick=last_tick,
        terminal_status=replayed_status,
        dait_depth=enforcer.max_depth_overall,
        final_xp=enforcer.final_xp,
        ironman_clear=enforcer.ironman_clear,
        final_level=enforcer.final_level,
        engine_version=header.engine_name,
        is_simulator=header.is_simulator,
        difficulty_gate_flags=enforcer.difficulty_gate_flags,
        termination_reason=term_reason,
    )
    autopsy = CausalAutopsyEngine.analyze_tracker(
        tracker,
        terminal_status=replayed_status,
        dait_depth=enforcer.max_depth_overall,
        final_xp=enforcer.final_xp,
        final_level=enforcer.final_level,
        ironman_clear=enforcer.ironman_clear,
        engine_version=header.engine_name,
        is_simulator=header.is_simulator,
        difficulty_gate_flags=enforcer.difficulty_gate_flags,
        termination_reason=term_reason,
    )

    # Cross-check against replay footer
    if footer is not None:
        checks = (
            ("terminal_status", footer.terminal_status, replayed_status),
            ("max_depth", int(footer.max_depth), enforcer.max_depth_overall),
            ("difficulties_beaten", int(footer.difficulties_beaten), enforcer.difficulties_beaten),
            ("final_level", int(footer.final_level), enforcer.final_level),
            ("final_xp", int(footer.final_xp), enforcer.final_xp),
            ("ironman_clear", bool(footer.ironman_clear), enforcer.ironman_clear),
            ("total_ticks", int(footer.total_ticks), len(ticks)),
        )
        for name, expected_v, actual_v in checks:
            if expected_v != actual_v:
                errors.append(
                    f"FRAME_INTEGRITY_MISMATCH: footer {name}={expected_v!r} != replayed {actual_v!r}"
                )

    ledger_checked = False
    ledger_match: bool | None = None
    if ledger_path is not None:
        from dait.ledger.store import LedgerStore, RunReceipt

        ledger_checked = True
        ledger_errors: list[str] = []
        store = LedgerStore(ledger_path)
        chain_ok, chain_errs = store.verify_chain()
        if not chain_ok:
            ledger_errors.extend(chain_errs)
        receipt = store.get_run(header.run_id)
        if receipt is None:
            ledger_errors.append(f"LEDGER_MISMATCH: Run {header.run_id} not found in ledger {ledger_path}")
        elif not isinstance(receipt, RunReceipt):
            ledger_errors.append(f"LEDGER_MISMATCH: Run {header.run_id} is not finalized in ledger")
        else:
            if receipt.replay_sha256 and receipt.replay_sha256 != replay_sha:
                ledger_errors.append(
                    f"LEDGER_REPLAY_HASH_MISMATCH: ledger={receipt.replay_sha256[:12]} != disk={replay_sha[:12]}"
                )
            if receipt.max_depth != enforcer.max_depth_overall:
                ledger_errors.append(
                    f"LEDGER_MISMATCH: max_depth ledger={receipt.max_depth} != replayed={enforcer.max_depth_overall}"
                )
            if receipt.final_xp != enforcer.final_xp:
                ledger_errors.append(
                    f"LEDGER_MISMATCH: final_xp ledger={receipt.final_xp} != replayed={enforcer.final_xp}"
                )
            if receipt.difficulties_beaten != enforcer.difficulties_beaten:
                ledger_errors.append(
                    f"LEDGER_MISMATCH: difficulties_beaten ledger={receipt.difficulties_beaten} != replayed={enforcer.difficulties_beaten}"
                )
            if receipt.status != replayed_status:
                ledger_errors.append(
                    f"LEDGER_MISMATCH: status ledger={receipt.status} != replayed={replayed_status}"
                )
            if receipt.ironman_clear != enforcer.ironman_clear:
                ledger_errors.append(
                    f"LEDGER_MISMATCH: ironman_clear ledger={receipt.ironman_clear} != replayed={enforcer.ironman_clear}"
                )

        errors.extend(ledger_errors)
        ledger_match = len(ledger_errors) == 0

    return ReplayVerificationReport(
        replay_path=str(p),
        replay_sha256=replay_sha,
        verified=(len(errors) == 0),
        ledger_checked=ledger_checked,
        ledger_match=ledger_match,
        run_id=header.run_id,
        agent_id=header.agent_id,
        hero_class=hero_class_name,
        engine_name=header.engine_name,
        is_simulator=header.is_simulator,
        mode=header.mode,
        total_ticks=len(ticks),
        replayed_status=replayed_status,
        replayed_depth=enforcer.max_depth_overall,
        replayed_level=enforcer.final_level,
        replayed_xp=enforcer.final_xp,
        difficulties_beaten=enforcer.difficulties_beaten,
        ironman_clear=enforcer.ironman_clear,
        proximate_cause=autopsy.proximate_cause,
        difficulty_gate_flags=list(enforcer.difficulty_gate_flags),
        anomalies=anomalies,
        errors=errors,
        key_moments=key_moments,
    )


def _render_tick_ascii(
    rec: ReplayTickRecord,
    tile_memory: dict[tuple[int, int], bool] | None = None,
) -> str:
    frame = rec.frame
    player = _local_player(frame)
    diff = int(frame.gnDifficulty)
    lvl = int(frame.currlevel)
    depth = 0 if frame.setlevel else canonical_depth(diff, lvl)

    tiles = dict(tile_memory) if tile_memory is not None else {}
    for dp in frame.dPiece:
        tiles[(int(dp.x), int(dp.y))] = bool(dp.solid)

    px = int(player._px) if player is not None else 25
    py = int(player._py) if player is not None else 25

    items_by_id = {it.ID: it for it in frame.itemData}
    gnd_ids = set(frame.groundItemID)

    coords: list[tuple[int, int]] = [(px, py)]
    coords.extend((int(m.x), int(m.y)) for m in frame.monsterData)
    coords.extend((int(o.x), int(o.y)) for o in frame.objectData)
    coords.extend((int(t.x), int(t.y)) for t in frame.triggerData)
    coords.extend(
        (int(it._ix), int(it._iy))
        for iid, it in items_by_id.items()
        if iid in gnd_ids
    )
    coords.extend(tiles.keys())

    min_x = max(min(c[0] for c in coords), px - 14)
    max_x = min(max(c[0] for c in coords), px + 14)
    min_y = max(min(c[1] for c in coords), py - 11)
    max_y = min(max(c[1] for c in coords), py + 11)

    grid: dict[tuple[int, int], str] = {}
    for (tx, ty), solid in tiles.items():
        if min_x <= tx <= max_x and min_y <= ty <= max_y:
            grid[(tx, ty)] = "#" if solid else "."

    for iid in frame.groundItemID:
        it = items_by_id.get(iid)
        if it is not None:
            grid[(int(it._ix), int(it._iy))] = "$"

    for obj in frame.objectData:
        pos = (int(obj.x), int(obj.y))
        if obj.type in DOOR_OBJECT_IDS:
            grid[pos] = "/" if obj.doorState != 0 else "+"
        elif obj.type in SHRINE_OBJECT_IDS:
            grid[pos] = "S"
        else:
            grid[pos] = "O"

    for trg in frame.triggerData:
        pos = (int(trg.x), int(trg.y))
        if trg.type == TriggerType.WM_DIABNEXTLVL:
            grid[pos] = ">"
        elif trg.type == TriggerType.WM_DIABPREVLVL:
            grid[pos] = "<"
        else:
            grid[pos] = "*"

    mon_lines: list[str] = []
    for m in frame.monsterData:
        pos = (int(m.x), int(m.y))
        nm_lower = m.name.lower()
        dead = m.mode == MonsterMode.DEATH
        if DIABLO_BOSS_NAME in nm_lower:
            grid[pos] = "d" if dead else "D"
        elif BLACK_DEATH_SUBSTR in nm_lower:
            grid[pos] = "b" if dead else "B"
        else:
            grid[pos] = "x" if dead else "M"
        state_str = "DEAD" if dead else f"mode={m.mode}"
        mon_lines.append(f"#{m.index} {m.name} ({m.x},{m.y}) [{state_str}]")

    grid[(px, py)] = "@"

    lines: list[str] = []
    if player is not None:
        hp = raw_to_display_hp(player._pHitPoints)
        mhp = raw_to_display_hp(player._pMaxHP)
        mp = raw_to_display_hp(player._pMana)
        mmp = raw_to_display_hp(player._pMaxMana)
        pots = sum(
            1
            for iid in player.SpdList
            if iid >= 0 and iid in items_by_id and items_by_id[iid]._iMiscId in POTION_MISC_IDS
        )
        loc = "Town" if lvl == 0 else f"L{lvl}"
        lines.append(
            f"--- Tick {rec.tick} | {DIFFICULTY_NAMES.get(diff, diff)} {loc} (DAIT L{depth}) | "
            f"clvl {player._pLevel} ({player._pExperience:,} XP) | HP {hp}/{mhp} Mana {mp}/{mmp} | "
            f"Pots={pots} Gold={player._pGold} STR={player._pBaseStr} DEX={player._pBaseDex} VIT={player._pBaseVit} ---"
        )
    else:
        lines.append(f"--- Tick {rec.tick} | DAIT L{depth} ---")

    for y in range(min_y, max_y + 1):
        lines.append("".join(grid.get((x, y), " ") for x in range(min_x, max_x + 1)))

    if rec.commands:
        cmds_txt = ", ".join(describe_command(c, frame) for c in rec.commands)
        lines.append(f"Commands: {cmds_txt}")
    if rec.blocked_commands:
        lines.append(f"Blocked: {rec.blocked_commands}")
    if mon_lines:
        lines.append("Monsters: " + "; ".join(mon_lines[:8]))
    return "\n".join(lines)


def format_replay_ascii(
    replay_path: str | Path,
    *,
    tick: int | None = None,
    from_tick: int | None = None,
    to_tick: int | None = None,
    floor: int | None = None,
) -> str:
    """Render key moments + ASCII tactical map slices for fast terminal replay validation."""
    report = verify_replay(replay_path)
    _, ticks, _ = read_replay(replay_path)

    # Accumulate floor tile memory across ticks so walls/corridors remain visible
    tile_mem_by_floor: dict[tuple[int, int], dict[tuple[int, int], bool]] = {}
    snap_memories: dict[int, dict[tuple[int, int], bool]] = {}
    for rec in ticks:
        fk = (int(rec.frame.gnDifficulty), int(rec.frame.currlevel))
        mem = tile_mem_by_floor.setdefault(fk, {})
        for dp in rec.frame.dPiece:
            mem[(int(dp.x), int(dp.y))] = bool(dp.solid)
        snap_memories[rec.tick] = dict(mem)

    selected: list[ReplayTickRecord] = []
    if tick is not None:
        selected = [r for r in ticks if r.tick == tick]
    elif from_tick is not None or to_tick is not None:
        lo = from_tick if from_tick is not None else 0
        hi = to_tick if to_tick is not None else (ticks[-1].tick if ticks else 0)
        in_range = [r for r in ticks if lo <= r.tick <= hi]
        if len(in_range) > 20:
            step = max(1, len(in_range) // 20)
            selected = in_range[::step]
            if in_range[-1] not in selected:
                selected.append(in_range[-1])
        else:
            selected = in_range
    elif floor is not None:
        on_floor = [
            r
            for r in ticks
            if (0 if r.frame.setlevel else canonical_depth(int(r.frame.gnDifficulty), int(r.frame.currlevel))) == floor
        ]
        if on_floor:
            diablo_ticks = [
                r
                for r in on_floor
                if any(DIABLO_BOSS_NAME in m.name.lower() for m in r.frame.monsterData)
            ]
            picks = [on_floor[0]]
            if diablo_ticks:
                picks.append(diablo_ticks[0])
                picks.append(diablo_ticks[-1])
            picks.append(on_floor[-1])
            seen_t: set[int] = set()
            for r in picks:
                if r.tick not in seen_t:
                    seen_t.add(r.tick)
                    selected.append(r)
    else:
        km_ticks = sorted({km.tick for km in report.key_moments})
        by_t = {r.tick: r for r in ticks}
        selected = [by_t[t] for t in km_ticks[:8] if t in by_t]

    sim_banner = " [SIMULATOR — UNOFFICIAL]" if report.is_simulator else " [Official DevilutionX]"
    out: list[str] = [
        f"=== DAIT Replay Inspection: {report.run_id}{sim_banner} ===",
        f"Agent: {report.agent_id} ({report.hero_class}) | Engine: {report.engine_name} | "
        f"Verified: {report.verified} | SHA256: {report.replay_sha256[:16]}...",
        f"Outcome: status={report.replayed_status} depth={report.replayed_depth}/48 "
        f"crowns={report.difficulties_beaten} clvl={report.replayed_level} xp={report.replayed_xp:,} "
        f"ticks={report.total_ticks} cause={report.proximate_cause}",
    ]
    if report.anomalies:
        out.append("Audit Anomalies:")
        for a in report.anomalies:
            out.append(f"  - {a}")
    if report.errors:
        out.append("Verification Errors:")
        for e in report.errors:
            out.append(f"  - {e}")

    out.append("Key Moments:")
    for km in report.key_moments:
        out.append(f"  [t={km.tick:>4} L{km.depth:>2}] {km.kind}: {km.summary}")

    if selected:
        out.append("")
        for rec in selected:
            out.append(_render_tick_ascii(rec, snap_memories.get(rec.tick)))
            out.append("")

    return "\n".join(out).rstrip() + "\n"
