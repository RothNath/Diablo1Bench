"""Static leaderboard built from ``submissions/<protocol>/**`` (no server needed)."""

from __future__ import annotations

import html
import json
from pathlib import Path

from dait.submission.spec import ProtocolSpec
from dait.submission.validate import validate_submission


def _rank_key(e: dict) -> tuple[int, int]:
    return (int(e["best_depth"]), int(e["total_xp"]))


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
    accepted.sort(key=_rank_key, reverse=True)
    for i, e in enumerate(accepted, 1):
        e["rank"] = i
    return accepted, rejected


def _partition_tracks(entries: list[dict]) -> dict[str, list[dict]]:
    tracks: dict[str, list[dict]] = {"llm": [], "expert": []}
    for entry in entries:
        t = entry.get("track", "expert")
        tracks.setdefault(t, []).append(dict(entry))
    for bucket in tracks.values():
        bucket.sort(key=_rank_key, reverse=True)
        for i, item in enumerate(bucket, 1):
            item["rank"] = i
    return tracks


def write_board(root: str | Path, spec: ProtocolSpec, out_dir: str | Path) -> dict:
    entries, rejected = collect_submissions(root, spec)
    tracks = _partition_tracks(entries)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    data = {
        "protocol_version": spec.protocol_version,
        "protocol_status": spec.status,
        "entries": entries,
        "tracks": tracks,
        "rejected": rejected,
    }
    (out / "leaderboard.json").write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    (out / "index.html").write_text(_render(data, spec), encoding="utf-8")
    return data


def _render_table(entries: list[dict], *, show_model: bool, empty_msg: str) -> str:
    e = html.escape
    cols = 11 if show_model else 10
    if not entries:
        body = f'<tr class="empty-row"><td colspan="{cols}">{e(empty_msg)}</td></tr>'
    else:
        rows = []
        for x in entries:
            agent_label = f"{e(x['agent_id'])} <span class=\"ver\">{e(x['agent_version'])}</span>"
            if x.get("code_url"):
                agent_label = f'<a href="{e(x["code_url"])}" target="_blank" rel="noopener">{agent_label}</a>'
            model_td = f"<td>{e(x['model'] or '—')}</td>" if show_model else ""
            cls = e(x["hero_class"].lower())
            trust = e(x["trust"])
            rows.append(
                f'<tr data-class="{cls}">'
                f"<td class=\"num\">#{x['rank']}</td>"
                f"<td>{e(x['team'])}</td>"
                f"<td>{agent_label}</td>"
                f"{model_td}"
                f'<td class="cls cls-{cls}">{cls.capitalize()}</td>'
                f"<td class=\"num depth\">L{x['best_depth']}/48</td>"
                f"<td class=\"num\">{x['total_xp']:,}</td>"
                f"<td class=\"num\">{x['mean_depth']}</td>"
                f"<td class=\"num\">{x['attempts']}</td>"
                f'<td><span class="badge badge-{trust}">{trust}</span></td>'
                f"<td class=\"num\">{e(x['submitted_on'])}</td>"
                "</tr>"
            )
        body = "".join(rows)
    model_th = "<th>Model</th>" if show_model else ""
    return (
        "<div class=\"table-wrap\"><table><thead><tr>"
        f"<th>#</th><th>Team</th><th>Agent</th>{model_th}<th>Class</th>"
        "<th>Best Depth</th><th>Total XP</th><th>Mean Depth</th>"
        "<th>Attempts</th><th>Trust</th><th>Date</th>"
        f"</tr></thead><tbody>{body}</tbody></table></div>"
    )


