#!/usr/bin/env python3
"""
make_seamless_loop.py — Multi-target seamless ambient video loop & Lo-Fi stream builder.

Supports:
  - Desktop 4K/1080p live wallpapers (wallpaper-4k)
  - PocketFlutter mobile game animated backgrounds (game-light-mp4, adaptive 1280x720 or 720x1280 <= 2.0 MB / ~6.75s)
  - WebGL2 / PWA RPG ambient canvases (pwa-webm, VP9 <= 1.8 MB / ~6.75s)
  - App Store Connect / Google Play Previews (app-preview-16x9, app-preview-9x16 @ 30fps)
  - 30-min / 60-min zero-reencode 4K Lo-Fi streams (--repeat-duration)
  - Stage 3 Visual Gate 3x2 contact sheet + ffprobe JSON verification (--grid-check)
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from fractions import Fraction
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


PROFILES = (
    "wallpaper-4k",
    "game-light-mp4",
    "pwa-webm",
    "app-preview-16x9",
    "app-preview-9x16",
)

MODES = ("xfade", "pingpong")


def ensure_media_tools_on_path() -> None:
    """Ensure Homebrew / local bin directories are on PATH inside sandboxed or launchd shells."""
    extra_dirs = ["/opt/homebrew/bin", "/usr/local/bin", str(Path.home() / ".local" / "bin")]
    current = os.environ.get("PATH", "")
    parts = [p for p in current.split(os.pathsep) if p]
    changed = False
    for d in extra_dirs:
        if d not in parts and Path(d).is_dir():
            parts.insert(0, d)
            changed = True
    if changed:
        os.environ["PATH"] = os.pathsep.join(parts)


def run_cmd(cmd: List[str], check: bool = True) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if check and proc.returncode != 0:
        cmd_str = " ".join(cmd)
        raise RuntimeError(
            f"Command failed (exit {proc.returncode}):\n  {cmd_str}\nStderr:\n{proc.stderr.strip()}"
        )
    return proc


def parse_fps(rate_str: str) -> float:
    if not rate_str or rate_str == "0/0":
        return 24.0
    try:
        return float(Fraction(rate_str))
    except (ValueError, ZeroDivisionError):
        return 24.0


def probe_media(path: Path, count_frames: bool = False) -> Dict[str, Any]:
    if not path.exists():
        raise FileNotFoundError(f"Media file not found: {path}")

    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
    ]
    if count_frames:
        cmd.append("-count_frames")
    cmd.append(str(path))

    proc = run_cmd(cmd)
    data = json.loads(proc.stdout)
    streams = data.get("streams", [])
    fmt = data.get("format", {})

    video_streams = [s for s in streams if s.get("codec_type") == "video"]
    audio_streams = [s for s in streams if s.get("codec_type") == "audio"]

    if not video_streams and not audio_streams:
        raise ValueError(f"No media streams found in {path}")

    v0 = video_streams[0] if video_streams else {}
    dur_candidates = [
        v0.get("duration"),
        fmt.get("duration"),
        (v0.get("tags") or {}).get("DURATION"),
    ]
    duration = 0.0
    for dc in dur_candidates:
        if dc is not None:
            if isinstance(dc, str) and ":" in dc:
                parts = dc.split(":")
                if len(parts) == 3:
                    duration = float(parts[0]) * 3600 + float(parts[1]) * 60 + float(parts[2])
                    break
            try:
                val = float(dc)
                if val > 0:
                    duration = val
                    break
            except ValueError:
                continue

    fps_str = (
        v0.get("avg_frame_rate")
        if v0.get("avg_frame_rate") not in (None, "0/0")
        else v0.get("r_frame_rate", "24/1")
    )
    fps = parse_fps(fps_str)

    nb_frames_raw = v0.get("nb_read_frames") or v0.get("nb_frames")
    if nb_frames_raw is not None and str(nb_frames_raw).isdigit():
        nb_frames = int(nb_frames_raw)
    elif duration > 0 and fps > 0:
        nb_frames = max(1, int(round(duration * fps)))
    else:
        nb_frames = 0

    size_bytes = int(fmt.get("size") or path.stat().st_size)

    return {
        "path": str(path),
        "width": int(v0.get("width", 0)),
        "height": int(v0.get("height", 0)),
        "video_codec": v0.get("codec_name", ""),
        "pix_fmt": v0.get("pix_fmt", ""),
        "fps": round(fps, 4),
        "fps_rational": fps_str,
        "duration_sec": round(duration, 4),
        "nb_frames": nb_frames,
        "video_streams": len(video_streams),
        "audio_streams": len(audio_streams),
        "size_bytes": size_bytes,
        "size_mb": round(size_bytes / (1024.0 * 1024.0), 4),
    }


def build_pre_normalize_chain(
    profile: str,
    in_width: int,
    in_height: int,
    max_width: Optional[int],
    max_height: Optional[int],
    max_long_edge: Optional[int],
    fit_mode: str,
    input_fps_rational: str,
) -> Tuple[str, Optional[int]]:
    """Build spatial & frame-rate normalization filter chain applied once before loop splitting."""
    filters: List[str] = []
    target_fps: Optional[int] = None
    is_portrait = in_height > in_width > 0

    if profile == "app-preview-16x9":
        target_w, target_h = 1920, 1080
        target_fps = 30
    elif profile == "app-preview-9x16":
        target_w, target_h = 1080, 1920
        target_fps = 30
    else:
        target_w, target_h = 0, 0

    if target_w and target_h:
        if fit_mode == "pad":
            filters.append(
                f"scale={target_w}:{target_h}:force_original_aspect_ratio=decrease:flags=lanczos,"
                f"pad={target_w}:{target_h}:(ow-iw)/2:(oh-ih)/2:black"
            )
        else:
            filters.append(
                f"scale={target_w}:{target_h}:force_original_aspect_ratio=increase:flags=lanczos,"
                f"crop={target_w}:{target_h}"
            )
    else:
        if max_width is not None and max_width > 0:
            filters.append(f"scale='min({max_width},iw)':-2:flags=lanczos")
        if max_height is not None and max_height > 0:
            filters.append(f"scale=-2:'min({max_height},ih)':flags=lanczos")

        if max_width is None and max_height is None:
            eff_long_edge = max_long_edge
            if eff_long_edge is None and profile == "game-light-mp4":
                # Adaptive 720p class: 1280x720 for 16:9 landscape, 720x1280 for 9:16 portrait
                eff_long_edge = 1280
            elif eff_long_edge is None and profile == "pwa-webm":
                eff_long_edge = 1920

            if eff_long_edge is not None and eff_long_edge > 0:
                if is_portrait:
                    filters.append(f"scale=-2:'min({eff_long_edge},ih)':flags=lanczos")
                else:
                    filters.append(f"scale='min({eff_long_edge},iw)':-2:flags=lanczos")

        filters.append("scale=trunc(iw/2)*2:trunc(ih/2)*2")

    if target_fps is not None:
        filters.append(f"fps={target_fps}")
    elif input_fps_rational and input_fps_rational != "0/0":
        filters.append(f"fps={input_fps_rational}")

    filters.extend(["format=yuv420p", "setsar=1", "settb=AVTB"])
    return ",".join(filters), target_fps


def build_video_loop_filtergraph(
    mode: str,
    dur: float,
    nb_frames: int,
    eff_fps: float,
    xfade_s: float,
    pre_chain: str,
) -> Tuple[str, float]:
    """Construct the frame-exact [0:v] -> [vout] filtergraph and return expected loop duration."""
    eff_n = max(nb_frames, int(round(dur * eff_fps)))

    if mode == "xfade":
        if xfade_s <= 0:
            raise ValueError("--xfade must be > 0 seconds.")
        if dur <= xfade_s + 0.1:
            raise ValueError(
                f"Input clip duration ({dur:.2f}s) is too short for --xfade {xfade_s:.2f}s."
            )

        if eff_fps > 0 and eff_n > 4:
            xfade_frames = max(1, min(int(round(xfade_s * eff_fps)), (eff_n - 2) // 2))
            main_frames = eff_n - xfade_frames
            offset_frames = max(1, eff_n - 2 * xfade_frames)
            xfade_exact = xfade_frames / eff_fps
            offset = max(1.0 / eff_fps, offset_frames / eff_fps)
            expected_dur = main_frames / eff_fps
            fg = (
                f"[0:v]{pre_chain},split=2[vmain][vhead];"
                f"[vmain]trim=start_frame={xfade_frames}:end_frame={eff_n},setpts=PTS-STARTPTS[main];"
                f"[vhead]trim=start_frame=0:end_frame={xfade_frames},setpts=PTS-STARTPTS[head];"
                f"[main][head]xfade=transition=fade:duration={xfade_exact:.6f}:offset={offset:.6f},"
                f"format=yuv420p[vout]"
            )
            return fg, expected_dur

        offset = max(0.1, dur - 2.0 * xfade_s)
        expected_dur = max(0.2, dur - xfade_s)
        fg = (
            f"[0:v]{pre_chain},split=2[vmain][vhead];"
            f"[vmain]trim=start={xfade_s:.6f}:end={dur:.6f},setpts=PTS-STARTPTS[main];"
            f"[vhead]trim=start=0:end={xfade_s:.6f},setpts=PTS-STARTPTS[head];"
            f"[main][head]xfade=transition=fade:duration={xfade_s:.6f}:offset={offset:.6f},"
            f"format=yuv420p[vout]"
        )
        return fg, expected_dur

    if mode == "pingpong":
        if eff_n > 3:
            # Drop turnaround duplicate (end_frame=eff_n-1) and wrap-around duplicate (start_frame=1)
            trim_expr = f"trim=start_frame=1:end_frame={eff_n - 1}"
            expected_frames = 2 * eff_n - 2
        else:
            trim_expr = "trim=start_frame=1"
            expected_frames = max(2, 2 * eff_n - 1)
        expected_dur = expected_frames / eff_fps if eff_fps > 0 else dur * 2.0
        fg = (
            f"[0:v]{pre_chain},split=2[vfwd][vrev];"
            f"[vfwd]setpts=PTS-STARTPTS[fwd];"
            f"[vrev]{trim_expr},setpts=PTS-STARTPTS,reverse,setpts=PTS-STARTPTS[rev];"
            f"[fwd][rev]concat=n=2:v=1:a=0,format=yuv420p[vout]"
        )
        return fg, expected_dur

    raise ValueError(f"Unsupported loop mode: {mode}")


def profile_video_encode_args(
    profile: str,
    target_fps: Optional[int],
    expected_dur: float = 6.75,
    is_repeated: bool = False,
) -> List[str]:
    args: List[str] = []
    eff_dur = max(1.0, expected_dur)

    if profile == "wallpaper-4k":
        args.extend([
            "-c:v", "libx264",
            "-preset", "slow",
            "-crf", "18",
            "-pix_fmt", "yuv420p",
            "-movflags", "+faststart",
        ])
    elif profile == "game-light-mp4":
        # Budget: <= 2.0 MB for single-cycle loop (both ~6.75s xfade and ~15.8s pingpong)
        max_kbps = 2200 if is_repeated else max(450, min(2200, int((2.0 * 1024 * 1024 * 8 * 0.86) / eff_dur / 1000)))
        buf_kbps = max_kbps * 2
        args.extend([
            "-c:v", "libx264",
            "-preset", "slow",
            "-crf", "26",
            "-maxrate", f"{max_kbps}k",
            "-bufsize", f"{buf_kbps}k",
            "-pix_fmt", "yuv420p",
            "-movflags", "+faststart",
        ])
    elif profile == "pwa-webm":
        # Budget: <= 1.8 MB for single-cycle loop via VP9 Constrained Quality (CQ) mode
        cap_kbps = 1900 if is_repeated else max(400, min(1900, int((1.8 * 1024 * 1024 * 8 * 0.84) / eff_dur / 1000)))
        target_kbps = max(350, int(cap_kbps * 0.85))
        buf_kbps = cap_kbps * 2
        args.extend([
            "-c:v", "libvpx-vp9",
            "-crf", "33",
            "-b:v", f"{target_kbps}k",
            "-minrate", "0",
            "-maxrate", f"{cap_kbps}k",
            "-bufsize", f"{buf_kbps}k",
            "-row-mt", "1",
            "-cpu-used", "2",
            "-pix_fmt", "yuv420p",
        ])
    elif profile in ("app-preview-16x9", "app-preview-9x16"):
        args.extend([
            "-c:v", "libx264",
            "-preset", "slow",
            "-crf", "20",
            "-profile:v", "high",
            "-level", "4.2",
            "-pix_fmt", "yuv420p",
            "-movflags", "+faststart",
        ])
    else:
        raise ValueError(f"Unknown profile: {profile}")

    if target_fps is not None:
        args.extend(["-r", str(target_fps)])
    return args


def build_single_cycle_audio_args(
    profile: str,
    bgm_path: Optional[Path],
    bgm_xfade: float,
    bgm_volume: float,
    silent_aac: bool,
    target_dur: float,
) -> Tuple[List[str], Optional[str], List[str]]:
    """
    Return (extra_input_args, audio_filtergraph_clause, audio_encode_args)
    for single-cycle seamless output.
    """
    if bgm_path is not None and silent_aac:
        raise ValueError("Cannot specify both --bgm and --silent-aac.")

    is_webm = profile == "pwa-webm"

    if bgm_path is not None:
        bgm_meta = probe_media(bgm_path)
        bgm_dur = bgm_meta["duration_sec"]
        axf = max(0.0, min(bgm_xfade, target_dur * 0.25))

        if bgm_dur >= target_dur + axf and axf > 0.05:
            extra_inputs = ["-i", str(bgm_path)]
            afg = (
                f"[1:a]volume={bgm_volume:.4f},asplit=2[amain][ahead];"
                f"[amain]atrim=start={axf:.6f}:end={target_dur + axf:.6f},asetpts=PTS-STARTPTS[am];"
                f"[ahead]atrim=start=0:end={axf:.6f},asetpts=PTS-STARTPTS[ah];"
                f"[am][ah]acrossfade=d={axf:.6f}:c1=tri:c2=tri[aout]"
            )
        else:
            extra_inputs = ["-stream_loop", "-1", "-i", str(bgm_path)]
            fade_d = min(0.25, axf) if axf > 0 else 0.0
            if fade_d > 0.02 and target_dur > 2 * fade_d:
                fade_out_st = max(0.0, target_dur - fade_d)
                afg = (
                    f"[1:a]volume={bgm_volume:.4f},atrim=0:{target_dur:.6f},asetpts=PTS-STARTPTS,"
                    f"afade=t=in:st=0:d={fade_d:.4f},afade=t=out:st={fade_out_st:.4f}:d={fade_d:.4f}[aout]"
                )
            else:
                afg = f"[1:a]volume={bgm_volume:.4f},atrim=0:{target_dur:.6f},asetpts=PTS-STARTPTS[aout]"

        if is_webm:
            a_enc = ["-map", "[aout]", "-c:a", "libopus", "-b:a", "128k", "-shortest"]
        else:
            a_enc = ["-map", "[aout]", "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2", "-shortest"]
        return extra_inputs, afg, a_enc

    if silent_aac:
        if is_webm:
            raise ValueError("--silent-aac is only valid for MP4/MOV profiles (not pwa-webm).")
        extra_inputs = [
            "-f", "lavfi",
            "-i", "anullsrc=channel_layout=stereo:sample_rate=48000",
        ]
        a_enc = [
            "-map", "1:a:0",
            "-c:a", "aac",
            "-b:a", "128k",
            "-ar", "48000",
            "-ac", "2",
            "-shortest",
        ]
        return extra_inputs, None, a_enc

    return [], None, ["-an"]


def build_repeated_stream(
    master_video: Path,
    output_path: Path,
    repeat_duration: float,
    profile: str,
    bgm_path: Optional[Path],
    bgm_volume: float,
    silent_aac: bool,
) -> None:
    """Stream-copy the seamless video master for long 30-min/60-min Lo-Fi outputs."""
    is_webm = profile == "pwa-webm" or output_path.suffix.lower() == ".webm"
    cmd: List[str] = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel", "error",
        "-y",
        "-stream_loop", "-1",
        "-i", str(master_video),
    ]

    if bgm_path is not None:
        cmd.extend(["-stream_loop", "-1", "-i", str(bgm_path)])
        cmd.extend(["-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy"])
        fade_out_st = max(0.0, repeat_duration - 1.5)
        af = f"volume={bgm_volume:.4f},afade=t=in:st=0:d=1.0,afade=t=out:st={fade_out_st:.4f}:d=1.5"
        cmd.extend(["-af", af])
        if is_webm:
            cmd.extend(["-c:a", "libopus", "-b:a", "128k"])
        else:
            cmd.extend(["-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2"])
    elif silent_aac:
        if is_webm:
            raise ValueError("--silent-aac cannot be muxed into a WebM container.")
        cmd.extend([
            "-f", "lavfi",
            "-i", "anullsrc=channel_layout=stereo:sample_rate=48000",
            "-map", "0:v:0",
            "-map", "1:a:0",
            "-c:v", "copy",
            "-c:a", "aac",
            "-b:a", "128k",
            "-ar", "48000",
            "-ac", "2",
        ])
    else:
        cmd.extend(["-map", "0:v:0", "-c:v", "copy", "-an"])

    cmd.extend(["-t", f"{repeat_duration:.4f}"])
    if not is_webm:
        cmd.extend(["-movflags", "+faststart"])
    cmd.append(str(output_path))
    run_cmd(cmd)


def extract_grid_3x2(
    video_path: Path,
    grid_out: Path,
    nb_frames: int,
    duration_sec: float,
    width: int = 0,
    height: int = 0,
) -> Dict[str, Any]:
    """
    Stage 3 Visual Gate: Extract a 6-frame time-ordered 3x2 contact sheet PNG
    spanning frame 0 (0%) through final frame N-1 (100% loop seam).
    """
    grid_out.parent.mkdir(parents=True, exist_ok=True)
    tile_w = 360 if height > width > 0 else 640

    if nb_frames >= 6:
        indices = [int(round(i * (nb_frames - 1) / 5.0)) for i in range(6)]
        select_terms = "+".join(f"eq(n\\,{idx})" for idx in indices)
        vf = (
            f"select='{select_terms}',"
            f"scale={tile_w}:-2:flags=lanczos,"
            f"tile=3x2:padding=4:margin=4:color=0x101014"
        )
        sample_timestamps = [
            round((idx / max(1, nb_frames - 1)) * duration_sec, 3) for idx in indices
        ]
    else:
        fps_sample = 6.0 / max(0.1, duration_sec)
        vf = (
            f"fps={fps_sample:.6f},"
            f"scale={tile_w}:-2:flags=lanczos,"
            f"tile=3x2:padding=4:margin=4:color=0x101014"
        )
        indices = list(range(nb_frames))
        sample_timestamps = []

    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel", "error",
        "-y",
        "-i", str(video_path),
        "-vf", vf,
        "-fps_mode", "vfr",
        "-frames:v", "1",
        str(grid_out),
    ]
    run_cmd(cmd)

    grid_info = probe_media(grid_out)
    return {
        "grid_png": str(grid_out),
        "grid_width": grid_info["width"],
        "grid_height": grid_info["height"],
        "grid_size_kb": round(grid_info["size_bytes"] / 1024.0, 2),
        "sampled_frame_indices": indices,
        "sampled_timestamps_sec": sample_timestamps,
    }


def validate_output(
    out_meta: Dict[str, Any],
    profile: str,
    mode: str,
    expected_dur: float,
    max_width: Optional[int],
    max_height: Optional[int],
    max_long_edge: Optional[int],
    expect_audio_streams: int,
    is_repeated: bool,
    grid_meta: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    checks: Dict[str, Any] = {}

    checks["audio_streams_ok"] = out_meta["audio_streams"] == expect_audio_streams
    checks["expected_audio_streams"] = expect_audio_streams

    dur_tol = 0.25 if mode == "pingpong" or is_repeated else 0.15
    checks["duration_ok"] = abs(out_meta["duration_sec"] - expected_dur) <= dur_tol
    checks["expected_duration_sec"] = round(expected_dur, 4)

    even_dims = (
        out_meta["width"] > 0
        and out_meta["height"] > 0
        and out_meta["width"] % 2 == 0
        and out_meta["height"] % 2 == 0
    )

    if profile == "app-preview-16x9":
        checks["dimensions_ok"] = (out_meta["width"], out_meta["height"]) == (1920, 1080)
        checks["fps_ok"] = abs(out_meta["fps"] - 30.0) <= 0.1
    elif profile == "app-preview-9x16":
        checks["dimensions_ok"] = (out_meta["width"], out_meta["height"]) == (1080, 1920)
        checks["fps_ok"] = abs(out_meta["fps"] - 30.0) <= 0.1
    elif profile == "game-light-mp4":
        dim_ok = even_dims
        if max_width is not None:
            dim_ok = dim_ok and out_meta["width"] <= max_width
        if max_height is not None:
            dim_ok = dim_ok and out_meta["height"] <= max_height
        if max_width is None and max_height is None:
            limit_long = max_long_edge or 1280
            dim_ok = dim_ok and max(out_meta["width"], out_meta["height"]) <= limit_long
        checks["dimensions_ok"] = dim_ok
        checks["fps_ok"] = out_meta["fps"] > 0
    else:
        checks["dimensions_ok"] = even_dims
        checks["fps_ok"] = out_meta["fps"] > 0

    if not is_repeated and profile == "game-light-mp4":
        checks["size_budget_mb"] = 2.0
        checks["size_budget_ok"] = out_meta["size_mb"] <= 2.0
    elif not is_repeated and profile == "pwa-webm":
        checks["size_budget_mb"] = 1.8
        checks["size_budget_ok"] = out_meta["size_mb"] <= 1.8
    else:
        checks["size_budget_mb"] = None
        checks["size_budget_ok"] = True

    if grid_meta is not None:
        checks["grid_exists"] = Path(grid_meta["grid_png"]).is_file() and grid_meta["grid_width"] > 0
    else:
        checks["grid_exists"] = True

    bool_keys = (
        "audio_streams_ok",
        "duration_ok",
        "dimensions_ok",
        "fps_ok",
        "size_budget_ok",
        "grid_exists",
    )
    passed = all(bool(checks[k]) for k in bool_keys)

    return {
        "passed": passed,
        "profile": profile,
        "mode": mode,
        "is_repeated_stream": is_repeated,
        "output": out_meta,
        "grid": grid_meta,
        "checks": checks,
    }


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Build verified seamless video loops across desktop, mobile game, PWA, App Preview, and Lo-Fi targets."
    )
    parser.add_argument("-i", "--input", required=True, type=Path, help="Input raw video path (.mp4/.mov/.webm)")
    parser.add_argument("-o", "--output", required=True, type=Path, help="Output seamless loop path")
    parser.add_argument("--mode", choices=MODES, default="xfade", help="Loop synthesis mode (default: xfade)")
    parser.add_argument("--xfade", type=float, default=1.2, help="Crossfade window in seconds for xfade mode (default: 1.2)")
    parser.add_argument("--profile", choices=PROFILES, default="wallpaper-4k", help="Target export profile")
    parser.add_argument("--max-width", type=int, default=None, help="Explicit maximum width override")
    parser.add_argument("--max-height", type=int, default=None, help="Explicit maximum height override")
    parser.add_argument(
        "--max-long-edge",
        type=int,
        default=None,
        help="Adaptive long-edge cap for landscape & portrait clips (game-light-mp4 defaults to 1280 -> 1280x720 or 720x1280)",
    )
    parser.add_argument("--fit", choices=("crop", "pad"), default="crop", help="Aspect fit strategy for app-preview-* profiles")
    parser.add_argument("--bgm", type=Path, default=None, help="Optional clean ambient/BGM audio file to loop and mux")
    parser.add_argument("--bgm-xfade", type=float, default=0.5, help="Audio crossfade/fade smoothing in seconds (default: 0.5)")
    parser.add_argument("--bgm-volume", type=float, default=1.0, help="Linear volume multiplier for --bgm (default: 1.0)")
    parser.add_argument("--silent-aac", action="store_true", help="Attach silent 48kHz stereo AAC track for App Store Connect")
    parser.add_argument(
        "--repeat-duration",
        type=float,
        default=None,
        help="Generate long Lo-Fi video of <seconds> using zero-reencode -stream_loop video stream-copy",
    )
    parser.add_argument(
        "--keep-master",
        type=Path,
        default=None,
        help="Optional path to save the single-cycle seamless master when --repeat-duration is active",
    )
    parser.add_argument(
        "--grid-check",
        action="store_true",
        help="Run Stage 3 Visual Gate: generate 3x2 contact sheet PNG + ffprobe JSON validation report",
    )
    parser.add_argument("--grid-out", type=Path, default=None, help="Custom path for 3x2 contact sheet PNG")
    parser.add_argument("--report-out", type=Path, default=None, help="Custom path for JSON verification report")
    parser.add_argument("--strict", action="store_true", help="Exit with code 2 if any validation check fails")
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    ensure_media_tools_on_path()
    args = parse_args(argv)

    if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
        print("ERROR: ffmpeg and ffprobe must be installed and on PATH.", file=sys.stderr)
        return 1

    in_meta = probe_media(args.input, count_frames=True)
    if in_meta["video_streams"] == 0:
        print(f"ERROR: Input file has no video stream: {args.input}", file=sys.stderr)
        return 1

    args.output.parent.mkdir(parents=True, exist_ok=True)

    pre_chain, target_fps = build_pre_normalize_chain(
        profile=args.profile,
        in_width=in_meta["width"],
        in_height=in_meta["height"],
        max_width=args.max_width,
        max_height=args.max_height,
        max_long_edge=args.max_long_edge,
        fit_mode=args.fit,
        input_fps_rational=in_meta["fps_rational"],
    )
    eff_fps = float(target_fps) if target_fps is not None else in_meta["fps"]
    eff_nb_frames = (
        int(round(in_meta["duration_sec"] * eff_fps))
        if target_fps is not None
        else in_meta["nb_frames"]
    )

    video_fg, single_loop_dur = build_video_loop_filtergraph(
        mode=args.mode,
        dur=in_meta["duration_sec"],
        nb_frames=eff_nb_frames,
        eff_fps=eff_fps,
        xfade_s=args.xfade,
        pre_chain=pre_chain,
    )
    is_repeated = args.repeat_duration is not None and args.repeat_duration > 0
    v_enc_args = profile_video_encode_args(
        args.profile,
        target_fps,
        expected_dur=single_loop_dur,
        is_repeated=is_repeated,
    )

    with tempfile.TemporaryDirectory(prefix="ambient_loop_") as tmp_dir:
        if is_repeated:
            master_ext = ".webm" if args.profile == "pwa-webm" else ".mp4"
            master_target = (
                args.keep_master if args.keep_master is not None else (Path(tmp_dir) / f"master{master_ext}")
            )
            master_target.parent.mkdir(parents=True, exist_ok=True)

            cmd_master = [
                "ffmpeg",
                "-hide_banner",
                "-loglevel", "error",
                "-y",
                "-i", str(args.input),
                "-filter_complex", video_fg,
                "-map", "[vout]",
                *v_enc_args,
                "-an",
                str(master_target),
            ]
            run_cmd(cmd_master)

            build_repeated_stream(
                master_video=master_target,
                output_path=args.output,
                repeat_duration=float(args.repeat_duration),
                profile=args.profile,
                bgm_path=args.bgm,
                bgm_volume=args.bgm_volume,
                silent_aac=args.silent_aac,
            )
            expected_final_dur = float(args.repeat_duration)
        else:
            extra_in, audio_fg, a_enc_args = build_single_cycle_audio_args(
                profile=args.profile,
                bgm_path=args.bgm,
                bgm_xfade=args.bgm_xfade,
                bgm_volume=args.bgm_volume,
                silent_aac=args.silent_aac,
                target_dur=single_loop_dur,
            )
            full_fg = f"{video_fg};{audio_fg}" if audio_fg else video_fg
            cmd_single = [
                "ffmpeg",
                "-hide_banner",
                "-loglevel", "error",
                "-y",
                "-i", str(args.input),
                *extra_in,
                "-filter_complex", full_fg,
                "-map", "[vout]",
                *v_enc_args,
                *a_enc_args,
                str(args.output),
            ]
            run_cmd(cmd_single)
            expected_final_dur = single_loop_dur

    need_frame_count = args.profile == "pwa-webm" or args.output.suffix.lower() == ".webm"
    out_meta = probe_media(args.output, count_frames=need_frame_count)

    grid_meta: Optional[Dict[str, Any]] = None
    if args.grid_check:
        grid_path = args.grid_out or args.output.with_name(f"{args.output.stem}_grid_3x2.png")
        grid_meta = extract_grid_3x2(
            video_path=args.output,
            grid_out=grid_path,
            nb_frames=out_meta["nb_frames"],
            duration_sec=out_meta["duration_sec"],
            width=out_meta["width"],
            height=out_meta["height"],
        )

    expect_audio = 1 if (args.bgm is not None or args.silent_aac) else 0
    report = validate_output(
        out_meta=out_meta,
        profile=args.profile,
        mode=args.mode,
        expected_dur=expected_final_dur,
        max_width=args.max_width,
        max_height=args.max_height,
        max_long_edge=args.max_long_edge,
        expect_audio_streams=expect_audio,
        is_repeated=is_repeated,
        grid_meta=grid_meta,
    )
    report["input"] = {
        "path": in_meta["path"],
        "width": in_meta["width"],
        "height": in_meta["height"],
        "fps": in_meta["fps"],
        "duration_sec": in_meta["duration_sec"],
        "audio_streams": in_meta["audio_streams"],
    }

    if args.grid_check or args.report_out is not None:
        report_path = args.report_out or args.output.with_name(f"{args.output.stem}_verify.json")
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        report["report_json"] = str(report_path)

    print(json.dumps(report, indent=2))

    if args.strict and not report["passed"]:
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
