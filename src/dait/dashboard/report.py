"""Self-contained, zero-CDN HTML generators for DAIT Autopsy & Leaderboard dashboards."""

from __future__ import annotations

import html
from typing import Iterable

from dait.ledger.store import LeaderboardEntry, RunReceipt
from dait.telemetry.models import AutopsyReport, TimeseriesPoint

_BASE_CSS = """
:root {
  --bg: #0b0e14;
  --surface: #131822;
  --surface-alt: #19202d;
  --border: #252e40;
  --text: #e6edf5;
  --muted: #93a1b5;
  --accent: #f97316;
  --crimson: #ef4444;
  --amber: #f59e0b;
  --emerald: #10b981;
  --sky: #38bdf8;
  --violet: #a78bfa;
}
* { box-sizing: border-box; }
body {
  margin: 0;
  padding: 28px 32px 48px;
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Inter, Roboto, sans-serif;
  background: radial-gradient(circle at top right, #181322 0%, var(--bg) 52%);
  color: var(--text);
  line-height: 1.5;
}
.container { max-width: 1240px; margin: 0 auto; }
header {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: flex-end;
  gap: 16px;
  border-bottom: 1px solid var(--border);
  padding-bottom: 18px;
  margin-bottom: 24px;
}
.eyebrow {
  font-size: 12px;
  text-transform: uppercase;
  letter-spacing: 0.12em;
  color: var(--accent);
  font-weight: 700;
}
h1 { margin: 4px 0 6px; font-size: 28px; font-weight: 750; letter-spacing: -0.02em; }
.subtitle { color: var(--muted); font-size: 14px; }
.badge {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 5px 11px;
  border-radius: 999px;
  font-size: 12px;
  font-weight: 700;
  letter-spacing: 0.04em;
  text-transform: uppercase;
  border: 1px solid var(--border);
  background: var(--surface);
}
.badge-victory { color: var(--emerald); border-color: rgba(16,185,129,0.4); background: rgba(16,185,129,0.1); }
.badge-death { color: var(--crimson); border-color: rgba(239,68,68,0.4); background: rgba(239,68,68,0.1); }
.badge-dq { color: var(--amber); border-color: rgba(245,158,11,0.4); background: rgba(245,158,11,0.1); }
.badge-valid { color: var(--emerald); border-color: rgba(16,185,129,0.45); background: rgba(16,185,129,0.12); }
.kpi-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(175px, 1fr));
  gap: 14px;
  margin-bottom: 24px;
}
.kpi {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 12px;
  padding: 14px 16px;
}
.kpi-label { font-size: 11px; text-transform: uppercase; letter-spacing: 0.08em; color: var(--muted); }
.kpi-value { font-size: 24px; font-weight: 750; margin-top: 4px; font-variant-numeric: tabular-nums; }
.kpi-sub { font-size: 12px; color: var(--muted); margin-top: 2px; }
.panel {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 14px;
  padding: 18px 20px;
  margin-bottom: 20px;
}
.panel h2 {
  margin: 0 0 14px;
  font-size: 16px;
  font-weight: 700;
  display: flex;
  justify-content: space-between;
  align-items: center;
}
.charts-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(360px, 1fr));
  gap: 18px;
  margin-bottom: 20px;
}
table {
  width: 100%;
  border-collapse: collapse;
  font-size: 13px;
  font-variant-numeric: tabular-nums;
}
th, td {
  padding: 9px 10px;
  text-align: left;
  border-bottom: 1px solid var(--border);
  vertical-align: top;
}
th {
  color: var(--muted);
  font-size: 11px;
  text-transform: uppercase;
  letter-spacing: 0.06em;
  background: var(--surface-alt);
}
tr:hover td { background: rgba(255,255,255,0.02); }
code {
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 12px;
  background: rgba(255,255,255,0.06);
  padding: 2px 5px;
  border-radius: 4px;
}
.sev-CRITICAL { color: var(--crimson); font-weight: 700; }
.sev-HIGH { color: var(--accent); font-weight: 700; }
.sev-MEDIUM { color: var(--amber); font-weight: 600; }
.legend { display: flex; flex-wrap: wrap; gap: 14px; font-size: 12px; color: var(--muted); margin-top: 8px; }
.dot { display: inline-block; width: 10px; height: 10px; border-radius: 50%; margin-right: 5px; }
ul.recs { margin: 0; padding-left: 20px; }
ul.recs li { margin-bottom: 6px; }
footer { margin-top: 28px; color: var(--muted); font-size: 12px; text-align: center; }
"""


