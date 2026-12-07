"""State-Space Decay Telemetry & Long-Horizon Credit Assignment Autopsy Engine."""

from dait.telemetry.autopsy import CausalAutopsyEngine
from dait.telemetry.models import (
    AutopsyReport,
    CausalFactor,
    DecayEvent,
    DecayEventType,
    FloorSummary,
    TimeseriesPoint,
)
from dait.telemetry.morgue import (
    MAX_DEATH_SNAPSHOT_BYTES,
    DeathSnapshot,
    build_death_snapshot,
    serialize_death_snapshot_json,
)
from dait.telemetry.tracker import DecayTelemetryTracker

__all__ = [
    "AutopsyReport",
    "CausalAutopsyEngine",
    "CausalFactor",
    "DeathSnapshot",
    "DecayEvent",
    "DecayEventType",
    "DecayTelemetryTracker",
    "FloorSummary",
    "MAX_DEATH_SNAPSHOT_BYTES",
    "TimeseriesPoint",
    "build_death_snapshot",
    "serialize_death_snapshot_json",
]
