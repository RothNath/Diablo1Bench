"""Tests for DevilutionX wire parity, latency, pack AI, and geometry in InteractiveDAPIServer."""

from __future__ import annotations

from dait.constants import (
    HeroClass,
    ItemMiscId,
    ItemType,
    MonsterMode,
    ObjectId,
    PlayerMode,
    SpellID,
    SpellType,
    raw_to_display_hp,
)
from dait.sdk import (
    cmd_cast_xy,
    cmd_get_item,
    cmd_move,
    cmd_operate_object,
    cmd_set_spell,
    cmd_use_belt_item,
)
from dait.simulator.interactive_sim import InteractiveDAPIServer


def test_sim_defaults_to_realistic_and_door_wire_parity() -> None:
    sim = InteractiveDAPIServer(seed=42, hero_class=HeroClass.WARRIOR, max_ticks=500)
    assert sim.realistic is True
    sim.start_sync()

    # Descend to L1 and stand next to the first closed door
    sim._descend_to(1)
    fmap = sim._current_floor()
    door = next(o for o in fmap.objects if o.otype in {ObjectId.OBJ_L1LDOOR, ObjectId.OBJ_L1RDOOR} and o.door_state == 0)
    sim.px, sim.py = door.x - 1, door.y
    if (sim.px, sim.py) in fmap.solid:
        sim.px, sim.py = door.x, door.y - 1
    sim.futx, sim.futy = sim.px, sim.py

    frame = sim.build_frame()
    od = next(o for o in frame.objectData if o.index == door.index)
    # DevilutionX wire parity: ObjectData.solid is False on doors, doorState==0, dPiece.solid is True
    assert od.solid is False
    assert od.doorState == 0
    assert od.selectable is True
    dp = next(t for t in frame.dPiece if t.x == door.x and t.y == door.y)
    assert dp.solid is True

    # 2-tick dispatch latency: tick 1 queues operateObject (door still closed)
    f1 = sim.step_sync([cmd_operate_object(door.index)])
    assert f1 is not None
    assert door.door_state == 0

    # Tick 2 decrements delay -> executes on tick 3 (or 2nd step after queue)
    f2 = sim.step_sync([])
    assert f2 is not None
    f3 = sim.step_sync([])
    assert f3 is not None
    assert door.door_state == 1
    dp_open = next(t for t in f3.dPiece if t.x == door.x and t.y == door.y)
    assert dp_open.solid is False


def test_sim_queued_action_overwritten_by_next_tick_move() -> None:
    sim = InteractiveDAPIServer(seed=42, hero_class=HeroClass.WARRIOR, max_ticks=500)
    sim.start_sync()
    sim._descend_to(1)
    fmap = sim._current_floor()
    door = next(o for o in fmap.objects if o.otype in {ObjectId.OBJ_L1LDOOR, ObjectId.OBJ_L1RDOOR} and o.door_state == 0)
    sim.px, sim.py = door.x - 1, door.y
    if (sim.px, sim.py) in fmap.solid:
        sim.px, sim.py = door.x, door.y - 1

    # Queue operateObject on tick 1, then immediately overwrite with move on tick 2 (the real DevilutionX trap!)
    sim.step_sync([cmd_operate_object(door.index)])
    sim.step_sync([cmd_move(sim.px - 1, sim.py)])
    sim.step_sync([])
    sim.step_sync([])
    # Door should NOT have opened because move overwrote the queued operateObject
    assert door.door_state == 0


def test_sim_belt_scroll_requires_castxy_not_usebeltitem() -> None:
    sim = InteractiveDAPIServer(seed=42, hero_class=HeroClass.WARRIOR, max_ticks=500)
    sim.start_sync()
    sim.hp = 20
    sc = sim._alloc_item(
        name="Scroll of Healing",
        itype=ItemType.MISC,
        misc_id=ItemMiscId.IMISC_SCROLL,
        spell=SpellID.HEALING,
        value=50,
    )
    sim.spd_list[0] = sc.id

    # Authentic DevilutionX: useBeltItem does NOT cast or consume a scroll
    f1 = sim.step_sync([cmd_use_belt_item(0)])
    assert f1 is not None
    assert sim.spd_list[0] == sc.id
    assert raw_to_display_hp(f1.playerData[0]._pHitPoints) == 20

    # Casting via setSpell(..., SCROLL) + castXY enters PM_SPELL and resolves after 12 ticks
    sim.step_sync([cmd_set_spell(int(SpellID.HEALING), int(SpellType.SCROLL))])
    f_cast = sim.step_sync([cmd_cast_xy(sim.px, sim.py)])
    assert f_cast is not None
    assert f_cast.playerData[0]._pmode == PlayerMode.PM_SPELL
    assert sim.spd_list[0] == sc.id  # not yet consumed mid-cast

    for _ in range(13):
        sim.step_sync([])
    assert sim.spd_list[0] == -1
    assert sim.hp > 20


