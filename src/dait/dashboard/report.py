"""Self-contained, zero-CDN HTML generators for DAIT Autopsy & Leaderboard dashboards."""

from __future__ import annotations

import base64
import collections
import gzip
import html
import json
import os
import re
from pathlib import Path
from typing import Any, Iterable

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
tr.clickable-row { cursor: pointer; transition: background 0.14s ease; }
tr.clickable-row:hover td { background: rgba(249,115,22,0.08); }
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
.morgue-meta { display: flex; flex-wrap: wrap; gap: 10px; margin-bottom: 12px; font-size: 12px; }
.morgue-stat { background: var(--surface-alt); border: 1px solid var(--border); border-radius: 8px; padding: 6px 10px; }
.morgue-drain { border-color: rgba(239,68,68,0.55); background: rgba(239,68,68,0.12); color: var(--crimson); font-weight: 700; }
.pill { display: inline-block; padding: 1px 6px; border-radius: 5px; font-size: 11px; font-weight: 700; margin-left: 4px; }
.pill-unid { background: rgba(245,158,11,0.18); color: var(--amber); border: 1px solid rgba(245,158,11,0.45); }
.pill-cursed { background: rgba(239,68,68,0.18); color: var(--crimson); border: 1px solid rgba(239,68,68,0.45); }
.pill-magic { background: rgba(56,189,248,0.14); color: var(--sky); }
.pill-unique { background: rgba(167,139,250,0.18); color: var(--violet); }
.pill-clip { background: rgba(16,185,129,0.16); color: var(--emerald); border: 1px solid rgba(16,185,129,0.42); }
.belt-grid { display: grid; grid-template-columns: repeat(8, minmax(0, 1fr)); gap: 6px; margin: 8px 0 14px; }
.belt-slot { background: var(--surface-alt); border: 1px solid var(--border); border-radius: 6px; padding: 6px; font-size: 11px; text-align: center; min-height: 44px; }
.inv-grid { display: grid; grid-template-columns: repeat(10, minmax(22px, 1fr)); gap: 3px; max-width: 360px; margin: 8px 0 12px; }
.inv-cell { background: var(--surface-alt); border: 1px solid var(--border); border-radius: 3px; font-size: 10px; text-align: center; padding: 3px 0; color: var(--muted); }
.inv-cell-full { background: rgba(56,189,248,0.18); border-color: rgba(56,189,248,0.55); color: var(--text); font-weight: 700; }
.deaths-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(290px, 1fr));
  gap: 14px;
}
.death-card {
  background: var(--surface-alt);
  border: 1px solid var(--border);
  border-radius: 12px;
  padding: 14px 16px;
  cursor: pointer;
  transition: border-color 0.16s ease, transform 0.12s ease, box-shadow 0.16s ease;
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.death-card:hover, .death-card:focus-visible {
  border-color: var(--accent);
  box-shadow: 0 0 0 1px rgba(249,115,22,0.35), 0 8px 24px rgba(0,0,0,0.35);
  transform: translateY(-1px);
  outline: none;
}
.death-card-top {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 8px;
}
.death-card-gear {
  font-size: 12px;
  color: var(--muted);
  line-height: 1.4;
}
.death-card-footer {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
  margin-top: auto;
  padding-top: 8px;
  border-top: 1px solid var(--border);
  font-size: 12px;
}
.btn-inspect {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  margin-top: 4px;
  padding: 4px 10px;
  border-radius: 6px;
  border: 1px solid rgba(56,189,248,0.45);
  background: rgba(56,189,248,0.12);
  color: var(--sky);
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
}
.btn-inspect:hover {
  border-color: var(--accent);
  background: rgba(249,115,22,0.16);
  color: var(--text);
}
.btn-link {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  margin-top: 8px;
  padding: 4px 9px;
  border-radius: 6px;
  border: 1px solid rgba(249,115,22,0.4);
  background: rgba(249,115,22,0.1);
  color: var(--accent);
  font-size: 11px;
  font-weight: 700;
  cursor: pointer;
}
.btn-link:hover {
  background: rgba(249,115,22,0.2);
  color: var(--text);
}
.modal-backdrop {
  position: fixed;
  inset: 0;
  background: rgba(5, 8, 13, 0.84);
  backdrop-filter: blur(4px);
  z-index: 999;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 20px;
}
.modal-backdrop[hidden] { display: none; }
.modal-dialog {
  max-width: 1060px;
  width: 100%;
  max-height: 90vh;
  overflow-y: auto;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 14px;
  padding: 0 24px 24px;
  box-shadow: 0 24px 70px rgba(0, 0, 0, 0.65);
}
.modal-toolbar {
  position: sticky;
  top: 0;
  z-index: 5;
  background: var(--surface);
  border-bottom: 1px solid var(--border);
  padding: 14px 0;
  margin-bottom: 16px;
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 12px;
}
.modal-nav-group { display: flex; align-items: center; gap: 8px; }
.modal-btn {
  padding: 5px 11px;
  border-radius: 7px;
  border: 1px solid var(--border);
  background: var(--surface-alt);
  color: var(--text);
  font-size: 12px;
  font-weight: 600;
  cursor: pointer;
}
.modal-btn:hover:not(:disabled) { border-color: var(--accent); color: var(--accent); }
.modal-btn:disabled { opacity: 0.4; cursor: not-allowed; }
.video-wrap {
  text-align: center;
  background: #07090e;
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 12px;
  margin-bottom: 16px;
}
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


def _coerce_snapshot_dict(death_snapshot: Any) -> dict[str, Any] | None:
    if death_snapshot is None:
        return None
    if hasattr(death_snapshot, "model_dump"):
        return death_snapshot.model_dump()
    if isinstance(death_snapshot, dict):
        return death_snapshot
    return None


def _format_morgue_item_cell(item: dict[str, Any]) -> tuple[str, str, str]:
    name = html.escape(str(item.get("name", "Unknown")))
    true_name = item.get("true_name")
    identified = item.get("identified", True)
    quality = str(item.get("quality", "NORMAL"))
    pills: list[str] = []
    if quality == "UNIQUE":
        pills.append('<span class="pill pill-unique">UNIQUE</span>')
    elif quality == "MAGIC":
        pills.append('<span class="pill pill-magic">MAGIC</span>')
    if not identified and (quality != "NORMAL" or true_name or item.get("true_affixes")):
        pills.append('<span class="pill pill-unid">UNIDENTIFIED</span>')
    aff = item.get("true_affixes") or {}
    if isinstance(aff, dict) and aff.get("cursed"):
        pills.append('<span class="pill pill-cursed">CURSED</span>')

    name_html = f"<strong>{name}</strong>{''.join(pills)}"
    if true_name:
        name_html += f'<div class="subtitle" style="font-size:11px">True Name: <code>{html.escape(str(true_name))}</code></div>'

    if item.get("indestructible"):
        dur_html = "Indestruct."
    elif "max_dur" in item:
        dur_html = f"{int(item.get('dur', 0))}/{int(item['max_dur'])}"
    elif "max_charges" in item:
        dur_html = f"{int(item.get('charges', 0))}/{int(item['max_charges'])} chg"
    else:
        dur_html = "—"

    parts: list[str] = []
    if "ac" in item:
        parts.append(f"AC {int(item['ac'])}")
    if "min_dam" in item or "max_dam" in item:
        parts.append(f"Dmg {int(item.get('min_dam', 0))}-{int(item.get('max_dam', 0))}")
    if item.get("type") == "GOLD" and item.get("value"):
        parts.append(f"{int(item['value']):,}g")
    if item.get("spell"):
        parts.append(f"Spell {html.escape(str(item['spell']))}")
    if isinstance(aff, dict):
        for k, v in aff.items():
            if k == "cursed":
                continue
            parts.append(f"{html.escape(str(k))}={html.escape(str(v))}")
    aff_html = f"<code>{', '.join(parts)}</code>" if parts else "—"
    return name_html, dur_html, aff_html


def _render_morgue_snapshot_html(death_snapshot: Any, *, compact: bool = False) -> str:
    snap = _coerce_snapshot_dict(death_snapshot)
    if not snap:
        return ""

    gold = int(snap.get("gold", 0))
    base_mhp = int(snap.get("base_max_hp", snap.get("current_max_hp", 0)))
    curr_mhp = int(snap.get("current_max_hp", 0))
    perm_hp = int(snap.get("permanent_hp_lost", max(0, base_mhp - curr_mhp)))
    base_mmp = int(snap.get("base_max_mana", snap.get("current_max_mana", 0)))
    curr_mmp = int(snap.get("current_max_mana", 0))
    perm_mana = int(snap.get("permanent_mana_lost", max(0, base_mmp - curr_mmp)))
    stats = snap.get("stats") or {}
    resists = snap.get("resistances") or {}
    spells = snap.get("spell_levels") or {}
    equipped = snap.get("equipped") or []
    inventory = snap.get("inventory") or []
    belt = snap.get("belt") or []
    hold_item = snap.get("hold_item")
    inv_grid = snap.get("inventory_grid")

    drain_badge = (
        f'<div class="morgue-stat morgue-drain">Black Death Drain: -{perm_hp} MaxHP (Base {base_mhp} → Curr {curr_mhp})</div>'
        if perm_hp > 0
        else f'<div class="morgue-stat">MaxHP (Base/Curr): <strong>{base_mhp}/{curr_mhp}</strong></div>'
    )
    mana_drain = (
        f" (-{perm_mana} drained)"
        if perm_mana > 0
        else ""
    )
    spell_str = (
        ", ".join(f"{html.escape(str(k))} Lv.{int(v)}" for k, v in sorted(spells.items()))
        if spells
        else "None"
    )
    meta_html = (
        '<div class="morgue-meta">'
        f'<div class="morgue-stat">Captured Tick <code>{int(snap.get("captured_tick", 0))}</code> (Death @ <code>{int(snap.get("death_tick", 0))}</code>)</div>'
        f'<div class="morgue-stat">Pre-Death Gold: <strong>{gold:,}g</strong></div>'
        f"{drain_badge}"
        f'<div class="morgue-stat">MaxMana (Base/Curr): <strong>{base_mmp}/{curr_mmp}</strong>{mana_drain}</div>'
        f'<div class="morgue-stat">Stats: STR {int(stats.get("str", 0))} · MAG {int(stats.get("mag", 0))} · DEX {int(stats.get("dex", 0))} · VIT {int(stats.get("vit", 0))} · AC {int(stats.get("ac", 0))}</div>'
        f'<div class="morgue-stat">Resists: Magic {int(resists.get("magic", 0))}% · Fire {int(resists.get("fire", 0))}% · Light {int(resists.get("lightning", 0))}%</div>'
        f'<div class="morgue-stat">Spells: <code>{spell_str}</code></div>'
        "</div>"
    )

    eq_rows: list[str] = []
    for it in equipped:
        slot_lbl = html.escape(str(it.get("slot_name", f"Slot {it.get('slot', '')}")))
        n_html, d_html, a_html = _format_morgue_item_cell(it)
        eq_rows.append(f"<tr><td><code>{slot_lbl}</code></td><td>{n_html}</td><td>{d_html}</td><td>{a_html}</td></tr>")
    if not eq_rows:
        eq_rows.append('<tr><td colspan="4" class="subtitle">No equipped items captured.</td></tr>')

    belt_by_slot = {int(b.get("slot", -1)): b for b in belt if isinstance(b, dict)}
    belt_cells: list[str] = []
    for slot_idx in range(8):
        b = belt_by_slot.get(slot_idx)
        if b is not None:
            belt_cells.append(
                f'<div class="belt-slot"><div style="color:var(--muted);font-size:10px">Belt {slot_idx + 1}</div>'
                f'<div><strong>{html.escape(str(b.get("name", "Item")))}</strong></div></div>'
            )
        else:
            belt_cells.append(
                f'<div class="belt-slot" style="opacity:0.45"><div style="font-size:10px">Belt {slot_idx + 1}</div><div>Empty</div></div>'
            )

    grid_html = ""
    if isinstance(inv_grid, list) and len(inv_grid) == 4:
        cells_html: list[str] = []
        for row in inv_grid:
            for cell in list(row)[:10]:
                cval = int(cell)
                cls = "inv-cell inv-cell-full" if cval != 0 else "inv-cell"
                cells_html.append(f'<div class="{cls}">{cval if cval != 0 else "·"}</div>')
        grid_html = (
            f'<div style="font-size:12px;color:var(--muted);margin-top:6px">10×4 Inventory Grid ({int(snap.get("inventory_grid_occupied", 0))}/40 cells occupied)</div>'
            f'<div class="inv-grid">{"".join(cells_html)}</div>'
        )

    inv_rows: list[str] = []
    for idx, it in enumerate(inventory):
        n_html, d_html, a_html = _format_morgue_item_cell(it)
        slot_num = int(it.get("inv_index", idx))
        inv_rows.append(f"<tr><td><code>#{slot_num}</code></td><td>{n_html}</td><td>{d_html}</td><td>{a_html}</td></tr>")
    if hold_item:
        n_html, d_html, a_html = _format_morgue_item_cell(hold_item)
        inv_rows.append(f'<tr><td><code>CURSOR</code></td><td>{n_html}</td><td>{d_html}</td><td>{a_html}</td></tr>')
    if not inv_rows:
        inv_rows.append('<tr><td colspan="4" class="subtitle">Inventory empty at time of death.</td></tr>')

    heading = "" if compact else "<h2>Morgue Snapshot (Pre-Death Inventory, Equipment &amp; True Affixes)</h2>"
    wrap_cls = "" if compact else "panel"
    return (
        f'<section class="{wrap_cls}">'
        f"{heading}"
        f"{meta_html}"
        "<h3 style='margin:10px 0 6px;font-size:13px;color:var(--muted)'>Equipped Gear &amp; Durability</h3>"
        "<table><thead><tr><th>Slot</th><th>Item / Identity</th><th>Durability</th><th>Stats &amp; True Affixes</th></tr></thead>"
        f"<tbody>{''.join(eq_rows)}</tbody></table>"
        "<h3 style='margin:12px 0 4px;font-size:13px;color:var(--muted)'>8-Slot Belt</h3>"
        f'<div class="belt-grid">{"".join(belt_cells)}</div>'
        f"{grid_html}"
        "<h3 style='margin:10px 0 6px;font-size:13px;color:var(--muted)'>10×4 Inventory Items</h3>"
        "<table><thead><tr><th>Slot</th><th>Item / Identity</th><th>Durability</th><th>Stats &amp; True Affixes</th></tr></thead>"
        f"<tbody>{''.join(inv_rows)}</tbody></table>"
        "</section>"
    )


def _resolve_video_source(
    clip_path: Path,
    *,
    output_dir: Path | None = None,
    embed_clips: bool = False,
    max_embed_bytes: int = 4_000_000,
) -> tuple[str, str, bool]:
    ext = clip_path.suffix.lstrip(".").lower()
    mime = "video/mp4" if ext == "mp4" else "video/webm"
    if embed_clips and clip_path.exists() and clip_path.is_file():
        size_b = clip_path.stat().st_size
        if 0 < size_b <= max_embed_bytes:
            b64 = base64.b64encode(clip_path.read_bytes()).decode("ascii")
            return f"data:{mime};base64,{b64}", mime, True
    if output_dir is not None:
        try:
            rel = os.path.relpath(clip_path.resolve(), output_dir.resolve())
            return Path(rel).as_posix(), mime, False
        except OSError:
            pass
    return clip_path.name, mime, False


def _render_death_clip_html(
    death_clip_path: str | Path | None,
    *,
    output_dir: Path | None = None,
    embed_clips: bool = False,
    compact: bool = False,
    clip_sha256: str = "",
    replay_href: str | None = None,
) -> str:
    if not death_clip_path:
        if not compact:
            return ""
        replay_link = (
            f' <a href="{html.escape(replay_href)}" target="_blank" rel="noopener" '
            'style="color:var(--sky);font-weight:600;margin-left:8px">Open Interactive Map Replay ↗</a>'
            if replay_href
            else ""
        )
        return (
            '<div class="morgue-stat" style="margin-bottom:14px">'
            "No death video clip was recorded for this run (launch <code>dait proxy --capture-display :99</code> "
            f"for automatic 30s+3s <code>/dev/shm</code> ring-buffer capture).{replay_link}"
            "</div>"
        )

    clip_p = Path(death_clip_path)
    src_val, mime, is_embedded = _resolve_video_source(
        clip_p, output_dir=output_dir, embed_clips=embed_clips
    )
    src_esc = html.escape(src_val)
    sha_note = f" · SHA-256 <code>{html.escape(clip_sha256[:12])}…</code>" if clip_sha256 else ""
    embed_note = " · Embedded standalone clip" if is_embedded else f" · File: <code>{html.escape(clip_p.name)}</code>"
    replay_note = (
        f' · <a href="{html.escape(replay_href)}" target="_blank" rel="noopener" '
        'style="color:var(--sky)">2D Map Replay ↗</a>'
        if replay_href
        else ""
    )

    if compact:
        return (
            '<div class="video-wrap">'
            '<video controls preload="metadata" playsinline width="640" height="480" '
            'style="max-width:100%;height:auto;border-radius:8px;border:1px solid var(--border);background:#000">'
            f'<source src="{src_esc}" type="{mime}" />'
            f"Your browser does not support HTML5 video (<code>{html.escape(clip_p.name)}</code>)."
            "</video>"
            '<div class="subtitle" style="font-size:12px;margin-top:8px">'
            f"Death Clip (<code>640x480</code> @ <code>20 FPS</code> · <code>/dev/shm</code> ring buffer)"
            f"{embed_note}{sha_note}{replay_note}"
            "</div>"
            "</div>"
        )

    return (
        '<section class="panel" style="margin-top:20px">'
        "<h2>Death Clip Replay (Final 30s + 3s Post-Death)</h2>"
        '<p class="subtitle" style="margin-bottom:10px">'
        'Captured continuously in <code>/dev/shm</code> (<code>640x480</code> @ <code>20 FPS</code>) '
        f"via headless <code>Xvfb + ffmpeg</code> rolling ring buffer.{embed_note}{sha_note}"
        "</p>"
        '<video controls preload="metadata" playsinline width="640" height="480" '
        'style="max-width:100%;height:auto;border-radius:8px;border:1px solid var(--border);background:#000">'
        f'<source src="{src_esc}" type="{mime}" />'
        f"Your browser does not support HTML5 video (<code>{html.escape(clip_p.name)}</code>)."
        "</video>"
        "</section>"
    )


def render_autopsy_html(
    report: AutopsyReport,
    timeseries: Iterable[TimeseriesPoint] = (),
    *,
    death_snapshot: Any = None,
    death_clip_path: str | Path | None = None,
    output_dir: Path | None = None,
    embed_clips: bool = False,
) -> str:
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

  {_render_morgue_snapshot_html(death_snapshot)}
  {_render_death_clip_html(death_clip_path, output_dir=output_dir, embed_clips=embed_clips)}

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


def _recover_death_snapshot_from_replay(r: RunReceipt) -> dict[str, Any] | None:
    """Best-effort pre-death inventory recovery from tail frames of replay.dait.gz for legacy DEATH runs."""
    if str(getattr(r, "status", "")).upper() != "DEATH":
        return None
    cand_replays: list[Path] = []
    if getattr(r, "replay_path", None):
        cand_replays.append(Path(str(r.replay_path)))
    if getattr(r, "telemetry_path", None):
        cand_replays.append(Path(str(r.telemetry_path)).parent / "replay.dait.gz")

    replay_file = next((p for p in cand_replays if p.exists() and p.is_file()), None)
    if replay_file is None:
        return None

    try:
        from dait.constants import PlayerMode, raw_to_display_hp
        from dait.proto import game_pb2
        from dait.telemetry.morgue import build_death_snapshot

        with replay_file.open("rb") as probe:
            magic = probe.read(2)
        opener = gzip.open if magic == b"\x1f\x8b" else Path.open
        tail: collections.deque[str] = collections.deque(maxlen=40)
        with opener(replay_file, "rt", encoding="utf-8") as fh:
            for line in fh:
                if '"type":"tick"' in line:
                    tail.append(line)

        if not tail:
            return None

        last_alive: game_pb2.FrameUpdate | None = None
        last_alive_tick = -1
        death_tick = -1
        last_seen_tick = -1
        for line in tail:
            obj = json.loads(line)
            tick = int(obj["tick"])
            last_seen_tick = tick
            fr = game_pb2.FrameUpdate()
            fr.ParseFromString(base64.b64decode(obj["frame"]))
            pl = next(
                (p for p in fr.playerData if p.pnum == fr.player),
                fr.playerData[0] if fr.playerData else None,
            )
            if pl is None:
                continue
            hp = raw_to_display_hp(int(pl._pHitPoints))
            if hp > 0 and int(pl._pmode) != int(PlayerMode.PM_DEATH):
                last_alive = fr
                last_alive_tick = tick
            elif death_tick < 0:
                death_tick = tick

        if last_alive is None:
            return None
        if death_tick < 0:
            death_tick = last_seen_tick if last_seen_tick >= last_alive_tick else last_alive_tick

        perm_hp = 0
        perm_mana = 0
        if getattr(r, "autopsy_json", ""):
            try:
                aj = json.loads(r.autopsy_json)
                for fs in aj.get("floor_summaries") or []:
                    perm_hp += int(fs.get("permanent_hp_lost", 0))
                    perm_mana += int(fs.get("permanent_mana_lost", 0))
            except (ValueError, TypeError):
                pass

        snap = build_death_snapshot(
            last_alive,
            run_id=r.run_id,
            agent_id=r.agent_id,
            captured_tick=last_alive_tick,
            death_tick=death_tick,
            permanent_hp_lost=perm_hp,
            permanent_mana_lost=perm_mana,
        ).model_dump()
        snap["_source"] = "replay_fallback"
        return snap
    except Exception:
        return None


def _load_run_death_snapshot(r: RunReceipt, death_snapshots: dict[str, Any] | None) -> dict[str, Any] | None:
    if death_snapshots and r.run_id in death_snapshots:
        return _coerce_snapshot_dict(death_snapshots[r.run_id])
    cand_paths: list[Path] = []
    ds_path = getattr(r, "death_snapshot_path", None)
    if ds_path:
        cand_paths.append(Path(ds_path))
    if r.telemetry_path:
        cand_paths.append(Path(r.telemetry_path).parent / "death_snapshot.json")
    if getattr(r, "replay_path", None):
        cand_paths.append(Path(str(r.replay_path)).parent / "death_snapshot.json")
    for p in cand_paths:
        if p.exists() and p.is_file():
            try:
                loaded = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    return loaded
            except (OSError, json.JSONDecodeError):
                pass
    return _recover_death_snapshot_from_replay(r)


def _load_run_death_clip(r: RunReceipt, death_clips: dict[str, str | Path] | None) -> Path | None:
    cand_paths: list[Path] = []
    if death_clips and r.run_id in death_clips and death_clips[r.run_id]:
        cand_paths.append(Path(death_clips[r.run_id]))
    dc_path = getattr(r, "death_clip_path", None)
    if dc_path:
        cand_paths.append(Path(dc_path))
    for base_attr in ("telemetry_path", "replay_path"):
        base_val = getattr(r, base_attr, None)
        if base_val:
            parent = Path(str(base_val)).parent
            cand_paths.append(parent / "death_clip.webm")
            cand_paths.append(parent / "death_clip.mp4")
    for p in cand_paths:
        try:
            if p.exists() and p.is_file() and p.stat().st_size > 0:
                return p
        except OSError:
            continue
    return None


def _resolve_sibling_replay_href(r: RunReceipt, *, output_dir: Path | None) -> str | None:
    if output_dir is None:
        return None
    for base_attr in ("telemetry_path", "replay_path"):
        base_val = getattr(r, base_attr, None)
        if not base_val:
            continue
        cand = Path(str(base_val)).parent / "replay.html"
        if cand.exists() and cand.is_file():
            try:
                return Path(os.path.relpath(cand.resolve(), output_dir.resolve())).as_posix()
            except OSError:
                continue
    return None


def _render_death_modal_payload(
    r: RunReceipt,
    *,
    is_sim: bool,
    snap: dict[str, Any] | None,
    clip_path: Path | None,
    output_dir: Path | None,
    embed_clips: bool,
    replay_href: str | None,
) -> str:
    eng_badge = (
        '<span class="badge badge-dq">[SIMULATOR — UNOFFICIAL]</span>'
        if is_sim
        else '<span class="badge badge-valid">Official DevilutionX</span>'
    )
    status_cls = "badge-victory" if r.ironman_clear else ("badge-dq" if r.status == "DISQUALIFIED" else "badge-death")
    ev_pills: list[str] = []
    if clip_path is not None:
        ev_pills.append('<span class="pill pill-clip">Death Video Clip</span>')
    if snap is not None:
        if snap.get("_source") == "replay_fallback":
            ev_pills.append('<span class="pill pill-magic">Inventory Recovered (replay.dait.gz)</span>')
        else:
            ev_pills.append('<span class="pill pill-magic">Morgue Snapshot Sealed</span>')

    video_html = _render_death_clip_html(
        clip_path,
        output_dir=output_dir,
        embed_clips=embed_clips,
        compact=True,
        clip_sha256=getattr(r, "death_clip_sha256", "") or "",
        replay_href=replay_href,
    )
    if snap is not None:
        morgue_html = _render_morgue_snapshot_html(snap, compact=True)
    else:
        morgue_html = (
            '<div class="morgue-stat">No pre-death inventory snapshot is available for this run.</div>'
        )

    return (
        '<div style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:flex-start;gap:12px;margin-bottom:14px">'
        "<div>"
        f'<div class="eyebrow">Receipt #{r.receipt_seq} · {html.escape(r.hero_class)} Death Inspection{"".join(ev_pills)}</div>'
        f'<h2 style="margin:4px 0 4px;font-size:20px">{html.escape(r.agent_id)} <span class="subtitle">(v{html.escape(r.agent_version)}) · L{r.max_depth}/48</span></h2>'
        '<div class="subtitle" style="font-size:12px">'
        f'Run: <code>{html.escape(r.run_id)}</code> · XP: <strong>{r.final_xp:,}</strong> '
        f'· Proximate Cause: <code>{html.escape(r.proximate_cause or r.status)}</code> '
        f'· Receipt: <code>{html.escape(r.receipt_sha256[:12])}…</code>'
        "</div>"
        "</div>"
        f'<div style="display:flex;gap:8px;align-items:center">{eng_badge}<span class="badge {status_cls}">{html.escape(r.status)}</span></div>'
        "</div>"
        f"{video_html}"
        '<h3 style="margin:12px 0 8px;font-size:15px">Inventory &amp; Equipment at Time of Death</h3>'
        f"{morgue_html}"
    )


def render_leaderboard_html(
    entries: list[LeaderboardEntry],
    *,
    chain_valid: bool,
    recent_runs: list[RunReceipt] | None = None,
    mode_label: str | None = None,
    death_snapshots: dict[str, Any] | None = None,
    death_clips: dict[str, str | Path] | None = None,
    output_dir: Path | None = None,
    embed_clips: bool = False,
) -> str:
    """Render a self-contained HTML DAIT Class Leaderboard with clickable Death & Inventory viewer."""
    from dait.constants import is_official_devilutionx_engine
    from dait.ledger.store import format_crowns

    chain_badge = (
        '<span class="badge badge-valid">SHA-256 Ledger Chain: VALID</span>'
        if chain_valid
        else '<span class="badge badge-death">SHA-256 Ledger Chain: TAMPER DETECTED</span>'
    )

    run_bundles: list[dict[str, Any]] = []
    seen_dom_ids: set[str] = set()
    best_death_by_leader: dict[tuple[str, str], dict[str, Any]] = {}
    has_sim_runs = False

    for idx, r in enumerate(recent_runs or []):
        is_sim = r.mode == "simulator" or not is_official_devilutionx_engine(r.engine_version)
        if is_sim:
            has_sim_runs = True
        snap = _load_run_death_snapshot(r, death_snapshots)
        clip_path = _load_run_death_clip(r, death_clips)
        inspectable = (str(r.status).upper() == "DEATH") or (snap is not None) or (clip_path is not None)
        slug = re.sub(r"[^A-Za-z0-9_-]+", "_", r.run_id).strip("_") or f"run_{idx}"
        dom_id = slug if slug not in seen_dom_ids else f"{slug}_{idx}"
        seen_dom_ids.add(dom_id)
        bundle = {
            "receipt": r,
            "is_sim": is_sim,
            "snap": snap,
            "clip_path": clip_path,
            "replay_href": _resolve_sibling_replay_href(r, output_dir=output_dir),
            "inspectable": inspectable,
            "dom_id": dom_id,
        }
        run_bundles.append(bundle)
        if inspectable:
            key = (r.agent_id.lower(), r.hero_class.lower())
            prev = best_death_by_leader.get(key)
            if prev is None or (r.max_depth, r.final_xp, r.receipt_seq) > (
                prev["receipt"].max_depth,
                prev["receipt"].final_xp,
                prev["receipt"].receipt_seq,
            ):
                best_death_by_leader[key] = bundle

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
            leader_bundle = best_death_by_leader.get((top.agent_id.lower(), cls_name.lower()))
            leader_btn = (
                f'<div><button type="button" class="btn-link" data-open-death="{html.escape(leader_bundle["dom_id"])}">'
                "Inspect Death &amp; Inventory →</button></div>"
                if leader_bundle is not None
                else ""
            )
            podium_cards.append(
                '<div class="kpi">'
                f'<div class="kpi-label">{cls_name} Leader</div>'
                f'<div class="kpi-value">L{top.best_depth} <span style="font-size:14px;color:var(--muted)">/ 48</span> '
                f'<span style="font-size:20px" title="{top.crowns} difficulties beaten">{crowns_str if top.crowns > 0 else ""}</span></div>'
                f'<div class="kpi-sub"><code>{html.escape(top.agent_id)}</code> · {top.best_xp:,} XP</div>'
                f'<div class="kpi-sub" style="margin-top:4px;font-size:11px">{" · ".join(diff_labels)}</div>'
                f"{leader_btn}"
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

    death_cards: list[str] = []
    modal_templates: list[str] = []
    run_rows: list[str] = []

    inspectable_bundles = [b for b in run_bundles if b["inspectable"]]
    ordered_death_bundles = sorted(
        inspectable_bundles,
        key=lambda b: (1 if b["is_sim"] else 0, -int(b["receipt"].receipt_seq)),
    )

    for b in ordered_death_bundles:
        r = b["receipt"]
        is_sim = b["is_sim"]
        snap = b["snap"]
        clip_path = b["clip_path"]
        dom_id_esc = html.escape(b["dom_id"])

        modal_inner = _render_death_modal_payload(
            r,
            is_sim=is_sim,
            snap=snap,
            clip_path=clip_path,
            output_dir=output_dir,
            embed_clips=embed_clips,
            replay_href=b["replay_href"],
        )
        modal_title = html.escape(f"#{r.receipt_seq} · {r.agent_id} ({r.hero_class}) · L{r.max_depth}/48")
        modal_templates.append(
            f'<template id="death-modal-tpl-{dom_id_esc}" data-dom-id="{dom_id_esc}" data-title="{modal_title}">'
            f"{modal_inner}"
            "</template>"
        )

        eq_items = (snap or {}).get("equipped") or []
        inv_items = (snap or {}).get("inventory") or []
        belt_items = (snap or {}).get("belt") or []
        gold_val = int((snap or {}).get("gold", 0))
        perm_hp = int((snap or {}).get("permanent_hp_lost", 0))
        eq_names = ", ".join(str(it.get("name", "?")) for it in eq_items[:4]) or "No equipped gear"
        if len(eq_items) > 4:
            eq_names += f" +{len(eq_items) - 4} more"
        drain_pill = f' <span class="pill pill-cursed">-{perm_hp} MaxHP</span>' if perm_hp > 0 else ""
        sim_tag = ' <span style="color:#f59e0b;font-weight:700">[SIM]</span>' if is_sim else ""
        clip_badge = '<span class="pill pill-clip">Death Clip</span>' if clip_path is not None else ""
        inv_badge = (
            f'<span class="pill pill-magic">Inventory ({len(eq_items)} eq · {len(inv_items)} bag)</span>'
            if snap is not None
            else ""
        )
        gear_line = (
            f'<div><strong>Equipped:</strong> {html.escape(eq_names)}</div>'
            f'<div><strong>Gold:</strong> {gold_val:,}g · <strong>Belt:</strong> {len(belt_items)}/8{drain_pill}</div>'
            if snap is not None
            else "<div>Pre-death inventory unavailable for this run.</div>"
        )
        death_cards.append(
            f'<div class="death-card" role="button" tabindex="0" data-open-death="{dom_id_esc}">'
            '<div class="death-card-top">'
            "<div>"
            f'<div><strong>{html.escape(r.agent_id)}</strong> · {html.escape(r.hero_class)}{sim_tag}</div>'
            f'<div class="subtitle" style="font-size:11px">#{r.receipt_seq} · <code>{html.escape(r.run_id)}</code> · {r.final_xp:,} XP</div>'
            "</div>"
            f'<div style="text-align:right"><strong style="color:var(--crimson);font-size:18px">L{r.max_depth}</strong>'
            '<span class="subtitle" style="font-size:11px">/48</span></div>'
            "</div>"
            f'<div style="font-size:12px">Cause: <code>{html.escape(r.proximate_cause or r.status)}</code></div>'
            f'<div class="death-card-gear">{gear_line}</div>'
            '<div class="death-card-footer">'
            f'<div style="display:flex;flex-wrap:wrap;gap:4px">{clip_badge}{inv_badge}</div>'
            '<span style="color:var(--accent);font-weight:700;white-space:nowrap">Click to inspect →</span>'
            "</div>"
            "</div>"
        )

    for b in run_bundles:
        r = b["receipt"]
        is_sim = b["is_sim"]
        snap = b["snap"]
        clip_path = b["clip_path"]
        dom_id_esc = html.escape(b["dom_id"])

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
        clip_tag = ' <span class="pill pill-clip">Clip</span>' if clip_path is not None else ""
        if b["inspectable"]:
            if snap:
                eq_cnt = len(snap.get("equipped") or [])
                inv_cnt = len(snap.get("inventory") or [])
                gold_val = int(snap.get("gold", 0))
                perm_hp = int(snap.get("permanent_hp_lost", 0))
                drain_tag = f' <span class="pill pill-cursed">-{perm_hp}HP</span>' if perm_hp > 0 else ""
                summary_line = f'<div><strong>{gold_val:,}g</strong> · {eq_cnt} eq · {inv_cnt} bag{drain_tag}{clip_tag}</div>'
            else:
                summary_line = f'<div>{clip_tag or "Death recorded"}</div>'
            morgue_display = (
                f"{summary_line}"
                f'<button type="button" class="btn-inspect" data-open-death="{dom_id_esc}">Inspect Morgue</button>'
            )
            tr_attrs = f' class="clickable-row" data-open-death="{dom_id_esc}" title="Click to inspect death video &amp; inventory"'
        else:
            morgue_display = "—"
            tr_attrs = ""

        run_rows.append(
            f"<tr{tr_attrs}>"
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
            f"<td>{morgue_display}</td>"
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

    deaths_heading = (
        "Recorded Run Deaths (Click to Inspect Clip &amp; Death Inventory)"
        if (has_sim_runs or (mode_label and "simulator" in mode_label.lower()))
        else "Official Run Deaths (Click to Inspect Clip &amp; Death Inventory)"
    )
    deaths_section_html = (
        '<section class="panel">'
        f"<h2>{deaths_heading}</h2>"
        f'<div class="deaths-grid">{"".join(death_cards)}</div>'
        "</section>"
        if death_cards
        else ""
    )

    modal_script = """<script>
(function() {
  var modal = document.getElementById('dait-death-modal');
  if (!modal) return;
  var bodyEl = document.getElementById('dait-death-modal-body');
  var titleEl = document.getElementById('dait-death-modal-title');
  var counterEl = document.getElementById('dait-death-modal-counter');
  var prevBtn = document.getElementById('dait-death-prev');
  var nextBtn = document.getElementById('dait-death-next');
  var dialogEl = modal.querySelector('.modal-dialog');
  var templates = Array.prototype.slice.call(document.querySelectorAll('template[id^="death-modal-tpl-"]'));
  var orderedIds = templates.map(function(t) { return t.getAttribute('data-dom-id'); });
  var currentIndex = -1;

  function pauseModalVideos() {
    var vids = bodyEl.querySelectorAll('video');
    for (var i = 0; i < vids.length; i++) {
      try {
        vids[i].pause();
        vids[i].currentTime = 0;
      } catch (e) {}
    }
  }

  function openDeathModal(domId) {
    var idx = orderedIds.indexOf(domId);
    if (idx < 0) return;
    var tpl = templates[idx];
    pauseModalVideos();
    bodyEl.innerHTML = '';
    bodyEl.appendChild(tpl.content.cloneNode(true));
    currentIndex = idx;
    titleEl.textContent = tpl.getAttribute('data-title') || domId;
    counterEl.textContent = (idx + 1) + ' / ' + orderedIds.length;
    if (prevBtn) prevBtn.disabled = (idx <= 0);
    if (nextBtn) nextBtn.disabled = (idx >= orderedIds.length - 1);
    modal.hidden = false;
    document.body.style.overflow = 'hidden';
    if (dialogEl) dialogEl.scrollTop = 0;
  }

  function closeDeathModal() {
    if (modal.hidden) return;
    pauseModalVideos();
    bodyEl.innerHTML = '';
    modal.hidden = true;
    document.body.style.overflow = '';
    currentIndex = -1;
  }

  document.addEventListener('click', function(e) {
    if (!modal.hidden) {
      if (e.target === modal || e.target.closest('#dait-death-close')) {
        closeDeathModal();
        return;
      }
      if (e.target.closest('#dait-death-prev') && currentIndex > 0) {
        openDeathModal(orderedIds[currentIndex - 1]);
        return;
      }
      if (e.target.closest('#dait-death-next') && currentIndex >= 0 && currentIndex < orderedIds.length - 1) {
        openDeathModal(orderedIds[currentIndex + 1]);
        return;
      }
    }
    var sel = window.getSelection ? String(window.getSelection()) : '';
    if (sel) return;
    if (e.target.closest('a, video')) return;
    var trigger = e.target.closest('[data-open-death]');
    if (trigger) {
      e.preventDefault();
      openDeathModal(trigger.getAttribute('data-open-death'));
    }
  });

  document.addEventListener('keydown', function(e) {
    if (!modal.hidden) {
      if (e.key === 'Escape') {
        e.preventDefault();
        closeDeathModal();
      } else if (e.key === 'ArrowLeft' && currentIndex > 0) {
        e.preventDefault();
        openDeathModal(orderedIds[currentIndex - 1]);
      } else if (e.key === 'ArrowRight' && currentIndex >= 0 && currentIndex < orderedIds.length - 1) {
        e.preventDefault();
        openDeathModal(orderedIds[currentIndex + 1]);
      }
      return;
    }
    if (e.key === 'Enter' || e.key === ' ') {
      var focused = document.activeElement;
      if (focused && focused.classList && focused.classList.contains('death-card') && focused.hasAttribute('data-open-death')) {
        e.preventDefault();
        openDeathModal(focused.getAttribute('data-open-death'));
      }
    }
  });
})();
</script>"""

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
      <div class="subtitle">1 crown (👑) awarded per difficulty beaten (Normal L16 · Nightmare L32 · Hell L48). Ties broken by XP. Only real DevilutionX runs count officially. Click any death entry to inspect its video replay and death inventory.</div>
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

  {deaths_section_html}

  <section class="panel">
    <h2>Committed Run Receipts (Hash-Chained Audit Log)</h2>
    <table>
      <thead>
        <tr>
          <th>Seq</th><th>Run ID</th><th>Agent</th><th>Class</th><th>Engine</th><th>Status</th>
          <th>Depth</th><th>Crowns</th><th>XP</th><th>Replay</th><th>Morgue</th><th>Receipt SHA-256</th>
        </tr>
      </thead>
      <tbody>{''.join(run_rows) if run_rows else '<tr><td colspan="12" class="subtitle">No finalized receipts.</td></tr>'}</tbody>
    </table>
  </section>

  <div id="dait-death-templates" hidden>
    {''.join(modal_templates)}
  </div>

  <div id="dait-death-modal" class="modal-backdrop" hidden role="dialog" aria-modal="true" aria-label="Run Death and Inventory Viewer">
    <div class="modal-dialog">
      <div class="modal-toolbar">
        <div>
          <strong id="dait-death-modal-title" style="font-size:14px">Run Death Inspection</strong>
          <span id="dait-death-modal-counter" class="subtitle" style="margin-left:8px;font-size:12px"></span>
        </div>
        <div class="modal-nav-group">
          <button type="button" id="dait-death-prev" class="modal-btn">← Prev</button>
          <button type="button" id="dait-death-next" class="modal-btn">Next →</button>
          <button type="button" id="dait-death-close" class="modal-btn">Close ×</button>
        </div>
      </div>
      <div id="dait-death-modal-body"></div>
    </div>
  </div>

  <footer>Generated by DAIT Authoritative Ledger · Cryptographically Hash-Chained SQLite Audit</footer>
</div>
{modal_script}
</body>
</html>
"""
