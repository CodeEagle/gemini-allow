#!/usr/bin/env python3
"""Parser for modern Apple dual-JSON .ips crash (309) and JetsamEvent (298) logs."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


@dataclass
class UsedImage:
    index: int
    uuid: str
    base: int
    size: int
    name: str
    path: str
    arch: str = "arm64"


@dataclass
class StackFrame:
    frame_index: int
    image_index: int
    image_name: str
    image_offset: int
    load_address: int
    address: int
    symbol: str = ""
    symbol_location: Optional[int] = None
    source_file: str = ""
    source_line: Optional[int] = None
    symbolicated: str = ""


@dataclass
class JetsamProcess:
    name: str
    pid: int
    uuid: str
    reason: str
    rpages: int
    peak_pages: int
    memory_mb: float
    peak_mb: float
    states: List[str] = field(default_factory=list)
    exceeds_extension_limit: bool = False
    coalition_name: str = ""
    bundle_id: str = ""


@dataclass
class ParsedIPS:
    file_path: str
    filename: str
    bug_type: str
    proc_name: str
    bundle_id: str
    app_version: str
    os_version: str
    model_code: str
    timestamp_raw: str
    timestamp_utc: Optional[datetime]
    incident_id: str = ""
    app_name: str = ""
    coalition_name: str = ""
    # Crash (309) fields
    exception: Dict[str, Any] = field(default_factory=dict)
    termination: Dict[str, Any] = field(default_factory=dict)
    asi: Dict[str, List[str]] = field(default_factory=dict)
    faulting_thread: Optional[int] = None
    faulting_thread_name: str = ""
    frames: List[StackFrame] = field(default_factory=list)
    used_images: List[UsedImage] = field(default_factory=list)
    # Jetsam (298) fields
    page_size: int = 16384
    largest_process: str = ""
    jetsam_processes: List[JetsamProcess] = field(default_factory=list)
    memory_status: Dict[str, Any] = field(default_factory=dict)


def normalize_uuid(raw: str) -> str:
    return re.sub(r"[^0-9A-Fa-f]", "", str(raw or "")).upper()


def parse_apple_timestamp(raw: str) -> Optional[datetime]:
    """Parse Apple .ips timestamp formats into timezone-aware UTC datetime."""
    text = str(raw or "").strip()
    if not text:
        return None
    # Examples:
    # "2026-12-09 18:20:01.00 +0800"
    # "2026-12-09 18:20:01.1234 +0800"
    # "2026-12-09T10:20:01Z"
    # "2026-12-09 18:20:01 +0800"
    iso_candidate = text
    if iso_candidate.endswith("Z"):
        iso_candidate = iso_candidate[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(iso_candidate)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        pass

    # Normalize fractional seconds and space before timezone offset
    m = re.match(
        r"^(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}:\d{2})(?:\.(\d+))?\s*([+-]\d{2}:?\d{2}|Z)?$",
        text,
    )
    if not m:
        return None
    date_part, time_part, frac, tz_part = m.groups()
    frac_str = ""
    if frac:
        frac_str = "." + (frac[:6].ljust(6, "0"))
    tz_str = "+00:00"
    if tz_part and tz_part != "Z":
        if ":" in tz_part:
            tz_str = tz_part
        else:
            tz_str = f"{tz_part[:3]}:{tz_part[3:]}"
    try:
        dt = datetime.fromisoformat(f"{date_part}T{time_part}{frac_str}{tz_str}")
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _load_dual_json(text: str) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Load modern Apple .ips dual-JSON (header JSON on line 1 + body JSON)."""
    stripped = text.lstrip()
    if not stripped:
        raise ValueError("Empty .ips content")

    decoder = json.JSONDecoder()
    first_obj, idx = decoder.raw_decode(stripped)
    if not isinstance(first_obj, dict):
        raise ValueError("First JSON object in .ips is not a dict")

    rest = stripped[idx:].lstrip()
    if not rest:
        # Single-JSON .ips fallback
        return first_obj, first_obj

    second_obj, _ = decoder.raw_decode(rest)
    if not isinstance(second_obj, dict):
        raise ValueError("Second JSON object in .ips is not a dict")
    return first_obj, second_obj


