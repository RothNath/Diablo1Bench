"""Transport-agnostic Track A (Direct LLM Play) controller over TCP `DAPIClient`.

Connects to `IronmanEvaluatorProxy` over authentic SFML TCP Protobuf framing, so
the exact same direct-play pathway works identically against BOTH:
  - `dait sim-server` (Simulator Practice)
  - Live `DevilutionX + DAPI` (Official Leaderboard)

Contains ZERO tactical or strategic bot heuristics — every decision is made by
the caller (an LLM or human operator).
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

from dait.constants import (
    CursorId,
    EquipSlot,
    ItemMiscId,
    MonsterMode,
    PlayerMode,
    SpellID,
    SpellType,
    StatCommand,
    raw_to_display_hp,
)
from dait.llm.observer import (
    DOOR_IDS,
    DirectPlayMemory,
    build_observation_dict,
    get_local_player,
    render_observation_text,
)
from dait.proto import command_pb2, game_pb2
from dait.sdk import (
    DAPIClient,
    cmd_attack_monster,
    cmd_attack_xy,
    cmd_buy_item,
    cmd_cast_monster,
    cmd_cast_xy,
    cmd_drop_cursor_item,
    cmd_get_item,
    cmd_identify_item,
    cmd_increase_stat,
    cmd_move,
    cmd_operate_object,
    cmd_put_cursor_item,
    cmd_put_in_cursor,
    cmd_quit,
    cmd_repair_item,
    cmd_select_store_option,
    cmd_sell_item,
    cmd_set_spell,
    cmd_skill_recharge,
    cmd_skill_repair,
    cmd_talk,
    cmd_toggle_inventory,
    cmd_use_belt_item,
    cmd_use_item,
)

SLOT_MAP: dict[str, int] = {
    "HEAD": int(EquipSlot.HEAD),
    "RING_R": int(EquipSlot.RIGHTRING),
    "RING_L": int(EquipSlot.LEFTRING),
    "AMULET": int(EquipSlot.AMULET),
    "HAND_L": int(EquipSlot.LEFTHAND),
    "HAND_R": int(EquipSlot.RIGHTHAND),
    "BODY": int(EquipSlot.BODY),
}

STAT_MAP: dict[str, int] = {
    "str": int(StatCommand.ADDSTR),
    "mag": int(StatCommand.ADDMAG),
    "dex": int(StatCommand.ADDDEX),
    "vit": int(StatCommand.ADDVIT),
}


SPELL_ALIASES: dict[str, str] = {
    "HEAL": "HEALING",
    "TP": "TOWN_PORTAL",
    "TOWNPORTAL": "TOWN_PORTAL",
    "PORTAL": "TOWN_PORTAL",
    "IDENT": "IDENTIFY",
    "ID": "IDENTIFY",
    "REPAIR": "ITEM_REPAIR",
    "RECHARGE": "STAFF_RECHARGE",
    "DISARM": "TRAP_DISARM",
    "FIRE_BOLT": "FIREBOLT",
    "FIRE_BALL": "FIREBALL",
    "FIRE_WALL": "FIREWALL",
    "CHAIN": "CHAIN_LIGHTNING",
    "HOLY": "HOLY_BOLT",
    "CHARGED": "CHARGED_BOLT",
    "STONE": "STONE_CURSE",
    "MANASHIELD": "MANA_SHIELD",
    "HEALOTHER": "HEAL_OTHER",
    "BONE": "BONE_SPIRIT",
    "BLOOD": "BLOOD_STAR",
    "FLAME": "FLAME_WAVE",
}


def _resolve_spell_id(spell: int | str) -> int:
    if isinstance(spell, int):
        return spell
    s = str(spell).strip()
    if s.isdigit():
        return int(s)
    key = s.upper().replace("-", "_").replace(" ", "_")
    if key.startswith("SPL_"):
        key = key[4:]
    key = SPELL_ALIASES.get(key, key)
    if hasattr(SpellID, key):
        return int(getattr(SpellID, key))
    raise ValueError(f"Unknown spell {spell!r}")


class DirectPlayController:
    """Zero-heuristic primitive-action controller for Track A Direct LLM Play."""

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 1026,
        *,
        clock_provider: Callable[[], dict[str, Any] | None] | None = None,
    ) -> None:
        self.host = host
        self.port = int(port)
        self.client = DAPIClient()
        self.memory = DirectPlayMemory()
        self.clock_provider = clock_provider
        self.frame: game_pb2.FrameUpdate | None = None
        self.turn: int = 0
        self.ticks: int = 0
        self.done: bool = False
        self._lock = asyncio.Lock()

    def get_clock(self) -> dict[str, Any] | None:
        """Return a fresh copy of the live clock snapshot if a provider is attached."""
        if self.clock_provider is None:
            return None
        snap = self.clock_provider()
        return dict(snap) if isinstance(snap, dict) else None

    async def connect(self, retries: int = 40, retry_delay: float = 0.05) -> dict[str, Any]:
        """Connect to the running `IronmanEvaluatorProxy` and receive Frame 0."""
        last_exc: Exception | None = None
        for _ in range(max(1, retries)):
            try:
                await self.client.connect(self.host, self.port)
                last_exc = None
                break
            except OSError as exc:
                last_exc = exc
                await asyncio.sleep(retry_delay)
        if last_exc is not None:
            raise last_exc

        frame = await self.client.recv_frame()
        if frame is None:
            self.done = True
            raise ConnectionError("Proxy closed connection before delivering Frame 0")
        self.frame = frame
        self.memory.update(frame)
        return self._format_response(["Connected to DAIT Evaluator Proxy"])

    async def close(self) -> None:
        await self.client.close()

    async def _step(self, cmds: list[command_pb2.Command]) -> game_pb2.FrameUpdate | None:
        """Send one tick's commands and await the next sanitized FrameUpdate."""
        if self.done:
            return self.frame
        try:
            await self.client.send_commands(cmds)
            nxt = await self.client.recv_frame()
        except (OSError, ConnectionError):
            self.done = True
            return self.frame

        if nxt is None:
            self.done = True
            return self.frame
        self.frame = nxt
        self.ticks += 1
        self.memory.update(nxt)
        p = get_local_player(nxt)
        if p is not None and (int(p._pmode) == PlayerMode.PM_DEATH or raw_to_display_hp(p._pHitPoints) <= 0):
            self.done = True
        return nxt

    def _format_response(self, events: list[str] | None = None) -> dict[str, Any]:
        clock = self.get_clock()
        if self.frame is None:
            return {
                "ok": False,
                "done": True,
                "error": "Not connected",
                "clock": clock,
                "text": "",
                "state": {},
            }
        state = build_observation_dict(
            self.frame, self.memory, turn=self.turn, ticks=self.ticks, events=events, clock=clock
        )
        text = render_observation_text(
            self.frame, self.memory, turn=self.turn, ticks=self.ticks, events=events, clock=clock
        )
        return {
            "ok": True,
            "done": self.done or (not state.get("alive", True)),
            "turn": self.turn,
            "ticks": self.ticks,
            "clock": clock,
            "events": list(events or []),
            "text": text,
            "state": state,
        }

    def get_observation(self, events: list[str] | None = None) -> dict[str, Any]:
        return self._format_response(events)

    async def execute_action(self, action: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """Execute a single primitive action (or interruptible `batch`) and return the updated observation."""
        async with self._lock:
            p_dict = dict(params or {})
            act = str(action).strip().lower().replace("_", "-")
            if act == "status":
                return self._format_response([])
            if self.done or self.frame is None:
                return self._format_response(["Session already ended"])

            self.turn += 1
            if act == "batch":
                events = await self._act_batch(p_dict)
            else:
                events = await self._dispatch_single(act, p_dict)

            return self._format_response(events)

    async def _act_batch(self, p_dict: dict[str, Any]) -> list[str]:
        """Execute a short queue of primitive actions, aborting immediately on danger or floor change."""
        actions = p_dict.get("actions")
        if not isinstance(actions, list) or not actions:
            raise ValueError("batch requires a non-empty 'actions' list")
        if len(actions) > 10:
            raise ValueError(f"batch allows at most 10 primitive actions per turn, got {len(actions)}")
        ignore_new_monsters = bool(p_dict.get("ignore_new_monsters", False))
        events: list[str] = []

        for idx, item in enumerate(actions, 1):
            if self.done or self.frame is None:
                break
            if not isinstance(item, dict) or not str(item.get("action", "")).strip():
                raise ValueError(f"batch step {idx}: each entry must be a dict with an 'action' key")
            sub_act = str(item["action"]).strip().lower().replace("_", "-")
            if sub_act in {"batch", "status"}:
                raise ValueError(f"batch step {idx}: {sub_act!r} is not allowed inside a batch")
            sub_params = (
                dict(item["params"])
                if isinstance(item.get("params"), dict)
                else {k: v for k, v in item.items() if k != "action"}
            )

            p0 = get_local_player(self.frame)
            lvl0 = int(self.frame.currlevel)
            hp0 = raw_to_display_hp(p0._pHitPoints) if p0 is not None else 0
            seen0 = {int(m.index) for m in self.frame.monsterData if m.mode != MonsterMode.DEATH}

            step_events = await self._dispatch_single(sub_act, sub_params)
            events.extend(step_events)

            if self.done or self.frame is None:
                break
            if idx < len(actions):
                p1 = get_local_player(self.frame)
                lvl1 = int(self.frame.currlevel)
                hp1 = raw_to_display_hp(p1._pHitPoints) if p1 is not None else 0
                seen1 = {int(m.index) for m in self.frame.monsterData if m.mode != MonsterMode.DEATH}
                if lvl1 != lvl0:
                    events.append(f"Batch interrupted after step {idx}/{len(actions)}: floor changed ({lvl0}->{lvl1})")
                    break
                if hp1 < hp0:
                    events.append(f"Batch interrupted after step {idx}/{len(actions)}: took damage ({hp0}->{hp1})")
                    break
                new_monsters = sorted(seen1 - seen0)
                if new_monsters and not ignore_new_monsters:
                    events.append(f"Batch interrupted after step {idx}/{len(actions)}: new monster(s) spotted {new_monsters}")
                    break

        return events

    async def _dispatch_single(self, act: str, p_dict: dict[str, Any]) -> list[str]:
        events: list[str] = []
        if act == "move":
            events = await self._act_move(
                int(p_dict["x"]),
                int(p_dict["y"]),
                ticks=int(p_dict.get("ticks", 120)),
                force=bool(p_dict.get("force", False)),
            )
        elif act == "attack":
            events = await self._act_attack(
                int(p_dict["idx"]),
                ticks=int(p_dict.get("ticks", 100)),
                stop_hp_pct=float(p_dict.get("stop_hp_pct", 0.35)),
            )
        elif act == "attack-xy":
            await self._step([cmd_attack_xy(int(p_dict["x"]), int(p_dict["y"]))])
            events.append(f"Attacked tile ({int(p_dict['x'])},{int(p_dict['y'])})")
        elif act == "cast-monster":
            spell_id = _resolve_spell_id(p_dict["spell"])
            stype = int(p_dict.get("spell_type", SpellType.SPELL))
            await self._step([cmd_set_spell(spell_id, stype)])
            await self._step([cmd_cast_monster(int(p_dict["idx"]))])
            events.append(f"Cast spell={spell_id} on monster idx={int(p_dict['idx'])}")
        elif act == "cast-xy":
            spell_id = _resolve_spell_id(p_dict["spell"])
            stype = int(p_dict.get("spell_type", SpellType.SPELL))
            await self._step([cmd_set_spell(spell_id, stype)])
            await self._step([cmd_cast_xy(int(p_dict["x"]), int(p_dict["y"]))])
            events.append(f"Cast spell={spell_id} at ({int(p_dict['x'])},{int(p_dict['y'])})")
        elif act == "operate":
            events = await self._act_operate(int(p_dict["obj_idx"]), ticks=int(p_dict.get("ticks", 45)))
        elif act == "get":
            events = await self._act_get(int(p_dict["item_id"]), ticks=int(p_dict.get("ticks", 45)))
        elif act == "use-belt":
            events = await self._act_use_belt(int(p_dict["slot"]))
        elif act == "use-item":
            events = await self._act_use_item(int(p_dict["item_id"]))
        elif act == "equip":
            events = await self._act_equip(int(p_dict["item_id"]), str(p_dict["slot"]))
        elif act == "drop":
            events = await self._act_drop(int(p_dict["item_id"]))
        elif act == "identify":
            events = await self._act_identify(int(p_dict["item_id"]))
        elif act == "repair":
            events = await self._act_repair(int(p_dict["item_id"]))
        elif act == "recharge":
            events = await self._act_recharge(int(p_dict["item_id"]))
        elif act == "stat":
            which = str(p_dict["which"]).strip().lower()
            count = max(1, int(p_dict.get("count", 1)))
            if which not in STAT_MAP:
                raise ValueError(f"Unknown stat {which!r}; expected str|mag|dex|vit")
            for _ in range(count):
                await self._step([cmd_increase_stat(STAT_MAP[which])])
            events.append(f"Allocated +{count} {which.upper()}")
        elif act == "talk":
            await self._step([cmd_talk(int(p_dict["x"]), int(p_dict["y"]))])
            events.append(f"Talked to NPC at ({int(p_dict['x'])},{int(p_dict['y'])})")
        elif act == "store-option":
            opt = int(p_dict["option"])
            await self._step([cmd_select_store_option(opt)])
            events.append(f"Selected store option {opt}")
        elif act == "buy":
            iid = int(p_dict["item_id"])
            await self._step([cmd_buy_item(iid)])
            events.append(f"Bought item {iid}")
        elif act == "sell":
            iid = int(p_dict["item_id"])
            await self._step([cmd_sell_item(iid)])
            events.append(f"Sold item {iid}")
        elif act == "town-repair":
            iid = int(p_dict["item_id"])
            await self._step([cmd_repair_item(iid)])
            events.append(f"Town-repaired item {iid}")
        elif act == "wait":
            events = await self._act_wait(ticks=int(p_dict.get("ticks", 10)))
        elif act == "quit":
            await self._step([cmd_quit()])
            self.done = True
            events.append("Sent quit command")
        else:
            raise ValueError(f"Unknown action {act!r}")
        return events

    async def _act_move(self, tx: int, ty: int, *, ticks: int = 35, force: bool = False) -> list[str]:
        assert self.frame is not None
        p0 = get_local_player(self.frame)
        assert p0 is not None
        lvl0 = int(self.frame.currlevel)
        hp0 = raw_to_display_hp(p0._pHitPoints)
        seen0 = {int(m.index) for m in self.frame.monsterData if m.mode != MonsterMode.DEATH}
        last_pos = (int(p0._px), int(p0._py))
        stuck = 0
        stuck_limit = 20 if force else 12
        events: list[str] = []

        for step in range(max(1, ticks)):
            p = get_local_player(self.frame)
            if p is None or self.done:
                break
            px, py = int(p._px), int(p._py)
            if (px, py) == (tx, ty):
                events.append(f"Arrived ({tx},{ty}) in {step}t")
                break
            dx = max(-5, min(5, tx - px))
            dy = max(-5, min(5, ty - py))
            should_move = (
                step == 0
                or int(p._pmode) == PlayerMode.PM_STAND
                or (force and stuck > 0 and stuck % 3 == 0)
            )
            cmds = [cmd_move(px + dx, py + dy)] if should_move else []
            await self._step(cmds)
            if self.done or self.frame is None:
                events.append("Session ended while moving")
                break

            p = get_local_player(self.frame)
            if p is None:
                break
            px, py = int(p._px), int(p._py)
            hp = raw_to_display_hp(p._pHitPoints)
            if int(self.frame.currlevel) != lvl0:
                events.append(f"Changed floor L{lvl0}->L{self.frame.currlevel} after {step + 1}t")
                break
            if (px, py) == (tx, ty):
                events.append(f"Arrived ({tx},{ty}) in {step + 1}t")
                break
            if not force and hp < hp0:
                events.append(f"HP dropped {hp0}->{hp} after {step + 1}t")
                break
            cur_mobs = {int(m.index) for m in self.frame.monsterData if m.mode != MonsterMode.DEATH}
            if not force and (cur_mobs - seen0):
                events.append(f"New monster(s) spotted after {step + 1}t")
                break
            if (px, py) == last_pos:
                stuck += 1
                if stuck >= stuck_limit:
                    events.append(f"Stopped at ({px},{py}) (blocked/idle) after {step + 1}t")
                    break
            else:
                stuck = 0
                last_pos = (px, py)
        return events

    async def _act_attack(self, target_idx: int, *, ticks: int = 35, stop_hp_pct: float = 0.35) -> list[str]:
        assert self.frame is not None
        p0 = get_local_player(self.frame)
        assert p0 is not None
        hp0 = raw_to_display_hp(p0._pHitPoints)
        max_hp = max(1, raw_to_display_hp(p0._pMaxHP))
        events: list[str] = []

        for step in range(max(1, ticks)):
            p = get_local_player(self.frame)
            if p is None or self.done:
                break
            # Only issue cmd_attack_monster when standing/idle or on step 0 if not mid-attack
            should_click = int(p._pmode) == PlayerMode.PM_STAND or (
                step == 0 and int(p._pmode) != PlayerMode.PM_ATTACK
            )
            await self._step([cmd_attack_monster(target_idx)] if should_click else [])
            if self.done or self.frame is None:
                events.append("DIED in combat")
                break
            p = get_local_player(self.frame)
            if p is None:
                break
            hp = raw_to_display_hp(p._pHitPoints)
            alive_target = any(
                int(m.index) == target_idx and m.mode != MonsterMode.DEATH
                for m in self.frame.monsterData
            )
            if not alive_target:
                events.append(f"Target idx={target_idx} SLAIN in {step + 1}t!")
                break
            if hp < hp0 and hp <= int(max_hp * stop_hp_pct):
                events.append(f"Safety stop: HP {hp0}->{hp}/{max_hp} after {step + 1}t")
                break
            if hp0 - hp >= max(15, int(max_hp * 0.25)):
                events.append(f"Chunked: HP {hp0}->{hp} after {step + 1}t")
                break
        return events

    async def _act_operate(self, obj_idx: int, *, ticks: int = 45) -> list[str]:
        assert self.frame is not None
        obj0 = next((o for o in self.frame.objectData if int(o.index) == obj_idx), None)
        is_door = obj0 is not None and int(obj0.type) in DOOR_IDS
        initial_door_state = int(obj0.doorState) if obj0 is not None else -1
        initial_solid = bool(obj0.solid) if obj0 is not None else False
        p0 = get_local_player(self.frame)
        last_pos = (int(p0._px), int(p0._py)) if p0 is not None else None
        idle_ticks = 0
        events: list[str] = []

        for step in range(max(1, ticks)):
            p = get_local_player(self.frame)
            reissue = (
                step == 0
                or (p is not None and int(p._pmode) == PlayerMode.PM_STAND and idle_ticks > 0 and idle_ticks % 6 == 0)
            )
            await self._step([cmd_operate_object(obj_idx)] if reissue else [])
            if self.done or self.frame is None:
                break
            obj = next((o for o in self.frame.objectData if int(o.index) == obj_idx), None)
            if obj is None:
                events.append(f"Operated obj={obj_idx} in {step + 1}t")
                break
            if is_door:
                if int(obj.doorState) != initial_door_state or (initial_solid and not obj.solid):
                    events.append(f"Operated door obj={obj_idx} in {step + 1}t")
                    break
            else:
                if (not obj.selectable) or (initial_solid and not obj.solid):
                    events.append(f"Operated obj={obj_idx} in {step + 1}t")
                    break
            p_after = get_local_player(self.frame)
            if p_after is not None:
                pos = (int(p_after._px), int(p_after._py))
                if pos == last_pos and int(p_after._pmode) == PlayerMode.PM_STAND:
                    idle_ticks += 1
                    if idle_ticks >= 14:
                        events.append(f"Stopped operating obj={obj_idx} (no state change) after {step + 1}t")
                        break
                else:
                    idle_ticks = 0
                    last_pos = pos
        return events or [f"Sent operate obj={obj_idx}"]

    async def _act_get(self, item_id: int, *, ticks: int = 45) -> list[str]:
        assert self.frame is not None
        was_on_ground = item_id in set(self.frame.groundItemID)
        p0 = get_local_player(self.frame)
        last_pos = (int(p0._px), int(p0._py)) if p0 is not None else None
        idle_ticks = 0
        events: list[str] = []

        for step in range(max(1, ticks)):
            p = get_local_player(self.frame)
            reissue = (
                step == 0
                or (p is not None and int(p._pmode) == PlayerMode.PM_STAND and idle_ticks > 0 and idle_ticks % 6 == 0)
            )
            await self._step([cmd_get_item(item_id)] if reissue else [])
            if self.done or self.frame is None:
                break
            p_after = get_local_player(self.frame)
            if p_after is not None and (
                item_id in set(p_after.InvList)
                or item_id in set(p_after.SpdList)
                or item_id in set(p_after.InvBody)
                or (was_on_ground and item_id not in set(self.frame.groundItemID))
            ):
                events.append(f"Picked up item {item_id} in {step + 1}t")
                break
            if p_after is not None:
                pos = (int(p_after._px), int(p_after._py))
                if pos == last_pos and int(p_after._pmode) == PlayerMode.PM_STAND:
                    idle_ticks += 1
                    if idle_ticks >= 14:
                        events.append(f"Stopped getting item {item_id} (blocked/idle) after {step + 1}t")
                        break
                else:
                    idle_ticks = 0
                    last_pos = pos
        return events or [f"Sent get item {item_id}"]

    async def _cast_scroll_item(
        self,
        item_id: int,
        it: game_pb2.ItemData,
        source_label: str,
        *,
        max_wait: int = 18,
    ) -> list[str]:
        assert self.frame is not None
        spell_id = int(it._iSpell)
        name = str(it._iIName if it._iIdentified and it._iIName else it._iName or f"Scroll#{spell_id}")
        p = get_local_player(self.frame)
        if p is None:
            return [f"No player to cast {name}"]
        await self._step([cmd_set_spell(spell_id, int(SpellType.SCROLL))])
        if self.done or self.frame is None:
            return [f"Session ended preparing {name}"]
        p = get_local_player(self.frame)
        if p is None:
            return [f"No player to cast {name}"]
        await self._step([cmd_cast_xy(int(p._px), int(p._py))])
        if spell_id == int(SpellID.IDENTIFY):
            return [f"Activated {name} ({source_label})"]
        for step in range(max_wait):
            if self.done or self.frame is None:
                break
            p_cur = get_local_player(self.frame)
            if p_cur is None:
                break
            still_held = item_id in set(p_cur.SpdList) or item_id in set(p_cur.InvList)
            if not still_held:
                return [f"Cast {name} ({source_label}) in {step + 2}t"]
            await self._step([])
        return [f"Cast {name} ({source_label})"]

    async def _act_use_belt(self, slot: int) -> list[str]:
        assert self.frame is not None
        p = get_local_player(self.frame)
        if p is not None and 0 <= slot < len(p.SpdList) and int(p.SpdList[slot]) >= 0:
            item_id = int(p.SpdList[slot])
            it = next((x for x in self.frame.itemData if int(x.ID) == item_id), None)
            if (
                it is not None
                and int(it._iMiscId) in (int(ItemMiscId.IMISC_SCROLL), int(ItemMiscId.IMISC_SCROLLT))
                and int(it._iSpell) > 0
            ):
                return await self._cast_scroll_item(item_id, it, f"belt slot {slot}")
        await self._step([cmd_use_belt_item(slot)])
        return [f"Used belt slot {slot}"]

    async def _act_use_item(self, item_id: int) -> list[str]:
        assert self.frame is not None
        it = next((x for x in self.frame.itemData if int(x.ID) == item_id), None)
        if (
            it is not None
            and int(it._iMiscId) in (int(ItemMiscId.IMISC_SCROLL), int(ItemMiscId.IMISC_SCROLLT))
            and int(it._iSpell) > 0
        ):
            return await self._cast_scroll_item(item_id, it, f"item {item_id}")
        await self._step([cmd_use_item(item_id)])
        return [f"Used item {item_id}"]

    async def _act_equip(self, item_id: int, slot_name: str) -> list[str]:
        assert self.frame is not None
        key = slot_name.strip().upper()
        if key not in SLOT_MAP:
            raise ValueError(f"Unknown equip slot {slot_name!r}; expected {list(SLOT_MAP)}")
        slot_id = SLOT_MAP[key]
        opened_inv = False
        if not self.frame.invflag:
            await self._step([cmd_toggle_inventory()])
            opened_inv = True
        await self._step([cmd_put_in_cursor(item_id)])
        await self._step([cmd_put_cursor_item(slot_id)])
        if opened_inv and self.frame is not None and self.frame.invflag:
            await self._step([cmd_toggle_inventory()])
        return [f"Equipped item {item_id} -> {key}"]

    async def _act_drop(self, item_id: int) -> list[str]:
        assert self.frame is not None
        opened_inv = False
        if not self.frame.invflag:
            await self._step([cmd_toggle_inventory()])
            opened_inv = True
        await self._step([cmd_put_in_cursor(item_id)])
        await self._step([cmd_drop_cursor_item()])
        if opened_inv and self.frame is not None and self.frame.invflag:
            await self._step([cmd_toggle_inventory()])
        return [f"Dropped item {item_id}"]

    async def _act_identify(self, item_id: int) -> list[str]:
        assert self.frame is not None
        p = get_local_player(self.frame)
        if p is not None and int(self.frame.cursor) != int(CursorId.CURSOR_IDENTIFY):
            # Find a Scroll of Identify in pack or belt and activate it first
            items_by_id = {int(it.ID): it for it in self.frame.itemData}
            scroll_id = None
            for cand_id in list(p.InvList) + list(p.SpdList):
                it = items_by_id.get(int(cand_id))
                if it is None:
                    continue
                if int(it._iMiscId) == int(ItemMiscId.IMISC_SCROLL) and (
                    int(it._iSpell) == int(SpellID.IDENTIFY)
                    or "identify" in str(it._iName).lower()
                ):
                    scroll_id = int(cand_id)
                    break
            if scroll_id is not None:
                await self._step([cmd_use_item(scroll_id)])
                if self.frame is not None and int(self.frame.cursor) != int(CursorId.CURSOR_IDENTIFY):
                    p_cur = get_local_player(self.frame)
                    if p_cur is not None:
                        await self._step([cmd_set_spell(int(SpellID.IDENTIFY), int(SpellType.SCROLL))])
                        await self._step([cmd_cast_xy(int(p_cur._px), int(p_cur._py))])
        await self._step([cmd_identify_item(item_id)])
        return [f"Identified item {item_id}"]

    async def _act_repair(self, item_id: int) -> list[str]:
        assert self.frame is not None
        p = get_local_player(self.frame)
        if p is not None and int(self.frame.cursor) != int(CursorId.CURSOR_REPAIR):
            await self._step([cmd_set_spell(int(SpellID.ITEM_REPAIR), int(SpellType.SKILL))])
            p = get_local_player(self.frame)
            if p is not None:
                await self._step([cmd_cast_xy(int(p._px), int(p._py))])
        await self._step([cmd_skill_repair(item_id)])
        return [f"Used Repair skill on item {item_id}"]

    async def _act_recharge(self, item_id: int) -> list[str]:
        assert self.frame is not None
        p = get_local_player(self.frame)
        if p is not None and int(self.frame.cursor) != int(CursorId.CURSOR_RECHARGE):
            await self._step([cmd_set_spell(int(SpellID.STAFF_RECHARGE), int(SpellType.SKILL))])
            p = get_local_player(self.frame)
            if p is not None:
                await self._step([cmd_cast_xy(int(p._px), int(p._py))])
        await self._step([cmd_skill_recharge(item_id)])
        return [f"Used Recharge skill on item {item_id}"]

    async def _act_wait(self, *, ticks: int = 10) -> list[str]:
        assert self.frame is not None
        p0 = get_local_player(self.frame)
        assert p0 is not None
        hp0 = raw_to_display_hp(p0._pHitPoints)
        seen0 = {int(m.index) for m in self.frame.monsterData if m.mode != MonsterMode.DEATH}
        events: list[str] = []
        for step in range(max(1, ticks)):
            await self._step([])
            if self.done or self.frame is None:
                break
            p = get_local_player(self.frame)
            if p is None:
                break
            px, py = int(p._px), int(p._py)
            hp = raw_to_display_hp(p._pHitPoints)
            if hp < hp0:
                events.append(f"HP {hp0}->{hp} while waiting ({step + 1}t)")
                break
            cur_mobs = {int(m.index) for m in self.frame.monsterData if m.mode != MonsterMode.DEATH}
            if cur_mobs - seen0:
                events.append(f"New monster appeared after {step + 1}t")
                break
            if any(
                m.mode != MonsterMode.DEATH and max(abs(int(m.x) - px), abs(int(m.y) - py)) <= 1
                for m in self.frame.monsterData
            ):
                events.append(f"Enemy reached melee range after {step + 1}t")
                break
        return events
