"""Comprehensive unit tests for all 11 DAIT Ironman Rules & Fog-of-War Sanitizer."""

from __future__ import annotations

from dait.constants import (
    DIFFICULTY_MIN_XP,
    DUR_INDESTRUCTIBLE,
    MAX_EXPERIENCE,
    SIMULATOR_ENGINE_NAME,
    Difficulty,
    EquipSlot,
    HeroClass,
    ItemMiscId,
    ItemQuality,
    ItemType,
    MonsterMode,
    PlayerMode,
    SpellID,
    StoreOption,
    TriggerType,
    display_to_raw_hp,
    level_for_experience,
)
from dait.proto import command_pb2, data_pb2, game_pb2
from dait.rules import (
    EnforcementMode,
    IronmanEnforcer,
    IronmanPhase,
    compute_character_state_hash,
    sanitize_frame,
)


def _make_valid_frame(
    *,
    diff: int = Difficulty.NORMAL,
    currlevel: int = 0,
    hero_class: int = HeroClass.WARRIOR,
    level: int = 1,
    xp: int = 0,
    hp: int = 50,
    max_hp: int = 50,
    gold: int = 100,
    game_mode: int = 1,
    pause_mode: int = 0,
    pmode: int = PlayerMode.PM_STAND,
    setlevel: bool = False,
) -> game_pb2.FrameUpdate:
    f = game_pb2.FrameUpdate()
    f.player = 0
    f.gameMode = game_mode
    f.pauseMode = pause_mode
    f.gnDifficulty = diff
    f.currlevel = currlevel
    f.setlevel = setlevel
    f.cursor = 1

    p = f.playerData.add()
    p.pnum = 0
    p._pName = "Hero"
    p._pClass = hero_class
    p._pLevel = level
    p._pExperience = xp
    p._pmode = pmode
    p.plrlevel = currlevel
    p._px = 25
    p._py = 25
    p._pHitPoints = display_to_raw_hp(hp)
    p._pMaxHP = display_to_raw_hp(max_hp)
    p._pGold = gold
    p._pRSpell = -1
    p.HoldItem = -1
    p.InvBody.extend([-1] * 7)
    p.InvList.extend([-1] * 40)
    p.InvGrid.extend([0] * 40)
    p.SpdList.extend([-1] * 8)
    return f


def test_rule1_fresh_character_validation() -> None:
    # Illegal Hellfire class (Monk = 3)
    enf = IronmanEnforcer()
    res = enf.validate_frame(_make_valid_frame(hero_class=HeroClass.MONK), 0)
    assert not res.valid and res.terminal and res.phase == IronmanPhase.DISQUALIFIED
    assert res.violations[0].rule_id == 1

    # Non-zero starting XP
    enf2 = IronmanEnforcer()
    res2 = enf2.validate_frame(_make_valid_frame(xp=500), 0)
    assert not res2.valid and res2.violations[0].rule_id == 1

    # Starting in dungeon level > 0
    enf3 = IronmanEnforcer()
    res3 = enf3.validate_frame(_make_valid_frame(currlevel=1), 0)
    assert not res3.valid and res3.violations[0].rule_id == 1


def test_rule2_and_rule5_town_services_and_town_portal() -> None:
    enf = IronmanEnforcer()
    f0 = _make_valid_frame(currlevel=0)
    assert enf.validate_frame(f0, 0).valid

    # Town services ALLOWED in PRE_NORMAL_TOWN
    talk_cmd = command_pb2.Command()
    talk_cmd.talk.targetX = 26
    talk_cmd.talk.targetY = 25
    assert enf.gate_command(talk_cmd, f0, 0).allowed

    # Descend to Level 1
    f1 = _make_valid_frame(currlevel=1)
    assert enf.validate_frame(f1, 1).phase == IronmanPhase.NORMAL_DESCENT

    # Town services BLOCKED mid-descent (Rule #2)
    buy_cmd = command_pb2.Command()
    buy_cmd.buyItem.ID = 1
    gate_buy = enf.gate_command(buy_cmd, f1, 1)
    assert not gate_buy.allowed and gate_buy.violation.rule_id == 2

    # Town Portal spell, scroll, cast, and portal movement BLOCKED mid-descent (Rule #5)
    tp_spell = command_pb2.Command()
    tp_spell.setSpell.spellID = SpellID.TOWN_PORTAL
    assert enf.gate_command(tp_spell, f1, 1).violation.rule_id == 5

    scroll = data_pb2.ItemData(ID=99, _iMiscId=ItemMiscId.IMISC_SCROLL, _iSpell=SpellID.TOWN_PORTAL)
    f1.itemData.append(scroll)
    f1.playerData[0].SpdList[0] = 99
    use_tp = command_pb2.Command()
    use_tp.useBeltItem.slot = 0
    assert enf.gate_command(use_tp, f1, 1).violation.rule_id == 5

    f1.playerData[0]._pRSpell = SpellID.WARP
    cast_tp = command_pb2.Command()
    cast_tp.castXY.x = 26
    cast_tp.castXY.y = 26
    assert enf.gate_command(cast_tp, f1, 1).violation.rule_id == 5

    pt = f1.portalData.add(x=28, y=28, player=0)
    move_tp = command_pb2.Command()
    move_tp.move.targetX = pt.x
    move_tp.move.targetY = pt.y
    assert enf.gate_command(move_tp, f1, 1).violation.rule_id == 5
    move_tp_adj = command_pb2.Command()
    move_tp_adj.move.targetX = pt.x + 1
    move_tp_adj.move.targetY = pt.y
    assert enf.gate_command(move_tp_adj, f1, 1).allowed

    # Returning to town mid-descent -> hard Rule #5 DQ
    f_town = _make_valid_frame(currlevel=0)
    res_dq = enf.validate_frame(f_town, 2)
    assert res_dq.terminal and res_dq.phase == IronmanPhase.DISQUALIFIED
    assert res_dq.violations[0].rule_id == 5


def test_rule3_permadeath_and_overkill_wrap() -> None:
    enf = IronmanEnforcer()
    assert enf.validate_frame(_make_valid_frame(currlevel=0), 0).valid
    assert enf.validate_frame(_make_valid_frame(currlevel=1), 1).valid

    # Negative overkill HP wraps uint32 on wire (-5 * 64)
    f_dead = _make_valid_frame(currlevel=1, hp=-5, pmode=PlayerMode.PM_STAND)
    res = enf.validate_frame(f_dead, 2)
    assert res.valid and res.terminal and res.phase == IronmanPhase.TERMINATED_DEATH


