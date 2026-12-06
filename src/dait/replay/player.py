"""Self-contained interactive HTML5 Match Replay Player & Audit Validator."""

from __future__ import annotations

import html
import json
from pathlib import Path
from typing import Any

from dait.constants import (
    DIABLO_BOSS_NAME,
    DIFFICULTY_MIN_LEVEL,
    DIFFICULTY_MIN_XP,
    DIFFICULTY_NAMES,
    EXP_LEVEL_THRESHOLDS,
    POTION_MISC_IDS,
    EquipSlot,
    MonsterMode,
    TriggerType,
    canonical_depth,
    raw_to_display_hp,
)
from dait.replay.models import ReplayVerificationReport
from dait.replay.recorder import describe_command, read_replay
from dait.replay.verifier import verify_replay

_EQUIP_SLOT_SHORT = {
    int(EquipSlot.HEAD): "Head",
    int(EquipSlot.AMULET): "Amulet",
    int(EquipSlot.BODY): "Armor",
    int(EquipSlot.LEFTHAND): "Main",
    int(EquipSlot.RIGHTHAND): "Off",
    int(EquipSlot.LEFTRING): "RingL",
    int(EquipSlot.RIGHTRING): "RingR",
}

_FRAME_KEYS = (
    "t",
    "d",
    "l",
    "depth",
    "px",
    "py",
    "pm",
    "hp",
    "mhp",
    "mp",
    "mmp",
    "lvl",
    "xp",
    "gold",
    "str",
    "mag",
    "dex",
    "vit",
    "ac",
    "pots",
    "mon",
    "obj",
    "trg",
    "gnd",
    "eq",
    "cmds",
    "blk",
    "ev",
)


def _rle_encode(raw: str) -> str:
    """Compact run-length encoding for floor grid chars ('.', '_', '#')."""
    if not raw:
        return ""
    out: list[str] = []
    i = 0
    n = len(raw)
    while i < n:
        ch = raw[i]
        j = i + 1
        while j < n and raw[j] == ch:
            j += 1
        cnt = j - i
        out.append(f"{cnt}{ch}" if cnt > 2 else ch * cnt)
        i = j
    return "".join(out)


def _select_indices(
    ticks: list,
    key_ticks: set[int],
    stride: int,
    max_frames: int,
) -> list[int]:
    n = len(ticks)
    if n == 0:
        return []
    keep: set[int] = {0, n - 1}
    prev_hp: int | None = None
    prev_mhp: int | None = None
    prev_lvl: int | None = None
    prev_fk: tuple[int, int] | None = None

    for i, rec in enumerate(ticks):
        f = rec.frame
        fk = (int(f.gnDifficulty), int(f.currlevel))
        is_key = (
            rec.tick in key_ticks
            or fk != prev_fk
            or bool(rec.blocked_commands)
            or bool(rec.violations)
            or any(DIABLO_BOSS_NAME in m.name.lower() for m in f.monsterData)
        )
        prev_fk = fk
        p = next((pl for pl in f.playerData if pl.pnum == f.player), None)
        if p is not None:
            hp = raw_to_display_hp(p._pHitPoints)
            mhp = raw_to_display_hp(p._pMaxHP)
            lvl = int(p._pLevel)
            if (
                (prev_lvl is not None and lvl != prev_lvl)
                or (prev_mhp is not None and mhp != prev_mhp)
                or (prev_hp is not None and hp <= 0)
            ):
                is_key = True
            prev_hp, prev_mhp, prev_lvl = hp, mhp, lvl

        if is_key or (stride <= 1) or (i % stride == 0):
            keep.add(i)

    ordered = sorted(keep)
    if max_frames > 0 and len(ordered) > max_frames:
        step = len(ordered) / float(max_frames)
        downsampled: set[int] = set()
        idx_f = 0.0
        while int(idx_f) < len(ordered):
            downsampled.add(ordered[int(idx_f)])
            idx_f += step
        # Always preserve key ticks even after max_frames downsampling
        for i, rec in enumerate(ticks):
            if rec.tick in key_ticks or i in (0, n - 1):
                downsampled.add(i)
        ordered = sorted(downsampled)
    return ordered


