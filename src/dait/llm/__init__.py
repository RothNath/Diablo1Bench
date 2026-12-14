"""Track A (Autonomous Direct LLM Play) package for DAIT.

Provides a transport-agnostic, zero-heuristic direct-play pathway that connects
to `IronmanEvaluatorProxy` over authentic TCP Protobuf (`DAPIClient`), working
identically against both `dait sim-server` and live `DevilutionX + DAPI`.
"""

from dait.llm.bridge import DirectPlayHTTPBridge, fetch_bridge_state, send_bridge_action
from dait.llm.controller import DirectPlayController
from dait.llm.observer import DirectPlayMemory, build_observation_dict, render_observation_text

__all__ = [
    "DirectPlayController",
    "DirectPlayHTTPBridge",
    "DirectPlayMemory",
    "build_observation_dict",
    "fetch_bridge_state",
    "render_observation_text",
    "send_bridge_action",
]