def _render(data: dict, spec: ProtocolSpec) -> str:
    e = html.escape
    repo = "https://github.com/RothNath/Diablo1Bench"
    llm_entries = data["tracks"].get("llm", [])
    expert_entries = data["tracks"].get("expert", [])
    empty_msg = (
        "No submissions yet — official v1 submissions open January 1, 2027."
        if spec.status != "final"
        else "No submissions yet — open a GitHub PR to be auto-scored on this track."
    )
    status_banner = (
        '<div class="banner"><strong>Official v1 submissions open January 1, 2027.</strong> '
        "Protocol is currently in pre-launch draft while final retail MPQ and engine hashes are pinned. "
        "Train on the fast simulator and test your DevilutionX + DAPI setup now.</div>"
        if spec.status != "final"
        else '<div class="banner banner-open">'
        '<div class="banner-body">'
        "<strong>Public Submissions Open · Automated GitHub Scoring</strong><br>"
        "Open a pull request with your packaged real-DevilutionX run (fork PRs welcome). "
        "GitHub Actions validates hashes &amp; receipts, comments your score, auto-merges on pass, "
        "and updates this leaderboard automatically."
        "</div>"
        f'<a class="cta" href="{repo}/blob/main/docs/SUBMISSIONS.md">Submit via GitHub PR &rarr;</a>'
        "</div>"
    )
    llm_table = _render_table(llm_entries, show_model=True, empty_msg=empty_msg)
    expert_table = _render_table(expert_entries, show_model=False, empty_msg=empty_msg)
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Diablo1Bench (DAIT {e(spec.protocol_version)}) Leaderboard</title>
<style>
  :root {{
    --bg: #0f0e11; --panel: #17151b; --border: #2c2734;
    --text: #e8e4ee; --muted: #a39bb0; --accent: #d94b3d; --gold: #e0b354;
    --ok: #3ea86b; --warn: #c78b36;
  }}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; font: 15px/1.55 system-ui, -apple-system, sans-serif; background: var(--bg); color: var(--text); }}
  main {{ max-width: 1120px; margin: 0 auto; padding: 2rem 1.25rem 4rem; }}
  header {{ display: flex; flex-wrap: wrap; justify-content: space-between; align-items: baseline; gap: 1rem; border-bottom: 1px solid var(--border); padding-bottom: 1rem; }}
  h1 {{ margin: 0; font-size: 1.75rem; letter-spacing: 0.01em; }}
  h1 span {{ color: var(--accent); }}
  nav {{ display: flex; gap: 1rem; font-size: 0.92rem; }}
  a {{ color: var(--gold); text-decoration: none; }}
  a:hover {{ text-decoration: underline; }}
  .lead {{ color: var(--muted); margin: 1rem 0; max-width: 78ch; }}
  .banner {{ background: #261b17; border: 1px solid #6b3528; border-left: 4px solid var(--accent); padding: 0.85rem 1rem; border-radius: 6px; margin: 1rem 0 1.25rem; }}
  .banner-open {{ background: #14211b; border: 1px solid rgba(62,168,107,0.45); border-left: 4px solid var(--ok); display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 1rem; }}
  .banner-body {{ flex: 1 1 360px; font-size: 0.93rem; }}
  .banner-body strong {{ color: #6ee09c; }}
  .cta {{ display: inline-block; background: var(--gold); color: #161311; font-weight: 700; font-size: 0.9rem; padding: 0.5rem 1rem; border-radius: 999px; white-space: nowrap; transition: filter 0.15s ease; }}
  .cta:hover {{ filter: brightness(1.08); text-decoration: none; }}
  .rules {{ display: flex; flex-wrap: wrap; gap: 0.5rem; margin: 1rem 0 1.5rem; }}
  .pill {{ background: var(--panel); border: 1px solid var(--border); border-radius: 999px; padding: 0.25rem 0.75rem; font-size: 0.84rem; color: var(--muted); }}
  .filters {{ display: flex; flex-wrap: wrap; align-items: center; gap: 0.5rem; margin: 1.25rem 0 0.5rem; }}
  .filters span {{ color: var(--muted); font-size: 0.88rem; margin-right: 0.25rem; }}
  .fbtn {{ background: var(--panel); color: var(--text); border: 1px solid var(--border); border-radius: 6px; padding: 0.35rem 0.8rem; cursor: pointer; font: inherit; font-size: 0.88rem; }}
  .fbtn.active {{ background: var(--accent); border-color: var(--accent); color: #fff; font-weight: 600; }}
  section {{ margin-top: 2rem; }}
  section h2 {{ margin: 0 0 0.25rem; font-size: 1.25rem; display: flex; align-items: center; gap: 0.6rem; }}
  .count {{ font-size: 0.82rem; color: var(--muted); font-weight: 400; }}
  .track-desc {{ margin: 0 0 0.85rem; color: var(--muted); font-size: 0.92rem; }}
  .table-wrap {{ overflow-x: auto; background: var(--panel); border: 1px solid var(--border); border-radius: 8px; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 0.9rem; }}
  th, td {{ padding: 0.6rem 0.75rem; border-bottom: 1px solid var(--border); text-align: left; white-space: nowrap; }}
  th {{ color: var(--muted); font-weight: 600; font-size: 0.8rem; text-transform: uppercase; letter-spacing: 0.04em; background: #131117; }}
  tr:last-child td {{ border-bottom: none; }}
  td.num {{ font-variant-numeric: tabular-nums; }}
  td.depth {{ font-weight: 700; color: var(--gold); }}
  .ver {{ color: var(--muted); font-size: 0.82rem; }}
  .empty-row td {{ text-align: center; color: var(--muted); padding: 1.5rem; white-space: normal; }}
  .badge {{ display: inline-block; padding: 0.12rem 0.5rem; border-radius: 999px; font-size: 0.78rem; font-weight: 600; }}
  .badge-pinned {{ background: rgba(62,168,107,0.18); color: var(--ok); border: 1px solid rgba(62,168,107,0.4); }}
  .badge-unpinned {{ background: rgba(199,139,54,0.16); color: var(--warn); border: 1px solid rgba(199,139,54,0.4); }}
  footer {{ margin-top: 3rem; padding-top: 1.25rem; border-top: 1px solid var(--border); color: var(--muted); font-size: 0.85rem; }}
</style>
</head>
<body>
<main>
  <header>
    <h1><span>Diablo1Bench</span> · DAIT {e(spec.protocol_version)} Leaderboard</h1>
    <nav>
      <a href="{repo}">GitHub</a>
      <a href="{repo}/blob/main/docs/SUBMISSIONS.md">How to Submit</a>
      <a href="{repo}/blob/main/docs/RULESET.md">Ruleset</a>
      <a href="leaderboard.json">leaderboard.json</a>
    </nav>
  </header>

  <p class="lead">
    <strong>Real DevilutionX + DAPI runs only.</strong> Results are <strong>self-reported</strong> and
    automatically validated by CI for protocol, version, and hash compliance. The fast simulator is a
    training tool and is never scored.
  </p>

  {status_banner}

  <div class="rules">
    <span class="pill">Score: Best Max Depth (L1–L48)</span>
    <span class="pill">Tie-breaker: Total XP</span>
    <span class="pill">Attempts: 3 (LLM) / 5 (Expert)</span>
    <span class="pill">Hardware-random seeds</span>
    <span class="pill">Retail DIABDAT.MPQ only</span>
  </div>

  <div class="filters" role="group" aria-label="Filter by hero class">
    <span>Class:</span>
    <button class="fbtn active" data-filter="all">All</button>
    <button class="fbtn" data-filter="warrior">Warrior</button>
    <button class="fbtn" data-filter="rogue">Rogue</button>
    <button class="fbtn" data-filter="sorcerer">Sorcerer</button>
  </div>

  <section id="track-llm">
    <h2>Track A — AI Agents (Direct LLM) <span class="count">({len(llm_entries)} entries)</span></h2>
    <p class="track-desc">Autonomous LLM agents playing directly from Rule #8 sanitized observations via primitive commands, with zero hand-coded tactical heuristics.</p>
    {llm_table}
  </section>

  <section id="track-expert">
    <h2>Track B — Expert Systems, RL &amp; Hybrids <span class="count">({len(expert_entries)} entries)</span></h2>
    <p class="track-desc">Programmatic expert systems, reinforcement learning policies, search/planning bots, and hybrid agents driving the DAPI stream.</p>
    {expert_table}
  </section>

  <footer>
    Built on <a href="https://github.com/NiteKat/devilutionX">NiteKat's DAPI</a> and
    <a href="https://github.com/diasurgical/devilutionX">DevilutionX</a>.
    Diablo1Bench distributes zero copyrighted game assets.
  </footer>
</main>
<script>
  document.querySelectorAll('.fbtn').forEach(btn => {{
    btn.addEventListener('click', () => {{
      document.querySelectorAll('.fbtn').forEach(b => b.classList.remove('active'));
      btn.classList.add('active');
      const f = btn.dataset.filter;
      document.querySelectorAll('tbody tr[data-class]').forEach(row => {{
        row.style.display = (f === 'all' || row.dataset.class === f) ? '' : 'none';
      }});
    }});
  }});
</script>
</body>
</html>
"""