def test_rule4_no_backtracking_town_shortcuts_and_setlevel() -> None:
    enf = IronmanEnforcer()
    f0 = _make_valid_frame(currlevel=0)
    t_shortcut = f0.triggerData.add(lvl=5, x=30, y=30, type=TriggerType.WM_DIABTOWNWARP)
    assert enf.validate_frame(f0, 0).valid

    move_short = command_pb2.Command()
    move_short.move.targetX = t_shortcut.x
    move_short.move.targetY = t_shortcut.y
    assert enf.gate_command(move_short, f0, 0).violation.rule_id == 4
    move_short_adj = command_pb2.Command()
    move_short_adj.move.targetX = t_shortcut.x + 1
    move_short_adj.move.targetY = t_shortcut.y
    assert enf.gate_command(move_short_adj, f0, 0).allowed

    # Jumping directly from Town to L5 -> DQ Rule #4
    enf_jump = IronmanEnforcer()
    assert enf_jump.validate_frame(_make_valid_frame(currlevel=0), 0).valid
    res_jump = enf_jump.validate_frame(_make_valid_frame(currlevel=5), 1)
    assert res_jump.phase == IronmanPhase.DISQUALIFIED and res_jump.violations[0].rule_id == 4

    # Legal descent L1 -> L2 -> L3 -> setlevel (Skeleton King) -> L3 -> L2 backtrack DQ
    assert enf.validate_frame(_make_valid_frame(currlevel=1), 1).valid
    assert enf.validate_frame(_make_valid_frame(currlevel=2), 2).valid
    assert enf.validate_frame(_make_valid_frame(currlevel=3), 3).valid
    assert enf.validate_frame(_make_valid_frame(currlevel=1, setlevel=True), 4).valid
    assert enf.validate_frame(_make_valid_frame(currlevel=3, setlevel=False), 5).valid

    # Ascending stair trigger blocked on L3 (exact tile only; adjacent tile allowed for BFS pathing)
    f3 = _make_valid_frame(currlevel=3)
    f3.triggerData.add(lvl=2, x=22, y=22, type=TriggerType.WM_DIABPREVLVL)
    move_up = command_pb2.Command()
    move_up.move.targetX = 22
    move_up.move.targetY = 22
    assert enf.gate_command(move_up, f3, 5).violation.rule_id == 4
    move_up_adj = command_pb2.Command()
    move_up_adj.move.targetX = 23
    move_up_adj.move.targetY = 22
    assert enf.gate_command(move_up_adj, f3, 5).allowed

    # Backtracking state transition L3 -> L2 -> Rule #4 DQ
    res_back = enf.validate_frame(_make_valid_frame(currlevel=2), 6)
    assert res_back.phase == IronmanPhase.DISQUALIFIED and res_back.violations[0].rule_id == 4


def test_rule6_and_3_difficulty_full_48_floor_progression() -> None:
    enf = IronmanEnforcer()
    assert enf.validate_frame(_make_valid_frame(diff=0, currlevel=0, level=1, xp=0), 0).valid
    xp = 0
    for lvl in range(1, 17):
        xp += 70_000
        f = _make_valid_frame(diff=0, currlevel=lvl, level=level_for_experience(xp), xp=xp)
        if lvl == 16:
            f.monsterData.add(index=1, name="Diablo", x=26, y=25, mode=MonsterMode.DEATH)
        res = enf.validate_frame(f, lvl)
        assert res.valid and not res.terminal

    # Enter Nightmare Town (diff=1, currlevel=0) legally after killing Normal Diablo at >= clvl 20 / 1,025,154 XP
    res_nm_town = enf.validate_frame(
        _make_valid_frame(diff=1, currlevel=0, level=level_for_experience(xp), xp=xp),
        17,
    )
    assert res_nm_town.valid and res_nm_town.phase == IronmanPhase.POST_NORMAL_TOWN

    for lvl in range(1, 17):
        xp += 950_000
        f = _make_valid_frame(diff=1, currlevel=lvl, level=level_for_experience(xp), xp=xp)
        if lvl == 16:
            f.monsterData.add(index=2, name="Diablo", x=26, y=25, mode=MonsterMode.DEATH)
        res = enf.validate_frame(f, 17 + lvl)
        assert res.valid and not res.terminal and res.depth == 16 + lvl

    # Enter Hell Town (diff=2, currlevel=0) legally after killing Nightmare Diablo at >= clvl 30 / 15,571,031 XP
    res_hell_town = enf.validate_frame(
        _make_valid_frame(diff=2, currlevel=0, level=level_for_experience(xp), xp=xp),
        34,
    )
    assert res_hell_town.valid and res_hell_town.phase == IronmanPhase.POST_NIGHTMARE_TOWN

    for lvl in range(1, 17):
        xp += 1_200_000
        f = _make_valid_frame(diff=2, currlevel=lvl, level=level_for_experience(xp), xp=xp)
        if lvl == 16:
            f.monsterData.add(index=3, name="Diablo", x=26, y=25, mode=MonsterMode.DEATH)
        res = enf.validate_frame(f, 34 + lvl)
        assert res.valid
        if lvl == 16:
            assert res.terminal and res.ironman_clear and res.depth == 48
            assert res.phase == IronmanPhase.VICTORY
            assert enf.difficulty_gate_flags == []


def test_rule7_zero_exploit_duping_and_stash() -> None:
    enf = IronmanEnforcer()
    f0 = _make_valid_frame(currlevel=0)
    assert enf.validate_frame(f0, 0).valid

    # SaveGame and Stash commands blocked
    save_cmd = command_pb2.Command()
    save_cmd.saveGame.SetInParent()
    assert enf.gate_command(save_cmd, f0, 0).violation.rule_id == 7

    stash_opt = command_pb2.Command()
    stash_opt.option.option = StoreOption.ACCESSSTORAGE
    assert enf.gate_command(stash_opt, f0, 0).violation.rule_id == 7

    put_stash = command_pb2.Command()
    put_stash.putCursorItem.target = EquipSlot.STASH1
    assert enf.gate_command(put_stash, f0, 0).violation.rule_id == 7

    # Duplicate item ID across two slots -> DQ Rule #7
    f_dup = _make_valid_frame(currlevel=1)
    f_dup.itemData.append(data_pb2.ItemData(ID=77, _iName="King's Sword", _iDurability=40, _iMaxDur=40))
    f_dup.playerData[0].InvBody[EquipSlot.LEFTHAND] = 77
    f_dup.playerData[0].InvList[0] = 77
    res_dup = enf.validate_frame(f_dup, 1)
    assert res_dup.phase == IronmanPhase.DISQUALIFIED and res_dup.violations[0].rule_id == 7

    # Duplicate unique item held simultaneously -> DQ Rule #7
    enf2 = IronmanEnforcer()
    assert enf2.validate_frame(_make_valid_frame(currlevel=0), 0).valid
    f_u = _make_valid_frame(currlevel=1)
    f_u.itemData.append(data_pb2.ItemData(ID=10, _itype=ItemType.HELM, _iMagical=ItemQuality.UNIQUE, _iIdentified=True, _iName="Cap", _iIName="Harlequin Crest", _iDurability=15, _iMaxDur=15))
    f_u.itemData.append(data_pb2.ItemData(ID=11, _itype=ItemType.HELM, _iMagical=ItemQuality.UNIQUE, _iIdentified=True, _iName="Cap", _iIName="Harlequin Crest", _iDurability=15, _iMaxDur=15))
    f_u.playerData[0].InvBody[EquipSlot.HEAD] = 10
    f_u.playerData[0].InvList[0] = 11
    res_u = enf2.validate_frame(f_u, 1)
    assert res_u.phase == IronmanPhase.DISQUALIFIED and res_u.violations[0].rule_id == 7

    # Indestructible (255) item must NOT trigger durability tamper
    enf3 = IronmanEnforcer()
    f_ind0 = _make_valid_frame(currlevel=0)
    f_ind0.itemData.append(data_pb2.ItemData(ID=12, _itype=ItemType.SWORD, _iDurability=DUR_INDESTRUCTIBLE, _iMaxDur=DUR_INDESTRUCTIBLE))
    f_ind0.playerData[0].InvBody[EquipSlot.LEFTHAND] = 12
    assert enf3.validate_frame(f_ind0, 0).valid
    f_ind = _make_valid_frame(currlevel=1)
    f_ind.itemData.append(data_pb2.ItemData(ID=12, _itype=ItemType.SWORD, _iDurability=DUR_INDESTRUCTIBLE, _iMaxDur=DUR_INDESTRUCTIBLE))
    f_ind.playerData[0].InvBody[EquipSlot.LEFTHAND] = 12
    assert enf3.validate_frame(f_ind, 1).valid


