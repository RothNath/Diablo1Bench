"""Live `/dev/shm` rolling `ffmpeg` ring buffer for Xvfb death-clip capture.

When live DevilutionX Multiplayer + DAPI runs cannot replay deterministically
from Frame 0 (due to hardware RNG entropy, multi-player turn jitter, and
Single-Player-only `--demo` restrictions), `LiveRingBufferRecorder` continuously
captures the active Xvfb display into a RAM-backed bounded segment ring in
`/dev/shm` (`-segment_time 10 -segment_wrap 5`, zero disk I/O until death) and
exports only the final `30s + 3s` post-death clip (`640x480`, `20 FPS`) upon
authentic `DEATH`.
"""

from __future__ import annotations

import json
import shutil
import signal
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from dait.constants import (
    DEFAULT_DEATH_CLIP_MAX_BYTES,
    DEFAULT_DEATH_CLIP_POST_SECONDS,
    DEFAULT_DEATH_CLIP_PRE_SECONDS,
    DEFAULT_RING_SEGMENT_SECONDS,
    DEFAULT_RING_SEGMENT_WRAP,
    DEFAULT_SHM_RING_ROOT,
    DEFAULT_VIDEO_FPS,
    DEFAULT_VIDEO_HEIGHT,
    DEFAULT_VIDEO_WIDTH,
)


@dataclass
class RingBufferConfig:
    """Configuration for `ffmpeg x11grab` rolling segment capture in `/dev/shm`."""

    display: str
    shm_root: Path = Path(DEFAULT_SHM_RING_ROOT)
    width: int = DEFAULT_VIDEO_WIDTH
    height: int = DEFAULT_VIDEO_HEIGHT
    fps: int = DEFAULT_VIDEO_FPS
    segment_time: int = DEFAULT_RING_SEGMENT_SECONDS
    segment_wrap: int = DEFAULT_RING_SEGMENT_WRAP
    pre_death_seconds: float = DEFAULT_DEATH_CLIP_PRE_SECONDS
    post_death_seconds: float = DEFAULT_DEATH_CLIP_POST_SECONDS
    output_format: Literal["webm", "mp4"] = "webm"
    max_clip_bytes: int = DEFAULT_DEATH_CLIP_MAX_BYTES

    def __post_init__(self) -> None:
        self.shm_root = Path(self.shm_root)
        self.output_format = str(self.output_format).strip().lower()  # type: ignore[assignment]
        if self.output_format not in {"webm", "mp4"}:
            raise ValueError(f"Unsupported output_format={self.output_format!r}; expected 'webm' or 'mp4'")
        if self.width <= 0 or self.height <= 0 or self.fps <= 0:
            raise ValueError("Video width, height, and fps must be positive")
        if self.segment_time <= 0 or self.segment_wrap <= 0:
            raise ValueError("segment_time and segment_wrap must be positive")


def _parse_fps_fraction(raw: str | None) -> float:
    if not raw or raw == "0/0":
        return 0.0
    if "/" in raw:
        num_s, den_s = raw.split("/", 1)
        try:
            num = float(num_s)
            den = float(den_s)
            return round(num / den, 3) if den > 0 else 0.0
        except ValueError:
            return 0.0
    try:
        return round(float(raw), 3)
    except ValueError:
        return 0.0


def probe_video_metadata(path: str | Path) -> dict[str, Any]:
    """Run `ffprobe` and return `{width, height, fps, duration_s, size_bytes, codec}`."""
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"Video file not found: {p}")

    proc = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_format",
            "-show_streams",
            "-of",
            "json",
            str(p),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    info = json.loads(proc.stdout or "{}")
    fmt = info.get("format", {})
    streams = info.get("streams", [])
    vstream = next((s for s in streams if s.get("codec_type") == "video"), None) or {}

    duration_s = 0.0
    for cand in (fmt.get("duration"), vstream.get("duration")):
        if cand is not None:
            try:
                val = float(cand)
                if val > 0:
                    duration_s = val
                    break
            except (TypeError, ValueError):
                pass

    fps = _parse_fps_fraction(vstream.get("avg_frame_rate")) or _parse_fps_fraction(
        vstream.get("r_frame_rate")
    )
    size_bytes = p.stat().st_size
    if fmt.get("size") is not None:
        try:
            size_bytes = int(fmt["size"])
        except (TypeError, ValueError):
            pass

    return {
        "width": int(vstream.get("width") or 0),
        "height": int(vstream.get("height") or 0),
        "fps": fps,
        "duration_s": round(duration_s, 3),
        "size_bytes": int(size_bytes),
        "codec": str(vstream.get("codec_name") or ""),
    }