def _extract_os_version(header: Dict[str, Any], body: Dict[str, Any]) -> str:
    os_v = body.get("osVersion")
    if isinstance(os_v, dict):
        train = str(os_v.get("train") or "").strip()
        build = str(os_v.get("build") or "").strip()
        if train and build:
            return f"{train} ({build})"
        return train or build
    if isinstance(os_v, str) and os_v.strip():
        return os_v.strip()
    return str(header.get("os_version") or body.get("build") or "").strip()


def _parse_used_images(body: Dict[str, Any]) -> List[UsedImage]:
    images: List[UsedImage] = []
    raw_images = body.get("usedImages")
    if not isinstance(raw_images, list):
        return images
    for idx, item in enumerate(raw_images):
        if not isinstance(item, dict):
            continue
        base_raw = item.get("base", 0)
        try:
            base = int(base_raw, 0) if isinstance(base_raw, str) else int(base_raw or 0)
        except (ValueError, TypeError):
            base = 0
        try:
            size = int(item.get("size") or 0)
        except (ValueError, TypeError):
            size = 0
        images.append(
            UsedImage(
                index=idx,
                uuid=normalize_uuid(str(item.get("uuid") or "")),
                base=base,
                size=size,
                name=str(item.get("name") or ""),
                path=str(item.get("path") or ""),
                arch=str(item.get("arch") or "arm64"),
            )
        )
    return images


def _parse_crash_309(
    header: Dict[str, Any], body: Dict[str, Any], parsed: ParsedIPS
) -> None:
    parsed.used_images = _parse_used_images(body)
    img_by_idx = {img.index: img for img in parsed.used_images}

    exc = body.get("exception")
    if isinstance(exc, dict):
        parsed.exception = {
            k: exc.get(k)
            for k in ("type", "signal", "subtype", "codes", "rawCodes")
            if exc.get(k) is not None
        }

    term = body.get("termination")
    if isinstance(term, dict):
        parsed.termination = {
            k: term.get(k)
            for k in ("namespace", "code", "indicator", "byProc", "byPid", "reasons")
            if term.get(k) is not None
        }

    asi_raw = body.get("asi")
    if isinstance(asi_raw, dict):
        asi_clean: Dict[str, List[str]] = {}
        for k, v in asi_raw.items():
            if isinstance(v, list):
                lines = [str(x).strip() for x in v if str(x).strip()]
                if lines:
                    asi_clean[str(k)] = lines
            elif isinstance(v, str) and v.strip():
                asi_clean[str(k)] = [v.strip()]
        parsed.asi = asi_clean
    elif isinstance(body.get("asiBacktrace"), list):
        parsed.asi = {"asiBacktrace": [str(x) for x in body["asiBacktrace"] if x]}

    # Also capture fatalError / lastExceptionBacktrace if present
    ft = body.get("faultingThread")
    threads = body.get("threads")
    target_thread: Optional[Dict[str, Any]] = None
    if isinstance(threads, list) and threads:
        if isinstance(ft, int) and 0 <= ft < len(threads):
            parsed.faulting_thread = ft
            target_thread = threads[ft]
        else:
            for idx, th in enumerate(threads):
                if isinstance(th, dict) and th.get("triggered"):
                    parsed.faulting_thread = idx
                    target_thread = th
                    break
            if target_thread is None and isinstance(threads[0], dict):
                parsed.faulting_thread = 0
                target_thread = threads[0]

    if isinstance(target_thread, dict):
        parsed.faulting_thread_name = str(
            target_thread.get("name") or target_thread.get("queue") or ""
        )
        raw_frames = target_thread.get("frames") or []
        if isinstance(raw_frames, list):
            for f_idx, fr in enumerate(raw_frames[:30]):
                if not isinstance(fr, dict):
                    continue
                img_idx = int(fr.get("imageIndex", -1))
                img = img_by_idx.get(img_idx)
                load_addr = img.base if img else 0
                img_name = img.name if img else f"image#{img_idx}"
                offset_raw = fr.get("imageOffset", 0)
                try:
                    img_offset = (
                        int(offset_raw, 0)
                        if isinstance(offset_raw, str)
                        else int(offset_raw or 0)
                    )
                except (ValueError, TypeError):
                    img_offset = 0
                addr = load_addr + img_offset if load_addr else img_offset
                parsed.frames.append(
                    StackFrame(
                        frame_index=f_idx,
                        image_index=img_idx,
                        image_name=img_name,
                        image_offset=img_offset,
                        load_address=load_addr,
                        address=addr,
                        symbol=str(fr.get("symbol") or ""),
                        symbol_location=fr.get("symbolLocation"),
                        source_file=str(fr.get("sourceFile") or ""),
                        source_line=fr.get("sourceLine"),
                    )
                )