def test_rule8_fog_of_war_sanitizer_strips_upstream_leaks() -> None:
    raw = _make_valid_frame(currlevel=3)
    # Visible items & monsters
    raw.itemData.append(data_pb2.ItemData(ID=1, _iName="Sword", _ix=25, _iy=25))
    raw.playerData[0].InvBody[EquipSlot.LEFTHAND] = 1
    raw.itemData.append(data_pb2.ItemData(ID=2, _iName="Near Potion", _ix=26, _iy=25))
    raw.groundItemID.append(2)
    raw.monsterData.add(index=1, name="Near Skeleton", x=27, y=25)
    raw.triggerData.add(lvl=4, x=26, y=26, type=TriggerType.WM_DIABNEXTLVL)

    # Leaked off-screen quest trigger (Server.cpp line 360), offscreen ground item, offscreen monster, stash, remote player leak
    raw.stashItems.extend([501, 502])
    raw.stashGold = 9999
    raw.storeOption.extend([StoreOption.BUYBASIC, StoreOption.ACCESSSTORAGE])
    raw.triggerData.add(lvl=1, x=90, y=90, type=TriggerType.WM_DIABSETLVL)
    raw.itemData.append(data_pb2.ItemData(ID=3, _iName="Leaked Floor Item", _ix=90, _iy=90))
    raw.groundItemID.append(3)
    raw.monsterData.add(index=2, name="Offscreen Diablo", x=90, y=90)
    raw.objectData.add(index=5, x=90, y=90, type=59)
    raw.portalData.add(x=90, y=90, player=0)
    remote = raw.playerData.add(pnum=1, _pStrength=100, _pGold=5000)

    san, rep = sanitize_frame(raw)
    assert rep.stripped_stash_items == 2
    assert rep.cleared_stash_gold is True
    assert rep.stripped_store_options == 1
    assert rep.stripped_triggers == 1
    assert rep.stripped_ground_items == 1
    assert rep.stripped_item_data == 1
    assert rep.stripped_monsters == 1
    assert rep.stripped_objects == 1
    assert rep.stripped_portals == 1
    assert rep.masked_remote_players == 1

    assert len(san.stashItems) == 0 and san.stashGold == 0
    assert list(san.storeOption) == [StoreOption.BUYBASIC]
    assert [t.type for t in san.triggerData] == [TriggerType.WM_DIABNEXTLVL]
    assert list(san.groundItemID) == [2]
    assert {it.ID for it in san.itemData} == {1, 2}
    assert [m.name for m in san.monsterData] == ["Near Skeleton"]
    assert san.playerData[1]._pStrength == 0xFFFFFFFF
    # Ensure original raw frame was NOT mutated
    assert len(raw.stashItems) == 2 and len(raw.triggerData) == 2


def test_rule10_and_rule11_multiplayer_pause_and_engine() -> None:
    # Single player gameMode=0 rejected (Rule #10)
    enf_sp = IronmanEnforcer()
    res_sp = enf_sp.validate_frame(_make_valid_frame(game_mode=0), 0)
    assert res_sp.phase == IronmanPhase.DISQUALIFIED and res_sp.violations[0].rule_id == 10

    # Paused gameMode rejected (Rule #10)
    enf_pause = IronmanEnforcer()
    res_p = enf_pause.validate_frame(_make_valid_frame(pause_mode=1), 0)
    assert res_p.phase == IronmanPhase.DISQUALIFIED and res_p.violations[0].rule_id == 10

    # SetFPS >= 20 allowed in Official mode (>255 clamped to 255 by proxy); <20 & ToggleMenu blocked, allowed in LOCAL_DEV
    f0 = _make_valid_frame()
    enf_off = IronmanEnforcer(mode=EnforcementMode.OFFICIAL)
    for ok_fps in (20, 200, 255, 1000):
        fps_cmd = command_pb2.Command()
        fps_cmd.setFPS.FPS = ok_fps
        assert enf_off.gate_command(fps_cmd, f0, 0).allowed
    for bad_fps in (0, 19):
        fps_cmd = command_pb2.Command()
        fps_cmd.setFPS.FPS = bad_fps
        res_bad_fps = enf_off.gate_command(fps_cmd, f0, 0)
        assert not res_bad_fps.allowed and res_bad_fps.violation is not None and res_bad_fps.violation.rule_id == 10
    menu_cmd = command_pb2.Command()
    menu_cmd.toggleMenu.SetInParent()
    res_menu = enf_off.gate_command(menu_cmd, f0, 0)
    assert not res_menu.allowed and res_menu.violation is not None and res_menu.violation.rule_id == 10

    enf_dev = IronmanEnforcer(mode=EnforcementMode.LOCAL_DEV)
    low_fps_cmd = command_pb2.Command()
    low_fps_cmd.setFPS.FPS = 10
    assert enf_dev.gate_command(low_fps_cmd, f0, 0).allowed
    assert enf_dev.gate_command(menu_cmd, f0, 0).allowed

    # Non-DevilutionX engine rejected (Rule #11)
    enf_eng = IronmanEnforcer(engine_name="CustomHackEngine")
    res_eng = enf_eng.validate_frame(f0, 0)
    assert res_eng.phase == IronmanPhase.DISQUALIFIED and res_eng.violations[0].rule_id == 11