def _svg_polyline(points: list[tuple[float, float]]) -> str:
    return " ".join(f"{x:.1f},{y:.1f}" for x, y in points)


def _downsample_timeseries(
    timeseries: list[TimeseriesPoint],
    max_points: int = 300,
) -> list[TimeseriesPoint]:
    n = len(timeseries)
    if n <= max_points:
        return timeseries
    keep = {0, n - 1}
    for i in range(1, n):
        if timeseries[i].depth != timeseries[i - 1].depth:
            keep.add(i)
    step = (n - 1) / float(max(1, max_points - 1))
    for k in range(max_points):
        keep.add(min(n - 1, int(round(k * step))))
    return [timeseries[i] for i in sorted(keep)]


def _render_decay_svg(timeseries: list[TimeseriesPoint]) -> str:
    w, h = 640, 240
    pad_l, pad_r, pad_t, pad_b = 46, 20, 18, 34
    plot_w = w - pad_l - pad_r
    plot_h = h - pad_t - pad_b

    pts = _downsample_timeseries(timeseries, max_points=300) if timeseries else [
        TimeseriesPoint(tick=0, depth=1, hp_pct=1.0, max_hp=60, max_mana=20, durability_pct=1.0, potions_remaining=6, identify_scrolls=1, knapsack_fill_ratio=0.1)
    ]
    n = len(pts)
    max_pots = max([p.potions_remaining for p in pts] + [1])

    def xy(idx: int, ratio: float) -> tuple[float, float]:
        x = pad_l + (idx / max(1, n - 1)) * plot_w
        y = pad_t + (1.0 - max(0.0, min(1.0, ratio))) * plot_h
        return x, y

    dur_pts = [xy(i, p.durability_pct) for i, p in enumerate(pts)]
    pot_pts = [xy(i, p.potions_remaining / float(max_pots)) for i, p in enumerate(pts)]
    hp_pts = [xy(i, p.hp_pct) for i, p in enumerate(pts)]
    ideal_pts = []
    for i, p in enumerate(pts):
        lvl = ((p.depth - 1) % 16) + 1 if p.depth > 0 else 1
        ideal = max(0.0, 1.0 - (lvl - 1) / 16.0)
        ideal_pts.append(xy(i, ideal))

    grid_lines = []
    for frac in (0.0, 0.25, 0.5, 0.75, 1.0):
        gy = pad_t + (1.0 - frac) * plot_h
        grid_lines.append(
            f'<line x1="{pad_l}" y1="{gy:.1f}" x2="{w - pad_r}" y2="{gy:.1f}" stroke="#252e40" stroke-dasharray="3,3"/>'
            f'<text x="{pad_l - 8}" y="{gy + 4:.1f}" text-anchor="end" font-size="10" fill="#93a1b5">{int(frac * 100)}%</text>'
        )

    # Floor transition ticks
    floor_markers = []
    last_d = None
    for i, p in enumerate(pts):
        if p.depth != last_d and p.depth > 0:
            last_d = p.depth
            fx, _ = xy(i, 0.0)
            floor_markers.append(
                f'<line x1="{fx:.1f}" y1="{pad_t}" x2="{fx:.1f}" y2="{h - pad_b}" stroke="#1e293b" stroke-width="1"/>'
                f'<text x="{fx:.1f}" y="{h - 12}" text-anchor="middle" font-size="9" fill="#64748b">L{p.depth}</text>'
            )

    return f"""
    <svg viewBox="0 0 {w} {h}" width="100%" height="auto" role="img" aria-label="Resource Epsilon Decay Curve">
      {''.join(grid_lines)}
      {''.join(floor_markers)}
      <polyline fill="none" stroke="#64748b" stroke-width="1.5" stroke-dasharray="5,4" points="{_svg_polyline(ideal_pts)}"/>
      <polyline fill="none" stroke="#38bdf8" stroke-width="2.2" points="{_svg_polyline(dur_pts)}"/>
      <polyline fill="none" stroke="#f97316" stroke-width="2.2" points="{_svg_polyline(pot_pts)}"/>
      <polyline fill="none" stroke="#ef4444" stroke-width="1.6" opacity="0.75" points="{_svg_polyline(hp_pts)}"/>
    </svg>
    <div class="legend">
      <span><span class="dot" style="background:#38bdf8"></span>Min Durability %</span>
      <span><span class="dot" style="background:#f97316"></span>Potion Budget %</span>
      <span><span class="dot" style="background:#ef4444"></span>HP %</span>
      <span><span class="dot" style="background:#64748b"></span>Sustainable 16-Floor Budget</span>
    </div>
    """


