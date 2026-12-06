#!/usr/bin/env python3
"""Compile upstream DevilutionX DAPI .proto schemas into src/dait/proto/.

Upstream proto files live verbatim in proto/dapi/ (copied from NiteKat/devilutionX
PR #7983). Because they specify `option optimize_for = LITE_RUNTIME;` for C++
libprotobuf-lite, this script copies them to a temporary directory, strips that
C++-only option (which does not alter wire serialization), runs grpc_tools.protoc,
and rewrites bare generated imports into package-relative `from dait.proto import ...`
statements so `dait.proto` imports cleanly from any working directory.
"""

from __future__ import annotations

import pathlib
import re
import shutil
import subprocess
import sys
import tempfile

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
PROTO_SRC_DIR = REPO_ROOT / "proto" / "dapi"
PROTO_OUT_DIR = REPO_ROOT / "src" / "dait" / "proto"
PROTO_MODULES = ("command", "data", "game", "init", "message")


def main() -> int:
    PROTO_OUT_DIR.mkdir(parents=True, exist_ok=True)
    init_file = PROTO_OUT_DIR / "__init__.py"
    if not init_file.exists():
        init_file.write_text('"""Generated DAPI Protocol Buffer bindings."""\n', encoding="utf-8")

    with tempfile.TemporaryDirectory(prefix="dait_proto_") as tmp:
        tmp_dir = pathlib.Path(tmp)
        proto_files = sorted(PROTO_SRC_DIR.glob("*.proto"))
        if not proto_files:
            raise FileNotFoundError(f"No .proto files found in {PROTO_SRC_DIR}")

        for src in proto_files:
            text = src.read_text(encoding="utf-8")
            # Strip LITE_RUNTIME so Python descriptors & reflection work seamlessly.
            cleaned = re.sub(
                r"^\s*option\s+optimize_for\s*=\s*LITE_RUNTIME\s*;\s*\r?\n?",
                "",
                text,
                flags=re.MULTILINE,
            )
            (tmp_dir / src.name).write_text(cleaned, encoding="utf-8")

        cmd = [
            sys.executable,
            "-m",
            "grpc_tools.protoc",
            f"-I{tmp_dir}",
            f"--python_out={PROTO_OUT_DIR}",
            *[str(tmp_dir / f.name) for f in proto_files],
        ]
        subprocess.run(cmd, check=True)

    import_pattern = re.compile(
        r"^import (" + "|".join(f"{m}_pb2" for m in PROTO_MODULES) + r") as (\w+)$",
        flags=re.MULTILINE,
    )
    for pb_file in PROTO_OUT_DIR.glob("*_pb2.py"):
        content = pb_file.read_text(encoding="utf-8")
        rewritten = import_pattern.sub(r"from dait.proto import \1 as \2", content)
        pb_file.write_text(rewritten, encoding="utf-8")

    # Verify import works from repo root
    subprocess.run(
        [sys.executable, "-c", "from dait.proto import message_pb2, game_pb2, command_pb2, data_pb2, init_pb2"],
        cwd=str(REPO_ROOT),
        env={**dict(__import__("os").environ), "PYTHONPATH": str(REPO_ROOT / "src")},
        check=True,
    )
    print(f"Compiled {len(PROTO_MODULES)} DAPI proto schemas -> {PROTO_OUT_DIR}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