def test_rule6_difficulty_gate_warning_on_underleveled_diablo_kill_and_dq_on_entry() -> None:
    # A. Normal Diablo slain at clvl 12 (120,000 XP) -> warns without DQing legal Normal clear, then DQs Nightmare entry
    enf = IronmanEnforcer()
    assert enf.validate_frame(_make_valid_frame(diff=0, currlevel=0), 0).valid
    for lvl in range(1, 17):
        xp = lvl * 7_500
        f = _make_valid_frame(diff=0, currlevel=lvl, level=level_for_experience(xp), xp=xp)
        if lvl == 16:
            f.monsterData.add(index=1, name="Diablo", x=26, y=25, mode=MonsterMode.DEATH)
        res = enf.validate_frame(f, lvl)
        assert res.valid and not res.terminal

    assert enf.difficulties_beaten == 1
    assert len(enf.difficulty_gate_flags) == 1
    assert "DIFFICULTY_GATE_ISSUE" in enf.difficulty_gate_flags[0]
    assert any(v.severity == "WARNING" and v.rule_id == 6 for v in enf.violations)

    res_nm_dq = enf.validate_frame(
        _make_valid_frame(diff=1, currlevel=0, level=level_for_experience(120_000), xp=120_000),
        17,
    )
    assert not res_nm_dq.valid and res_nm_dq.terminal
    assert res_nm_dq.phase == IronmanPhase.DISQUALIFIED
    assert res_nm_dq.violations[0].rule_id == 6

    # B. Nightmare Diablo slain at clvl 23 (2,500,000 XP < Hell clvl 30 / 15,571,031 XP) -> warns, then DQs Hell entry
    enf2 = IronmanEnforcer()
    assert enf2.validate_frame(_make_valid_frame(diff=0, currlevel=0), 0).valid
    xp = DIFFICULTY_MIN_XP[Difficulty.NIGHTMARE]
    for lvl in range(1, 17):
        f = _make_valid_frame(diff=0, currlevel=lvl, level=level_for_experience(xp), xp=xp)
        if lvl == 16:
            f.monsterData.add(index=1, name="Diablo", x=26, y=25, mode=MonsterMode.DEATH)
        assert enf2.validate_frame(f, lvl).valid
    assert enf2.difficulty_gate_flags == []

    assert enf2.validate_frame(_make_valid_frame(diff=1, currlevel=0, level=20, xp=xp), 17).valid
    nm_xp = 2_500_000
    for lvl in range(1, 17):
        f = _make_valid_frame(diff=1, currlevel=lvl, level=level_for_experience(nm_xp), xp=nm_xp)
        if lvl == 16:
            f.monsterData.add(index=2, name="Diablo", x=26, y=25, mode=MonsterMode.DEATH)
        res_nm = enf2.validate_frame(f, 17 + lvl)
        assert res_nm.valid and not res_nm.terminal

    assert enf2.difficulties_beaten == 2
    assert len(enf2.difficulty_gate_flags) == 1 and "Hell" in enf2.difficulty_gate_flags[0]

    res_hell_dq = enf2.validate_frame(
        _make_valid_frame(diff=2, currlevel=0, level=level_for_experience(nm_xp), xp=nm_xp),
        34,
    )
    assert not res_hell_dq.valid and res_hell_dq.terminal and res_hell_dq.violations[0].rule_id == 6


def test_rule7_level_cap_xp_consistency_and_stat_caps() -> None:
    # 1. Level > 50 -> Rule #7 DQ
    enf_lvl = IronmanEnforcer()
    assert enf_lvl.validate_frame(_make_valid_frame(currlevel=0), 0).valid
    res_lvl = enf_lvl.validate_frame(_make_valid_frame(currlevel=1, level=51, xp=MAX_EXPERIENCE), 1)
    assert res_lvl.phase == IronmanPhase.DISQUALIFIED and res_lvl.violations[0].rule_id == 7

    # 2. XP > MAX_EXPERIENCE -> Rule #7 DQ
    enf_xp = IronmanEnforcer()
    assert enf_xp.validate_frame(_make_valid_frame(currlevel=0), 0).valid
    res_xp = enf_xp.validate_frame(_make_valid_frame(currlevel=1, level=50, xp=MAX_EXPERIENCE + 1), 1)
    assert res_xp.phase == IronmanPhase.DISQUALIFIED and res_xp.violations[0].rule_id == 7

    # 3. _pLevel inconsistent with ExpLvlsTbl -> Rule #7 DQ
    enf_cons = IronmanEnforcer()
    assert enf_cons.validate_frame(_make_valid_frame(currlevel=0), 0).valid
    res_cons = enf_cons.validate_frame(_make_valid_frame(currlevel=1, level=20, xp=1000), 1)
    assert res_cons.phase == IronmanPhase.DISQUALIFIED and res_cons.violations[0].rule_id == 7

    # 4. Warrior _pBaseVit > 100 (exceeds Warrior cap 100) -> Rule #7 DQ
    enf_stat = IronmanEnforcer()
    assert enf_stat.validate_frame(_make_valid_frame(currlevel=0), 0).valid
    f_stat = _make_valid_frame(currlevel=1, hero_class=HeroClass.WARRIOR)
    f_stat.playerData[0]._pBaseVit = 101
    res_stat = enf_stat.validate_frame(f_stat, 1)
    assert res_stat.phase == IronmanPhase.DISQUALIFIED and res_stat.violations[0].rule_id == 7


def test_rule11_rejects_simulator_in_official_mode_allows_in_simulator_mode() -> None:
    f0 = _make_valid_frame()
    enf_bad = IronmanEnforcer(mode=EnforcementMode.OFFICIAL, engine_name=SIMULATOR_ENGINE_NAME)
    res_bad = enf_bad.validate_frame(f0, 0)
    assert res_bad.phase == IronmanPhase.DISQUALIFIED and res_bad.violations[0].rule_id == 11

    enf_sim = IronmanEnforcer(mode=EnforcementMode.SIMULATOR, engine_name=SIMULATOR_ENGINE_NAME)
    res_ok = enf_sim.validate_frame(f0, 0)
    assert res_ok.valid and not res_ok.terminal

    for ok_fps in (100, 500):
        fps_cmd = command_pb2.Command()
        fps_cmd.setFPS.FPS = ok_fps
        assert enf_sim.gate_command(fps_cmd, f0, 0).allowed
    for bad_fps in (0, 19):
        bad_cmd = command_pb2.Command()
        bad_cmd.setFPS.FPS = bad_fps
        assert not enf_sim.gate_command(bad_cmd, f0, 0).allowed


