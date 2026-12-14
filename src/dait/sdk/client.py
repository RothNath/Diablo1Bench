"""Python DAPI Client SDK speaking authentic SFML TCP Protobuf framing."""

from __future__ import annotations

import asyncio

from dait.proto import command_pb2, game_pb2, message_pb2
from dait.protocol.framing import read_message_batch, write_message_batch


def _wrap_command(cmd: command_pb2.Command) -> message_pb2.Message:
    msg = message_pb2.Message()
    msg.command.CopyFrom(cmd)
    return msg


def cmd_move(x: int, y: int, move_type: int = 0) -> command_pb2.Command:
    c = command_pb2.Command()
    c.move.type = move_type
    c.move.targetX = x
    c.move.targetY = y
    return c


def cmd_talk(x: int, y: int) -> command_pb2.Command:
    c = command_pb2.Command()
    c.talk.targetX = x
    c.talk.targetY = y
    return c


def cmd_select_store_option(option: int) -> command_pb2.Command:
    c = command_pb2.Command()
    c.option.option = option
    return c


def cmd_buy_item(item_id: int) -> command_pb2.Command:
    c = command_pb2.Command()
    c.buyItem.ID = item_id
    return c


def cmd_sell_item(item_id: int) -> command_pb2.Command:
    c = command_pb2.Command()
    c.sellItem.ID = item_id
    return c


def cmd_repair_item(item_id: int) -> command_pb2.Command:
    c = command_pb2.Command()
    c.repairItem.ID = item_id
    return c


def cmd_attack_monster(index: int) -> command_pb2.Command:
    c = command_pb2.Command()
    c.attackMonster.index = index
    return c


def cmd_attack_xy(x: int, y: int) -> command_pb2.Command:
    c = command_pb2.Command()
    c.attackXY.x = x
    c.attackXY.y = y
    return c


def cmd_operate_object(index: int) -> command_pb2.Command:
    c = command_pb2.Command()
    c.operateObject.index = index
    return c


def cmd_use_belt_item(slot: int) -> command_pb2.Command:
    c = command_pb2.Command()
    c.useBeltItem.slot = slot
    return c


def cmd_increase_stat(stat: int) -> command_pb2.Command:
    c = command_pb2.Command()
    c.increaseStat.stat = stat
    return c


def cmd_get_item(item_id: int) -> command_pb2.Command:
    c = command_pb2.Command()
    c.getItem.ID = item_id
    return c


def cmd_set_spell(spell_id: int, spell_type: int = 1) -> command_pb2.Command:
    c = command_pb2.Command()
    c.setSpell.spellID = spell_id
    c.setSpell.spellType = spell_type
    return c


def cmd_cast_monster(index: int) -> command_pb2.Command:
    c = command_pb2.Command()
    c.castMonster.index = index
    return c


def cmd_cast_xy(x: int, y: int) -> command_pb2.Command:
    c = command_pb2.Command()
    c.castXY.x = x
    c.castXY.y = y
    return c


def cmd_put_in_cursor(item_id: int) -> command_pb2.Command:
    c = command_pb2.Command()
    c.putInCursor.ID = item_id
    return c


def cmd_put_cursor_item(target: int) -> command_pb2.Command:
    c = command_pb2.Command()
    c.putCursorItem.target = target
    return c


def cmd_drop_cursor_item() -> command_pb2.Command:
    c = command_pb2.Command()
    c.dropCursorItem.SetInParent()
    return c


def cmd_use_item(item_id: int) -> command_pb2.Command:
    c = command_pb2.Command()
    c.useItem.ID = item_id
    return c


def cmd_identify_item(item_id: int) -> command_pb2.Command:
    c = command_pb2.Command()
    c.identifyItem.ID = item_id
    return c


def cmd_cancel_qtext() -> command_pb2.Command:
    c = command_pb2.Command()
    c.cancelQText.SetInParent()
    return c


