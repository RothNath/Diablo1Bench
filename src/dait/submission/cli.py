"""`dait submission ...` commands."""

from __future__ import annotations

import json
from pathlib import Path

import click

import dait
from dait.submission.board import write_board
from dait.submission.harness import compute_harness_sha256
from dait.submission.package import PackageError, package_submission
from dait.submission.spec import HarnessRelease, load_protocol, protocol_path, save_protocol
from dait.submission.validate import validate_submission


@click.group()
def submission() -> None:
    """Package, validate and publish self-reported real-DevilutionX results."""


@submission.command()
@click.option("--ledger", "ledger_path", default="dait_ledger.sqlite", show_default=True)
@click.option("--out", "out_root", default="submissions", show_default=True)
@click.option("--protocol", default="v1", show_default=True)
@click.option("--team", default="anonymous", show_default=True, help="Optional company or individual name.")
@click.option("--agent-id", required=True)
@click.option("--class", "hero_class", required=True, type=click.Choice(["warrior", "rogue", "sorcerer"]))
@click.option("--model", default="", help="Model name (required for LLM-track agents).")
@click.option("--code-url", default="")
@click.option("--contact", default="")
@click.option("--seed-sha256", default=None, help="Seed hash, once the protocol pins one.")
def package(ledger_path, out_root, protocol, team, agent_id, hero_class, model, code_url, contact, seed_sha256):
    """Create submissions/<protocol>/<date>/<team>__<agent>__<id>/ from your ledger."""
    spec = load_protocol(protocol)
    try:
        out = package_submission(
            ledger_path=ledger_path, out_root=out_root, spec=spec, team=team, agent_id=agent_id,
            hero_class=hero_class, model=model, code_url=code_url, contact=contact, seed_sha256=seed_sha256,
        )
    except PackageError as exc:
        raise click.ClickException(str(exc)) from exc
    rep = validate_submission(out, spec, layout_root=out_root)
    click.echo(f"Packaged -> {out}")
    _print(rep)
    click.echo("Next: open a pull request adding this folder to the Diablo1Bench repo.")
    if not rep.ok:
        raise SystemExit(1)


@submission.command()
@click.argument("path", type=click.Path(exists=True, file_okay=False, path_type=Path))
@click.option("--protocol", default="v1", show_default=True)
@click.option("--layout-root", default=None, type=click.Path(file_okay=False, path_type=Path), help="Enforce folder layout under this root (CI uses `submissions`).")
@click.option("--json-out", type=click.Path(dir_okay=False, path_type=Path), default=None)
def validate(path, protocol, layout_root, json_out):
    """Validate one submission folder (exit 1 on any error)."""
    rep = validate_submission(path, load_protocol(protocol), layout_root=layout_root)
    _print(rep)
    if json_out:
        json_out.write_text(rep.model_dump_json(indent=2) + "\n", encoding="utf-8")
    if not rep.ok:
        raise SystemExit(1)


@submission.command()
@click.option("--root", default="submissions", show_default=True)
@click.option("--protocol", default="v1", show_default=True)
@click.option("--out", "out_dir", default="site", show_default=True)
def board(root, protocol, out_dir):
    """Build the static leaderboard (leaderboard.json + index.html)."""
    data = write_board(root, load_protocol(protocol), out_dir)
    click.echo(f"{len(data['entries'])} accepted, {len(data['rejected'])} rejected -> {out_dir}")


@submission.command("harness-hash")
def harness_hash():
    """Print this checkout's harness version and source hash."""
    click.echo(json.dumps({"harness_version": dait.__version__, "harness_sha256": compute_harness_sha256()}))


@submission.command("register-release")
@click.option("--protocol", default="v1", show_default=True)
def register_release(protocol):
    """Maintainer: register the current version+hash as an allowed harness release."""
    spec = load_protocol(protocol)
    spec.allowed_harness_releases[dait.__version__] = HarnessRelease(harness_sha256=compute_harness_sha256())
    save_protocol(spec, protocol_path(protocol))
    click.echo(f"Registered harness {dait.__version__} in protocol {protocol}")


def _print(rep) -> None:
    status = "OK" if rep.ok else "FAILED"
    click.echo(f"{status}: {rep.path} (trust={rep.trust})")
    for w in rep.warnings:
        click.echo(f"  warning: {w}")
    for e in rep.errors:
        click.echo(f"  error: {e}")
    if rep.summary:
        s = rep.summary
        click.echo(f"  best L{s.best_depth} total_xp={s.total_xp:,} mean_depth={s.mean_depth} attempts={s.attempts}")