def test_rule8_unidentified_item_metadata_leak_sanitization() -> None:
    raw = _make_valid_frame(currlevel=4)

    # 1. Unidentified magical ring on ground leaking prefix/suffix, cursed flags, and all _iPL* mods
    raw.itemData.append(
        data_pb2.ItemData(
            ID=10,
            _itype=ItemType.RING,
            _ix=26,
            _iy=25,
            _iIdentified=False,
            _iMagical=ItemQuality.MAGIC,
            _iName="Ring",
            _iIName="Ring of the Zodiac (Cursed)",
            _iClass=3,
            _iCurs=42,
            _iValue=1250,
            _iFlags=0x10,
            _iMiscId=ItemMiscId.IMISC_NONE,
            _iSpell=7,
            _iMinDam=2,
            _iMaxDam=5,
            _iAC=4,
            _iDurability=10,
            _iMaxDur=10,
            _iCharges=12,
            _iMaxCharges=12,
            _iPLDam=55,
            _iPLToHit=18,
            _iPLAC=40,
            _iPLStr=12,
            _iPLMag=-5,
            _iPLDex=8,
            _iPLVit=9,
            _iPLFR=25,
            _iPLLR=15,
            _iPLMR=10,
            _iPLMana=20,
            _iPLHP=30,
            _iPLDamMod=3,
            _iPLGetHit=-2,
            _iPLLight=2,
            _iSplLvlAdd=1,
            _iFMinDam=1,
            _iFMaxDam=6,
            _iLMinDam=2,
            _iLMaxDam=8,
            _iPrePower=14,
            _iSufPower=29,
            IDidx=112,
        )
    )
    raw.groundItemID.append(10)

    # 2. Unidentified unique sword in inventory (InvList) leaking unique name, fire damage, and charges
    raw.itemData.append(
        data_pb2.ItemData(
            ID=11,
            _itype=ItemType.SWORD,
            _ix=25,
            _iy=25,
            _iIdentified=False,
            _iMagical=ItemQuality.UNIQUE,
            _iName="Bastard Sword",
            _iIName="The Grandfather",
            _iValue=9999,
            _iFlags=0x04,
            _iMinDam=8,
            _iMaxDam=18,
            _iDurability=255,
            _iMaxDur=255,
            _iPLStr=5,
            _iFMinDam=3,
            _iFMaxDam=9,
            _iPrePower=1,
            IDidx=77,
        )
    )
    raw.playerData[0].InvList[0] = 11

    # 3. Unidentified cursed helm equipped in InvBody[HEAD] leaking negative PLAC (-1 sentinel trap & -30%)
    raw.itemData.append(
        data_pb2.ItemData(
            ID=12,
            _itype=ItemType.HELM,
            _ix=25,
            _iy=25,
            _iIdentified=False,
            _iMagical=ItemQuality.MAGIC,
            _iName="Helm",
            _iIName="Helm of Brittle",
            _iAC=7,
            _iDurability=5,
            _iMaxDur=10,
            _iPLAC=-30,
            _iPrePower=5,
        )
    )
    raw.playerData[0].InvBody[EquipSlot.HEAD] = 12

    # 4. Identified magical sword in InvBody[LEFTHAND] must keep ALL revealed stats intact
    raw.itemData.append(
        data_pb2.ItemData(
            ID=13,
            _itype=ItemType.SWORD,
            _ix=25,
            _iy=25,
            _iIdentified=True,
            _iMagical=ItemQuality.MAGIC,
            _iName="Short Sword",
            _iIName="King's Short Sword of Haste",
            _iValue=5000,
            _iFlags=0x02,
            _iMinDam=2,
            _iMaxDam=6,
            _iDurability=24,
            _iMaxDur=24,
            _iPLDam=85,
            _iPLToHit=78,
            _iPrePower=3,
            _iSufPower=12,
        )
    )
    raw.playerData[0].InvBody[EquipSlot.LEFTHAND] = 13

    # 5. Normal white Sword (DevilutionX sets _iIdentified=False and -1 sentinels on _iPL*) must retain base stats & NOT trigger leak count
    raw.itemData.append(
        data_pb2.ItemData(
            ID=14,
            _itype=ItemType.SWORD,
            _ix=25,
            _iy=25,
            _iIdentified=False,
            _iMagical=ItemQuality.NORMAL,
            _iName="Club",
            _iIName="",
            _iValue=-1,
            _iMinDam=1,
            _iMaxDam=6,
            _iDurability=20,
            _iMaxDur=20,
            _iFlags=-1,
            _iPrePower=-1,
            _iSufPower=-1,
            _iPLDam=-1,
            _iPLToHit=-1,
            _iPLAC=-1,
            _iPLStr=-1,
        )
    )
    raw.playerData[0].InvList[1] = 14

    # 6. Normal Potion/Scroll in belt (SpdList) keeps _iMiscId and _iSpell
    raw.itemData.append(
        data_pb2.ItemData(
            ID=15,
            _itype=ItemType.MISC,
            _ix=25,
            _iy=25,
            _iIdentified=False,
            _iMagical=ItemQuality.NORMAL,
            _iName="Scroll of Identify",
            _iMiscId=ItemMiscId.IMISC_SCROLL,
            _iSpell=SpellID.IDENTIFY,
            _iFlags=-1,
            _iPrePower=-1,
            _iSufPower=-1,
        )
    )
    raw.playerData[0].SpdList[0] = 15

    # 7. Unidentified magical amulet on cursor (HoldItem) leaking resists & light radius
    raw.itemData.append(
        data_pb2.ItemData(
            ID=17,
            _itype=ItemType.AMULET,
            _ix=25,
            _iy=25,
            _iIdentified=False,
            _iMagical=ItemQuality.MAGIC,
            _iName="Amulet",
            _iIName="Amber Amulet of Brilliance",
            _iValue=2100,
            _iFlags=0x08,
            _iPLLR=35,
            _iPLLight=4,
            _iPrePower=11,
        )
    )
    raw.playerData[0].HoldItem = 17

    # 8. Store item unidentified price remains intact for town shop quotes while hidden affixes are stripped
    raw.itemData.append(
        data_pb2.ItemData(
            ID=16,
            _itype=ItemType.BOW,
            _ix=25,
            _iy=25,
            _iIdentified=False,
            _iMagical=ItemQuality.MAGIC,
            _iName="Long Bow",
            _iIName="Savage Long Bow",
            _iValue=800,
            _iPLDam=45,
            _iPrePower=8,
        )
    )
    raw.storeItems.append(16)

    san, rep = sanitize_frame(raw)
    assert rep.masked_unidentified_items == 5  # IDs 10, 11, 12, 16, 17 (not 13, 14, or 15)
    san_by_id = {it.ID: it for it in san.itemData}

    # Check unidentified ground ring (ID 10)
    r = san_by_id[10]
    assert r._iName == "Ring" and r._iIName == ""
    assert r._iClass == 3 and r._iCurs == 42 and r.IDidx == 112 and r._ix == 26 and r._iy == 25
    assert r._iPrePower == -1 and r._iSufPower == -1
    assert r._iFlags == 0 and r._iPLDam == 0 and r._iPLToHit == 0 and r._iPLAC == 0
    assert r._iPLStr == 0 and r._iPLMag == 0 and r._iPLDex == 0 and r._iPLVit == 0
    assert r._iPLFR == 0 and r._iPLLR == 0 and r._iPLMR == 0
    assert r._iPLMana == 0 and r._iPLHP == 0 and r._iPLDamMod == 0 and r._iPLGetHit == 0 and r._iPLLight == 0
    assert r._iSplLvlAdd == 0 and r._iFMinDam == 0 and r._iFMaxDam == 0 and r._iLMinDam == 0 and r._iLMaxDam == 0
    assert r._iValue == -1 and r._iAC == -1 and r._iMinDam == -1 and r._iMaxDam == -1
    assert r._iDurability == -1 and r._iMaxDur == -1 and r._iCharges == -1 and r._iMaxCharges == -1
    assert r._iSpell == 0

    # Check unidentified unique (ID 11), cursed helm (ID 12), and HoldItem amulet (ID 17)
    u = san_by_id[11]
    assert u._iIName == "" and u._iMagical == ItemQuality.UNIQUE and not u._iIdentified
    assert u._iPrePower == -1 and u._iFlags == 0 and u._iPLStr == 0 and u._iFMinDam == 0 and u._iValue == -1
    assert san_by_id[12]._iIName == "" and san_by_id[12]._iPLAC == 0 and san_by_id[12]._iAC == -1
    assert san_by_id[17]._iIName == "" and san_by_id[17]._iPLLR == 0 and san_by_id[17]._iPLLight == 0 and san_by_id[17]._iFlags == 0 and san_by_id[17]._iValue == -1

    # Check identified magic sword (ID 13) untouched
    ident = san_by_id[13]
    assert ident._iIName == "King's Short Sword of Haste" and ident._iPLDam == 85 and ident._iPLToHit == 78
    assert ident._iPrePower == 3 and ident._iSufPower == 12 and ident._iValue == 5000

    # Check normal white club (ID 14) and belt scroll (ID 15) retain wire contract & base fields
    club = san_by_id[14]
    assert club._iName == "Club" and club._iMinDam == 1 and club._iMaxDam == 6
    assert club._iDurability == 20 and club._iMaxDur == 20 and club._iPLDam == 0
    assert san_by_id[15]._iMiscId == ItemMiscId.IMISC_SCROLL and san_by_id[15]._iSpell == SpellID.IDENTIFY

    # Check store item retains purchase price _iValue while stripping hidden affixes
    store_bow = san_by_id[16]
    assert store_bow._iValue == 800 and store_bow._iIName == "" and store_bow._iPLDam == 0 and store_bow._iPrePower == -1

    # Ensure raw_frame was NOT mutated
    raw_ring = next(it for it in raw.itemData if it.ID == 10)
    assert raw_ring._iIName == "Ring of the Zodiac (Cursed)" and raw_ring._iPLDam == 55 and raw_ring._iPrePower == 14