def cmd_set_fps(fps: int) -> command_pb2.Command:
    c = command_pb2.Command()
    c.setFPS.FPS = fps
    return c


def cmd_toggle_menu() -> command_pb2.Command:
    c = command_pb2.Command()
    c.toggleMenu.SetInParent()
    return c


def cmd_save_game() -> command_pb2.Command:
    c = command_pb2.Command()
    c.saveGame.SetInParent()
    return c


def cmd_quit() -> command_pb2.Command:
    c = command_pb2.Command()
    c.quit.SetInParent()
    return c


def cmd_clear_cursor() -> command_pb2.Command:
    c = command_pb2.Command()
    c.clearCursor.SetInParent()
    return c


def cmd_toggle_inventory() -> command_pb2.Command:
    c = command_pb2.Command()
    c.toggleInventory.SetInParent()
    return c


def cmd_toggle_character_sheet() -> command_pb2.Command:
    c = command_pb2.Command()
    c.toggleCharacterSheet.SetInParent()
    return c


def cmd_identify_store_item(item_id: int) -> command_pb2.Command:
    c = command_pb2.Command()
    c.identifyStoreItem.ID = item_id
    return c


def cmd_skill_repair(item_id: int) -> command_pb2.Command:
    c = command_pb2.Command()
    c.skillRepair.ID = item_id
    return c


def cmd_skill_recharge(item_id: int) -> command_pb2.Command:
    c = command_pb2.Command()
    c.skillRecharge.ID = item_id
    return c


def cmd_disarm_trap(index: int) -> command_pb2.Command:
    c = command_pb2.Command()
    c.disarmTrap.index = index
    return c


class DAPIClient:
    """Async TCP client for DAPI / DAIT Ironman Evaluator."""

    def __init__(self) -> None:
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None

    async def connect(self, host: str, port: int) -> None:
        self._reader, self._writer = await asyncio.open_connection(host, port)
        sock = self._writer.get_extra_info("socket")
        if sock is not None:
            try:
                import socket as _sock
                sock.setsockopt(_sock.IPPROTO_TCP, _sock.TCP_NODELAY, 1)
            except OSError:
                pass

    async def close(self) -> None:
        if self._writer is not None:
            self._writer.close()
            try:
                await self._writer.wait_closed()
            except OSError:
                pass
            self._writer = None
            self._reader = None

    async def __aenter__(self) -> DAPIClient:
        return self

    async def __aexit__(self, *args) -> None:
        await self.close()

    async def recv_frame(self) -> game_pb2.FrameUpdate | None:
        if self._reader is None:
            raise RuntimeError("DAPIClient is not connected")
        try:
            batch = await read_message_batch(self._reader)
        except (ConnectionResetError, BrokenPipeError, EOFError):
            return None
        if batch is None:
            return None
        for msg in batch:
            if msg.WhichOneof("msg") == "frameUpdate":
                return msg.frameUpdate
        return None

    async def send_commands(self, commands: list[command_pb2.Command] | None = None) -> None:
        if self._writer is None:
            raise RuntimeError("DAPIClient is not connected")
        msgs = [_wrap_command(c) for c in (commands or [])]
        await write_message_batch(self._writer, msgs)


class SyncDAPIClient:
    """Blocking synchronous wrapper over `DAPIClient` for RL/Gymnasium & simple scripts."""

    def __init__(self) -> None:
        self._loop = asyncio.new_event_loop()
        self._client = DAPIClient()

    def connect(self, host: str, port: int) -> None:
        self._loop.run_until_complete(self._client.connect(host, port))

    def recv_frame(self) -> game_pb2.FrameUpdate | None:
        return self._loop.run_until_complete(self._client.recv_frame())

    def send_commands(self, commands: list[command_pb2.Command] | None = None) -> None:
        self._loop.run_until_complete(self._client.send_commands(commands))

    def close(self) -> None:
        try:
            self._loop.run_until_complete(self._client.close())
        finally:
            self._loop.close()
