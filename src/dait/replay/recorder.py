"""Compressed gzipped protobuf tick-by-tick match recorder & reader for DAIT."""

from __future__ import annotations

import base64
import gzip
import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from dait.constants import StatCommand
from dait.proto import command_pb2, game_pb2
from dait.replay.models import ReplayFooter, ReplayHeader
from dait.rules.models import RuleViolation

_STAT_NAMES = {
    int(StatCommand.ADDSTR): "STR",
    int(StatCommand.ADDMAG): "MAG",
    int(StatCommand.ADDDEX): "DEX",
    int(StatCommand.ADDVIT): "VIT",
}


def sha256_file(path: str | Path) -> str:
    """Compute SHA-256 hex digest of a replay file on disk."""
    p = Path(path)
    h = hashlib.sha256()
    with p.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def describe_command(cmd: command_pb2.Command, frame: game_pb2.FrameUpdate | None = None) -> str:
    """Format a DAPI `Command` protobuf concisely for logs and replay inspection."""
    cname = cmd.WhichOneof("command")
    if cname is None:
        return "noop()"

    monsters = {m.index: m.name for m in frame.monsterData} if frame is not None else {}
    items = {it.ID: (it._iIName or it._iName) for it in frame.itemData} if frame is not None else {}

    def fmt_item(iid: int) -> str:
        nm = items.get(iid)
        return f"#{iid} {nm}" if nm else f"#{iid}"

    def fmt_mon(midx: int) -> str:
        nm = monsters.get(midx)
        return f"#{midx} {nm}" if nm else f"#{midx}"

    if cname == "move":
        return f"move({cmd.move.targetX},{cmd.move.targetY})"
    if cname == "talk":
        return f"talk({cmd.talk.targetX},{cmd.talk.targetY})"
    if cname == "option":
        return f"option({cmd.option.option})"
    if cname in {
        "buyItem",
        "sellItem",
        "rechargeItem",
        "repairItem",
        "getItem",
        "useItem",
        "identifyItem",
        "identifyStoreItem",
        "skillRepair",
        "skillRecharge",
        "putInCursor",
    }:
        iid = int(getattr(cmd, cname).ID)
        return f"{cname}({fmt_item(iid)})"
    if cname in {"attackMonster", "castMonster"}:
        midx = int(getattr(cmd, cname).index)
        return f"{cname}({fmt_mon(midx)})"
    if cname in {"attackXY", "castXY"}:
        sub = getattr(cmd, cname)
        return f"{cname}({sub.x},{sub.y})"
    if cname == "useBeltItem":
        return f"useBeltItem(slot {cmd.useBeltItem.slot})"
    if cname == "increaseStat":
        st = int(cmd.increaseStat.stat)
        return f"increaseStat({_STAT_NAMES.get(st, str(st))})"
    if cname in {"operateObject", "disarmTrap"}:
        idx = int(getattr(cmd, cname).index)
        return f"{cname}(#{idx})"
    if cname == "setSpell":
        return f"setSpell({cmd.setSpell.spellID})"
    if cname == "putCursorItem":
        return f"putCursorItem(slot {cmd.putCursorItem.target})"
    if cname == "setFPS":
        return f"setFPS({cmd.setFPS.FPS})"
    if cname == "sendChat":
        return f"sendChat({cmd.sendChat.message!r})"
    return f"{cname}()"


@dataclass
class ReplayTickRecord:
    tick: int
    frame: game_pb2.FrameUpdate
    commands: list[command_pb2.Command] = field(default_factory=list)
    blocked_commands: list[dict[str, Any]] = field(default_factory=list)
    violations: list[dict[str, Any]] = field(default_factory=list)


class ReplayRecorder:
    """Writes raw authoritative `FrameUpdate`s and agent `Command`s to `.dait.gz`."""

    def __init__(self, path: str | Path, header: ReplayHeader) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.header = header
        self.total_ticks: int = 0
        self._finalized: bool = False
        self._fh = gzip.open(self.path, "wt", encoding="utf-8", compresslevel=6)
        self._write_line({"type": "header", **header.model_dump()})

    def _write_line(self, obj: dict[str, Any]) -> None:
        self._fh.write(json.dumps(obj, separators=(",", ":")) + "\n")

    def record_tick(
        self,
        tick: int,
        raw_frame: game_pb2.FrameUpdate,
        *,
        commands: Sequence[command_pb2.Command] = (),
        blocked_commands: Sequence[dict[str, Any]] = (),
        violations: Sequence[RuleViolation | dict[str, Any]] = (),
    ) -> None:
        if self._finalized or self._fh.closed:
            return
        frame_b64 = base64.b64encode(raw_frame.SerializeToString()).decode("ascii")
        cmds_b64 = [
            base64.b64encode(cmd.SerializeToString()).decode("ascii")
            for cmd in commands
        ]
        viols_out = [
            v.model_dump() if isinstance(v, RuleViolation) else dict(v)
            for v in violations
        ]
        self._write_line(
            {
                "type": "tick",
                "tick": int(tick),
                "frame": frame_b64,
                "commands": cmds_b64,
                "blocked_commands": [dict(b) for b in blocked_commands],
                "violations": viols_out,
            }
        )
        self.total_ticks += 1

    def finalize(self, footer: ReplayFooter) -> Path:
        if not self._finalized and not self._fh.closed:
            self._write_line({"type": "footer", **footer.model_dump()})
            self._fh.flush()
            self._fh.close()
            self._finalized = True
        return self.path

    def close(self) -> None:
        if not self._fh.closed:
            self._fh.close()


def _open_replay_text(path: Path):
    with path.open("rb") as probe:
        magic = probe.read(2)
    if magic == b"\x1f\x8b":
        return gzip.open(path, "rt", encoding="utf-8")
    return path.open("rt", encoding="utf-8")


def read_replay(path: str | Path) -> tuple[ReplayHeader, list[ReplayTickRecord], ReplayFooter | None]:
    """Load a `.dait.gz` or uncompressed replay into header, decoded protobuf ticks, and footer."""
    p = Path(path)
    header: ReplayHeader | None = None
    ticks: list[ReplayTickRecord] = []
    footer: ReplayFooter | None = None

    with _open_replay_text(p) as fh:
        for line_no, line in enumerate(fh, start=1):
            stripped = line.strip()
            if not stripped:
                continue
            obj = json.loads(stripped)
            rec_type = obj.get("type")
            if rec_type == "header":
                payload = {k: v for k, v in obj.items() if k != "type"}
                header = ReplayHeader.model_validate(payload)
            elif rec_type == "tick":
                frame = game_pb2.FrameUpdate()
                frame.ParseFromString(base64.b64decode(obj["frame"]))
                cmds: list[command_pb2.Command] = []
                for c_b64 in obj.get("commands", []):
                    c = command_pb2.Command()
                    c.ParseFromString(base64.b64decode(c_b64))
                    cmds.append(c)
                ticks.append(
                    ReplayTickRecord(
                        tick=int(obj["tick"]),
                        frame=frame,
                        commands=cmds,
                        blocked_commands=list(obj.get("blocked_commands", [])),
                        violations=list(obj.get("violations", [])),
                    )
                )
            elif rec_type == "footer":
                payload = {k: v for k, v in obj.items() if k != "type"}
                footer = ReplayFooter.model_validate(payload)
            else:
                raise ValueError(f"Unknown replay record type {rec_type!r} on line {line_no} of {p}")

    if header is None:
        raise ValueError(f"Replay file {p} is missing a header record")
    return header, ticks, footer