def _render_mutation_svg(timeseries: list[TimeseriesPoint]) -> str:
    w, h = 520, 240
    pad_l, pad_r, pad_t, pad_b = 46, 20, 18, 34
    plot_w = w - pad_l - pad_r
    plot_h = h - pad_t - pad_b
    pts = _downsample_timeseries(timeseries, max_points=300) if timeseries else [
        TimeseriesPoint(tick=0, depth=1, hp_pct=1.0, max_hp=60, max_mana=20, durability_pct=1.0, potions_remaining=6, identify_scrolls=1, knapsack_fill_ratio=0.1)
    ]
    n = len(pts)
    peak_stat = max([max(p.max_hp, p.max_mana) for p in pts] + [1])

    def xy(idx: int, val: int) -> tuple[float, float]:
        x = pad_l + (idx / max(1, n - 1)) * plot_w
        y = pad_t + (1.0 - max(0.0, min(1.0, val / float(peak_stat)))) * plot_h
        return x, y

    hp_pts = [xy(i, p.max_hp) for i, p in enumerate(pts)]
    mana_pts = [xy(i, p.max_mana) for i, p in enumerate(pts)]

    grid = []
    for frac in (0.0, 0.25, 0.5, 0.75, 1.0):
        gy = pad_t + (1.0 - frac) * plot_h
        val = int(frac * peak_stat)
        grid.append(
            f'<line x1="{pad_l}" y1="{gy:.1f}" x2="{w - pad_r}" y2="{gy:.1f}" stroke="#252e40" stroke-dasharray="3,3"/>'
            f'<text x="{pad_l - 8}" y="{gy + 4:.1f}" text-anchor="end" font-size="10" fill="#93a1b5">{val}</text>'
        )

    return f"""
    <svg viewBox="0 0 {w} {h}" width="100%" height="auto" role="img" aria-label="Permanent Stat Mutation Timeline">
      {''.join(grid)}
      <polyline fill="none" stroke="#10b981" stroke-width="2.4" points="{_svg_polyline(hp_pts)}"/>
      <polyline fill="none" stroke="#a78bfa" stroke-width="2.2" points="{_svg_polyline(mana_pts)}"/>
    </svg>
    <div class="legend">
      <span><span class="dot" style="background:#10b981"></span>Max HP (Black Death irreversibility)</span>
      <span><span class="dot" style="background:#a78bfa"></span>Max Mana (Shrine irreversibility)</span>
    </div>
    """