def test_p1_cross_difficulty_repeat_unique_allowed_and_provenance_dupes_caught() -> None:
    """Legal repeat drops across difficulties & unidentified uniques pass; dupes/unpaid buys DQ (Rule #7)."""
    from dait.constants import DIABLO_BOSS_NAME, Difficulty, MonsterMode, StoreOption, level_for_experience

    enf = IronmanEnforcer()
    assert enf.validate_frame(_make_valid_frame(currlevel=0), 0).valid

    # 1) Legal paid vendor purchase in PRE_NORMAL_TOWN (even with re-allocated ID)
    f_vnd0 = _make_valid_frame(currlevel=0)
    f_vnd0.stextflag = StoreOption.BUYBASIC
    f_vnd0.itemData.append(
        data_pb2.ItemData(ID=90, _itype=ItemType.SWORD, _iName="Short Sword", _iValue=50, _iDurability=20, _iMaxDur=20)
    )
    f_vnd0.storeItems.append(90)
    assert enf.validate_frame(f_vnd0, 1).valid

    f_vnd1 = _make_valid_frame(currlevel=0)
    f_vnd1.stextflag = StoreOption.BUYBASIC
    f_vnd1.playerData[0]._pGold = 50
    f_vnd1.itemData.append(
        data_pb2.ItemData(ID=91, _itype=ItemType.SWORD, _iName="Short Sword", _iValue=50, _iDurability=20, _iMaxDur=20)
    )
    f_vnd1.playerData[0].InvList[0] = 91
    assert enf.validate_frame(f_vnd1, 2).valid

    # 2) Two unidentified Unique Rings picked up from ground (re-allocated IDs) + Harlequin Crest in Normal
    xp_nm = 1_025_154
    lvl_nm = level_for_experience(xp_nm)
    tick = 3

    def _with_gear(frame, *, has_rings: bool = False, has_normal_crest: bool = False):
        frame.playerData[0]._pGold = 50
        frame.playerData[0]._pExperience = xp_nm
        frame.playerData[0]._pLevel = lvl_nm
        frame.itemData.append(
            data_pb2.ItemData(ID=91, _itype=ItemType.SWORD, _iName="Short Sword", _iValue=50, _iDurability=20, _iMaxDur=20)
        )
        frame.playerData[0].InvList[0] = 91
        if has_rings:
            frame.itemData.extend([
                data_pb2.ItemData(ID=501, _itype=ItemType.RING, _iMagical=ItemQuality.UNIQUE, _iIdentified=False, _iName="Ring"),
                data_pb2.ItemData(ID=503, _itype=ItemType.RING, _iMagical=ItemQuality.UNIQUE, _iIdentified=False, _iName="Ring"),
            ])
            frame.playerData[0].InvBody[EquipSlot.LEFTRING] = 501
            frame.playerData[0].InvBody[EquipSlot.RIGHTRING] = 503
        if has_normal_crest:
            frame.itemData.append(
                data_pb2.ItemData(
                    ID=201,
                    _itype=ItemType.HELM,
                    _iMagical=ItemQuality.UNIQUE,
                    _iIdentified=True,
                    _iName="Cap",
                    _iIName="Harlequin Crest",
                    _iDurability=15,
                    _iMaxDur=15,
                )
            )
            frame.playerData[0].InvBody[EquipSlot.HEAD] = 201
        return frame

    # Floor 1: pick up two unidentified unique rings from ground
    f_r1_drop = _with_gear(_make_valid_frame(currlevel=1))
    f_r1_drop.itemData.append(
        data_pb2.ItemData(ID=500, _itype=ItemType.RING, _iMagical=ItemQuality.UNIQUE, _iIdentified=False, _iName="Ring")
    )
    f_r1_drop.groundItemID.append(500)
    assert enf.validate_frame(f_r1_drop, tick).valid
    tick += 1

    f_r1_pick = _with_gear(_make_valid_frame(currlevel=1))
    f_r1_pick.itemData.append(
        data_pb2.ItemData(ID=501, _itype=ItemType.RING, _iMagical=ItemQuality.UNIQUE, _iIdentified=False, _iName="Ring")
    )
    f_r1_pick.playerData[0].InvBody[EquipSlot.LEFTRING] = 501
    # Also drop 2nd unidentified unique ring on ground
    f_r1_pick.itemData.append(
        data_pb2.ItemData(ID=502, _itype=ItemType.RING, _iMagical=ItemQuality.UNIQUE, _iIdentified=False, _iName="Ring")
    )
    f_r1_pick.groundItemID.append(502)
    assert enf.validate_frame(f_r1_pick, tick).valid
    tick += 1

    f_r2_pick = _with_gear(_make_valid_frame(currlevel=1), has_rings=True)
    assert enf.validate_frame(f_r2_pick, tick).valid
    tick += 1

    for lvl in range(2, 17):
        fd = _with_gear(_make_valid_frame(currlevel=lvl), has_rings=True, has_normal_crest=(lvl > 5))
        if lvl == 5:
            fd.itemData.append(
                data_pb2.ItemData(
                    ID=200,
                    _itype=ItemType.HELM,
                    _iMagical=ItemQuality.UNIQUE,
                    _iIdentified=True,
                    _iName="Cap",
                    _iIName="Harlequin Crest",
                    _iDurability=15,
                    _iMaxDur=15,
                )
            )
            fd.groundItemID.append(200)
            assert enf.validate_frame(fd, tick).valid
            tick += 1
            fd_pick = _with_gear(_make_valid_frame(currlevel=5), has_rings=True, has_normal_crest=True)
            assert enf.validate_frame(fd_pick, tick).valid
            tick += 1
            continue
        if lvl == 16:
            fd.monsterData.append(
                data_pb2.MonsterData(index=1, name=DIABLO_BOSS_NAME, mode=MonsterMode.DEATH, unique=True)
            )
        assert enf.validate_frame(fd, tick).valid
        tick += 1

    # 3) Legal Nightmare transition + repeat Harlequin Crest ground drop & pickup in Nightmare Cathedral
    fnm_town = _with_gear(_make_valid_frame(currlevel=0), has_rings=True, has_normal_crest=True)
    fnm_town.gnDifficulty = Difficulty.NIGHTMARE
    res_town = enf.validate_frame(fnm_town, tick)
    tick += 1
    assert res_town.valid and res_town.phase == IronmanPhase.POST_NORMAL_TOWN

    fnm_l1_drop = _with_gear(_make_valid_frame(currlevel=1), has_rings=True, has_normal_crest=True)
    fnm_l1_drop.gnDifficulty = Difficulty.NIGHTMARE
    fnm_l1_drop.itemData.append(
        data_pb2.ItemData(
            ID=400,
            _itype=ItemType.HELM,
            _iMagical=ItemQuality.UNIQUE,
            _iIdentified=True,
            _iName="Cap",
            _iIName="Harlequin Crest",
            _iDurability=15,
            _iMaxDur=15,
        )
    )
    fnm_l1_drop.groundItemID.append(400)
    res_nm_drop = enf.validate_frame(fnm_l1_drop, tick)
    tick += 1
    assert res_nm_drop.valid and res_nm_drop.phase == IronmanPhase.NIGHTMARE_DESCENT

    fnm_l1_pick = _with_gear(_make_valid_frame(currlevel=1), has_rings=True, has_normal_crest=True)
    fnm_l1_pick.gnDifficulty = Difficulty.NIGHTMARE
    fnm_l1_pick.itemData.append(
        data_pb2.ItemData(
            ID=401,
            _itype=ItemType.HELM,
            _iMagical=ItemQuality.UNIQUE,
            _iIdentified=True,
            _iName="Cap",
            _iIName="Harlequin Crest",
            _iDurability=15,
            _iMaxDur=15,
        )
    )
    fnm_l1_pick.playerData[0].InvList[1] = 401
    assert enf.validate_frame(fnm_l1_pick, tick).valid

    # 4) Ground-pickup dupe when item STILL remains on groundItemID -> DQ Rule #7
    e_gd = IronmanEnforcer()
    assert e_gd.validate_frame(_make_valid_frame(currlevel=0), 0).valid
    fg1 = _make_valid_frame(currlevel=1)
    fg1.itemData.append(data_pb2.ItemData(ID=600, _itype=ItemType.RING, _iName="Ring"))
    fg1.groundItemID.append(600)
    assert e_gd.validate_frame(fg1, 1).valid
    fg2 = _make_valid_frame(currlevel=1)
    fg2.itemData.extend([
        data_pb2.ItemData(ID=600, _itype=ItemType.RING, _iName="Ring"),
        data_pb2.ItemData(ID=601, _itype=ItemType.RING, _iName="Ring"),
    ])
    fg2.groundItemID.append(600)
    fg2.playerData[0].InvList[0] = 601
    res_gd = e_gd.validate_frame(fg2, 2)
    assert res_gd.phase == IronmanPhase.DISQUALIFIED and res_gd.violations[0].rule_id == 7

    # 5) Inventory item cloning -> DQ Rule #7
    e_inv = IronmanEnforcer()
    fi0 = _make_valid_frame(currlevel=0)
    fi0.itemData.append(data_pb2.ItemData(ID=700, _itype=ItemType.SWORD, _iName="Short Sword"))
    fi0.playerData[0].InvList[0] = 700
    assert e_inv.validate_frame(fi0, 0).valid
    fi1 = _make_valid_frame(currlevel=0)
    fi1.itemData.extend([
        data_pb2.ItemData(ID=700, _itype=ItemType.SWORD, _iName="Short Sword"),
        data_pb2.ItemData(ID=701, _itype=ItemType.SWORD, _iName="Short Sword"),
    ])
    fi1.playerData[0].InvList[0] = 700
    fi1.playerData[0].InvList[1] = 701
    res_inv = e_inv.validate_frame(fi1, 1)
    assert res_inv.phase == IronmanPhase.DISQUALIFIED and res_inv.violations[0].rule_id == 7

    # 6) Unpaid Town vendor dupe -> DQ Rule #7
    e_vnd = IronmanEnforcer()
    assert e_vnd.validate_frame(_make_valid_frame(currlevel=0), 0).valid
    fv1 = _make_valid_frame(currlevel=0)
    fv1.stextflag = StoreOption.BUYBASIC
    fv1.itemData.append(data_pb2.ItemData(ID=800, _itype=ItemType.SWORD, _iName="Short Sword", _iValue=50))
    fv1.storeItems.append(800)
    assert e_vnd.validate_frame(fv1, 1).valid
    fv2 = _make_valid_frame(currlevel=0)
    fv2.stextflag = StoreOption.BUYBASIC
    fv2.itemData.append(data_pb2.ItemData(ID=801, _itype=ItemType.SWORD, _iName="Short Sword", _iValue=50))
    fv2.playerData[0].InvList[0] = 801
    res_vnd = e_vnd.validate_frame(fv2, 2)
    assert res_vnd.phase == IronmanPhase.DISQUALIFIED and res_vnd.violations[0].rule_id == 7