def order_ring_segments(ring_dir: Path, playlist_name: str = "ring.m3u8") -> list[Path]:
    """Return non-empty ring `.ts` segments sorted strictly oldest -> newest."""
    if not ring_dir.exists():
        return []

    playlist_path = ring_dir / playlist_name
    ordered: list[Path] = []
    if playlist_path.exists():
        try:
            for line in playlist_path.read_text(encoding="utf-8", errors="ignore").splitlines():
                stripped = line.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                cand = (ring_dir / stripped).resolve() if not Path(stripped).is_absolute() else Path(stripped)
                if cand.exists() and cand.is_file() and cand.stat().st_size > 0 and cand not in ordered:
                    ordered.append(cand)
        except OSError:
            ordered = []

    disk_segments = [
        p.resolve()
        for p in ring_dir.glob("seg_*.ts")
        if p.is_file() and p.stat().st_size > 0
    ]
    if not disk_segments:
        return [p for p in ordered if p.exists() and p.stat().st_size > 0]

    if not ordered:
        return sorted(disk_segments, key=lambda p: (p.stat().st_mtime_ns, p.name))

    last_playlist_mtime = ordered[-1].stat().st_mtime_ns
    newer_tail = sorted(
        (p for p in disk_segments if p.stat().st_mtime_ns > last_playlist_mtime),
        key=lambda p: (p.stat().st_mtime_ns, p.name),
    )
    if newer_tail:
        newer_set = set(newer_tail)
        ordered = [p for p in ordered if p not in newer_set] + newer_tail

    # Also include any disk segment missing from playlist chronologically if playlist was partial
    present = set(ordered)
    missing = [p for p in disk_segments if p not in present]
    if missing:
        combined = set(ordered) | set(missing)
        return sorted(combined, key=lambda p: (p.stat().st_mtime_ns, p.name))

    return ordered


def _normalize_x11_display(display: str) -> str:
    d = display.strip()
    if not d:
        raise ValueError("capture display must be non-empty")
    last_colon_part = d.split(":")[-1]
    if "." not in last_colon_part:
        return f"{d}.0"
    return d


