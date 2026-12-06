"""Transparent TCP Protobuf Proxy enforcing DAIT Ironman Rules & Telemetry."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from pathlib import Path

from dait.constants import (
    DEFAULT_DAPI_DISCOVERY_PORT,
    EXPECTED_ENGINE_NAME,
    HERO_CLASS_NAMES,
    SIMULATOR_ENGINE_NAME,
    is_official_devilutionx_engine,
)
from dait.dashboard.report import render_autopsy_html
from dait.ledger.store import LedgerStore, RunReceipt
from dait.proto import command_pb2, game_pb2, message_pb2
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
from dait.telemetry.tracker import DecayTelemetryTracker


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
    is_simulator: bool = False
    difficulty_gate_flags: list[str] = field(default_factory=list)
    replay_path: Path | None = None
    replay_sha256: str = ""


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
    loop = asyncio.get_running_loop()
    future: asyncio.Future[int] = loop.create_future()
    protocol = _UdpDiscoveryClientProtocol(future)
    transport, _ = await loop.create_datagram_endpoint(
        lambda: protocol,
        remote_addr=(host, discovery_port),
        allow_broadcast=True,
    )

    async def _retry_broadcasts() -> None:
        payload = pack_udp_broadcast()
        while not future.done():
            await asyncio.sleep(0.25)
            if future.done() or protocol.transport is None:
                break
            try:
                protocol.transport.sendto(payload)
            except OSError:
                break

    retry_task = asyncio.create_task(_retry_broadcasts())
    try:
        return await asyncio.wait_for(future, timeout=timeout)
    finally:
        retry_task.cancel()
        try:
            await retry_task
        except asyncio.CancelledError:
            pass
        transport.close()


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
        strict_dq_on_command_violation: bool = False,
        is_simulator: bool = False,
        record_replay: bool = True,
    ) -> None:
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
        )
        run_dir = self.artifacts_root / run_record.run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        telemetry_path = run_dir / "telemetry.jsonl"

        enforcer = IronmanEnforcer(
            mode=self.mode,
            strict_dq_on_command_violation=self.strict_dq_on_command_violation,
            engine_name=self.engine_name,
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
                    is_simulator=self.is_simulator,
                    started_at=run_record.started_at,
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
        }
        blocked_commands_count = 0
        final_status = "ABORTED"
        frame_index = 0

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

            while True:
                try:
                    engine_batch = await read_message_batch(engine_reader)
                except (EOFError, OSError, ConnectionError):
                    engine_batch = None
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

                # 1. Validate raw frame against all 11 Ironman rules
                validation = enforcer.validate_frame(raw_frame, frame_index)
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
                    if validation.ironman_clear:
                        final_status = "VICTORY"
                    elif enforcer.phase == IronmanPhase.DISQUALIFIED:
                        final_status = "DISQUALIFIED"
                    else:
                        final_status = "DEATH"

                    # Deliver final frame to agent on clean death or victory so it observes terminal outcome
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
                    break

                # 3. Sanitize Fog-of-War & stash leaks before forwarding to agent (Rule #8)
                sanitized_frame, san_rep = sanitize_frame(raw_frame)
                self._accumulate_sanitization(sanitization_totals, san_rep)

                out_msg = message_pb2.Message()
                out_msg.frameUpdate.CopyFrom(sanitized_frame)
                try:
                    await write_message_batch(agent_writer, [out_msg])
                except (OSError, ConnectionError):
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

                # 4. Read agent commands and enforce pre-forwarding command gate
                try:
                    agent_batch = await read_message_batch(agent_reader)
                except (EOFError, OSError, ConnectionError):
                    agent_batch = None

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

                if recorder is not None:
                    recorder.record_tick(
                        frame_index,
                        raw_frame,
                        commands=raw_cmds,
                        blocked_commands=tick_blocked,
                        violations=tick_violations,
                    )

                if dq_from_cmd:
                    break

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

                frame_index += 1

        finally:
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
            )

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
                    )
                )
                replay_sha = sha256_file(replay_path)

            (run_dir / "autopsy.json").write_text(
                CausalAutopsyEngine.to_json(autopsy_report),
                encoding="utf-8",
            )
            (run_dir / "autopsy.md").write_text(
                CausalAutopsyEngine.to_markdown(autopsy_report),
                encoding="utf-8",
            )
            (run_dir / "autopsy.html").write_text(
                render_autopsy_html(autopsy_report, tracker.timeseries),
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
                hero_class=tracker.hero_class_name if tracker.hero_class_name != "Unknown" else "Warrior",
            )

            if replay_path is not None and replay_path.exists():
                (run_dir / "replay.html").write_text(
                    render_replay_html(replay_path, ledger_path=self.ledger.db_path),
                    encoding="utf-8",
                )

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
            is_simulator=self.is_simulator,
            difficulty_gate_flags=list(enforcer.difficulty_gate_flags),
            replay_path=replay_path if (replay_path is not None and replay_path.exists()) else None,
            replay_sha256=replay_sha,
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