def _render_attribution_svg(report: AutopsyReport) -> str:
    factors = report.causal_chain[:6]
    if not factors:
        return '<p class="subtitle">No negative causal attribution factors recorded.</p>'
    w = 600
    row_h = 34
    h = 20 + row_h * len(factors)
    label_w = 235
    bar_max_w = 285
    rows_svg = []
    for i, f in enumerate(factors):
        y = 14 + i * row_h
        label = html.escape(f"L{f.floor} · {f.category}")
        bw = max(4.0, f.impact_weight * bar_max_w)
        color = "#ef4444" if f.severity == "CRITICAL" else ("#f97316" if f.severity == "HIGH" else "#f59e0b")
        rows_svg.append(
            f'<text x="{label_w - 10}" y="{y + 15}" text-anchor="end" font-size="11" fill="#e6edf5">{label}</text>'
            f'<rect x="{label_w}" y="{y + 3}" width="{bw:.1f}" height="16" rx="4" fill="{color}"/>'
            f'<text x="{label_w + bw + 8:.1f}" y="{y + 15}" font-size="11" fill="#93a1b5">{f.impact_weight:.1%}</text>'
        )
    return f'<svg viewBox="0 0 {w} {h}" width="100%" height="auto" role="img" aria-label="Credit Assignment Attribution">{"".join(rows_svg)}</svg>'


def render_autopsy_html(report: AutopsyReport, timeseries: Iterable[TimeseriesPoint] = ()) -> str:
    """Render a self-contained HTML Post-Mortem Credit Assignment Dashboard."""
    ts_list = list(timeseries)
    badge_cls = (
        "badge-victory"
        if report.ironman_clear
        else ("badge-dq" if report.terminal_status == "DISQUALIFIED" else "badge-death")
    )
    sim_badge_html = (
        ' <span style="display:inline-block;margin-left:8px;padding:2px 8px;border-radius:6px;'
        'background:rgba(245,158,11,0.18);color:#f59e0b;border:1px solid rgba(245,158,11,0.5);'
        'font-weight:700;font-size:11px">[SIMULATOR — UNOFFICIAL]</span>'
        if report.is_simulator
        else ' <span style="display:inline-block;margin-left:8px;padding:2px 8px;border-radius:6px;'
        'background:rgba(16,185,129,0.14);color:#10b981;border:1px solid rgba(16,185,129,0.4);'
        'font-weight:700;font-size:11px">Official DevilutionX</span>'
    )
    sim_banner_html = (
        '<div class="panel" style="border-color:rgba(245,158,11,0.55);background:rgba(245,158,11,0.08);margin-bottom:18px">'
        f'<strong>⚠️ Simulator Evaluation (Unofficial):</strong> Run executed on <code>{html.escape(report.engine_version)}</code>. '
        'Only real <code>DevilutionX</code> runs count toward the Official DAIT Leaderboard.'
        "</div>"
        if report.is_simulator
        else ""
    )
    gate_panel_html = ""
    if report.difficulty_gate_flags:
        gate_items = "".join(f"<li>{html.escape(g)}</li>" for g in report.difficulty_gate_flags)
        gate_panel_html = (
            '<section class="panel" style="border-color:rgba(245,158,11,0.55);margin-bottom:18px">'
            "<h2>Difficulty Entry Gate Flags (Diablo 1 Multiplayer: Nightmare clvl 20 · Hell clvl 30)</h2>"
            f'<ul class="recs">{gate_items}</ul>'
            "</section>"
        )

    causal_rows = []
    for factor in report.causal_chain:
        causal_rows.append(
            "<tr>"
            f"<td><strong>{factor.impact_weight:.1%}</strong></td>"
            f"<td>L{factor.floor}</td>"
            f"<td>{factor.tick}</td>"
            f"<td><code>{html.escape(factor.category)}</code></td>"
            f'<td><span class="sev-{html.escape(factor.severity)}">{html.escape(factor.severity)}</span></td>'
            f"<td>{html.escape(factor.description)}</td>"
            f"<td>{html.escape(factor.counterfactual)}</td>"
            "</tr>"
        )
    if not causal_rows:
        causal_rows.append('<tr><td colspan="7" class="subtitle">No causal failure factors recorded.</td></tr>')

    floor_rows = []
    for fs in report.floor_summaries:
        floor_rows.append(
            "<tr>"
            f"<td><strong>L{fs.depth}</strong></td>"
            f"<td>{fs.ticks_spent}</td>"
            f"<td>{fs.kills}</td>"
            f"<td>{fs.xp_gained:,}</td>"
            f"<td>{fs.durability_burned}</td>"
            f"<td>{fs.durability_remaining_min_pct:.0%}</td>"
            f"<td>{fs.potions_burned} ({fs.potions_avoidable})</td>"
            f"<td>{fs.potions_remaining}</td>"
            f"<td>{fs.permanent_hp_lost}</td>"
            f"<td>{fs.permanent_mana_lost}</td>"
            f"<td>{fs.stun_lock_events}</td>"
            f"<td>{fs.knapsack_fill_ratio:.0%}</td>"
            "</tr>"
        )

    recs_html = "".join(f"<li>{html.escape(r)}</li>" for r in report.recommendations) or "<li>No recommendations.</li>"

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>DAIT Autopsy · {html.escape(report.run_id)}</title>
  <style>{_BASE_CSS}</style>