def test_sim_gold_pickup_merges_into_existing_stack() -> None:
    sim = InteractiveDAPIServer(seed=42, hero_class=HeroClass.WARRIOR, max_ticks=500)
    sim.start_sync()
    sim._descend_to(1)
    fmap = sim._current_floor()
    start_gold = sim.gold

    g1 = sim._alloc_item(name="Gold", itype=ItemType.GOLD, value=50, x=sim.px, y=sim.py)
    g2 = sim._alloc_item(name="Gold", itype=ItemType.GOLD, value=75, x=sim.px, y=sim.py)
    fmap.ground_items.extend([g1.id, g2.id])

    # Pick up first gold pile (2-tick latency)
    sim.step_sync([cmd_get_item(g1.id)])
    sim.step_sync([])
    sim.step_sync([])
    assert g1.id not in fmap.ground_items
    assert g1.id in sim.inv_list
    assert sim.gold == start_gold + 50

    # Pick up second gold pile -> merges into g1 without adding g2.id to inv_list
    sim.step_sync([cmd_get_item(g2.id)])
    sim.step_sync([])
    sim.step_sync([])
    assert g2.id not in fmap.ground_items
    assert g2.id not in sim.inv_list
    assert sim.gold == start_gold + 125
    assert sim.items[g1.id].value == 125


def test_sim_pack_chain_aggro_flanking_and_pillars() -> None:
    sim = InteractiveDAPIServer(seed=42, hero_class=HeroClass.WARRIOR, max_ticks=500)
    sim.start_sync()
    sim._descend_to(1)
    fmap = sim._current_floor()

    # Verify Cathedral L1 has pillar obstacles inside Room 2 (23..34, 7..20)
    room2_pillars = [
        (x, y)
        for x in range(25, 33)
        for y in range(9, 19)
        if (x, y) in fmap.solid
    ]
    assert len(room2_pillars) >= 4

    # Verify pack chain-aggro: waking one Fallen in Room 2 wakes its Room 2 packmates
    fallen = [m for m in fmap.monsters if "fallen" in m.name.lower() and 23 <= m.x <= 34 and 7 <= m.y <= 20]
    assert len(fallen) >= 2
    assert len({m.pack_id for m in fallen}) == 1
    for m in fmap.monsters:
        m.awake = False
    # Place player in LOS of the first Fallen
    lead = fallen[0]
    sim.px, sim.py = lead.x - 1, lead.y
    if (sim.px, sim.py) in fmap.solid:
        sim.px, sim.py = lead.x, lead.y - 1
    sim._step_monsters()
    assert lead.awake is True
    assert all(m.awake for m in fallen)

    # Verify melee flanking: a monster directly behind an ally sidesteps instead of stalling
    sim.px, sim.py = 13, 13
    m1, m2 = fallen[0], fallen[1]
    m1.x, m1.y = 14, 13
    m2.x, m2.y = 15, 13
    m1.awake = m2.awake = True
    m1.mode = m2.mode = MonsterMode.STAND
    m1.flee_ticks = m2.flee_ticks = 0
    sim.tick = 10  # matches move_mod == 10
    sim._step_monsters()
    assert (m2.x, m2.y) != (15, 13)
    assert max(abs(m2.x - sim.px), abs(m2.y - sim.py)) <= 2


