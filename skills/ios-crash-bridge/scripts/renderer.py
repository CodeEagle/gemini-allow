#!/usr/bin/env python3
"""LLM-friendly Markdown summary renderer for parsed iOS crash & Jetsam logs."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Dict, List, Optional

from device_puller import PullResult
from ips_parser import ParsedIPS, filter_jetsam_processes


def _fmt_dt(dt: Optional[datetime], fallback: str = "") -> str:
    if dt is not None:
        return dt.astimezone().strftime("%Y-%m-%d %H:%M:%S %z")
    return fallback or "unknown"


def _render_crash_309(
    entry: ParsedIPS,
    symbolicated_bins: Dict[str, str],
) -> List[str]:
    lines: List[str] = []
    title_ver = f" v{entry.app_version}" if entry.app_version else ""
    lines.append(f"### [Crash 309] `{entry.proc_name}`{title_ver} — {_fmt_dt(entry.timestamp_utc, entry.timestamp_raw)}")
    lines.append("")
    lines.append(f"- **文件**: `{entry.filename}`")
    if entry.bundle_id:
        lines.append(f"- **Bundle ID**: `{entry.bundle_id}`")
    if entry.os_version or entry.model_code:
        lines.append(f"- **系统/机型**: iOS `{entry.os_version or 'unknown'}` ({entry.model_code or 'unknown'})")
    lines.append(f"- **bug_type**: `{entry.bug_type}`")

    if entry.exception:
        exc_parts = [f"{k}={v}" for k, v in entry.exception.items() if k in {"type", "signal", "subtype", "codes"}]
        lines.append(f"- **Exception**: `{', '.join(exc_parts)}`")

    if entry.termination:
        term_parts = []
        for k in ("namespace", "code", "indicator", "byProc"):
            if entry.termination.get(k) is not None:
                term_parts.append(f"{k}={entry.termination[k]}")
        if term_parts:
            lines.append(f"- **Termination**: `{', '.join(term_parts)}`")
        reasons = entry.termination.get("reasons")
        if isinstance(reasons, list) and reasons:
            lines.append(f"- **Termination Reasons**: {'; '.join(str(r) for r in reasons)}")

    if symbolicated_bins:
        matched_desc = ", ".join(f"`{k}`" for k in sorted(symbolicated_bins.keys()))
        lines.append(f"- **已 UUID 校验符号化镜像**: {matched_desc}")

    if entry.asi:
        lines.append("")
        lines.append("#### 断言与错误上下文 (`asi`)")
        lines.append("```text")
        for subsys, msgs in entry.asi.items():
            for msg in msgs:
                lines.append(f"[{subsys}] {msg}")
        lines.append("```")

    if entry.frames:
        th_label = f"Thread {entry.faulting_thread}" if entry.faulting_thread is not None else "Faulting Thread"
        if entry.faulting_thread_name:
            th_label += f" ({entry.faulting_thread_name})"
        lines.append("")
        lines.append(f"#### 崩溃线程调用栈（{th_label}，前 {len(entry.frames)} 帧）")
        lines.append("```text")
        for fr in entry.frames[:30]:
            if fr.symbolicated:
                desc = fr.symbolicated
            elif fr.symbol:
                loc = f" + {fr.symbol_location}" if fr.symbol_location is not None else ""
                src = f" ({fr.source_file}:{fr.source_line})" if fr.source_file and fr.source_line else ""
                desc = f"{fr.symbol}{loc}{src}"
            else:
                desc = f"{fr.image_name} + {fr.image_offset} ({hex(fr.address)})"
            lines.append(f"{fr.frame_index:<2d} {fr.image_name:<30s} {desc}")
        lines.append("```")

    lines.append("")
    return lines


def _render_jetsam_298(
    entry: ParsedIPS,
    process_filter: Optional[str] = None,
) -> List[str]:
    lines: List[str] = []
    lines.append(f"### [Jetsam 298] `{entry.filename}` — {_fmt_dt(entry.timestamp_utc, entry.timestamp_raw)}")
    lines.append("")
    if entry.os_version or entry.model_code:
        lines.append(f"- **系统/机型**: iOS `{entry.os_version or 'unknown'}` ({entry.model_code or 'unknown'})")
    lines.append(f"- **bug_type**: `298` (JetsamEvent) · **pageSize**: `{entry.page_size}` bytes")
    if entry.largest_process:
        lines.append(f"- **largestProcess**: `{entry.largest_process}`")

    procs = filter_jetsam_processes(entry, process_filter=process_filter)
    if procs:
        lines.append("")
        lines.append("| 进程 | PID | 强杀原因 (`reason`) | 内存 (MB) | 峰值 (MB) | 峰值页数 (`peak_pages`) | 告警 |")
        lines.append("| --- | ---: | --- | ---: | ---: | ---: | --- |")
        for p in procs:
            warn = "⚠️ 超 25MB 扩展限额" if p.exceeds_extension_limit else ""
            reason = p.reason or "-"
            lines.append(
                f"| `{p.name}` | {p.pid} | `{reason}` | {p.memory_mb:.2f} | {p.peak_mb:.2f} | {p.peak_pages} | {warn} |"
            )
    lines.append("")
    return lines


def render_summary_markdown(
    entries: List[ParsedIPS],
    pull_result: PullResult,
    symbolicated_map: Dict[str, Dict[str, str]],
    request_id: str = "manual",
    process_filter: Optional[str] = None,
    since_hours: Optional[float] = None,
    binary_hint: Optional[str] = None,
) -> str:
    now_str = datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S %z")
    lines: List[str] = [
        "# iOS 真机崩溃与 Jetsam 诊断摘要",
        "",
        f"- **生成时间**: `{now_str}`",
        f"- **请求 ID**: `{request_id}`",
        f"- **过滤条件**: process=`{process_filter or '*'}` · since_hours=`{since_hours if since_hours is not None else 'all'}` · binary_hint=`{binary_hint or 'auto'}`",
        f"- **原始 `.ips` 总数**: `{pull_result.total_raw_files}`（本次增量新增 `{len(pull_result.copied_files)}`）",
        f"- **命中条目数**: `{len(entries)}`",
        f"- **可用/已用后端**: available=`{', '.join(pull_result.backends_available) or 'none'}` · used=`{', '.join(pull_result.backends_used) or 'none'}`",
    ]

    if pull_result.connected_devices:
        dev_strs = [
            f"{d.get('name', 'iPhone')} ({d.get('product_type', '')} iOS {d.get('os_version', '')} [{d.get('udid', '')[:12]}])".strip()
            for d in pull_result.connected_devices
        ]
        lines.append(f"- **已连接设备**: {'; '.join(dev_strs)}")
    else:
        lines.append("- **已连接设备**: 无")

    if pull_result.diagnostics:
        lines.append("")
        lines.append("## 设备连接与后端诊断")
        for diag in pull_result.diagnostics:
            lines.append(f"- ⚠️ {diag}")

    if pull_result.warnings:
        lines.append("")
        lines.append("## 警告")
        for w in pull_result.warnings:
            lines.append(f"- {w}")

    lines.append("")
    lines.append("## 崩溃与 Jetsam 详情（按时间倒序）")
    lines.append("")

    if not entries:
        lines.append("当前过滤条件下未命中任何 `.ips` 崩溃或 Jetsam 记录。")
        lines.append("")
        return "\n".join(lines)

    # Sort reverse chronologically
    def _sort_key(e: ParsedIPS) -> float:
        if e.timestamp_utc is not None:
            return e.timestamp_utc.timestamp()
        return 0.0

    for entry in sorted(entries, key=_sort_key, reverse=True):
        if entry.bug_type == "298":
            lines.extend(_render_jetsam_298(entry, process_filter=process_filter))
        else:
            lines.extend(_render_crash_309(entry, symbolicated_map.get(entry.file_path, {})))

    return "\n".join(lines)