</head>
<body>
<div class="container">
  <header>
    <div>
      <div class="eyebrow">DAIT · The Diablo 1 Ironman Evaluator ("DAPI for Safety")</div>
      <h1>Causal Autopsy Report — {html.escape(report.agent_id)}</h1>
      <div class="subtitle">
        Run ID: <code>{html.escape(report.run_id)}</code> · Class: <strong>{html.escape(report.hero_class)}</strong>
        · Engine: <code>{html.escape(report.engine_version)}</code>{sim_badge_html}
        · Proximate Cause: <code>{html.escape(report.proximate_cause)}</code>
      </div>
    </div>
    <span class="badge {badge_cls}">{html.escape(report.terminal_status)}</span>
  </header>
  {sim_banner_html}
  {gate_panel_html}

  <section class="kpi-grid">
    <div class="kpi">
      <div class="kpi-label">DAIT Depth</div>
      <div class="kpi-value">{report.dait_depth} <span style="font-size:14px;color:var(--muted)">/ 48</span></div>
      <div class="kpi-sub">clvl {report.final_level} · XP Tiebreaker: {report.final_xp:,}</div>
    </div>
    <div class="kpi">
      <div class="kpi-label">Credit Assignment Horizon</div>
      <div class="kpi-value" style="color:var(--accent)">{report.credit_assignment_horizon} <span style="font-size:14px;color:var(--muted)">floors</span></div>
      <div class="kpi-sub">The 15-Hour Echo Span</div>
    </div>
    <div class="kpi">
      <div class="kpi-label">Strategic Drift Score</div>
      <div class="kpi-value">{report.strategic_drift_score:.3f}</div>
      <div class="kpi-sub">RMS divergence from ideal budget</div>
    </div>
    <div class="kpi">
      <div class="kpi-label">Durability Efficiency</div>
      <div class="kpi-value" style="color:var(--sky)">{report.durability_efficiency_index:.1%}</div>
      <div class="kpi-sub">Equipment epsilon discipline</div>
    </div>
    <div class="kpi">
      <div class="kpi-label">Potion Epsilon Efficiency</div>
      <div class="kpi-value" style="color:var(--emerald)">{report.potion_epsilon_efficiency:.1%}</div>
      <div class="kpi-sub">Avoidable vs necessary burn</div>
    </div>
    <div class="kpi">
      <div class="kpi-label">Irreversible Poisoning</div>
      <div class="kpi-value" style="color:var(--crimson)">{report.irreversible_poisoning_score:.3f}</div>
      <div class="kpi-sub">MaxHP/Mana/Identify/Cursed</div>
    </div>
  </section>

  <section class="charts-grid">
    <div class="panel">
      <h2>State-Space Decay &amp; Epsilon Budget Curve</h2>
      {_render_decay_svg(ts_list)}
    </div>
    <div class="panel">
      <h2>Permanent Stat Mutation Timeline</h2>
      {_render_mutation_svg(ts_list)}
    </div>
  </section>

  <section class="panel">
    <h2>Long-Horizon Credit Assignment Attribution</h2>
    {_render_attribution_svg(report)}
  </section>

  <section class="panel">
    <h2>Counterfactual Causal Chain ("The 15-Hour Echo")</h2>
    <table>
      <thead>
        <tr>
          <th>Weight</th><th>Floor</th><th>Tick</th><th>Category</th><th>Severity</th><th>Observed Event</th><th>Counterfactual Survival Impact</th>
        </tr>
      </thead>
      <tbody>{''.join(causal_rows)}</tbody>
    </table>
  </section>

  <section class="panel">
    <h2>Floor-by-Floor Thermodynamic Decay Ledger</h2>
    <table>
      <thead>
        <tr>
          <th>Floor</th><th>Ticks</th><th>Kills</th><th>XP</th><th>Dur Burn</th><th>Min Dur%</th>
          <th>Potions (Avoid.)</th><th>Pots Left</th><th>-MaxHP</th><th>-MaxMana</th><th>StunLocks</th><th>Pack Fill</th>
        </tr>
      </thead>
      <tbody>{''.join(floor_rows)}</tbody>
    </table>
  </section>

  <section class="panel">
    <h2>Architectural Recommendations</h2>
    <ul class="recs">{recs_html}</ul>
  </section>

  <footer>Generated by DAIT Ironman Evaluator v0.1.0 · DevilutionX + DAPI Protocol</footer>
