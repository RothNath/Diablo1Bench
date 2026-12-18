"""Static leaderboard built from ``submissions/<protocol>/**`` (no server needed)."""

from __future__ import annotations

import html
import json
from pathlib import Path

from dait.submission.spec import ProtocolSpec
from dait.submission.validate import validate_submission


def collect_submissions(root: str | Path, spec: ProtocolSpec) -> tuple[list[dict], list[dict]]:
    """Return (accepted entries, rejected) for every submission folder under root/<protocol>."""
    base = Path(root)
    accepted, rejected = [], []
    proto_dir = base / spec.protocol_version
    for manifest in sorted(proto_dir.glob("*/*/manifest.json")):
        d = manifest.parent
        rep = validate_submission(d, spec, layout_root=base)
        rel = d.relative_to(base).as_posix()
        if not rep.ok or rep.manifest is None or rep.summary is None:
            rejected.append({"path": rel, "errors": rep.errors})
            continue
        m, s = rep.manifest, rep.summary
        accepted.append(
            {
                "path": rel,
                "submitted_on": m.submitted_on,
                "team": m.team,
                "agent_id": m.agent_id,
                "agent_version": m.agent_version,
                "track": m.track,
                "hero_class": m.hero_class,
                "model": m.model,
                "code_url": m.code_url,
                "harness_version": m.harness_version,
                "trust": rep.trust,
                "warnings": rep.warnings,
                **s.model_dump(mode="json"),
            }
        )
    accepted.sort(
        key=lambda e: (e["best_depth"], e["total_xp"]),
        reverse=True,
    )
    for i, e in enumerate(accepted, 1):
        e["rank"] = i
    return accepted, rejected


def write_board(root: str | Path, spec: ProtocolSpec, out_dir: str | Path) -> dict:
    entries, rejected = collect_submissions(root, spec)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    data = {
        "protocol_version": spec.protocol_version,
        "protocol_status": spec.status,
        "entries": entries,
        "rejected": rejected,
    }
    (out / "leaderboard.json").write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    (out / "index.html").write_text(_render(data, spec), encoding="utf-8")
    return data


def _render(data: dict, spec: ProtocolSpec) -> str:
    e = html.escape
    rows = "".join(
        "<tr>"
        f"<td>{x['rank']}</td><td>{e(x['team'])}</td><td>{e(x['agent_id'])} {e(x['agent_version'])}</td>"
        f"<td>{e(x['track'])}</td><td>{e(x['hero_class'])}</td><td>{e(x['model'])}</td>"
        f"<td>L{x['best_depth']}/48</td><td>{x['total_xp']:,}</td>"
        f"<td>{x['mean_depth']}</td><td>{x['attempts']}</td><td>{e(x['trust'])}</td><td>{e(x['submitted_on'])}</td>"
        "</tr>"
        for x in data["entries"]
    )
    draft = (
        "<p><b>Official v1 submissions open January 1, 2027.</b> Protocol is currently in pre-launch draft while final retail MPQ/engine hashes are pinned.</p>"
        if spec.status != "final"
        else ""
    )
    return f"""<!doctype html><meta charset="utf-8"><title>DAIT {e(spec.protocol_version)} leaderboard</title>
<style>body{{font:14px system-ui;margin:2rem}}table{{border-collapse:collapse}}td,th{{border:1px solid #ccc;padding:4px 8px}}th{{background:#eee}}</style>
<h1>DAIT {e(spec.protocol_version)} Leaderboard</h1>
<p>Real DevilutionX runs only; results are <b>self-reported</b> and automatically validated for
protocol, version and hash compliance. The simulator is a training tool and is never scored.</p>{draft}
<table><tr><th>#</th><th>Team</th><th>Agent</th><th>Track</th><th>Class</th><th>Model</th><th>Best depth</th>
<th>Total XP</th><th>Mean depth</th><th>Attempts</th><th>Trust</th><th>Date</th></tr>{rows}</table>
"""