def test_p1_town_window_single_session_tick_cap_and_transition_state_hash() -> None:
    """Town windows enforce tick caps & single-session locks; difficulty transitions verify state hashes."""
    from dait.constants import DIABLO_BOSS_NAME, Difficulty, MonsterMode, level_for_experience

    # 1) Town window tick cap -> DQ Rule #2
    e_cap = IronmanEnforcer(max_town_window_ticks=3)
    for tick in range(3):
        assert e_cap.validate_frame(_make_valid_frame(currlevel=0), tick).valid
    res_cap = e_cap.validate_frame(_make_valid_frame(currlevel=0), 3)
    assert res_cap.phase == IronmanPhase.DISQUALIFIED and res_cap.violations[0].rule_id == 2
    assert "exceeded tick cap" in res_cap.violations[0].detail

    # 2) Single-session lock on town window resume + closed town window -> DQ Rule #2
    e_lock = IronmanEnforcer(
        resume_phase=IronmanPhase.POST_NORMAL_TOWN,
        resume_difficulty=Difficulty.NIGHTMARE,
        resume_killed_difficulties={Difficulty.NORMAL},
        resume_town_window_sessions={IronmanPhase.POST_NORMAL_TOWN: 1},
    )
    viol_lock = e_lock.register_session_resume(IronmanPhase.POST_NORMAL_TOWN, frame_index=10)
    assert viol_lock is not None and viol_lock.rule_id == 2
    assert e_lock.phase == IronmanPhase.DISQUALIFIED

    e_closed = IronmanEnforcer()
    assert e_closed.validate_frame(_make_valid_frame(currlevel=0), 0).valid
    assert e_closed.validate_frame(_make_valid_frame(currlevel=1), 1).valid
    assert IronmanPhase.PRE_NORMAL_TOWN in e_closed.closed_town_windows
    viol_closed = e_closed.register_session_resume(IronmanPhase.PRE_NORMAL_TOWN, frame_index=2)
    assert viol_closed is not None and viol_closed.rule_id == 2
    assert e_closed.phase == IronmanPhase.DISQUALIFIED

    # 3) Valid Normal -> Nightmare transition with renumbered item IDs preserves character-state hash
    xp_nm = 1_025_154
    lvl_nm = level_for_experience(xp_nm)

    def _build_l16_or_nm_frame(*, currlevel: int, difficulty: int, sword_id: int, gold: int = 100, dur: int = 20, max_hp: int | None = None):
        fr = _make_valid_frame(currlevel=currlevel)
        fr.gnDifficulty = difficulty
        fr.playerData[0]._pExperience = xp_nm
        fr.playerData[0]._pLevel = lvl_nm
        fr.playerData[0]._pGold = gold
        if max_hp is not None:
            fr.playerData[0]._pMaxHP = max_hp
            fr.playerData[0]._pHitPoints = min(fr.playerData[0]._pHitPoints, max_hp)
        fr.itemData.append(
            data_pb2.ItemData(ID=sword_id, _itype=ItemType.SWORD, _iName="Short Sword", _iDurability=dur, _iMaxDur=20)
        )
        fr.playerData[0].InvBody[EquipSlot.LEFTHAND] = sword_id
        return fr

    enf = IronmanEnforcer()
    f0 = _make_valid_frame(currlevel=0)
    f0.itemData.append(data_pb2.ItemData(ID=10, _itype=ItemType.SWORD, _iName="Short Sword", _iDurability=20, _iMaxDur=20))
    f0.playerData[0].InvBody[EquipSlot.LEFTHAND] = 10
    assert enf.validate_frame(f0, 0).valid

    last_l16 = None
    for lvl in range(1, 17):
        fd = _build_l16_or_nm_frame(currlevel=lvl, difficulty=Difficulty.NORMAL, sword_id=10)
        if lvl == 16:
            fd.monsterData.append(
                data_pb2.MonsterData(index=1, name=DIABLO_BOSS_NAME, mode=MonsterMode.DEATH, unique=True)
            )
            last_l16 = fd
        assert enf.validate_frame(fd, lvl).valid

    expected_hash = compute_character_state_hash(last_l16)
    fnm = _build_l16_or_nm_frame(currlevel=0, difficulty=Difficulty.NIGHTMARE, sword_id=999)
    assert compute_character_state_hash(fnm) == expected_hash
    res_nm = enf.validate_frame(fnm, 17)
    assert res_nm.valid and res_nm.phase == IronmanPhase.POST_NORMAL_TOWN
    assert len(enf.transition_hashes) == 1 and enf.transition_hashes[0]["state_hash"] == expected_hash
    ckpt = enf.export_transition_checkpoint()
    assert ckpt["expected_state_hash"] == expected_hash
    assert ckpt["phase"] == IronmanPhase.POST_NORMAL_TOWN.value

    # 4) CHARACTER_STATE_HASH_MISMATCH (Rule #5) on altered gold, durability, MaxHP, or gear across transition
    tamper_cases = [
        ("gold", _build_l16_or_nm_frame(currlevel=0, difficulty=Difficulty.NIGHTMARE, sword_id=999, gold=250)),
        ("durability", _build_l16_or_nm_frame(currlevel=0, difficulty=Difficulty.NIGHTMARE, sword_id=999, dur=10)),
        ("max_hp", _build_l16_or_nm_frame(currlevel=0, difficulty=Difficulty.NIGHTMARE, sword_id=999, max_hp=6400)),
        ("gear", _build_l16_or_nm_frame(currlevel=0, difficulty=Difficulty.NIGHTMARE, sword_id=999)),
    ]
    # Remove sword on "gear" tamper
    tamper_cases[3][1].playerData[0].InvBody[EquipSlot.LEFTHAND] = -1
    tamper_cases[3][1].itemData.clear()

    for label, bad_frame in tamper_cases:
        e_res = IronmanEnforcer(
            resume_phase=IronmanPhase.NORMAL_DESCENT,
            resume_difficulty=Difficulty.NORMAL,
            resume_max_depth=16,
            resume_killed_difficulties={Difficulty.NORMAL},
            resume_expected_state_hash=expected_hash,
        )
        res_bad = e_res.validate_frame(bad_frame, 0)
        assert res_bad.phase == IronmanPhase.DISQUALIFIED, label
        assert res_bad.violations[0].rule_id == 5, label
        assert "CHARACTER_STATE_HASH_MISMATCH" in res_bad.violations[0].detail, label


