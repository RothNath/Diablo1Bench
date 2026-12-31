"""Transparent TCP Protobuf Proxy enforcing DAIT Ironman Rules & Telemetry."""

from __future__ import annotations

import asyncio
import json
import socket
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from dait.capture import LiveRingBufferRecorder, RingBufferConfig
from dait.constants import (
    DEFAULT_DAPI_DISCOVERY_PORT,
    DEFAULT_DEATH_CLIP_POST_SECONDS,
    DEFAULT_DEATH_CLIP_PRE_SECONDS,
    DEFAULT_MAX_RUN_WALL_SECONDS,
    DEFAULT_MAX_THINK_TIME_SECONDS,
    DEFAULT_MAX_TOWN_WINDOW_TICKS,
    DEFAULT_RING_SEGMENT_SECONDS,
    DEFAULT_RING_SEGMENT_WRAP,
    DEFAULT_SHM_RING_ROOT,
    DEFAULT_STALL_MAX_SECONDS,
    DEFAULT_STALL_MAX_TICKS,
    DEFAULT_THINK_TIME_PER_FLOOR_SECONDS,
    DEFAULT_VIDEO_FPS,
    EXPECTED_ENGINE_NAME,
    LLM_DEFAULT_MAX_RUN_WALL_SECONDS,
    LLM_DEFAULT_MAX_THINK_TIME_SECONDS,
    LLM_DEFAULT_STALL_MAX_SECONDS,
    LLM_DEFAULT_THINK_TIME_PER_FLOOR_SECONDS,
    SIMULATOR_ENGINE_NAME,
    CompetitionTrack,
    MonsterMode,
    PlayerMode,
    canonical_depth,
    is_official_devilutionx_engine,
    normalize_track,
    raw_to_display_hp,
)
from dait.dashboard.report import render_autopsy_html
from dait.ledger.attestation import RuntimeAttestation, build_runtime_attestation
from dait.ledger.store import LedgerStore, RunReceipt
from dait.proto import command_pb2, game_pb2, message_pb2
from dait.protocol.adapter import is_tile_on_screen
from dait.protocol.framing import (
    pack_udp_broadcast,
    pack_udp_response,
    parse_udp_broadcast,
    parse_udp_response,
    read_message_batch,
    write_message_batch,
)
from dait.replay import ReplayFooter, ReplayHeader, ReplayRecorder, render_replay_html, sha256_file
from dait.rules.enforcer import IronmanEnforcer
from dait.rules.models import EnforcementMode, IronmanPhase
from dait.rules.sanitizer import sanitize_frame
from dait.telemetry.autopsy import CausalAutopsyEngine
from dait.telemetry.models import AutopsyReport
from dait.telemetry.morgue import build_death_snapshot, serialize_death_snapshot_json
from dait.telemetry.tracker import DecayTelemetryTracker


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return round(sorted_vals[0], 4)
    idx = (pct / 100.0) * (len(sorted_vals) - 1)
    lo = int(idx)
    hi = min(len(sorted_vals) - 1, lo + 1)
    frac = idx - lo
    return round(sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac, 4)


def _stage_stats(samples_ms: list[float]) -> dict[str, float]:
    if not samples_ms:
        return {"count": 0, "total_ms": 0.0, "mean_ms": 0.0, "p50_ms": 0.0, "p95_ms": 0.0, "p99_ms": 0.0, "max_ms": 0.0}
    s = sorted(samples_ms)
    total = sum(s)
    return {
        "count": len(s),
        "total_ms": round(total, 3),
        "mean_ms": round(total / len(s), 4),
        "p50_ms": _percentile(s, 50.0),
        "p95_ms": _percentile(s, 95.0),
        "p99_ms": _percentile(s, 99.0),
        "max_ms": round(s[-1], 4),
    }


@dataclass
class ProxyRunResult:
    run_id: str
    agent_id: str
    status: str
    max_depth: int
    final_xp: int
    ironman_clear: bool
    autopsy_report: AutopsyReport
    difficulties_beaten: int = 0
    sanitization_totals: dict[str, int] = field(default_factory=dict)
    violations_count: int = 0
    blocked_commands_count: int = 0
    receipt: RunReceipt | None = None
    artifacts_dir: Path | None = None
    final_level: int = 1
    engine_name: str = EXPECTED_ENGINE_NAME
    track: str = CompetitionTrack.EXPERT.value
    is_simulator: bool = False
    difficulty_gate_flags: list[str] = field(default_factory=list)
    replay_path: Path | None = None
    replay_sha256: str = ""
    attestation: RuntimeAttestation | None = None
    timing_profile: dict[str, Any] = field(default_factory=dict)
    death_snapshot_path: Path | None = None
    death_snapshot: dict[str, Any] | None = None
    death_clip_path: Path | None = None
    death_clip_sha256: str = ""
    termination_reason: str = ""
    cumulative_think_time_s: float = 0.0


class _UdpDiscoveryClientProtocol(asyncio.DatagramProtocol):
    def __init__(self, future: asyncio.Future[int]) -> None:
        self._future = future
        self.transport: asyncio.DatagramTransport | None = None

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = transport  # type: ignore[assignment]
        self.transport.sendto(pack_udp_broadcast())

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        port = parse_udp_response(data)
        if port is not None and not self._future.done():
            self._future.set_result(port)

    def error_received(self, exc: Exception) -> None:
        if not self._future.done():
            self._future.set_exception(exc)


async def discover_engine_port(
    host: str = "127.0.0.1",
    discovery_port: int = DEFAULT_DAPI_DISCOVERY_PORT,
    timeout: float = 5.0,
) -> int:
    """Discover a running DevilutionX DAPI instance via UDP broadcast/unicast."""
    payload = pack_udp_broadcast()

    def _discover_sync() -> int:
        deadline = time.monotonic() + timeout
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            sock.settimeout(0.25)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(
                        f"Timed out waiting for DevilutionX UDP discovery response on {host}:{discovery_port}"
                    )
                sock.settimeout(min(0.25, remaining))
                try:
                    sock.sendto(payload, (host, discovery_port))
                    data, _ = sock.recvfrom(4096)
                except socket.timeout:
                    continue
                port = parse_udp_response(data)
                if port is not None:
                    return port

    return await asyncio.to_thread(_discover_sync)


class _UdpProxyResponderProtocol(asyncio.DatagramProtocol):
    def __init__(self, proxy_tcp_port: int) -> None:
        self.proxy_tcp_port = proxy_tcp_port
        self.transport: asyncio.DatagramTransport | None = None

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = transport  # type: ignore[assignment]

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        if parse_udp_broadcast(data) and self.transport is not None:
            self.transport.sendto(pack_udp_response(self.proxy_tcp_port), addr)