def build_replay_payload(
    replay_path: str | Path,
    *,
    ledger_path: str | Path | None = None,
    stride: int = 1,
    max_frames: int = 3000,
) -> tuple[ReplayVerificationReport, dict[str, Any]]:
    """Build verified metadata + compact floor/frame JSON payload for HTML replay rendering."""
    report = verify_replay(replay_path, ledger_path=ledger_path)
    header, ticks, _ = read_replay(replay_path)

    # Accumulate floor tile maps across ALL ticks so geometry is complete even when strided
    floor_tiles: dict[str, dict[tuple[int, int], int]] = {}
    for rec in ticks:
        f = rec.frame
        fk = f"{int(f.gnDifficulty)}:{int(f.currlevel)}"
        tmap = floor_tiles.setdefault(fk, {})
        for dp in f.dPiece:
            pos = (int(dp.x), int(dp.y))
            solid_val = 1 if dp.solid else 0
            if pos not in tmap:
                tmap[pos] = solid_val

    floors_out: dict[str, dict[str, Any]] = {}
    for fk, tmap in floor_tiles.items():
        if tmap:
            xs = [pos[0] for pos in tmap]
            ys = [pos[1] for pos in tmap]
            min_x, max_x = min(xs), max(xs)
            min_y, max_y = min(ys), max(ys)
            w = max_x - min_x + 1
            h = max_y - min_y + 1
            buf = ["."] * (w * h)
            for (tx, ty), solid_val in tmap.items():
                buf[(ty - min_y) * w + (tx - min_x)] = "#" if solid_val else "_"
            floors_out[fk] = {
                "minX": min_x,
                "maxX": max_x,
                "minY": min_y,
                "maxY": max_y,
                "w": w,
                "h": h,
                "rle": _rle_encode("".join(buf)),
            }
        else:
            floors_out[fk] = {
                "minX": 0,
                "maxX": 48,
                "minY": 0,
                "maxY": 48,
                "w": 0,
                "h": 0,
                "rle": "",
            }

    key_ticks = {km.tick for km in report.key_moments}
    selected = _select_indices(ticks, key_ticks, max(1, stride), max_frames)

    frames_out: list[list[Any]] = []
    for idx in selected:
        rec = ticks[idx]
        f = rec.frame
        diff = int(f.gnDifficulty)
        lvl = int(f.currlevel)
        depth = 0 if f.setlevel else canonical_depth(diff, lvl)
        p = next((pl for pl in f.playerData if pl.pnum == f.player), None)
        items_by_id = {it.ID: it for it in f.itemData}

        if p is not None:
            px, py, pm = int(p._px), int(p._py), int(p._pmode)
            hp = raw_to_display_hp(p._pHitPoints)
            mhp = raw_to_display_hp(p._pMaxHP)
            mp = raw_to_display_hp(p._pMana)
            mmp = raw_to_display_hp(p._pMaxMana)
            plvl = int(p._pLevel)
            pxp = int(p._pExperience)
            gold = int(p._pGold)
            b_str = int(p._pBaseStr)
            b_mag = int(p._pBaseMag)
            b_dex = int(p._pBaseDex)
            b_vit = int(p._pBaseVit)
            pac = int(p._pArmorClass)
            pots = sum(
                1
                for iid in p.SpdList
                if iid >= 0 and iid in items_by_id and items_by_id[iid]._iMiscId in POTION_MISC_IDS
            )
            eq = []
            for slot, iid in enumerate(p.InvBody):
                if iid >= 0 and iid in items_by_id:
                    it = items_by_id[iid]
                    eq.append(
                        [
                            _EQUIP_SLOT_SHORT.get(slot, f"S{slot}"),
                            it._iIName or it._iName,
                            int(it._iDurability),
                            int(it._iMaxDur),
                        ]
                    )
        else:
            px, py, pm = 25, 25, 0
            hp = mhp = mp = mmp = 0
            plvl, pxp, gold = 1, 0, 0
            b_str = b_mag = b_dex = b_vit = pac = pots = 0
            eq = []

        mon_list = [
            [int(m.x), int(m.y), m.name, int(m.mode), 1 if m.unique else 0]
            for m in f.monsterData
        ]
        obj_list = [
            [int(o.x), int(o.y), int(o.type), int(o.doorState), int(o.shrineType)]
            for o in f.objectData
        ]
        trg_list = [
            [int(t.x), int(t.y), int(t.type), int(t.lvl)]
            for t in f.triggerData
        ]
        gnd_list = []
        for iid in f.groundItemID:
            it = items_by_id.get(iid)
            if it is not None:
                gnd_list.append([int(it._ix), int(it._iy), it._iIName or it._iName, int(it._iMagical)])

        cmds_str = [describe_command(c, f) for c in rec.commands]
        blocked_str = [
            f"BLOCKED Rule #{b.get('rule_id', '?')}: {b.get('detail') or b.get('command_type', '')}"
            for b in rec.blocked_commands
        ]
        ev_str = [
            f"[{v.get('severity', 'INFO')} R#{v.get('rule_id', '?')}] {v.get('detail', '')}"
            for v in rec.violations
        ]

        frames_out.append(
            [
                rec.tick,
                diff,
                lvl,
                depth,
                px,
                py,
                pm,
                hp,
                mhp,
                mp,
                mmp,
                plvl,
                pxp,
                gold,
                b_str,
                b_mag,
                b_dex,
                b_vit,
                pac,
                pots,
                mon_list,
                obj_list,
                trg_list,
                gnd_list,
                eq,
                cmds_str,
                blocked_str,
                ev_str,
            ]
        )

    payload = {
        "meta": {
            "run_id": report.run_id,
            "agent_id": report.agent_id,
            "hero_class": report.hero_class,
            "engine_name": report.engine_name,
            "is_simulator": report.is_simulator,
            "mode": report.mode,
            "started_at": header.started_at,
            "replay_sha256": report.replay_sha256,
            "verified": report.verified,
            "ledger_checked": report.ledger_checked,
            "ledger_match": report.ledger_match,
            "replayed_status": report.replayed_status,
            "replayed_depth": report.replayed_depth,
            "replayed_level": report.replayed_level,
            "replayed_xp": report.replayed_xp,
            "difficulties_beaten": report.difficulties_beaten,
            "proximate_cause": report.proximate_cause,
            "difficulty_gate_flags": report.difficulty_gate_flags,
            "anomalies": report.anomalies,
            "errors": report.errors,
            "total_ticks": report.total_ticks,
            "rendered_frames": len(frames_out),
            "nightmare_min_lvl": DIFFICULTY_MIN_LEVEL[1],
            "nightmare_min_xp": DIFFICULTY_MIN_XP[1],
            "hell_min_lvl": DIFFICULTY_MIN_LEVEL[2],
            "hell_min_xp": DIFFICULTY_MIN_XP[2],
            "exp_thresholds": list(EXP_LEVEL_THRESHOLDS[:50]),
            "difficulty_names": {str(k): v for k, v in DIFFICULTY_NAMES.items()},
            "death_monster_mode": int(MonsterMode.DEATH),
            "next_trigger_type": int(TriggerType.WM_DIABNEXTLVL),
            "prev_trigger_type": int(TriggerType.WM_DIABPREVLVL),
            "key_moments": [km.model_dump() for km in report.key_moments],
        },
        "floors": floors_out,
        "frameKeys": list(_FRAME_KEYS),
        "frames": frames_out,
    }
    return report, payload


def render_replay_html(
    replay_path: str | Path,
    *,
    ledger_path: str | Path | None = None,
    stride: int = 1,
    max_frames: int = 3000,
) -> str:
    """Render a self-contained interactive HTML5 Match Replay Player & Audit Validator."""
    report, payload = build_replay_payload(
        replay_path,
        ledger_path=ledger_path,
        stride=stride,
        max_frames=max_frames,
    )
    safe_json = json.dumps(payload, separators=(",", ":")).replace("</", "<\\/")
    title_text = html.escape(f"DAIT Match Replay · {report.run_id} ({report.hero_class})")

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{title_text}</title>
  <script src="https://www.gstatic.com/antigravity/web/dev/tailwindcss.min.js"></script>
