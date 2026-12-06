"""Verifiable Match Replay recording, verification, inspection, and HTML5 playback."""

from dait.replay.models import (
    MIN_PLAUSIBLE_DIABLO_CLEAR_LEVEL,
    REPLAY_FORMAT_VERSION,
    ReplayFooter,
    ReplayHeader,
    ReplayKeyMoment,
    ReplayVerificationReport,
)
from dait.replay.player import build_replay_payload, render_replay_html
from dait.replay.recorder import (
    ReplayRecorder,
    ReplayTickRecord,
    describe_command,
    read_replay,
    sha256_file,
)
from dait.replay.verifier import format_replay_ascii, verify_replay

__all__ = [
    "MIN_PLAUSIBLE_DIABLO_CLEAR_LEVEL",
    "REPLAY_FORMAT_VERSION",
    "ReplayFooter",
    "ReplayHeader",
    "ReplayKeyMoment",
    "ReplayRecorder",
    "ReplayTickRecord",
    "ReplayVerificationReport",
    "build_replay_payload",
    "describe_command",
    "format_replay_ascii",
    "read_replay",
    "render_replay_html",
    "sha256_file",
    "verify_replay",
]