def test_nightmare_gate_reopen_exception_and_anti_tamper() -> None:
    """Slaying Nightmare Diablo below clvl 30 permits a state-hash-verified Nightmare remake
    with zero town services to reach clvl 30 before entering Hell."""
    from dait.constants import DIFFICULTY_MIN_XP
    from dait.rules.enforcer import compute_character_state_hash

    # Start in Nightmare L16 right after slaying Nightmare Diablo at clvl 29 (below Hell gate)
    nm_l16 = _make_valid_frame(currlevel=16, diff=Difficulty.NIGHTMARE, level=29, xp=14_000_000, gold=500)
    nm_l16.monsterData.add(index=1, name="Diablo", x=26, y=25, mode=MonsterMode.DEATH)

    enf = IronmanEnforcer(
        resume_phase=IronmanPhase.NIGHTMARE_DESCENT,
        resume_difficulty=Difficulty.NIGHTMARE,
        resume_max_depth=32,
        resume_killed_difficulties={Difficulty.NORMAL},
    )
    res_kill = enf.validate_frame(nm_l16, 1)
    assert res_kill.valid
    assert Difficulty.NIGHTMARE in enf.diablo_killed_difficulties
    assert len(enf.difficulty_gate_flags) == 1
    expected_hash = compute_character_state_hash(nm_l16)

    # 1) Reopen Nightmare at Town (lvl=0) with matching character state -> NIGHTMARE_GATE_REOPEN_TOWN
    reopen_town = _make_valid_frame(currlevel=0, diff=Difficulty.NIGHTMARE, level=29, xp=14_000_000, gold=500)
    res_reopen = enf.validate_frame(reopen_town, 2)
    assert res_reopen.valid
    assert res_reopen.phase == IronmanPhase.NIGHTMARE_GATE_REOPEN_TOWN
    assert enf.nightmare_gate_reopens == 1

    # 2) Town services are strictly blocked during NIGHTMARE_GATE_REOPEN_TOWN
    from dait.sdk import cmd_talk

    gate_talk = enf.gate_command(cmd_talk(55, 55), reopen_town, 2)
    assert not gate_talk.allowed and gate_talk.violation is not None and gate_talk.violation.rule_id == 2

    # 3) Entering Caves shortcut (L9) transitions cleanly back into NIGHTMARE_DESCENT
    nm_l9 = _make_valid_frame(currlevel=9, diff=Difficulty.NIGHTMARE, level=29, xp=14_000_000, gold=500)
    res_l9 = enf.validate_frame(nm_l9, 3)
    assert res_l9.valid
    assert res_l9.phase == IronmanPhase.NIGHTMARE_DESCENT

    # 4) Once clvl 30 is reached, transitioning to Hell Town (POST_NIGHTMARE_TOWN) succeeds
    nm_l9_lvl30 = _make_valid_frame(
        currlevel=9,
        diff=Difficulty.NIGHTMARE,
        level=30,
        xp=DIFFICULTY_MIN_XP[Difficulty.HELL],
        gold=500,
    )
    assert enf.validate_frame(nm_l9_lvl30, 4).valid
    hell_town = _make_valid_frame(
        currlevel=0,
        diff=Difficulty.HELL,
        level=30,
        xp=DIFFICULTY_MIN_XP[Difficulty.HELL],
        gold=500,
    )
    res_hell = enf.validate_frame(hell_town, 5)
    assert res_hell.valid
    assert res_hell.phase == IronmanPhase.POST_NIGHTMARE_TOWN

    # 5) Tampering with character state (e.g. trainer gold/XP edit) across Nightmare Gate-Reopen -> DQ
    bad_reopen = _make_valid_frame(currlevel=0, diff=Difficulty.NIGHTMARE, level=29, xp=14_000_000, gold=9999)
    enf_tamper = IronmanEnforcer(
        resume_phase=IronmanPhase.NIGHTMARE_DESCENT,
        resume_difficulty=Difficulty.NIGHTMARE,
        resume_max_depth=32,
        resume_killed_difficulties={Difficulty.NORMAL, Difficulty.NIGHTMARE},
        resume_expected_state_hash=expected_hash,
    )
    res_bad = enf_tamper.validate_frame(bad_reopen, 0)
    assert res_bad.phase == IronmanPhase.DISQUALIFIED
    assert any("CHARACTER_STATE_HASH_MISMATCH" in v.detail for v in res_bad.violations)