class LiveRingBufferRecorder:
    """Manages an `ffmpeg x11grab` rolling segment ring in `/dev/shm` for one run."""

    def __init__(self, config: RingBufferConfig) -> None:
        self.config = config
        self._run_id: str | None = None
        self._ring_dir: Path | None = None
        self._proc: subprocess.Popen[bytes] | None = None
        self._log_fh = None
        self._stopped: bool = False

    @property
    def ring_dir(self) -> Path | None:
        return self._ring_dir

    def start(self, run_id: str) -> Path:
        if self._proc is not None:
            raise RuntimeError("LiveRingBufferRecorder already started")
        cfg = self.config
        self._run_id = run_id
        self._stopped = False
        self._ring_dir = cfg.shm_root / run_id
        self._ring_dir.mkdir(parents=True, exist_ok=True)

        inp_display = _normalize_x11_display(cfg.display)
        playlist_path = self._ring_dir / "ring.m3u8"
        seg_pattern = self._ring_dir / "seg_%02d.ts"
        log_path = self._ring_dir / "ffmpeg_capture.log"
        self._log_fh = log_path.open("wb")

        cmd = [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "warning",
            "-y",
            "-f",
            "x11grab",
            "-draw_mouse",
            "0",
            "-framerate",
            str(cfg.fps),
            "-video_size",
            f"{cfg.width}x{cfg.height}",
            "-i",
            inp_display,
            "-an",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-tune",
            "zerolatency",
            "-crf",
            "22",
            "-g",
            str(cfg.fps),
            "-keyint_min",
            str(cfg.fps),
            "-sc_threshold",
            "0",
            "-pix_fmt",
            "yuv420p",
            "-f",
            "segment",
            "-segment_format",
            "mpegts",
            "-segment_time",
            str(cfg.segment_time),
            "-segment_wrap",
            str(cfg.segment_wrap),
            "-reset_timestamps",
            "1",
            "-segment_list",
            str(playlist_path),
            "-segment_list_size",
            str(cfg.segment_wrap),
            str(seg_pattern),
        ]

        self._proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=self._log_fh,
        )
        time.sleep(0.15)
        if self._proc.poll() is not None:
            self._close_log()
            err_text = ""
            try:
                err_text = log_path.read_text(encoding="utf-8", errors="ignore").strip()
            except OSError:
                pass
            raise RuntimeError(
                f"ffmpeg x11grab exited immediately on display {inp_display} (rc={self._proc.returncode}): {err_text}"
            )
        return self._ring_dir

    def _close_log(self) -> None:
        if self._log_fh is not None:
            try:
                self._log_fh.close()
            except OSError:
                pass
            self._log_fh = None

    def stop(self, timeout: float = 6.0) -> None:
        if self._stopped and (self._proc is None or self._proc.poll() is not None):
            self._close_log()
            return
        proc = self._proc
        self._stopped = True
        if proc is None:
            self._close_log()
            return

        if proc.poll() is None:
            if proc.stdin is not None:
                try:
                    proc.stdin.write(b"q\n")
                    proc.stdin.flush()
                    proc.stdin.close()
                except OSError:
                    pass
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                try:
                    proc.send_signal(signal.SIGINT)
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    proc.terminate()
                    try:
                        proc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=2.0)
        self._close_log()

    def _encode_trimmed_clip(
        self,
        *,
        merged_ts: Path,
        output_path: Path,
        trim_start: float,
        duration_cap: float,
        video_kbps: int | None = None,
    ) -> None:
        cfg = self.config
        ext = output_path.suffix.lstrip(".").lower() or cfg.output_format
        if ext not in {"webm", "mp4"}:
            ext = cfg.output_format

        cmd: list[str] = [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "warning",
            "-y",
            "-i",
            str(merged_ts),
            "-ss",
            f"{trim_start:.3f}",
            "-t",
            f"{duration_cap:.3f}",
            "-vf",
            f"fps={cfg.fps},scale={cfg.width}:{cfg.height}:flags=lanczos",
            "-pix_fmt",
            "yuv420p",
            "-an",
        ]
        if ext == "webm":
            kbps = video_kbps or 340
            cmd.extend(
                [
                    "-c:v",
                    "libvpx-vp9",
                    "-b:v",
                    f"{kbps}k",
                    "-maxrate",
                    f"{int(kbps * 1.35)}k",
                    "-bufsize",
                    f"{kbps * 2}k",
                    "-crf",
                    "33",
                    "-deadline",
                    "good",
                    "-cpu-used",
                    "4",
                ]
            )
        else:
            kbps = video_kbps or 360
            if video_kbps is not None:
                cmd.extend(
                    [
                        "-c:v",
                        "libx264",
                        "-preset",
                        "fast",
                        "-b:v",
                        f"{kbps}k",
                        "-maxrate",
                        f"{int(kbps * 1.25)}k",
                        "-bufsize",
                        f"{kbps * 2}k",
                        "-movflags",
                        "+faststart",
                    ]
                )
            else:
                cmd.extend(
                    [
                        "-c:v",
                        "libx264",
                        "-preset",
                        "fast",
                        "-crf",
                        "26",
                        "-maxrate",
                        "400k",
                        "-bufsize",
                        "800k",
                        "-movflags",
                        "+faststart",
                    ]
                )
        cmd.append(str(output_path))
        subprocess.run(cmd, check=True, capture_output=True)

    def finalize_death_clip(self, output_path: str | Path) -> Path | None:
        """Stop capture, concatenate the `/dev/shm` ring, and export final 30s+3s clip."""
        self.stop()
        if self._ring_dir is None or not self._ring_dir.exists():
            return None

        segments = order_ring_segments(self._ring_dir)
        if not segments:
            return None

        out = Path(output_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        concat_txt = self._ring_dir / "concat.txt"
        lines = []
        for seg in segments:
            escaped = str(seg.resolve()).replace("'", "'\\''")
            lines.append(f"file '{escaped}'")
        concat_txt.write_text("\n".join(lines) + "\n", encoding="utf-8")

        merged_ts = self._ring_dir / "merged.ts"
        subprocess.run(
            [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "warning",
                "-y",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(concat_txt),
                "-c",
                "copy",
                str(merged_ts),
            ],
            check=True,
            capture_output=True,
        )
        if not merged_ts.exists() or merged_ts.stat().st_size == 0:
            return None

        meta = probe_video_metadata(merged_ts)
        total_dur = float(meta.get("duration_s") or 0.0)
        cfg = self.config
        target_dur = float(cfg.pre_death_seconds) + float(cfg.post_death_seconds)
        if total_dur <= 0.0:
            total_dur = target_dur
        trim_start = max(0.0, total_dur - target_dur)

        self._encode_trimmed_clip(
            merged_ts=merged_ts,
            output_path=out,
            trim_start=trim_start,
            duration_cap=target_dur,
        )

        if out.exists() and cfg.max_clip_bytes > 0 and out.stat().st_size > cfg.max_clip_bytes:
            actual_dur = max(1.0, min(total_dur, target_dur))
            tight_kbps = max(120, int(cfg.max_clip_bytes * 8 * 0.78 / actual_dur / 1000))
            self._encode_trimmed_clip(
                merged_ts=merged_ts,
                output_path=out,
                trim_start=trim_start,
                duration_cap=target_dur,
                video_kbps=tight_kbps,
            )

        if out.exists() and out.stat().st_size > 0:
            return out
        return None

    def cleanup(self) -> None:
        """Stop capture and delete all `/dev/shm` scratch files for this run."""
        try:
            self.stop()
        finally:
            if self._ring_dir is not None and self._ring_dir.exists():
                shutil.rmtree(self._ring_dir, ignore_errors=True)