def _parse_jetsam_298(
    header: Dict[str, Any], body: Dict[str, Any], parsed: ParsedIPS
) -> None:
    try:
        page_size = int(body.get("pageSize") or 16384)
    except (ValueError, TypeError):
        page_size = 16384
    if page_size <= 0:
        page_size = 16384
    parsed.page_size = page_size
    parsed.largest_process = str(body.get("largestProcess") or "")
    ms = body.get("memoryStatus")
    if isinstance(ms, dict):
        parsed.memory_status = ms

    raw_procs = body.get("processes")
    if not isinstance(raw_procs, list):
        return

    bytes_per_mb = 1024.0 * 1024.0
    for proc in raw_procs:
        if not isinstance(proc, dict):
            continue
        name = str(proc.get("name") or "")
        reason = str(proc.get("reason") or "").strip()
        try:
            rpages = int(proc.get("rpages") or 0)
        except (ValueError, TypeError):
            rpages = 0
        peak_raw = proc.get("rpages_max") or proc.get("lifetimeMax") or rpages
        try:
            peak_pages = max(rpages, int(peak_raw or 0))
        except (ValueError, TypeError):
            peak_pages = rpages
        mem_mb = round((rpages * page_size) / bytes_per_mb, 2)
        peak_mb = round((peak_pages * page_size) / bytes_per_mb, 2)
        states_raw = proc.get("states") or []
        states = [str(s) for s in states_raw] if isinstance(states_raw, list) else []
        try:
            pid = int(proc.get("pid") or 0)
        except (ValueError, TypeError):
            pid = 0
        is_ext = "extension" in name.lower() or "keyboard" in name.lower()
        exceeds_ext = (peak_mb >= 25.0 or mem_mb >= 25.0) and (is_ext or bool(reason))
        parsed.jetsam_processes.append(
            JetsamProcess(
                name=name,
                pid=pid,
                uuid=normalize_uuid(str(proc.get("uuid") or "")),
                reason=reason,
                rpages=rpages,
                peak_pages=peak_pages,
                memory_mb=mem_mb,
                peak_mb=peak_mb,
                states=states,
                exceeds_extension_limit=exceeds_ext,
                coalition_name=str(proc.get("coalitionName") or proc.get("coalition") or ""),
                bundle_id=str(proc.get("bundleID") or proc.get("bundleId") or ""),
            )
        )


_PROCESS_ALIAS_GROUPS: Tuple[Tuple[str, ...], ...] = (
    (
        "typewriter",
        "typewriterkeyboard",
        "typewriterkeyboardextension",
        "typewriterkit",
        "keyboardsmith",
        "keysmith",
        "com.codeeagle",
    ),
)


def expand_process_filter_tokens(process_filter: Optional[str]) -> List[str]:
    """Split `|` / `,`-delimited process filter and expand known project aliases."""
    raw = str(process_filter or "").strip()
    if not raw:
        return []
    tokens: List[str] = []
    seen: set[str] = set()
    for part in re.split(r"[|,]", raw):
        tok = part.strip().lower()
        if not tok:
            continue
        if tok not in seen:
            seen.add(tok)
            tokens.append(tok)
        for group in _PROCESS_ALIAS_GROUPS:
            if tok in group or any(tok == g or (len(tok) >= 6 and g.startswith(tok)) for g in group):
                for alias in group:
                    if alias not in seen:
                        seen.add(alias)
                        tokens.append(alias)
    return tokens


