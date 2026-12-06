"""AST architectural isolation tests enforcing strict separation of examples/ironman_bot/."""

from __future__ import annotations

import ast
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
BOT_DIR = REPO_ROOT / "examples" / "ironman_bot"
CORE_DIR = REPO_ROOT / "src" / "dait"

FORBIDDEN_BOT_PREFIXES = (
    "dait.rules",
    "dait.telemetry",
    "dait.ledger",
    "dait.proxy",
    "dait.simulator",
    "dait.dashboard",
    "dait.replay",
    "dait.cli",
)


def _extract_imports(py_file: Path) -> set[str]:
    tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
    mods: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                mods.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            mods.add(node.module)
    return mods


def test_example_bot_never_imports_core_evaluator_internals() -> None:
    bot_files = sorted(BOT_DIR.glob("*.py"))
    assert len(bot_files) >= 8

    for py_file in bot_files:
        imports = _extract_imports(py_file)
        for mod in imports:
            for forbidden in FORBIDDEN_BOT_PREFIXES:
                assert not (mod == forbidden or mod.startswith(f"{forbidden}.")), (
                    f"Isolation violation in {py_file.relative_to(REPO_ROOT)}: forbidden import '{mod}'"
                )


def test_core_dait_never_imports_example_bot() -> None:
    core_files = sorted(CORE_DIR.rglob("*.py"))
    assert len(core_files) >= 10

    for py_file in core_files:
        imports = _extract_imports(py_file)
        for mod in imports:
            assert "ironman_bot" not in mod and not mod.startswith("examples"), (
                f"Core coupling violation in {py_file.relative_to(REPO_ROOT)}: imported '{mod}'"
            )