def test_jarulf_item_drops_qlvl_racks_cursed_and_uniques() -> None:
    """Verify Jarulf 3.1-3.8 qlvl gating, Weapon Rack / Armor Stand drops, cursed affixes, and unique dedup."""
    import random
    from dait.constants import ItemQuality, WEAPON_ITEM_TYPES
    from dait.simulator.item_drops import (
        BASE_ITEMS,
        compute_ilvl,
        generate_consumable_kwargs,
        generate_container_drops,
        generate_equipment_kwargs,
    )

    assert compute_ilvl(1, 0) == 1
    assert compute_ilvl(4, 1) == 19
    assert compute_ilvl(4, 2) == 30

    base_qlvl = {b.name: b.qlvl for b in BASE_ITEMS}
    rng = random.Random(12345)

    # 1. ilvl=1 strictly respects qlvl <= 1 and never drops high-level staves/books
    for _ in range(400):
        kw = generate_equipment_kwargs(rng, ilvl=1, x=1, y=1, onlygood=False, allow_unique=False)
        assert base_qlvl[kw["name"]] <= 1
        if kw["itype"] == ItemType.STAFF and kw.get("spell"):
            assert kw["spell"] in {SpellID.FIREBOLT, SpellID.CHARGED_BOLT, SpellID.HOLY_BOLT, SpellID.HEALING}
    for _ in range(200):
        ckw = generate_consumable_kwargs(rng, ilvl=1, x=1, y=1)
        if ckw.get("misc_id") == ItemMiscId.IMISC_BOOK:
            assert ckw["spell"] in {SpellID.FIREBOLT, SpellID.CHARGED_BOLT, SpellID.HOLY_BOLT, SpellID.HEALING}

    # 2. Weapon Racks drop diverse weapons (including bows!) and Armor Stands drop armor/helm/shield at 2*dlvl
    rack_types: set[int] = set()
    stand_types: set[int] = set()
    for _ in range(200):
        r_items, r_gold = generate_container_drops(rng, otype=ObjectId.OBJ_WEAPONRACK, dlvl=3, difficulty=0, x=5, y=5)
        assert len(r_items) == 1 and r_gold == 0
        assert r_items[0]["itype"] in WEAPON_ITEM_TYPES
        assert base_qlvl[r_items[0]["name"]] <= 6
        rack_types.add(r_items[0]["itype"])

        s_items, s_gold = generate_container_drops(rng, otype=ObjectId.OBJ_ARMORSTAND, dlvl=3, difficulty=0, x=5, y=5)
        assert len(s_items) == 1 and s_gold == 0
        assert s_items[0]["itype"] in {
            ItemType.LIGHT_ARMOR, ItemType.MEDIUM_ARMOR, ItemType.HEAVY_ARMOR, ItemType.HELM, ItemType.SHIELD
        }
        assert base_qlvl[s_items[0]["name"]] <= 6
        stand_types.add(s_items[0]["itype"])
    assert ItemType.BOW in rack_types and len(rack_types) >= 4
    assert ItemType.LIGHT_ARMOR in stand_types and ItemType.HELM in stand_types

    # 3. Normal magic drops can be cursed; onlygood=True drops are never cursed and can yield deduplicated Uniques
    saw_cursed = False
    for _ in range(600):
        kw = generate_equipment_kwargs(rng, ilvl=8, x=1, y=1, onlygood=False, allow_unique=False)
        if kw["magical"] == ItemQuality.MAGIC and (
            kw.get("pl_dam", 0) < 0 or kw.get("pl_ac", 0) < 0 or kw.get("pl_str", 0) < 0 or kw.get("pl_hp", 0) < 0
        ):
            saw_cursed = True
            break
    assert saw_cursed is True

    dropped_uniques: set[str] = set()
    for _ in range(600):
        kw = generate_equipment_kwargs(
            rng, ilvl=12, x=1, y=1, onlygood=True, allow_unique=True, dropped_uniques=dropped_uniques
        )
        assert kw["magical"] in {ItemQuality.MAGIC, ItemQuality.UNIQUE}
        if kw["magical"] == ItemQuality.MAGIC:
            assert kw.get("pl_dam", 0) >= 0 and kw.get("pl_ac", 0) >= 0 and kw.get("pl_hp", 0) >= 0
    assert len(dropped_uniques) >= 5

    # 4. Normal monster drop rates match Jarulf 3.8.1 (~10.7% items, ~30.3% gold)
    #    and real-game 16-room floors have authentic barrel/chest/rack/monster density.
    sim = InteractiveDAPIServer(seed=99, hero_class=HeroClass.ROGUE, max_ticks=200)
    sim.start_sync()
    sim._descend_to(2)
    fmap = sim._current_floor()
    assert sim._map_size == 96
    barrels = [o for o in fmap.objects if o.otype in {ObjectId.OBJ_BARREL, ObjectId.OBJ_BARRELEX}]
    chests = [o for o in fmap.objects if o.otype in {ObjectId.OBJ_CHEST1, ObjectId.OBJ_CHEST2, ObjectId.OBJ_CHEST3}]
    racks = [o for o in fmap.objects if o.otype == ObjectId.OBJ_WEAPONRACK]
    stands = [o for o in fmap.objects if o.otype == ObjectId.OBJ_ARMORSTAND]
    assert len(barrels) >= 25
    assert len(chests) >= 7
    assert len(racks) >= 1 and len(stands) >= 1
    assert len(fmap.monsters) >= 95

    mob = next(m for m in fmap.monsters if not m.unique)
    fmap.ground_items.clear()
    gold_drops = 0
    item_drops = 0
    trials = 1000
    for _ in range(trials):
        g0, i0 = sim.gold, len(fmap.ground_items)
        sim._spawn_mob_loot(fmap, mob)
        if len(fmap.ground_items) > i0:
            item_drops += 1
        elif sim.gold > g0:
            gold_drops += 1
    assert 0.075 <= item_drops / trials <= 0.145
    assert 0.25 <= gold_drops / trials <= 0.36

