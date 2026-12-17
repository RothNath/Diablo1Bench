"""Deterministic hash of the evaluator harness source (versioning verification)."""

from __future__ import annotations

import hashlib
from pathlib import Path

import dait

# Excluded: the simulator (training-only, never scored) and this submission tooling
# (it consumes the hash, so it must not be part of it).
_EXCLUDED_DIRS = {"simulator", "submission", "__pycache__"}


def harness_files(pkg_root: Path | None = None) -> list[Path]:
    root = pkg_root or Path(dait.__file__).resolve().parent
    out = []
    for p in sorted(root.rglob("*.py")):
        rel = p.relative_to(root)
        if any(part in _EXCLUDED_DIRS for part in rel.parts):
            continue
        out.append(p)
    return out


def compute_harness_sha256(pkg_root: Path | None = None) -> str:
    """SHA-256 over sorted (relative path, LF-normalised content hash) pairs."""
    root = pkg_root or Path(dait.__file__).resolve().parent
    h = hashlib.sha256()
    for p in harness_files(root):
        data = p.read_bytes().replace(b"\r\n", b"\n")
        h.update(p.relative_to(root).as_posix().encode("utf-8"))
        h.update(b"\0")
        h.update(hashlib.sha256(data).digest())
    return h.hexdigest()