def parse_ips_text(text: str, file_path: str = "<memory>") -> ParsedIPS:
    header, body = _load_dual_json(text)
    bug_type = str(header.get("bug_type") or body.get("bug_type") or "").strip()
    app_name = str(header.get("app_name") or "").strip()
    coalition_name = str(body.get("coalitionName") or header.get("coalitionName") or "").strip()
    proc_name = str(
        body.get("procName")
        or app_name
        or body.get("largestProcess")
        or Path(file_path).stem
    ).strip()
    bundle_id = str(
        body.get("bundleInfo", {}).get("CFBundleIdentifier")
        if isinstance(body.get("bundleInfo"), dict)
        else ""
    ) or str(header.get("bundleID") or "")
    app_version = str(
        body.get("bundleInfo", {}).get("CFBundleShortVersionString")
        if isinstance(body.get("bundleInfo"), dict)
        else ""
    ) or str(header.get("app_version") or "")
    ts_raw = str(body.get("captureTime") or header.get("timestamp") or "").strip()
    ts_utc = parse_apple_timestamp(ts_raw)
    if ts_utc is None and header.get("timestamp"):
        ts_utc = parse_apple_timestamp(str(header.get("timestamp")))

    parsed = ParsedIPS(
        file_path=str(file_path),
        filename=Path(file_path).name,
        bug_type=bug_type,
        proc_name=proc_name,
        bundle_id=bundle_id,
        app_version=app_version,
        os_version=_extract_os_version(header, body),
        model_code=str(body.get("modelCode") or header.get("modelCode") or ""),
        timestamp_raw=ts_raw,
        timestamp_utc=ts_utc,
        incident_id=str(header.get("incident_id") or body.get("incident") or ""),
        app_name=app_name,
        coalition_name=coalition_name,
    )

    if bug_type == "298" or "processes" in body and "pageSize" in body:
        if not parsed.bug_type:
            parsed.bug_type = "298"
        _parse_jetsam_298(header, body, parsed)
    else:
        if not parsed.bug_type:
            parsed.bug_type = "309"
        _parse_crash_309(header, body, parsed)

    return parsed


def parse_ips_file(path: Path) -> Optional[ParsedIPS]:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
        return parse_ips_text(text, file_path=str(path))
    except Exception:
        return None


def _tokens_match_any(tokens: List[str], fields: List[str]) -> bool:
    for f in fields:
        if not f:
            continue
        low = f.lower()
        if any(tok in low for tok in tokens):
            return True
    return False


def matches_filter(
    parsed: ParsedIPS,
    process_filter: Optional[str] = None,
    since_hours: Optional[float] = None,
    now_utc: Optional[datetime] = None,
) -> bool:
    """Return True if a parsed .ips matches process_filter and since_hours."""
    if since_hours is not None and since_hours > 0:
        ref_now = now_utc or datetime.now(timezone.utc)
        cutoff = ref_now - timedelta(hours=float(since_hours))
        if parsed.timestamp_utc is not None and parsed.timestamp_utc < cutoff:
            return False

    tokens = expand_process_filter_tokens(process_filter)
    if not tokens:
        return True

    # Direct match on crash metadata & body fields
    haystack = [
        parsed.proc_name,
        parsed.app_name,
        parsed.bundle_id,
        parsed.coalition_name,
        parsed.filename,
        parsed.largest_process,
    ]
    if _tokens_match_any(tokens, haystack):
        return True

    # For Crash (309), also match main binary / app / extension / embedded framework images
    if parsed.bug_type != "298" and parsed.used_images:
        for img in parsed.used_images:
            path_low = img.path.lower()
            if img.index == 0 or any(seg in path_low for seg in (".app/", ".appex/", "/frameworks/")):
                if _tokens_match_any(tokens, [img.name, img.path]):
                    return True

    # For Jetsam (298), match if any killed or tracked process matches filter
    if parsed.bug_type == "298":
        for jp in parsed.jetsam_processes:
            if _tokens_match_any(tokens, [jp.name, jp.coalition_name, jp.bundle_id]):
                return True

    return False


def filter_jetsam_processes(
    parsed: ParsedIPS, process_filter: Optional[str] = None
) -> List[JetsamProcess]:
    """Return the relevant Jetsam processes (matching filter or killed)."""
    tokens = expand_process_filter_tokens(process_filter)
    if tokens:
        matched = [
            p
            for p in parsed.jetsam_processes
            if _tokens_match_any(tokens, [p.name, p.coalition_name, p.bundle_id])
        ]
        if matched:
            return sorted(matched, key=lambda p: (not bool(p.reason), -p.peak_mb))
    killed = [p for p in parsed.jetsam_processes if p.reason]
    if killed:
        return sorted(killed, key=lambda p: -p.peak_mb)[:10]
    return sorted(parsed.jetsam_processes, key=lambda p: -p.peak_mb)[:5]