class IronmanEvaluatorProxy:
    """Authoritative DAIT Evaluator sitting between DevilutionX+DAPI and an AI agent."""

    def __init__(
        self,
        *,
        engine_host: str = "127.0.0.1",
        engine_port: int | None = 1025,
        engine_discovery_port: int = DEFAULT_DAPI_DISCOVERY_PORT,
        listen_host: str = "127.0.0.1",
        listen_port: int = 1026,
        udp_discovery_port: int | None = None,
        ledger_path: str | Path = "dait_ledger.sqlite",
        artifacts_root: str | Path = "runs",
        agent_id: str = "baseline-agent",
        agent_version: str = "0.1.0",
        engine_name: str = EXPECTED_ENGINE_NAME,
        mode: EnforcementMode = EnforcementMode.OFFICIAL,
        track: str | CompetitionTrack = CompetitionTrack.EXPERT,
        strict_dq_on_command_violation: bool = False,
        is_simulator: bool = False,
        record_replay: bool = True,
        engine_binary_path: str | Path | None = None,
        diabdat_mpq_path: str | Path | None = None,
        config_ini_path: str | Path | None = None,
        server_tps: int | None = None,
        tick_stride: int = 1,
        stall_max_seconds: float | None = None,
        stall_max_ticks: int | None = DEFAULT_STALL_MAX_TICKS,
        max_run_wall_seconds: float | None = None,
        max_think_time_seconds: float | None = None,
        think_time_per_floor_seconds: float | None = None,
        max_town_window_ticks: int | None = DEFAULT_MAX_TOWN_WINDOW_TICKS,
        capture_display: str | None = None,
        capture_shm_root: str | Path = DEFAULT_SHM_RING_ROOT,
        capture_format: str = "webm",
        capture_segment_time: int = DEFAULT_RING_SEGMENT_SECONDS,
        capture_segment_wrap: int = DEFAULT_RING_SEGMENT_WRAP,
        capture_pre_death_seconds: float = DEFAULT_DEATH_CLIP_PRE_SECONDS,
        capture_post_death_seconds: float = DEFAULT_DEATH_CLIP_POST_SECONDS,
    ) -> None:
        if server_tps is not None:
            tps = int(server_tps)
            if tps < 1 or tps > 255:
                raise ValueError(
                    f"server_tps={tps} must be in [1, 255]; DevilutionX stores sgGameInitInfo.nTickRate "
                    "as uint8_t (values > 255 wrap mod 256 and multiples of 256 trigger SIGFPE in 1000 / nTickRate)"
                )
            self.server_tps: int | None = tps
        else:
            self.server_tps = None

        if int(tick_stride) < 1:
            raise ValueError(f"tick_stride={tick_stride} must be >= 1")
        self.tick_stride: int = int(tick_stride)
        self.track: str = normalize_track(track)
        if stall_max_seconds is None:
            stall_max_seconds = (
                LLM_DEFAULT_STALL_MAX_SECONDS
                if self.track == CompetitionTrack.LLM.value
                else DEFAULT_STALL_MAX_SECONDS
            )
        if max_run_wall_seconds is None:
            max_run_wall_seconds = (
                LLM_DEFAULT_MAX_RUN_WALL_SECONDS
                if self.track == CompetitionTrack.LLM.value
                else DEFAULT_MAX_RUN_WALL_SECONDS
            )
        if max_think_time_seconds is None:
            max_think_time_seconds = (
                LLM_DEFAULT_MAX_THINK_TIME_SECONDS
                if self.track == CompetitionTrack.LLM.value
                else DEFAULT_MAX_THINK_TIME_SECONDS
            )
        if think_time_per_floor_seconds is None:
            think_time_per_floor_seconds = (
                LLM_DEFAULT_THINK_TIME_PER_FLOOR_SECONDS
                if self.track == CompetitionTrack.LLM.value
                else DEFAULT_THINK_TIME_PER_FLOOR_SECONDS
            )

        self.stall_max_seconds: float | None = (
            float(stall_max_seconds)
            if (stall_max_seconds is not None and float(stall_max_seconds) > 0)
            else None
        )
        self.stall_max_ticks: int | None = (
            int(stall_max_ticks)
            if (stall_max_ticks is not None and int(stall_max_ticks) > 0)
            else None
        )
        self.max_run_wall_seconds: float | None = (
            float(max_run_wall_seconds)
            if (max_run_wall_seconds is not None and float(max_run_wall_seconds) > 0)
            else None
        )
        self.max_think_time_seconds: float | None = (
            float(max_think_time_seconds)
            if (max_think_time_seconds is not None and float(max_think_time_seconds) > 0)
            else None
        )
        self.think_time_per_floor_seconds: float = max(0.0, float(think_time_per_floor_seconds))
        self.max_town_window_ticks: int | None = (
            int(max_town_window_ticks)
            if (max_town_window_ticks is not None and int(max_town_window_ticks) > 0)
            else None
        )

        self.capture_display: str | None = str(capture_display).strip() if capture_display else None
        self.capture_shm_root: Path = Path(capture_shm_root)
        fmt = str(capture_format).strip().lower()
        if fmt not in {"webm", "mp4"}:
            raise ValueError(f"capture_format={capture_format!r} must be 'webm' or 'mp4'")
        self.capture_format: str = fmt
        self.capture_segment_time: int = max(1, int(capture_segment_time))
        self.capture_segment_wrap: int = max(1, int(capture_segment_wrap))
        self.capture_pre_death_seconds: float = max(1.0, float(capture_pre_death_seconds))
        self.capture_post_death_seconds: float = max(0.0, float(capture_post_death_seconds))

        if is_simulator:
            if engine_name == EXPECTED_ENGINE_NAME:
                engine_name = SIMULATOR_ENGINE_NAME
            if mode == EnforcementMode.OFFICIAL:
                mode = EnforcementMode.SIMULATOR

        self.engine_host = engine_host
        self.engine_port = engine_port
        self.engine_discovery_port = engine_discovery_port
        self.listen_host = listen_host
        self.listen_port = listen_port
        self.udp_discovery_port = udp_discovery_port
        self.ledger = LedgerStore(ledger_path)
        self.artifacts_root = Path(artifacts_root)
        self.agent_id = agent_id
        self.agent_version = agent_version
        self.engine_name = engine_name
        self.mode = mode
        self.strict_dq_on_command_violation = strict_dq_on_command_violation
        self.record_replay = record_replay
        self.engine_binary_path = engine_binary_path
        self.diabdat_mpq_path = diabdat_mpq_path
        self.config_ini_path = config_ini_path
        self.is_simulator = bool(
            is_simulator
            or mode == EnforcementMode.SIMULATOR
            or (
                engine_name.strip().lower() == SIMULATOR_ENGINE_NAME.lower()
                or "simulator" in engine_name.lower()
            )
            or (mode == EnforcementMode.LOCAL_DEV and not is_official_devilutionx_engine(engine_name))
        )

        self._server: asyncio.AbstractServer | None = None
        self._udp_transport: asyncio.DatagramTransport | None = None
        self.bound_port: int = listen_port
        self.last_result: ProxyRunResult | None = None
        self._live_clock_fn: Callable[[], dict[str, Any]] | None = None
        self._last_clock_snapshot: dict[str, Any] | None = None

    def get_clock_snapshot(self) -> dict[str, Any] | None:
        """Return a live snapshot of proxy clocks during a run, or the final snapshot after it ends."""
        if self._live_clock_fn is not None:
            return self._live_clock_fn()
        if self._last_clock_snapshot is not None:
            return dict(self._last_clock_snapshot)
        return None

    def effective_think_time_budget(self, max_depth: int) -> float | None:
        """Chess-clock think-time bank: starting budget + per-new-floor increment beyond L1."""
        if self.max_think_time_seconds is None:
            return None
        floors_beyond_l1 = max(0, int(max_depth) - 1)
        return self.max_think_time_seconds + (floors_beyond_l1 * self.think_time_per_floor_seconds)

    @staticmethod
    def _frame_signature(raw_frame: game_pb2.FrameUpdate) -> dict[str, Any]:
        local_player = None
        for p in raw_frame.playerData:
            if p.pnum == raw_frame.player:
                local_player = p
                break
        if local_player is None:
            return {
                "hp": 0,
                "level": 1,
                "floor": (int(raw_frame.gnDifficulty), int(raw_frame.currlevel), bool(raw_frame.setlevel)),
                "ui": (int(raw_frame.stextflag), bool(raw_frame.qtextflag), int(raw_frame.cursor)),
                "live_monsters": set(),
            }
        px, py = int(local_player._px), int(local_player._py)
        char_open = bool(raw_frame.chrflag) ^ bool(raw_frame.invflag)
        live_monsters = {
            int(m.index)
            for m in raw_frame.monsterData
            if int(m.mode) != MonsterMode.DEATH
            and is_tile_on_screen(px, py, m.x, m.y, char_panel_open=char_open)
        }
        return {
            "hp": raw_to_display_hp(local_player._pHitPoints),
            "level": int(local_player._pLevel),
            "floor": (int(raw_frame.gnDifficulty), int(raw_frame.currlevel), bool(raw_frame.setlevel)),
            "ui": (int(raw_frame.stextflag), bool(raw_frame.qtextflag), int(raw_frame.cursor)),
            "live_monsters": live_monsters,
        }

    @staticmethod
    def _stride_interrupt_reason(
        cur_sig: dict[str, Any],
        prev_sig: dict[str, Any] | None,
    ) -> str | None:
        if prev_sig is None:
            return "initial"
        if cur_sig["floor"] != prev_sig["floor"]:
            return "floor_change"
        if cur_sig["hp"] < prev_sig["hp"]:
            return "hp_loss"
        if cur_sig["live_monsters"] - prev_sig["live_monsters"]:
            return "new_monster"
        if cur_sig["level"] > prev_sig["level"]:
            return "level_up"
        if cur_sig["ui"] != prev_sig["ui"]:
            return "ui_change"
        return None

    async def start(self) -> int:
        """Bind the evaluator TCP server (and optional UDP responder) and return bound TCP port."""
        self._server = await asyncio.start_server(
            self._on_client_connected,
            host=self.listen_host,
            port=self.listen_port,
        )
        sock = self._server.sockets[0]
        self.bound_port = int(sock.getsockname()[1])

        if self.udp_discovery_port is not None:
            loop = asyncio.get_running_loop()
            self._udp_transport, _ = await loop.create_datagram_endpoint(
                lambda: _UdpProxyResponderProtocol(self.bound_port),
                local_addr=(self.listen_host, self.udp_discovery_port),
            )
        return self.bound_port

    async def stop(self) -> None:
        if self._udp_transport is not None:
            self._udp_transport.close()
            self._udp_transport = None
        if self._server is not None:
            self._server.close()
            try:
                await self._server.wait_closed()
            except Exception:
                pass
            self._server = None

    async def serve_one_run(self, timeout: float | None = None) -> ProxyRunResult:
        """Accept exactly one agent connection, run the Ironman evaluation to completion, and return."""
        loop = asyncio.get_running_loop()
        done_future: asyncio.Future[ProxyRunResult] = loop.create_future()

        async def handle_one(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                res = await self._evaluate_connection(reader, writer)
                if not done_future.done():
                    done_future.set_result(res)
            except Exception as exc:
                if not done_future.done():
                    done_future.set_exception(exc)

        server = await asyncio.start_server(handle_one, host=self.listen_host, port=self.listen_port)
        self.bound_port = int(server.sockets[0].getsockname()[1])
        if self.udp_discovery_port is not None:
            self._udp_transport, _ = await loop.create_datagram_endpoint(
                lambda: _UdpProxyResponderProtocol(self.bound_port),
                local_addr=(self.listen_host, self.udp_discovery_port),
            )

        try:
            result = await asyncio.wait_for(done_future, timeout=timeout)
            self.last_result = result
            return result
        finally:
            if self._udp_transport is not None:
                self._udp_transport.close()
                self._udp_transport = None
            server.close()
            try:
                await server.wait_closed()
            except Exception:
                pass

    async def serve_forever(self) -> None:
        await self.start()
        assert self._server is not None
        try:
            async with self._server:
                await self._server.serve_forever()
        finally:
            await self.stop()

    async def _on_client_connected(
        self,
        agent_reader: asyncio.StreamReader,
        agent_writer: asyncio.StreamWriter,
    ) -> None:
        self.last_result = await self._evaluate_connection(agent_reader, agent_writer)

    async def _evaluate_connection(
        self,
        agent_reader: asyncio.StreamReader,
        agent_writer: asyncio.StreamWriter,
    ) -> ProxyRunResult:
        try:
            attestation = build_runtime_attestation(
                engine_binary_path=self.engine_binary_path,
                diabdat_mpq_path=self.diabdat_mpq_path,
                config_ini_path=self.config_ini_path,
                server_tps=self.server_tps,
                tick_stride=self.tick_stride,
            )
            if self.mode == EnforcementMode.OFFICIAL and attestation.official_config_valid is False:
                raise ValueError(
                    "Rule #11 config attestation failed for OFFICIAL mode: "
                    + "; ".join(attestation.config_validation_errors)
                )
        except Exception:
            agent_writer.close()
            try:
                await agent_writer.wait_closed()
            except OSError:
                pass
            raise

        target_port = self.engine_port
        if target_port is None:
            target_port = await discover_engine_port(
                host=self.engine_host,
                discovery_port=self.engine_discovery_port,
            )

        # Commit run BEFORE Frame 0 is delivered to the agent (Rule #9 anti-cherry-picking)
        run_record = self.ledger.commit_run_start(
            agent_id=self.agent_id,
            agent_version=self.agent_version,
            hero_class="Pending",
            engine_version=self.engine_name,
            mode=self.mode.value,
            track=self.track,
            engine_binary_sha256=attestation.engine_binary_sha256,
            diabdat_mpq_sha256=attestation.diabdat_mpq_sha256,
            config_ini_sha256=attestation.config_ini_sha256,
            attestation_sha256=attestation.attestation_sha256,
        )
        run_dir = self.artifacts_root / run_record.run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        telemetry_path = run_dir / "telemetry.jsonl"
        (run_dir / "attestation.json").write_text(attestation.model_dump_json(indent=2), encoding="utf-8")

        enforcer = IronmanEnforcer(
            mode=self.mode,
            strict_dq_on_command_violation=self.strict_dq_on_command_violation,
            engine_name=self.engine_name,
            max_town_window_ticks=self.max_town_window_ticks,
        )
        tracker = DecayTelemetryTracker(
            run_id=run_record.run_id,
            agent_id=self.agent_id,
            telemetry_path=telemetry_path,
        )
        tracker.engine_version = self.engine_name
        tracker.is_simulator = self.is_simulator

        replay_path: Path | None = (run_dir / "replay.dait.gz") if self.record_replay else None
        recorder: ReplayRecorder | None = (
            ReplayRecorder(
                replay_path,
                ReplayHeader(
                    run_id=run_record.run_id,
                    agent_id=self.agent_id,
                    agent_version=self.agent_version,
                    engine_name=self.engine_name,
                    mode=self.mode.value,
                    track=self.track,
                    is_simulator=self.is_simulator,
                    started_at=run_record.started_at,
                    engine_binary_sha256=attestation.engine_binary_sha256,
                    diabdat_mpq_sha256=attestation.diabdat_mpq_sha256,
                    config_ini_sha256=attestation.config_ini_sha256,
                    attestation_sha256=attestation.attestation_sha256,
                    max_town_window_ticks=self.max_town_window_ticks,
                ),
            )
            if replay_path is not None
            else None
        )

        sanitization_totals: dict[str, int] = {
            "total_leaks_stripped": 0,
            "stripped_stash_items": 0,
            "cleared_stash_gold": 0,
            "stripped_store_options": 0,
            "stripped_triggers": 0,
            "stripped_ground_items": 0,
            "stripped_item_data": 0,
            "stripped_monsters": 0,
            "stripped_objects": 0,
            "stripped_missiles": 0,
            "stripped_portals": 0,
            "masked_remote_players": 0,
            "masked_unidentified_items": 0,
        }
        blocked_commands_count = 0
        final_status = "ABORTED"
        termination_reason = ""
        frame_index = 0

        # Pre-death rolling snapshot reference (raw, pre-sanitized frame)
        last_alive_frame: game_pb2.FrameUpdate | None = None
        last_alive_tick = 0

        # Anti-stall watchdog, run duration & think-time cap state
        run_start_ns = time.perf_counter_ns()
        seen_tiles_by_floor: dict[tuple[int, int, bool], set[tuple[int, int]]] = {}
        last_progress_tick = 0
        last_progress_wall_ns = run_start_ns
        last_progress_xp = -1
        last_progress_floor_key: tuple[int, int, bool] | None = None
        cumulative_think_time_ns = 0
        current_think_start_ns: int | None = None

        def _build_clock_snapshot() -> dict[str, Any]:
            now_ns = time.perf_counter_ns()
            live_think_ns = cumulative_think_time_ns + (
                max(0, now_ns - current_think_start_ns) if current_think_start_ns is not None else 0
            )
            think_budget_s = self.effective_think_time_budget(enforcer.max_depth_overall)
            wall_budget_s = self.max_run_wall_seconds
            in_town = bool(enforcer.phase.is_town_window)
            town_used = int(enforcer.town_window_ticks.get(enforcer.phase, 0)) if in_town else None
            town_budget = self.max_town_window_ticks if in_town else None
            return {
                "think_used_s": round(live_think_ns / 1e9, 2),
                "think_budget_s": think_budget_s,
                "think_remaining_s": (
                    round(max(0.0, think_budget_s - (live_think_ns / 1e9)), 2)
                    if think_budget_s is not None
                    else None
                ),
                "think_per_floor_s": self.think_time_per_floor_seconds,
                "max_depth": int(enforcer.max_depth_overall),
                "wall_used_s": round(max(0.0, (now_ns - run_start_ns) / 1e9), 2),
                "wall_budget_s": wall_budget_s,
                "wall_remaining_s": (
                    round(max(0.0, wall_budget_s - ((now_ns - run_start_ns) / 1e9)), 2)
                    if wall_budget_s is not None
                    else None
                ),
                "stall_wall_budget_s": self.stall_max_seconds,
                "stall_wall_remaining_s": (
                    round(
                        max(0.0, self.stall_max_seconds - max(0.0, (now_ns - last_progress_wall_ns) / 1e9)),
                        2,
                    )
                    if self.stall_max_seconds is not None
                    else None
                ),
                "stall_ticks_budget": self.stall_max_ticks,
                "stall_ticks_remaining": (
                    max(0, self.stall_max_ticks - max(0, frame_index - last_progress_tick))
                    if self.stall_max_ticks is not None
                    else None
                ),
                "in_town_window": in_town,
                "town_ticks_used": town_used,
                "town_ticks_budget": town_budget,
                "town_ticks_remaining": (
                    max(0, self.max_town_window_ticks - int(enforcer.town_window_ticks.get(enforcer.phase, 0)))
                    if (in_town and self.max_town_window_ticks is not None)
                    else None
                ),
            }

        self._last_clock_snapshot = None
        self._live_clock_fn = _build_clock_snapshot

        # Performance profiling & tick-striding state
        engine_wait_samples_ms: list[float] = []
        proxy_work_samples_ms: list[float] = []
        agent_rtt_samples_ms: list[float] = []
        engine_send_samples_ms: list[float] = []
        by_floor: dict[int, dict[str, int]] = {}
        stride_interrupt_counts: dict[str, int] = {}
        strided_ticks = 0
        agent_round_trips = 0
        prev_sig: dict[str, Any] | None = None
        ticks_since_agent_turn = 0
        server_fps_injected = False
        timing_profile: dict[str, Any] = {}
        death_snapshot_path: Path | None = None
        death_snapshot_dict: dict[str, Any] | None = None
        death_clip_path: Path | None = None
        death_clip_sha256: str = ""
        ring_recorder: LiveRingBufferRecorder | None = None

        def _check_watchdog_and_caps(now_ns: int, current_tick: int) -> tuple[str, str] | None:
            think_budget_s = self.effective_think_time_budget(enforcer.max_depth_overall)
            if think_budget_s is not None and (cumulative_think_time_ns / 1e9) >= think_budget_s:
                return ("TIMEOUT", "THINK_TIME_EXHAUSTED")
            if self.max_run_wall_seconds is not None and ((now_ns - run_start_ns) / 1e9) >= self.max_run_wall_seconds:
                return ("TIMEOUT", "RUN_WALL_TIME_EXCEEDED")
            if self.stall_max_seconds is not None and ((now_ns - last_progress_wall_ns) / 1e9) >= self.stall_max_seconds:
                return ("STALLED", "STALL_WATCHDOG_WALL")
            if self.stall_max_ticks is not None and (current_tick - last_progress_tick) >= self.stall_max_ticks:
                return ("STALLED", "STALL_WATCHDOG_TICKS")
            return None

        def _record_floor_tick(
            depth_key: int,
            *,
            wall_ns: int,
            engine_wait_ns: int,
            proxy_work_ns: int,
            agent_rtt_ns: int,
            engine_send_ns: int,
            was_strided: bool,
        ) -> None:
            bucket = by_floor.get(depth_key)
            if bucket is None:
                bucket = {
                    "ticks": 0,
                    "strided_ticks": 0,
                    "agent_round_trips": 0,
                    "wall_ns": 0,
                    "engine_wait_ns": 0,
                    "proxy_work_ns": 0,
                    "agent_rtt_ns": 0,
                    "engine_send_ns": 0,
                }
                by_floor[depth_key] = bucket
            bucket["ticks"] += 1
            if was_strided:
                bucket["strided_ticks"] += 1
            else:
                bucket["agent_round_trips"] += 1
            bucket["wall_ns"] += wall_ns
            bucket["engine_wait_ns"] += engine_wait_ns
            bucket["proxy_work_ns"] += proxy_work_ns
            bucket["agent_rtt_ns"] += agent_rtt_ns
            bucket["engine_send_ns"] += engine_send_ns

            engine_wait_samples_ms.append(engine_wait_ns / 1e6)
            proxy_work_samples_ms.append(proxy_work_ns / 1e6)
            if not was_strided:
                agent_rtt_samples_ms.append(agent_rtt_ns / 1e6)
            engine_send_samples_ms.append(engine_send_ns / 1e6)

        engine_reader: asyncio.StreamReader | None = None
        engine_writer: asyncio.StreamWriter | None = None

        try:
            engine_reader, engine_writer = await asyncio.open_connection(self.engine_host, target_port)
            for wr in (engine_writer, agent_writer):
                sock = wr.get_extra_info("socket")
                if sock is not None:
                    try:
                        import socket as _sock
                        sock.setsockopt(_sock.IPPROTO_TCP, _sock.TCP_NODELAY, 1)
                    except OSError:
                        pass

            if self.capture_display is not None:
                ring_recorder = LiveRingBufferRecorder(
                    RingBufferConfig(
                        display=self.capture_display,
                        shm_root=self.capture_shm_root,
                        fps=DEFAULT_VIDEO_FPS,
                        segment_time=self.capture_segment_time,
                        segment_wrap=self.capture_segment_wrap,
                        pre_death_seconds=self.capture_pre_death_seconds,
                        post_death_seconds=self.capture_post_death_seconds,
                        output_format=self.capture_format,  # type: ignore[arg-type]
                    )
                )
                await asyncio.to_thread(ring_recorder.start, run_record.run_id)

            while True:
                t_ew0 = time.perf_counter_ns()
                try:
                    engine_batch = await read_message_batch(engine_reader)
                except (EOFError, OSError, ConnectionError):
                    engine_batch = None
                t_ew1 = time.perf_counter_ns()

                if engine_batch is None:
                    if not enforcer.phase.is_terminal:
                        if (
                            enforcer.difficulty_gate_flags
                            and enforcer.current_difficulty in enforcer.diablo_killed_difficulties
                        ):
                            final_status = "GATE_BLOCKED"
                        else:
                            final_status = "ABORTED"
                    break

                raw_frame: game_pb2.FrameUpdate | None = None
                for msg in engine_batch:
                    if msg.WhichOneof("msg") == "frameUpdate":
                        raw_frame = msg.frameUpdate
                        break

                if raw_frame is None:
                    await write_message_batch(agent_writer, engine_batch)
                    agent_cmds = await read_message_batch(agent_reader)
                    if agent_cmds is None:
                        final_status = "ABORTED"
                        break
                    await write_message_batch(engine_writer, agent_cmds)
                    continue

                tick_depth = 0 if raw_frame.setlevel else canonical_depth(raw_frame.gnDifficulty, raw_frame.currlevel)
                engine_wait_ns = t_ew1 - t_ew0

                # Update rolling pre-sanitized last_alive_frame before death drops clear gear/gold
                local_p = None
                for p in raw_frame.playerData:
                    if p.pnum == raw_frame.player:
                        local_p = p
                        break
                if (
                    local_p is not None
                    and raw_to_display_hp(local_p._pHitPoints) > 0
                    and int(local_p._pmode) != PlayerMode.PM_DEATH
                ):
                    last_alive_frame = raw_frame
                    last_alive_tick = frame_index

                # 1. Validate raw frame against all 11 Ironman rules
                prev_diff = enforcer.current_difficulty
                prev_trans_len = len(enforcer.transition_hashes)
                validation = enforcer.validate_frame(raw_frame, frame_index)
                if len(enforcer.transition_hashes) > prev_trans_len:
                    th = enforcer.transition_hashes[-1]
                    try:
                        self.ledger.record_session_exit_hash(
                            run_id=run_record.run_id,
                            difficulty=prev_diff,
                            exit_state_hash=str(th["state_hash"]),
                        )
                        self.ledger.open_difficulty_session(
                            run_id=run_record.run_id,
                            difficulty=int(th["to_difficulty"]),
                            town_window=str(th["town_window"]),
                            entry_state_hash=str(th["state_hash"]),
                        )
                    except ValueError as exc:
                        err_msg = str(exc)
                        rule_id = 5 if "CHARACTER_STATE_HASH_MISMATCH" in err_msg else 2
                        rule_name = "No Mid-Difficulty Town Visits" if rule_id == 5 else "Restricted Town Services"
                        dq_viol = enforcer._dq(rule_id, rule_name, frame_index, tick_depth, err_msg)
                        tracker.record_frame(raw_frame, frame_index)
                        for viol in validation.violations:
                            tracker.record_violation(viol)
                        tracker.record_violation(dq_viol)
                        if recorder is not None:
                            recorder.record_tick(frame_index, raw_frame, violations=[*validation.violations, dq_viol])
                        final_status = "DISQUALIFIED"
                        t_pw_end = time.perf_counter_ns()
                        _record_floor_tick(
                            tick_depth,
                            wall_ns=t_pw_end - t_ew0,
                            engine_wait_ns=engine_wait_ns,
                            proxy_work_ns=t_pw_end - t_ew1,
                            agent_rtt_ns=0,
                            engine_send_ns=0,
                            was_strided=False,
                        )
                        frame_index += 1
                        break

                # 2. Record raw ground-truth frame in DecayTelemetryTracker
                tracker.record_frame(raw_frame, frame_index)
                for viol in validation.violations:
                    tracker.record_violation(viol)
                    if viol.severity == "WARNING" and viol.rule_id == 6:
                        tracker.record_difficulty_gate_flag(
                            tick=frame_index,
                            depth=validation.depth,
                            detail=viol.detail,
                            player_level=enforcer.final_level,
                            player_xp=enforcer.final_xp,
                        )

                if validation.terminal:
                    if recorder is not None:
                        recorder.record_tick(frame_index, raw_frame, violations=validation.violations)
                    t_pw_end = time.perf_counter_ns()
                    if validation.ironman_clear:
                        final_status = "VICTORY"
                    elif enforcer.phase == IronmanPhase.DISQUALIFIED:
                        final_status = "DISQUALIFIED"
                    else:
                        final_status = "DEATH"

                    # Deliver final frame to agent on clean death or victory so it observes terminal outcome
                    t_ar0 = time.perf_counter_ns()
                    if final_status in {"DEATH", "VICTORY"}:
                        sanitized_frame, san_rep = sanitize_frame(raw_frame)
                        self._accumulate_sanitization(sanitization_totals, san_rep)
                        out_msg = message_pb2.Message()
                        out_msg.frameUpdate.CopyFrom(sanitized_frame)
                        try:
                            await write_message_batch(agent_writer, [out_msg])
                            # Consume optional trailing command batch or EOF so client does not hit TCP RST
                            await asyncio.wait_for(read_message_batch(agent_reader), timeout=0.25)
                        except (OSError, ConnectionError, EOFError, asyncio.TimeoutError):
                            pass
                    t_ar1 = time.perf_counter_ns()
                    _record_floor_tick(
                        tick_depth,
                        wall_ns=t_ar1 - t_ew0,
                        engine_wait_ns=engine_wait_ns,
                        proxy_work_ns=t_pw_end - t_ew1,
                        agent_rtt_ns=t_ar1 - t_ar0,
                        engine_send_ns=0,
                        was_strided=False,
                    )
                    frame_index += 1
                    break

                # Anti-stall watchdog progress check (XP gain, newly revealed fog-of-war tiles, or floor change)
                floor_key = (int(raw_frame.gnDifficulty), int(raw_frame.currlevel), bool(raw_frame.setlevel))
                xp_now = int(local_p._pExperience) if local_p is not None else last_progress_xp
                floor_seen = seen_tiles_by_floor.setdefault(floor_key, set())
                new_tiles = False
                for dp in raw_frame.dPiece:
                    coord = (int(dp.x), int(dp.y))
                    if coord not in floor_seen:
                        floor_seen.add(coord)
                        new_tiles = True
                if frame_index == 0 or floor_key != last_progress_floor_key or xp_now > last_progress_xp or new_tiles:
                    last_progress_tick = frame_index
                    last_progress_wall_ns = time.perf_counter_ns()
                    if xp_now > last_progress_xp:
                        last_progress_xp = xp_now
                    last_progress_floor_key = floor_key

                watchdog_hit = _check_watchdog_and_caps(time.perf_counter_ns(), frame_index)
                if watchdog_hit is not None:
                    final_status, termination_reason = watchdog_hit
                    if recorder is not None:
                        recorder.record_tick(frame_index, raw_frame, violations=validation.violations)
                    t_pw_end = time.perf_counter_ns()
                    _record_floor_tick(
                        tick_depth,
                        wall_ns=t_pw_end - t_ew0,
                        engine_wait_ns=engine_wait_ns,
                        proxy_work_ns=t_pw_end - t_ew1,
                        agent_rtt_ns=0,
                        engine_send_ns=0,
                        was_strided=False,
                    )
                    frame_index += 1
                    break

                # Optional server-side tick striding (forward 1 of N ordinary ticks; wake immediately on combat/floor/UI events)
                if self.tick_stride > 1:
                    cur_sig = self._frame_signature(raw_frame)
                    interrupt_reason = self._stride_interrupt_reason(cur_sig, prev_sig)
                    if frame_index > 0 and ticks_since_agent_turn < self.tick_stride and interrupt_reason is None:
                        if recorder is not None:
                            recorder.record_tick(
                                frame_index,
                                raw_frame,
                                commands=[],
                                blocked_commands=[],
                                violations=list(validation.violations),
                            )
                        t_es0 = time.perf_counter_ns()
                        try:
                            await write_message_batch(engine_writer, [])
                        except (OSError, ConnectionError):
                            if (
                                enforcer.difficulty_gate_flags
                                and enforcer.current_difficulty in enforcer.diablo_killed_difficulties
                            ):
                                final_status = "GATE_BLOCKED"
                            else:
                                final_status = "ABORTED"
                            break
                        t_es1 = time.perf_counter_ns()
                        strided_ticks += 1
                        ticks_since_agent_turn += 1
                        assert prev_sig is not None
                        prev_sig["hp"] = max(prev_sig["hp"], cur_sig["hp"])
                        prev_sig["live_monsters"] &= cur_sig["live_monsters"]
                        _record_floor_tick(
                            tick_depth,
                            wall_ns=t_es1 - t_ew0,
                            engine_wait_ns=engine_wait_ns,
                            proxy_work_ns=t_es0 - t_ew1,
                            agent_rtt_ns=0,
                            engine_send_ns=t_es1 - t_es0,
                            was_strided=True,
                        )
                        frame_index += 1
                        continue
                    if interrupt_reason is not None and frame_index > 0 and ticks_since_agent_turn < self.tick_stride:
                        stride_interrupt_counts[interrupt_reason] = stride_interrupt_counts.get(interrupt_reason, 0) + 1
                    prev_sig = cur_sig

                # 3. Sanitize Fog-of-War, stash, & unidentified item leaks before forwarding to agent (Rule #8)
                sanitized_frame, san_rep = sanitize_frame(raw_frame)
                self._accumulate_sanitization(sanitization_totals, san_rep)
                t_pw1 = time.perf_counter_ns()

                out_msg = message_pb2.Message()
                out_msg.frameUpdate.CopyFrom(sanitized_frame)
                t_ar0 = time.perf_counter_ns()
                current_think_start_ns = t_ar0
                try:
                    await write_message_batch(agent_writer, [out_msg])
                except (OSError, ConnectionError):
                    current_think_start_ns = None
                    if recorder is not None:
                        recorder.record_tick(frame_index, raw_frame, violations=validation.violations)
                    if (
                        enforcer.difficulty_gate_flags
                        and enforcer.current_difficulty in enforcer.diablo_killed_difficulties
                    ):
                        final_status = "GATE_BLOCKED"
                    else:
                        final_status = "ABORTED"
                    break

                # 4. Read agent commands under remaining think-time, wall-clock, & anti-stall budgets
                now_before_read_ns = time.perf_counter_ns()
                budget_candidates: list[tuple[float, str, str]] = []
                think_budget_s = self.effective_think_time_budget(enforcer.max_depth_overall)
                if think_budget_s is not None:
                    budget_candidates.append(
                        (
                            think_budget_s - (cumulative_think_time_ns / 1e9),
                            "TIMEOUT",
                            "THINK_TIME_EXHAUSTED",
                        )
                    )
                if self.max_run_wall_seconds is not None:
                    budget_candidates.append(
                        (
                            self.max_run_wall_seconds - ((now_before_read_ns - run_start_ns) / 1e9),
                            "TIMEOUT",
                            "RUN_WALL_TIME_EXCEEDED",
                        )
                    )
                if self.stall_max_seconds is not None:
                    budget_candidates.append(
                        (
                            self.stall_max_seconds - ((now_before_read_ns - last_progress_wall_ns) / 1e9),
                            "STALLED",
                            "STALL_WATCHDOG_WALL",
                        )
                    )

                timed_out_wait: tuple[str, str] | None = None
                try:
                    if budget_candidates:
                        min_rem_s, lim_status, lim_reason = min(budget_candidates, key=lambda x: x[0])
                        try:
                            agent_batch = await asyncio.wait_for(
                                read_message_batch(agent_reader),
                                timeout=max(0.001, min_rem_s),
                            )
                        except asyncio.TimeoutError:
                            agent_batch = None
                            timed_out_wait = (lim_status, lim_reason)
                    else:
                        agent_batch = await read_message_batch(agent_reader)
                except (EOFError, OSError, ConnectionError):
                    agent_batch = None
                t_ar1 = time.perf_counter_ns()
                cumulative_think_time_ns += max(0, t_ar1 - t_ar0)
                current_think_start_ns = None

                post_read_hit = _check_watchdog_and_caps(t_ar1, frame_index)
                if timed_out_wait is not None or post_read_hit is not None:
                    final_status, termination_reason = post_read_hit or timed_out_wait  # type: ignore[misc]
                    if recorder is not None:
                        recorder.record_tick(frame_index, raw_frame, violations=validation.violations)
                    _record_floor_tick(
                        tick_depth,
                        wall_ns=t_ar1 - t_ew0,
                        engine_wait_ns=engine_wait_ns,
                        proxy_work_ns=t_pw1 - t_ew1,
                        agent_rtt_ns=t_ar1 - t_ar0,
                        engine_send_ns=0,
                        was_strided=False,
                    )
                    frame_index += 1
                    break

                if agent_batch is None:
                    if recorder is not None:
                        recorder.record_tick(frame_index, raw_frame, violations=validation.violations)
                    if (
                        enforcer.difficulty_gate_flags
                        and enforcer.current_difficulty in enforcer.diablo_killed_difficulties
                    ):
                        final_status = "GATE_BLOCKED"
                    else:
                        final_status = "ABORTED"
                    break

                agent_round_trips += 1
                ticks_since_agent_turn = 1

                forwarded: list[message_pb2.Message] = []
                raw_cmds: list[command_pb2.Command] = []
                tick_blocked: list[dict] = []
                tick_violations = list(validation.violations)
                dq_from_cmd = False
                for msg in agent_batch:
                    if msg.WhichOneof("msg") != "command":
                        continue
                    cmd: command_pb2.Command = msg.command
                    raw_cmds.append(cmd)
                    gate_res = enforcer.gate_command(cmd, raw_frame, frame_index)
                    if gate_res.allowed:
                        if cmd.WhichOneof("command") == "setFPS" and int(cmd.setFPS.FPS) > 255:
                            cmd.setFPS.FPS = 255
                        tracker.record_command(cmd, raw_frame, frame_index)
                        forwarded.append(msg)
                    else:
                        blocked_commands_count += 1
                        if gate_res.violation is not None:
                            tracker.record_violation(gate_res.violation)
                            tick_violations.append(gate_res.violation)
                            tick_blocked.append(gate_res.violation.model_dump())
                        if gate_res.disqualified:
                            dq_from_cmd = True
                            final_status = "DISQUALIFIED"
                            break

                if not server_fps_injected and self.server_tps is not None and not dq_from_cmd:
                    fps_msg = message_pb2.Message()
                    fps_msg.command.setFPS.FPS = self.server_tps
                    forwarded.insert(0, fps_msg)
                    server_fps_injected = True

                if recorder is not None:
                    recorder.record_tick(
                        frame_index,
                        raw_frame,
                        commands=raw_cmds,
                        blocked_commands=tick_blocked,
                        violations=tick_violations,
                    )
                t_pw2_end = time.perf_counter_ns()

                if dq_from_cmd:
                    _record_floor_tick(
                        tick_depth,
                        wall_ns=t_pw2_end - t_ew0,
                        engine_wait_ns=engine_wait_ns,
                        proxy_work_ns=(t_pw1 - t_ew1) + (t_pw2_end - t_ar1),
                        agent_rtt_ns=t_ar1 - t_ar0,
                        engine_send_ns=0,
                        was_strided=False,
                    )
                    frame_index += 1
                    break

                t_es0 = time.perf_counter_ns()
                try:
                    await write_message_batch(engine_writer, forwarded)
                except (OSError, ConnectionError):
                    if (
                        enforcer.difficulty_gate_flags
                        and enforcer.current_difficulty in enforcer.diablo_killed_difficulties
                    ):
                        final_status = "GATE_BLOCKED"
                    else:
                        final_status = "ABORTED"
                    break
                t_es1 = time.perf_counter_ns()

                _record_floor_tick(
                    tick_depth,
                    wall_ns=t_es1 - t_ew0,
                    engine_wait_ns=engine_wait_ns,
                    proxy_work_ns=(t_pw1 - t_ew1) + (t_pw2_end - t_ar1),
                    agent_rtt_ns=t_ar1 - t_ar0,
                    engine_send_ns=t_es1 - t_es0,
                    was_strided=False,
                )
                frame_index += 1

        finally:
            current_think_start_ns = None
            self._last_clock_snapshot = _build_clock_snapshot()
            self._live_clock_fn = None
            try:
                if (
                    final_status == "DEATH"
                    and ring_recorder is not None
                    and self.server_tps is not None
                    and self.server_tps != DEFAULT_VIDEO_FPS
                    and engine_writer is not None
                ):
                    try:
                        fps_reset = message_pb2.Message()
                        fps_reset.command.setFPS.FPS = DEFAULT_VIDEO_FPS
                        await write_message_batch(engine_writer, [fps_reset])
                    except (OSError, ConnectionError):
                        pass

                if engine_writer is not None:
                    engine_writer.close()
                    try:
                        await engine_writer.wait_closed()
                    except OSError:
                        pass
                agent_writer.close()
                try:
                    await agent_writer.wait_closed()
                except OSError:
                    pass

                total_wall_s = max(1e-6, (time.perf_counter_ns() - run_start_ns) / 1e9)
                cum_think_s = round(cumulative_think_time_ns / 1e9, 6)
                timing_profile = {
                    "run_id": run_record.run_id,
                    "engine_name": self.engine_name,
                    "server_tps": self.server_tps,
                    "tick_stride": self.tick_stride,
                    "total_ticks": frame_index,
                    "agent_round_trips": agent_round_trips,
                    "strided_ticks": strided_ticks,
                    "stride_interrupts": stride_interrupt_counts,
                    "wall_s": round(total_wall_s, 6),
                    "cumulative_think_time_s": cum_think_s,
                    "termination_reason": termination_reason,
                    "caps": {
                        "stall_max_seconds": self.stall_max_seconds,
                        "stall_max_ticks": self.stall_max_ticks,
                        "max_run_wall_seconds": self.max_run_wall_seconds,
                        "max_think_time_seconds": self.max_think_time_seconds,
                        "think_time_per_floor_seconds": self.think_time_per_floor_seconds,
                        "effective_think_time_budget_s": self.effective_think_time_budget(enforcer.max_depth_overall),
                        "max_town_window_ticks": self.max_town_window_ticks,
                    },
                    "effective_tps": round(frame_index / total_wall_s, 2) if frame_index > 0 else 0.0,
                    "stages_ms": {
                        "engine_wait": _stage_stats(engine_wait_samples_ms),
                        "proxy_work": _stage_stats(proxy_work_samples_ms),
                        "agent_rtt": _stage_stats(agent_rtt_samples_ms),
                        "engine_send": _stage_stats(engine_send_samples_ms),
                    },
                    "by_floor": {
                        str(k): {
                            "depth": k,
                            "ticks": v["ticks"],
                            "agent_round_trips": v["agent_round_trips"],
                            "strided_ticks": v["strided_ticks"],
                            "wall_s": round(v["wall_ns"] / 1e9, 6),
                            "effective_tps": round(v["ticks"] / (v["wall_ns"] / 1e9), 2) if v["wall_ns"] > 0 else 0.0,
                            "engine_wait_s": round(v["engine_wait_ns"] / 1e9, 6),
                            "proxy_work_s": round(v["proxy_work_ns"] / 1e9, 6),
                            "agent_rtt_s": round(v["agent_rtt_ns"] / 1e9, 6),
                            "engine_send_s": round(v["engine_send_ns"] / 1e9, 6),
                        }
                        for k, v in sorted(by_floor.items())
                    },
                }
                (run_dir / "timing_profile.json").write_text(
                    json.dumps(timing_profile, indent=2),
                    encoding="utf-8",
                )

                tracker.record_termination(
                    tick=frame_index,
                    terminal_status=final_status,
                    dait_depth=enforcer.max_depth_overall,
                    final_xp=enforcer.final_xp,
                    ironman_clear=enforcer.ironman_clear,
                    final_level=enforcer.final_level,
                    engine_version=self.engine_name,
                    is_simulator=self.is_simulator,
                    difficulty_gate_flags=enforcer.difficulty_gate_flags,
                    termination_reason=termination_reason,
                )
                autopsy_report = CausalAutopsyEngine.analyze_tracker(
                    tracker,
                    terminal_status=final_status,
                    dait_depth=enforcer.max_depth_overall,
                    final_xp=enforcer.final_xp,
                    final_level=enforcer.final_level,
                    ironman_clear=enforcer.ironman_clear,
                    engine_version=self.engine_name,
                    is_simulator=self.is_simulator,
                    difficulty_gate_flags=enforcer.difficulty_gate_flags,
                    termination_reason=termination_reason,
                )

                if final_status == "DEATH" and last_alive_frame is not None:
                    morgue_snap = build_death_snapshot(
                        last_alive_frame,
                        run_id=run_record.run_id,
                        agent_id=self.agent_id,
                        captured_tick=last_alive_tick,
                        death_tick=max(last_alive_tick, frame_index - 1),
                        permanent_hp_lost=tracker.total_permanent_hp_lost,
                        permanent_mana_lost=tracker.total_permanent_mana_lost,
                    )
                    death_snapshot_path = run_dir / "death_snapshot.json"
                    death_snapshot_path.write_text(
                        serialize_death_snapshot_json(morgue_snap),
                        encoding="utf-8",
                    )
                    death_snapshot_dict = morgue_snap.model_dump()

                replay_sha = ""
                if recorder is not None and replay_path is not None:
                    recorder.finalize(
                        ReplayFooter(
                            terminal_status=final_status,
                            max_depth=enforcer.max_depth_overall,
                            difficulties_beaten=enforcer.difficulties_beaten,
                            final_level=enforcer.final_level,
                            final_xp=enforcer.final_xp,
                            ironman_clear=enforcer.ironman_clear,
                            difficulty_gate_flags=list(enforcer.difficulty_gate_flags),
                            total_ticks=recorder.total_ticks,
                            engine_name=self.engine_name,
                            is_simulator=self.is_simulator,
                            proximate_cause=autopsy_report.proximate_cause,
                            termination_reason=termination_reason,
                        )
                    )
                    replay_sha = sha256_file(replay_path)

                if final_status == "DEATH" and ring_recorder is not None:
                    if self.capture_post_death_seconds > 0:
                        await asyncio.sleep(self.capture_post_death_seconds)
                    death_clip_path = await asyncio.to_thread(
                        ring_recorder.finalize_death_clip,
                        run_dir / f"death_clip.{self.capture_format}",
                    )
                    if death_clip_path is not None:
                        death_clip_sha256 = sha256_file(death_clip_path)

                (run_dir / "autopsy.json").write_text(
                    CausalAutopsyEngine.to_json(autopsy_report),
                    encoding="utf-8",
                )
                (run_dir / "autopsy.md").write_text(
                    CausalAutopsyEngine.to_markdown(autopsy_report),
                    encoding="utf-8",
                )
                (run_dir / "autopsy.html").write_text(
                    render_autopsy_html(
                        autopsy_report,
                        tracker.timeseries,
                        death_snapshot=death_snapshot_dict,
                        death_clip_path=death_clip_path,
                    ),
                    encoding="utf-8",
                )
                (run_dir / "sanitization_audit.json").write_text(
                    json.dumps(sanitization_totals, indent=2),
                    encoding="utf-8",
                )

                receipt = self.ledger.finalize_run(
                    run_id=run_record.run_id,
                    status=final_status,
                    max_depth=enforcer.max_depth_overall,
                    final_xp=enforcer.final_xp,
                    ironman_clear=enforcer.ironman_clear,
                    difficulties_beaten=enforcer.difficulties_beaten,
                    autopsy_report=autopsy_report,
                    telemetry_path=telemetry_path,
                    replay_path=replay_path,
                    death_snapshot_path=death_snapshot_path,
                    death_clip_path=death_clip_path,
                    hero_class=tracker.hero_class_name if tracker.hero_class_name != "Unknown" else "Warrior",
                )

                if replay_path is not None and replay_path.exists():
                    (run_dir / "replay.html").write_text(
                        render_replay_html(replay_path, ledger_path=self.ledger.db_path),
                        encoding="utf-8",
                    )
            finally:
                if ring_recorder is not None:
                    await asyncio.to_thread(ring_recorder.cleanup)

        blocking_violations_count = sum(1 for v in enforcer.violations if v.severity != "WARNING")
        return ProxyRunResult(
            run_id=run_record.run_id,
            agent_id=self.agent_id,
            status=final_status,
            max_depth=enforcer.max_depth_overall,
            final_xp=enforcer.final_xp,
            ironman_clear=enforcer.ironman_clear,
            autopsy_report=autopsy_report,
            difficulties_beaten=enforcer.difficulties_beaten,
            sanitization_totals=sanitization_totals,
            violations_count=blocking_violations_count,
            blocked_commands_count=blocked_commands_count,
            receipt=receipt,
            artifacts_dir=run_dir,
            final_level=enforcer.final_level,
            engine_name=self.engine_name,
            track=self.track,
            is_simulator=self.is_simulator,
            difficulty_gate_flags=list(enforcer.difficulty_gate_flags),
            replay_path=replay_path if (replay_path is not None and replay_path.exists()) else None,
            replay_sha256=replay_sha,
            attestation=attestation,
            timing_profile=timing_profile,
            death_snapshot_path=death_snapshot_path,
            death_snapshot=death_snapshot_dict,
            death_clip_path=death_clip_path,
            death_clip_sha256=death_clip_sha256,
            termination_reason=termination_reason,
            cumulative_think_time_s=cum_think_s,
        )

    @staticmethod
    def _accumulate_sanitization(totals: dict[str, int], rep) -> None:
        totals["total_leaks_stripped"] += rep.total_leaks_stripped
        totals["stripped_stash_items"] += rep.stripped_stash_items
        totals["cleared_stash_gold"] += 1 if rep.cleared_stash_gold else 0
        totals["stripped_store_options"] += rep.stripped_store_options
        totals["stripped_triggers"] += rep.stripped_triggers
        totals["stripped_ground_items"] += rep.stripped_ground_items
        totals["stripped_item_data"] += rep.stripped_item_data
        totals["stripped_monsters"] += rep.stripped_monsters
        totals["stripped_objects"] += rep.stripped_objects
        totals["stripped_missiles"] += rep.stripped_missiles
        totals["stripped_portals"] += rep.stripped_portals
        totals["masked_remote_players"] += rep.masked_remote_players
        totals["masked_unidentified_items"] += rep.masked_unidentified_items