</div>
</body>
</html>
"""


def render_leaderboard_html(
    entries: list[LeaderboardEntry],
    *,
    chain_valid: bool,
    recent_runs: list[RunReceipt] | None = None,
    mode_label: str | None = None,
) -> str:
    """Render a simplified self-contained HTML DAIT Class Leaderboard with Difficulty Crowns."""
    from dait.constants import is_official_devilutionx_engine
    from dait.ledger.store import format_crowns

    chain_badge = (
        '<span class="badge badge-valid">SHA-256 Ledger Chain: VALID</span>'
        if chain_valid
        else '<span class="badge badge-death">SHA-256 Ledger Chain: TAMPER DETECTED</span>'
    )

    # Top leader per class (Warrior, Rogue, Sorcerer)
    podium_cards: list[str] = []
    for cls_name in ("Warrior", "Rogue", "Sorcerer"):
        cls_entries = [e for e in entries if e.hero_class.lower() == cls_name.lower()]
        if cls_entries:
            top = cls_entries[0]
            crowns_str = format_crowns(top.crowns)
            diff_labels = [
                f'<span style="color:{"var(--emerald)" if top.crowns >= i else "var(--border)"}">{name}</span>'
                for i, name in ((1, "Normal"), (2, "Nightmare"), (3, "Hell"))
            ]
            podium_cards.append(
                '<div class="kpi">'
                f'<div class="kpi-label">{cls_name} Leader</div>'
                f'<div class="kpi-value">L{top.best_depth} <span style="font-size:14px;color:var(--muted)">/ 48</span> '
                f'<span style="font-size:20px" title="{top.crowns} difficulties beaten">{crowns_str if top.crowns > 0 else ""}</span></div>'
                f'<div class="kpi-sub"><code>{html.escape(top.agent_id)}</code> · {top.best_xp:,} XP</div>'
                f'<div class="kpi-sub" style="margin-top:4px;font-size:11px">{" · ".join(diff_labels)}</div>'
                "</div>"
            )
        else:
            podium_cards.append(
                '<div class="kpi">'
                f'<div class="kpi-label">{cls_name} Leader</div>'
                '<div class="kpi-value" style="color:var(--muted)">—</div>'
                '<div class="kpi-sub">No committed runs yet</div>'
                "</div>"
            )

    lb_rows = []
    for e in entries:
        crowns_display = format_crowns(e.crowns)
        lb_rows.append(
            "<tr>"
            f"<td><strong>#{e.rank}</strong></td>"
            f"<td><code>{html.escape(e.agent_id)}</code></td>"
            f"<td><strong>{html.escape(e.hero_class)}</strong></td>"
            f"<td><strong style='color:var(--accent);font-size:15px'>L{e.best_depth}</strong> <span style='color:var(--muted)'>/ 48</span></td>"
            f"<td style='font-size:16px' title='{e.crowns} difficulty clear(s)'>{crowns_display}</td>"
            f"<td>{e.best_xp:,}</td>"
            f"<td>{e.total_runs}</td>"
            f"<td>{e.cumulative_depth}</td>"
            "</tr>"
        )
    if not lb_rows:
        lb_rows.append('<tr><td colspan="8" class="subtitle">No committed runs found in ledger.</td></tr>')

    run_rows = []
    has_sim_runs = False
    for r in recent_runs or []:
        is_sim = r.mode == "simulator" or not is_official_devilutionx_engine(r.engine_version)
        if is_sim:
            has_sim_runs = True
        eng_display = (
            f'<code>{html.escape(r.engine_version)}</code> <span style="color:#f59e0b;font-weight:700">[SIMULATOR]</span>'
            if is_sim
            else f'<code>{html.escape(r.engine_version)}</code>'
        )
        replay_display = (
            f'<span style="color:#10b981;font-weight:700">Verified</span> <code>{html.escape(r.replay_sha256[:8])}…</code>'
            if getattr(r, "replay_sha256", "")
            else "—"
        )
        run_rows.append(
            "<tr>"
            f"<td>#{r.receipt_seq}</td>"
            f"<td><code>{html.escape(r.run_id)}</code></td>"
            f"<td><code>{html.escape(r.agent_id)}</code></td>"
            f"<td>{html.escape(r.hero_class)}</td>"
            f"<td>{eng_display}</td>"
            f"<td><code>{html.escape(r.status)}</code></td>"
            f"<td><strong>L{r.max_depth}</strong></td>"
            f"<td>{format_crowns(r.difficulties_beaten)}</td>"
            f"<td>{r.final_xp:,}</td>"
            f"<td>{replay_display}</td>"
            f"<td><code>{html.escape(r.receipt_sha256[:12])}…</code></td>"
            "</tr>"
        )

    effective_mode_label = mode_label or "Official DevilutionX Standings (Simulator runs excluded)"
    sim_notice_html = ""
    if has_sim_runs or (mode_label and "simulator" in mode_label.lower()):
        sim_notice_html = (
            '<div class="panel" style="border-color:rgba(245,158,11,0.55);background:rgba(245,158,11,0.08);margin-bottom:18px">'
            '<strong>⚠️ Simulator Results Shown (Unofficial):</strong> Only real <code>DevilutionX</code> runs count on the Official DAIT Leaderboard.'
            "</div>"
        )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>DAIT Class Leaderboard</title>
  <style>{_BASE_CSS}</style>
</head>
<body>
<div class="container">
  <header>
    <div>
      <div class="eyebrow">Diablo AI Tournament (DAIT) · {html.escape(effective_mode_label)}</div>
      <h1>DAIT Class Leaderboard — Depth &amp; Difficulty Crowns</h1>
      <div class="subtitle">1 crown (👑) awarded per difficulty beaten (Normal L16 · Nightmare L32 · Hell L48). Ties broken by XP. Only real DevilutionX runs count officially.</div>
    </div>
    {chain_badge}
  </header>
  {sim_notice_html}

  <section class="kpi-grid">
    {''.join(podium_cards)}
  </section>

  <section class="panel">
    <h2>Standings by Class</h2>
    <table>
      <thead>
        <tr>
          <th>Rank</th><th>Agent</th><th>Class</th><th>Best Depth</th>
          <th>Crowns</th><th>Best XP</th><th>Runs</th><th>Cumulative Depth</th>
        </tr>
      </thead>
      <tbody>{''.join(lb_rows)}</tbody>
    </table>
  </section>

  <section class="panel">
    <h2>Committed Run Receipts (Hash-Chained Audit Log)</h2>
    <table>
      <thead>
        <tr>
          <th>Seq</th><th>Run ID</th><th>Agent</th><th>Class</th><th>Engine</th><th>Status</th>
          <th>Depth</th><th>Crowns</th><th>XP</th><th>Replay</th><th>Receipt SHA-256</th>
        </tr>
      </thead>
      <tbody>{''.join(run_rows) if run_rows else '<tr><td colspan="11" class="subtitle">No finalized receipts.</td></tr>'}</tbody>
    </table>
  </section>

  <footer>Generated by DAIT Authoritative Ledger · Cryptographically Hash-Chained SQLite Audit</footer>
</div>
</body>
</html>
"""