</head>
<body class="bg-[var(--background,#0b0f17)] text-[var(--foreground,#e6edf5)] antialiased m-0 p-3 sm:p-5">
  <div class="max-w-7xl mx-auto space-y-4">
    <!-- Top Audit & Match Header -->
    <header class="bg-[var(--card,#121826)] border border-[var(--border,#252e40)] rounded-xl p-4 flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
      <div class="min-w-0 space-y-1">
        <div class="text-xs uppercase tracking-wider text-[var(--muted-foreground,#93a1b5)] font-semibold">
          DAIT Match Replay &amp; Cryptographic Validator
        </div>
        <h1 class="text-lg sm:text-xl font-bold truncate" id="hdr-title">Replay — {html.escape(report.run_id)}</h1>
        <div class="flex flex-wrap items-center gap-2 text-xs text-[var(--muted-foreground,#93a1b5)]" id="hdr-sub"></div>
      </div>
      <div class="flex flex-wrap items-center gap-2 shrink-0" id="hdr-badges"></div>
    </header>

    <!-- Audit Anomalies & Gate Banner -->
    <section id="anomaly-banner" class="hidden bg-[var(--card,#121826)] border rounded-xl p-4 space-y-2"></section>

    <!-- Main Player Grid -->
    <div class="grid grid-cols-1 lg:grid-cols-12 gap-4">
      <!-- Left: Canvas Map + Transport + Key Moments -->
      <div class="lg:col-span-8 space-y-4 min-w-0">
        <div class="bg-[var(--card,#121826)] border border-[var(--border,#252e40)] rounded-xl p-3 sm:p-4 space-y-3">
          <!-- Map Controls -->
          <div class="flex flex-wrap items-center justify-between gap-2 text-xs pb-2 border-b border-[var(--border,#252e40)]">
            <div class="flex flex-wrap items-center gap-3">
              <span class="font-semibold text-[var(--foreground,#e6edf5)]" id="map-loc-label">Floor</span>
              <label class="inline-flex items-center gap-1.5 cursor-pointer text-[var(--muted-foreground,#93a1b5)]">
                <input id="chk-fow" type="checkbox" checked class="accent-[var(--primary,#3b82f6)]" />
                Fog of War
              </label>
              <label class="inline-flex items-center gap-1.5 cursor-pointer text-[var(--muted-foreground,#93a1b5)]">
                <input id="chk-trail" type="checkbox" checked class="accent-[var(--primary,#3b82f6)]" />
                Path Trail
              </label>
            </div>
            <div class="flex flex-wrap items-center gap-2 text-xs text-[var(--muted-foreground,#93a1b5)]" id="hover-readout">
              <span>@ Hero</span><span>·</span>
              <span style="color:#ef4444">D Diablo</span><span>·</span>
              <span style="color:#a855f7">B Black Death</span><span>·</span>
              <span>&gt; Stairs</span>
            </div>
          </div>

          <!-- Canvas Container -->
          <div class="relative w-full overflow-x-auto flex justify-center rounded-lg border border-[var(--border,#252e40)] bg-[var(--content,#080b12)]">
            <canvas id="map-canvas" width="760" height="520" class="max-w-full h-auto block"></canvas>
            <div id="map-tooltip" class="hidden pointer-events-none absolute px-2 py-1 rounded text-xs font-mono bg-[var(--card,#121826)] border border-[var(--border,#252e40)] shadow-lg"></div>
          </div>

          <!-- Transport Controls -->
          <div class="space-y-2 pt-1">
            <div class="flex flex-wrap items-center justify-between gap-2">
              <div class="flex flex-wrap items-center gap-1.5">
                <button id="btn-prev-km" type="button" title="Previous Key Moment ([)" class="px-2.5 py-1.5 rounded-lg text-xs font-semibold border border-[var(--border,#252e40)] hover:opacity-85">⏮ Event</button>
                <button id="btn-step-back" type="button" title="Previous Tick (Left Arrow)" class="px-2.5 py-1.5 rounded-lg text-xs font-semibold border border-[var(--border,#252e40)] hover:opacity-85">◀ -1</button>
                <button id="btn-play" type="button" title="Play / Pause (Space)" class="px-3.5 py-1.5 rounded-lg text-xs font-bold bg-[var(--primary,#3b82f6)] text-[var(--primary-foreground,#ffffff)] hover:opacity-90">▶ Play</button>
                <button id="btn-step-fwd" type="button" title="Next Tick (Right Arrow)" class="px-2.5 py-1.5 rounded-lg text-xs font-semibold border border-[var(--border,#252e40)] hover:opacity-85">+1 ▶</button>
                <button id="btn-next-km" type="button" title="Next Key Moment (])" class="px-2.5 py-1.5 rounded-lg text-xs font-semibold border border-[var(--border,#252e40)] hover:opacity-85">Event ⏭</button>
              </div>
              <div class="flex items-center gap-2 text-xs">
                <label class="text-[var(--muted-foreground,#93a1b5)] flex items-center gap-1">
                  Speed
                  <select id="sel-speed" class="bg-[var(--content,#0d1320)] text-[var(--foreground,#e6edf5)] border border-[var(--border,#252e40)] rounded px-2 py-1 text-xs">
                    <option value="0.5">0.5x</option>
                    <option value="1">1x (20 TPS)</option>
                    <option value="2">2x</option>
                    <option value="5" selected>5x</option>
                    <option value="10">10x</option>
                    <option value="20">20x</option>
                  </select>
                </label>
                <span id="tick-counter" class="font-mono tabular-nums font-semibold">Tick 0 / 0</span>
              </div>
            </div>
            <input id="scrubber" type="range" min="0" max="0" value="0" class="w-full accent-[var(--primary,#3b82f6)] cursor-pointer" />
            <div class="text-xs text-[var(--muted-foreground,#93a1b5)] flex flex-wrap justify-between gap-2">
              <span>Hotkeys: <code>Space</code> Play/Pause · <code>←/→</code> Step Tick · <code>[/]</code> Key Moments</span>
              <span id="current-cmd-pill" class="font-mono text-[var(--foreground,#e6edf5)]"></span>
            </div>
          </div>
        </div>

        <!-- Key Moments Quick-Jump Bar -->
        <div class="bg-[var(--card,#121826)] border border-[var(--border,#252e40)] rounded-xl p-3 sm:p-4 space-y-2">
          <div class="flex items-center justify-between gap-2">
            <h2 class="text-xs font-bold uppercase tracking-wider text-[var(--muted-foreground,#93a1b5)]">Key Moments Timeline</h2>
            <span class="text-xs text-[var(--muted-foreground,#93a1b5)]" id="km-count"></span>
          </div>
          <div id="km-strip" class="flex flex-wrap gap-1.5 max-h-40 overflow-y-auto"></div>
        </div>
      </div>

      <!-- Right: Live Hero Inspector & Event Log -->
      <div class="lg:col-span-4 space-y-4 min-w-0">
        <!-- Hero Vitals & Difficulty Gates -->
        <div class="bg-[var(--card,#121826)] border border-[var(--border,#252e40)] rounded-xl p-4 space-y-3">
          <div class="flex items-center justify-between">
            <h2 class="text-xs font-bold uppercase tracking-wider text-[var(--muted-foreground,#93a1b5)]">Hero Status</h2>
            <span id="hero-lvl-badge" class="font-mono text-xs font-bold px-2 py-0.5 rounded border border-[var(--border,#252e40)]">clvl 1</span>
          </div>

          <div class="space-y-2 text-xs">
            <div>
              <div class="flex justify-between font-mono mb-0.5">
                <span>HP</span><span id="hp-text">0 / 0</span>
              </div>
              <div class="w-full h-2.5 rounded bg-[var(--content,#0b0f17)] overflow-hidden border border-[var(--border,#252e40)]">
                <div id="hp-bar" class="h-full transition-all duration-75" style="width:100%;background:#ef4444"></div>
              </div>
            </div>
            <div>
              <div class="flex justify-between font-mono mb-0.5">
                <span>Mana</span><span id="mp-text">0 / 0</span>
              </div>
              <div class="w-full h-2.5 rounded bg-[var(--content,#0b0f17)] overflow-hidden border border-[var(--border,#252e40)]">
                <div id="mp-bar" class="h-full transition-all duration-75" style="width:100%;background:#3b82f6"></div>
              </div>
            </div>
          </div>

          <!-- XP & Multiplayer Gate Readiness -->
          <div class="pt-2 border-t border-[var(--border,#252e40)] space-y-2 text-xs">
            <div class="flex justify-between font-mono">
              <span class="text-[var(--muted-foreground,#93a1b5)]">Experience</span>
              <span id="xp-text" class="font-semibold">0 XP</span>
            </div>
            <div>
              <div class="flex justify-between text-xs text-[var(--muted-foreground,#93a1b5)] mb-0.5">
                <span>Nightmare Gate (clvl 20 / 1,025,154)</span>
                <span id="nm-pct" class="font-mono">0%</span>
              </div>
              <div class="w-full h-1.5 rounded bg-[var(--content,#0b0f17)] overflow-hidden">
                <div id="nm-bar" class="h-full" style="width:0%;background:#f59e0b"></div>
              </div>
            </div>
            <div>
              <div class="flex justify-between text-xs text-[var(--muted-foreground,#93a1b5)] mb-0.5">
                <span>Hell Gate (clvl 30 / 15,571,031)</span>
                <span id="hell-pct" class="font-mono">0%</span>
              </div>
              <div class="w-full h-1.5 rounded bg-[var(--content,#0b0f17)] overflow-hidden">
                <div id="hell-bar" class="h-full" style="width:0%;background:#ef4444"></div>
              </div>
            </div>
          </div>

          <!-- Stats & Resources Grid -->
          <div class="pt-2 border-t border-[var(--border,#252e40)] grid grid-cols-3 gap-2 text-xs font-mono" id="stats-grid"></div>
        </div>

        <!-- Equipped Gear & Nearby Entities -->
        <div class="bg-[var(--card,#121826)] border border-[var(--border,#252e40)] rounded-xl p-4 space-y-3">
          <h2 class="text-xs font-bold uppercase tracking-wider text-[var(--muted-foreground,#93a1b5)]">Equipped Gear Durability</h2>
          <div id="gear-list" class="space-y-1.5 text-xs"></div>
          <h2 class="text-xs font-bold uppercase tracking-wider text-[var(--muted-foreground,#93a1b5)] pt-2 border-t border-[var(--border,#252e40)]">Visible Monsters</h2>
          <div id="monster-list" class="space-y-1 text-xs font-mono"></div>
        </div>

        <!-- Synchronized Command & Event Log -->
        <div class="bg-[var(--card,#121826)] border border-[var(--border,#252e40)] rounded-xl p-4 space-y-2">
          <h2 class="text-xs font-bold uppercase tracking-wider text-[var(--muted-foreground,#93a1b5)]">Command &amp; Audit Feed</h2>
          <div id="cmd-log" class="space-y-1 text-xs font-mono max-h-56 overflow-y-auto"></div>
        </div>
      </div>
    </div>
  </div>

  <script id="replay-data" type="application/json">{safe_json}</script>
  <script>
    (() => {{
      const DATA = JSON.parse(document.getElementById("replay-data").textContent);
      const meta = DATA.meta;
      const floors = DATA.floors;
      function decodeRle(s) {{
        let out = "", num = "";
        for (let i = 0; i < s.length; i++) {{
          const c = s[i];
          if (c >= "0" && c <= "9") num += c;
          else {{
            const n = num ? parseInt(num, 10) : 1;
            out += c.repeat(n);
            num = "";
          }}
        }}
        return out;
      }}
      Object.keys(floors).forEach((fk) => {{
        const fl = floors[fk];
        if (typeof fl.rle === "string" && !fl.grid) {{
          fl.grid = decodeRle(fl.rle);
        }}
      }});
      const fKeys = DATA.frameKeys || null;
      const frames = fKeys ? DATA.frames.map((arr) => {{
        const o = {{}};
        for (let i = 0; i < fKeys.length; i++) o[fKeys[i]] = arr[i];
        o.fk = o.d + ":" + o.l;
        return o;
      }}) : DATA.frames;

      let curIdx = 0;
      let playing = false;
      let timerId = null;
      let hoverTile = null;

      const tickToFrameIdx = new Map();
      frames.forEach((fr, idx) => tickToFrameIdx.set(fr.t, idx));
      function findNearestFrameIdx(targetTick) {{
        if (tickToFrameIdx.has(targetTick)) return tickToFrameIdx.get(targetTick);
        let best = 0;
        let bestDiff = Infinity;
        for (let i = 0; i < frames.length; i++) {{
          const d = Math.abs(frames[i].t - targetTick);
          if (d < bestDiff) {{ bestDiff = d; best = i; }}
        }}
        return best;
      }}

      // Populate header
      document.getElementById("hdr-title").textContent =
        "Match Replay — " + meta.agent_id + " (" + meta.hero_class + ")";

      const subEl = document.getElementById("hdr-sub");
      [
        "Run: " + meta.run_id,
        "Depth: L" + meta.replayed_depth + "/48",
        "Crowns: " + meta.difficulties_beaten,
        "clvl " + meta.replayed_level + " (" + meta.replayed_xp.toLocaleString() + " XP)",
        "Engine: " + meta.engine_name,
        "SHA256: " + (meta.replay_sha256 ? meta.replay_sha256.slice(0, 12) : "—"),
      ].forEach((txt) => {{
        const span = document.createElement("span");
        span.textContent = txt;
        span.className = "px-1.5 py-0.5 rounded bg-[var(--content,#0b0f17)] border border-[var(--border,#252e40)] font-mono";
        subEl.appendChild(span);
      }});

      const badgesEl = document.getElementById("hdr-badges");
      function addBadge(text, colorHex, bgHex) {{
        const b = document.createElement("span");
        b.textContent = text;
        b.className = "px-2.5 py-1 rounded-full text-xs font-bold border";
        b.style.color = colorHex;
        b.style.borderColor = colorHex;
        b.style.background = bgHex;
        badgesEl.appendChild(b);
      }}
      if (meta.is_simulator) {{
        addBadge("[SIMULATOR — UNOFFICIAL]", "#f59e0b", "rgba(245,158,11,0.14)");
      }} else {{
        addBadge("Official DevilutionX", "#10b981", "rgba(16,185,129,0.14)");
      }}
      if (meta.verified) {{
        addBadge(meta.ledger_checked ? "CRYPTO VERIFIED + LEDGER" : "REPLAY VERIFIED", "#10b981", "rgba(16,185,129,0.14)");
      }} else {{
        addBadge("TAMPER / VERIFY FAILED", "#ef4444", "rgba(239,68,68,0.16)");
      }}
      addBadge(meta.replayed_status, meta.replayed_status === "VICTORY" ? "#10b981" : (meta.replayed_status === "DISQUALIFIED" ? "#ef4444" : "#f59e0b"), "rgba(59,130,246,0.10)");

      // Anomalies & errors banner
      const anomEl = document.getElementById("anomaly-banner");
      if (meta.errors.length > 0 || meta.anomalies.length > 0) {{
        anomEl.classList.remove("hidden");
        anomEl.style.borderColor = meta.errors.length > 0 ? "#ef4444" : "#f59e0b";
        const heading = document.createElement("div");
        heading.className = "flex items-center justify-between text-xs font-bold uppercase tracking-wider";
        heading.style.color = meta.errors.length > 0 ? "#ef4444" : "#f59e0b";
        heading.textContent = meta.errors.length > 0 ? "Verification Errors & Audit Flags" : "Audit Flags & Anomalies Requiring Review";
        anomEl.appendChild(heading);
        const ul = document.createElement("ul");
        ul.className = "space-y-1 text-xs";
        meta.errors.concat(meta.anomalies).forEach((msg) => {{
          const li = document.createElement("li");
          li.className = "font-mono";
          li.textContent = "• " + msg;
          ul.appendChild(li);
        }});
        anomEl.appendChild(ul);
      }}

      // Key Moments strip
      const kmStrip = document.getElementById("km-strip");
      document.getElementById("km-count").textContent = meta.key_moments.length + " events";
      const kmIndices = [];
      meta.key_moments.forEach((km) => {{
        const fi = findNearestFrameIdx(km.tick);
        kmIndices.push(fi);
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "px-2 py-1 rounded text-xs font-mono border border-[var(--border,#252e40)] hover:opacity-85 text-left";
        if (km.kind === "DIABLO_SLAIN" || km.kind === "ANOMALY" || km.kind === "RULE_VIOLATION") {{
          btn.style.borderColor = "#ef4444";
          btn.style.color = "#ef4444";
        }} else if (km.kind === "DIFFICULTY_GATE_ISSUE" || km.kind === "BLACK_DEATH_DRAIN") {{
          btn.style.borderColor = "#f59e0b";
          btn.style.color = "#f59e0b";
        }}
        btn.textContent = "t=" + km.tick + " L" + km.depth + " " + km.kind;
        btn.title = km.summary;
        btn.addEventListener("click", () => {{
          pause();
          setFrame(fi);
        }});
        kmStrip.appendChild(btn);
      }});

      const scrubber = document.getElementById("scrubber");
      scrubber.max = Math.max(0, frames.length - 1);
      scrubber.addEventListener("input", () => {{
        pause();
        setFrame(parseInt(scrubber.value, 10) || 0);
      }});

      const canvas = document.getElementById("map-canvas");
      const ctx = canvas.getContext("2d");
      const chkFow = document.getElementById("chk-fow");
      const chkTrail = document.getElementById("chk-trail");
      chkFow.addEventListener("change", drawCanvas);
      chkTrail.addEventListener("change", drawCanvas);

      function themePalette() {{
        const cs = getComputedStyle(document.documentElement);
        const isLight = document.documentElement.classList.contains("light");
        return {{
          bg: (cs.getPropertyValue("--content") || "").trim() || (isLight ? "#f8fafc" : "#070a11"),
          floor: isLight ? "#e2e8f0" : "#172033",
          floorFog: isLight ? "#f1f5f9" : "#0f1522",
          wall: isLight ? "#475569" : "#334155",
          wallFog: isLight ? "#94a3b8" : "#1e293b",
          gridLine: isLight ? "rgba(15,23,42,0.06)" : "rgba(255,255,255,0.04)",
          fg: (cs.getPropertyValue("--foreground") || "").trim() || (isLight ? "#0f172a" : "#e6edf5"),
          muted: (cs.getPropertyValue("--muted-foreground") || "").trim() || "#93a1b5",
          accent: "#38bdf8",
        }};
      }}

      let lastRenderTransform = {{ scale: 12, offX: 0, offY: 0, minX: 0, minY: 0 }};

      function drawCanvas() {{
        if (!frames.length) return;
        const fr = frames[curIdx];
        const floor = floors[fr.fk] || {{ minX: 0, maxX: 48, minY: 0, maxY: 48, w: 0, h: 0, grid: "" }};
        const pal = themePalette();

        const w = canvas.width;
        const h = canvas.height;
        ctx.fillStyle = pal.bg;
        ctx.fillRect(0, 0, w, h);

        const pad = 2;
        const minX = floor.minX - pad;
        const maxX = floor.maxX + pad;
        const minY = floor.minY - pad;
        const maxY = floor.maxY + pad;
        const spanX = Math.max(12, maxX - minX + 1);
        const spanY = Math.max(12, maxY - minY + 1);
        const scale = Math.max(8, Math.floor(Math.min((w - 24) / spanX, (h - 24) / spanY)));
        const offX = Math.floor((w - spanX * scale) / 2);
        const offY = Math.floor((h - spanY * scale) / 2);
        lastRenderTransform = {{ scale, offX, offY, minX, minY }};

        const useFow = chkFow.checked;
        const fw = floor.w || 0;
        const fh = floor.h || 0;
        const grid = floor.grid || "";
        let revealed = null;
        if (useFow && fw > 0 && fh > 0) {{
          revealed = new Uint8Array(fw * fh);
          for (let i = 0; i <= curIdx; i++) {{
            const st = frames[i];
            if (st.fk !== fr.fk) continue;
            const hx = st.px;
            const hy = st.py;
            for (let dy = -12; dy <= 12; dy++) {{
              const rem = 12 - Math.abs(dy);
              const gy = hy + dy - floor.minY;
              if (gy < 0 || gy >= fh) continue;
              const rowOff = gy * fw;
              for (let dx = -rem; dx <= rem; dx++) {{
                const gx = hx + dx - floor.minX;
                if (gx >= 0 && gx < fw) revealed[rowOff + gx] = 1;
              }}
            }}
          }}
        }}
        for (let gy = 0; gy < fh; gy++) {{
          const rowOff = gy * fw;
          const ty = floor.minY + gy;
          for (let gx = 0; gx < fw; gx++) {{
            const ch = grid[rowOff + gx];
            if (!ch || ch === ".") continue;
            if (revealed && !revealed[rowOff + gx]) continue;
            const tx = floor.minX + gx;
            const dist = Math.abs(tx - fr.px) + Math.abs(ty - fr.py);
            const inDiamond = dist <= 12;
            const sx = offX + (tx - minX) * scale;
            const sy = offY + (ty - minY) * scale;
            ctx.fillStyle = (ch === "#") ? (inDiamond ? pal.wall : pal.wallFog) : (inDiamond ? pal.floor : pal.floorFog);
            ctx.fillRect(sx, sy, scale, scale);
            ctx.strokeStyle = pal.gridLine;
            ctx.strokeRect(sx, sy, scale, scale);
          }}
        }}

        // Breadcrumb trail on same floor up to curIdx
        if (chkTrail.checked) {{
          ctx.beginPath();
          let started = false;
          for (let i = 0; i <= curIdx; i++) {{
            const step = frames[i];
            if (step.fk !== fr.fk) {{ started = false; continue; }}
            const cx = offX + (step.px - minX + 0.5) * scale;
            const cy = offY + (step.py - minY + 0.5) * scale;
            if (!started) {{ ctx.moveTo(cx, cy); started = true; }} else {{ ctx.lineTo(cx, cy); }}
          }}
          ctx.strokeStyle = "rgba(56,189,248,0.45)";
          ctx.lineWidth = 2;
          ctx.stroke();
        }}

        function tileCenter(tx, ty) {{
          return [offX + (tx - minX + 0.5) * scale, offY + (ty - minY + 0.5) * scale];
        }}

        // Triggers (stairs)
        (fr.trg || []).forEach(([tx, ty, ttype, lvl]) => {{
          const [cx, cy] = tileCenter(tx, ty);
          ctx.fillStyle = ttype === meta.next_trigger_type ? "#10b981" : (ttype === meta.prev_trigger_type ? "#94a3b8" : "#a78bfa");
          ctx.font = "bold " + Math.max(11, Math.floor(scale * 0.85)) + "px monospace";
          ctx.textAlign = "center";
          ctx.textBaseline = "middle";
          ctx.fillText(ttype === meta.next_trigger_type ? ">" : (ttype === meta.prev_trigger_type ? "<" : "*"), cx, cy);
        }});

        // Objects (doors / shrines)
        (fr.obj || []).forEach(([ox, oy, otype, door, shrine]) => {{
          const [cx, cy] = tileCenter(ox, oy);
          if (door >= 0) {{
            ctx.fillStyle = door === 1 ? "#94a3b8" : "#f59e0b";
            ctx.font = "bold " + Math.max(10, Math.floor(scale * 0.78)) + "px monospace";
            ctx.textAlign = "center";
            ctx.textBaseline = "middle";
            ctx.fillText(door === 1 ? "/" : "+", cx, cy);
          }} else if (shrine >= 0) {{
            ctx.fillStyle = "#38bdf8";
            ctx.font = "bold " + Math.max(11, Math.floor(scale * 0.8)) + "px monospace";
            ctx.textAlign = "center";
            ctx.textBaseline = "middle";
            ctx.fillText("S", cx, cy);
          }}
        }});

        // Ground items
        (fr.gnd || []).forEach(([gx, gy, gname, mag]) => {{
          const [cx, cy] = tileCenter(gx, gy);
          ctx.fillStyle = mag >= 2 ? "#f59e0b" : (mag === 1 ? "#60a5fa" : "#eab308");
          ctx.beginPath();
          ctx.arc(cx, cy, Math.max(2.5, scale * 0.22), 0, Math.PI * 2);
          ctx.fill();
        }});

        // Monsters
        (fr.mon || []).forEach(([mx, my, mname, mmode, uniq]) => {{
          const [cx, cy] = tileCenter(mx, my);
          const dead = mmode === meta.death_monster_mode;
          const lower = (mname || "").toLowerCase();
          const isDiablo = lower.includes("diablo");
          const isBD = lower.includes("black death");

          if (isDiablo && !dead) {{
            ctx.strokeStyle = "rgba(239,68,68,0.85)";
            ctx.lineWidth = 2;
            ctx.beginPath();
            ctx.arc(cx, cy, scale * 0.62, 0, Math.PI * 2);
            ctx.stroke();
          }} else if (isBD && !dead) {{
            ctx.strokeStyle = "rgba(168,85,247,0.8)";
            ctx.lineWidth = 1.5;
            ctx.beginPath();
            ctx.arc(cx, cy, scale * 0.52, 0, Math.PI * 2);
            ctx.stroke();
          }}

          ctx.fillStyle = dead ? pal.muted : (isDiablo ? "#ef4444" : (isBD ? "#c084fc" : "#fb7185"));
          ctx.font = "bold " + Math.max(11, Math.floor(scale * 0.85)) + "px monospace";
          ctx.textAlign = "center";
          ctx.textBaseline = "middle";
          const glyph = dead ? (isDiablo ? "d" : "x") : (isDiablo ? "D" : (isBD ? "B" : "M"));
          ctx.fillText(glyph, cx, cy);
        }});

        // Hero marker
        const [hx, hy] = tileCenter(fr.px, fr.py);
        ctx.fillStyle = fr.hp <= 0 ? "#ef4444" : "#38bdf8";
        ctx.beginPath();
        ctx.arc(hx, hy, Math.max(4, scale * 0.38), 0, Math.PI * 2);
        ctx.fill();
        ctx.strokeStyle = "#ffffff";
        ctx.lineWidth = 1.5;
        ctx.stroke();
        ctx.fillStyle = "#080b12";
        ctx.font = "bold " + Math.max(10, Math.floor(scale * 0.72)) + "px monospace";
        ctx.textAlign = "center";
        ctx.textBaseline = "middle";
        ctx.fillText("@", hx, hy);

        if (hoverTile) {{
          ctx.strokeStyle = "#facc15";
          ctx.lineWidth = 1.5;
          ctx.strokeRect(
            offX + (hoverTile.x - minX) * scale,
            offY + (hoverTile.y - minY) * scale,
            scale,
            scale
          );
        }}
      }}

      canvas.addEventListener("mousemove", (ev) => {{
        if (!frames.length) return;
        const rect = canvas.getBoundingClientRect();
        const cx = (ev.clientX - rect.left) * (canvas.width / rect.width);
        const cy = (ev.clientY - rect.top) * (canvas.height / rect.height);
        const tx = Math.floor((cx - lastRenderTransform.offX) / lastRenderTransform.scale) + lastRenderTransform.minX;
        const ty = Math.floor((cy - lastRenderTransform.offY) / lastRenderTransform.scale) + lastRenderTransform.minY;
        hoverTile = {{ x: tx, y: ty }};
        const fr = frames[curIdx];
        const infos = ["(" + tx + ", " + ty + ")"];
        if (fr.px === tx && fr.py === ty) infos.push("@ Hero (" + meta.hero_class + ")");
        (fr.mon || []).forEach(([mx, my, mname, mmode]) => {{
          if (mx === tx && my === ty) infos.push(mname + (mmode === meta.death_monster_mode ? " [DEAD]" : ""));
        }});
        (fr.gnd || []).forEach(([gx, gy, gname]) => {{
          if (gx === tx && gy === ty) infos.push("Loot: " + gname);
        }});
        (fr.trg || []).forEach(([rx, ry, rtype, rlvl]) => {{
          if (rx === tx && ry === ty) infos.push("Stairs -> L" + rlvl);
        }});
        const tip = document.getElementById("map-tooltip");
        tip.textContent = infos.join(" | ");
        tip.style.left = Math.min(rect.width - 140, Math.max(6, ev.clientX - rect.left + 10)) + "px";
        tip.style.top = Math.max(6, ev.clientY - rect.top - 28) + "px";
        tip.classList.remove("hidden");
        drawCanvas();
      }});
      canvas.addEventListener("mouseleave", () => {{
        hoverTile = null;
        document.getElementById("map-tooltip").classList.add("hidden");
        drawCanvas();
      }});

      function updateSidebar() {{
        if (!frames.length) return;
        const fr = frames[curIdx];
        const diffName = meta.difficulty_names[String(fr.d)] || ("Diff " + fr.d);
        const locStr = fr.l === 0 ? "Town" : ("Floor " + fr.l);
        document.getElementById("map-loc-label").textContent =
          diffName + " · " + locStr + " (DAIT L" + fr.depth + "/48)";
        document.getElementById("tick-counter").textContent =
          "Tick " + fr.t + " (" + (curIdx + 1) + "/" + frames.length + ")";
        scrubber.value = String(curIdx);

        const cmdPill = document.getElementById("current-cmd-pill");
        cmdPill.textContent = fr.cmds.length ? ("Cmd: " + fr.cmds.join(", ")) : "Cmd: —";

        document.getElementById("hero-lvl-badge").textContent = "clvl " + fr.lvl;
        document.getElementById("hp-text").textContent = fr.hp + " / " + fr.mhp;
        document.getElementById("hp-bar").style.width =
          Math.max(0, Math.min(100, (fr.hp / Math.max(1, fr.mhp)) * 100)).toFixed(1) + "%";
        document.getElementById("mp-text").textContent = fr.mp + " / " + fr.mmp;
        document.getElementById("mp-bar").style.width =
          Math.max(0, Math.min(100, (fr.mp / Math.max(1, fr.mmp)) * 100)).toFixed(1) + "%";

        document.getElementById("xp-text").textContent = fr.xp.toLocaleString() + " XP";
        const nmPct = Math.min(100, (fr.xp / Math.max(1, meta.nightmare_min_xp)) * 100);
        const hellPct = Math.min(100, (fr.xp / Math.max(1, meta.hell_min_xp)) * 100);
        document.getElementById("nm-pct").textContent = nmPct.toFixed(1) + "%";
        document.getElementById("nm-bar").style.width = nmPct.toFixed(1) + "%";
        document.getElementById("hell-pct").textContent = hellPct.toFixed(1) + "%";
        document.getElementById("hell-bar").style.width = hellPct.toFixed(1) + "%";

        const statsEl = document.getElementById("stats-grid");
        statsEl.innerHTML = "";
        [
          ["STR", fr.str],
          ["MAG", fr.mag],
          ["DEX", fr.dex],
          ["VIT", fr.vit],
          ["AC", fr.ac],
          ["Pots", fr.pots],
          ["Gold", fr.gold],
          ["Pos", fr.px + "," + fr.py],
          ["Diff", diffName],
        ].forEach(([k, v]) => {{
          const box = document.createElement("div");
          box.className = "px-2 py-1 rounded bg-[var(--content,#0b0f17)] border border-[var(--border,#252e40)]";
          box.textContent = k + ": " + v;
          statsEl.appendChild(box);
        }});

        const gearEl = document.getElementById("gear-list");
        gearEl.innerHTML = "";
        if (!fr.eq.length) {{
          const emp = document.createElement("div");
          emp.className = "text-[var(--muted-foreground,#93a1b5)]";
          emp.textContent = "No equipped gear";
          gearEl.appendChild(emp);
        }} else {{
          fr.eq.forEach(([slot, name, dur, mdur]) => {{
            const row = document.createElement("div");
            row.className = "flex justify-between font-mono gap-2";
            const nm = document.createElement("span");
            nm.className = "truncate";
            nm.textContent = "[" + slot + "] " + name;
            const dr = document.createElement("span");
            if (mdur === 255 || dur === 255) {{
              dr.textContent = "INDESTRUCTIBLE";
              dr.style.color = "#10b981";
            }} else {{
              dr.textContent = dur + "/" + mdur;
              if (dur <= 4) dr.style.color = "#ef4444";
            }}
            row.appendChild(nm);
            row.appendChild(dr);
            gearEl.appendChild(row);
          }});
        }}

        const monEl = document.getElementById("monster-list");
        monEl.innerHTML = "";
        if (!fr.mon.length) {{
          const m0 = document.createElement("div");
          m0.className = "text-[var(--muted-foreground,#93a1b5)]";
          m0.textContent = "No monsters visible on screen";
          monEl.appendChild(m0);
        }} else {{
          fr.mon.forEach(([mx, my, mname, mmode]) => {{
            const row = document.createElement("div");
            const dead = mmode === meta.death_monster_mode;
            row.textContent = mname + " (" + mx + "," + my + ") " + (dead ? "[DEAD]" : "mode=" + mmode);
            if (!dead && mname.toLowerCase().includes("diablo")) row.style.color = "#ef4444";
            else if (!dead && mname.toLowerCase().includes("black death")) row.style.color = "#c084fc";
            else if (dead) row.style.opacity = "0.55";
            monEl.appendChild(row);
          }});
        }}

        const logEl = document.getElementById("cmd-log");
        logEl.innerHTML = "";
        const startLog = Math.max(0, curIdx - 12);
        for (let i = curIdx; i >= startLog; i--) {{
          const itemFr = frames[i];
          const parts = [];
          if (itemFr.cmds.length) parts.push(itemFr.cmds.join(", "));
          if (itemFr.blk.length) parts.push(itemFr.blk.join("; "));
          if (itemFr.ev.length) parts.push(itemFr.ev.join("; "));
          if (!parts.length && i !== curIdx) continue;
          const line = document.createElement("div");
          line.className = i === curIdx ? "px-1.5 py-0.5 rounded bg-[var(--content,#0b0f17)] border border-[var(--border,#252e40)]" : "opacity-75";
          if (itemFr.ev.length || itemFr.blk.length) line.style.color = "#f59e0b";
          line.textContent = "[t=" + itemFr.t + " L" + itemFr.depth + "] " + (parts.join(" | ") || "(idle)");
          logEl.appendChild(line);
        }}
      }}

      function setFrame(idx) {{
        if (!frames.length) return;
        curIdx = Math.max(0, Math.min(frames.length - 1, idx));
        drawCanvas();
        updateSidebar();
      }}

      function pause() {{
        playing = false;
        if (timerId !== null) {{
          clearInterval(timerId);
          timerId = null;
        }}
        document.getElementById("btn-play").textContent = "▶ Play";
      }}

      function startPlay() {{
        if (!frames.length) return;
        if (curIdx >= frames.length - 1) setFrame(0);
        playing = true;
        document.getElementById("btn-play").textContent = "⏸ Pause";
        const speed = parseFloat(document.getElementById("sel-speed").value) || 5;
        const intervalMs = Math.max(12, Math.round(50 / speed));
        if (timerId !== null) clearInterval(timerId);
        timerId = setInterval(() => {{
          if (curIdx >= frames.length - 1) {{
            pause();
            return;
          }}
          setFrame(curIdx + 1);
        }}, intervalMs);
      }}

      document.getElementById("btn-play").addEventListener("click", () => {{
        if (playing) pause(); else startPlay();
      }});
      document.getElementById("btn-step-back").addEventListener("click", () => {{ pause(); setFrame(curIdx - 1); }});
      document.getElementById("btn-step-fwd").addEventListener("click", () => {{ pause(); setFrame(curIdx + 1); }});
      document.getElementById("btn-prev-km").addEventListener("click", () => {{
        pause();
        const prev = kmIndices.filter((x) => x < curIdx);
        setFrame(prev.length ? prev[prev.length - 1] : 0);
      }});
      document.getElementById("btn-next-km").addEventListener("click", () => {{
        pause();
        const nxt = kmIndices.find((x) => x > curIdx);
        setFrame(nxt !== undefined ? nxt : frames.length - 1);
      }});
      document.getElementById("sel-speed").addEventListener("change", () => {{
        if (playing) startPlay();
      }});

      window.addEventListener("keydown", (e) => {{
        if (e.target && (e.target.tagName === "INPUT" || e.target.tagName === "SELECT")) return;
        if (e.code === "Space") {{ e.preventDefault(); if (playing) pause(); else startPlay(); }}
        else if (e.key === "ArrowLeft") {{ e.preventDefault(); pause(); setFrame(curIdx - 1); }}
        else if (e.key === "ArrowRight") {{ e.preventDefault(); pause(); setFrame(curIdx + 1); }}
        else if (e.key === "[") {{ document.getElementById("btn-prev-km").click(); }}
        else if (e.key === "]") {{ document.getElementById("btn-next-km").click(); }}
      }});
      window.addEventListener("themechange", drawCanvas);

      setFrame(0);
    }})();
  </script>
</body>
</html>
"""
