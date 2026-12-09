#!/usr/bin/env python3
"""Multi-backend iPhone crash log puller (incremental, non-destructive)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple


@dataclass
class PullResult:
    connected_devices: List[Dict[str, str]] = field(default_factory=list)
    backends_available: List[str] = field(default_factory=list)
    backends_used: List[str] = field(default_factory=list)
    copied_files: List[str] = field(default_factory=list)
    total_raw_files: int = 0
    warnings: List[str] = field(default_factory=list)
    diagnostics: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, object]:
        return {
            "connected_devices": self.connected_devices,
            "backends_available": self.backends_available,
            "backends_used": self.backends_used,
            "copied_files": self.copied_files,
            "total_raw_files": self.total_raw_files,
            "warnings": self.warnings,
            "diagnostics": self.diagnostics,
        }


def _run(cmd: Sequence[str], timeout: int = 45) -> Tuple[int, str, str]:
    try:
        res = subprocess.run(
            list(cmd),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return res.returncode, res.stdout, res.stderr
    except (OSError, subprocess.SubprocessError) as exc:
        return 127, "", str(exc)


def _find_tool(name: str) -> Optional[str]:
    found = shutil.which(name)
    if found:
        return found
    for prefix in ("/opt/homebrew/bin", "/usr/local/bin", os.path.expanduser("~/.local/bin")):
        cand = Path(prefix) / name
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
    return None


def _sync_ips_tree(src_dir: Path, raw_dir: Path) -> List[str]:
    """Incrementally copy .ips / .ips.synced files from src_dir into raw_dir."""
    copied: List[str] = []
    if not src_dir.is_dir():
        return copied
    raw_dir.mkdir(parents=True, exist_ok=True)
    try:
        for dirpath, _, filenames in os.walk(src_dir):
            for fn in filenames:
                low = fn.lower()
                if not (low.endswith(".ips") or low.endswith(".ips.synced")):
                    continue
                src = Path(dirpath) / fn
                dst_name = fn[:-7] if low.endswith(".ips.synced") else fn
                dst = raw_dir / dst_name
                try:
                    s_stat = src.stat()
                    if dst.exists():
                        d_stat = dst.stat()
                        if d_stat.st_size == s_stat.st_size and int(d_stat.st_mtime) >= int(s_stat.st_mtime):
                            continue
                    shutil.copy2(src, dst)
                    copied.append(str(dst))
                except OSError:
                    continue
    except OSError:
        pass
    return copied


def _pull_pymobiledevice3(bin_path: str, raw_dir: Path, result: PullResult) -> bool:
    """Pull crash logs via pymobiledevice3 without --erase."""
    rc_list, out_list, err_list = _run([bin_path, "usbmux", "list"], timeout=15)
    if rc_list == 0 and out_list.strip():
        try:
            devices = json.loads(out_list)
            if isinstance(devices, list):
                for d in devices:
                    if isinstance(d, dict):
                        result.connected_devices.append(
                            {
                                "backend": "pymobiledevice3",
                                "udid": str(d.get("UniqueDeviceID") or d.get("Identifier") or ""),
                                "name": str(d.get("DeviceName") or "iPhone"),
                                "product_type": str(d.get("ProductType") or ""),
                                "os_version": str(d.get("ProductVersion") or ""),
                            }
                        )
        except json.JSONDecodeError:
            pass
    elif err_list.strip():
        result.warnings.append(f"pymobiledevice3 usbmux list: {err_list.strip()[:160]}")

    if not result.connected_devices:
        return False

    with tempfile.TemporaryDirectory(prefix="ios-crash-pmd3-") as tmp:
        # IMPORTANT: Do NOT pass --erase so logs remain on the iPhone
        rc, _, err = _run([bin_path, "crash", "pull", tmp], timeout=60)
        if rc == 0:
            copied = _sync_ips_tree(Path(tmp), raw_dir)
            result.copied_files.extend(copied)
            result.backends_used.append("pymobiledevice3")
            return True
        result.warnings.append(f"pymobiledevice3 crash pull failed (rc={rc}): {err.strip()[:180]}")
        return False


def _pull_idevicecrashreport(bin_path: str, raw_dir: Path, result: PullResult) -> bool:
    """Pull crash logs via libimobiledevice `idevicecrashreport -k` (keeps device logs)."""
    idevice_id = _find_tool("idevice_id")
    if idevice_id:
        rc_id, out_id, _ = _run([idevice_id, "-l"], timeout=10)
        if rc_id == 0:
            for line in out_id.splitlines():
                udid = line.strip()
                if udid:
                    result.connected_devices.append(
                        {"backend": "libimobiledevice", "udid": udid, "name": "iOS Device"}
                    )
    with tempfile.TemporaryDirectory(prefix="ios-crash-imd-") as tmp:
        # -k keeps crash reports on the device
        rc, _, err = _run([bin_path, "-k", tmp], timeout=60)
        if rc == 0:
            copied = _sync_ips_tree(Path(tmp), raw_dir)
            result.copied_files.extend(copied)
            result.backends_used.append("idevicecrashreport")
            return True
        if err.strip():
            result.warnings.append(f"idevicecrashreport -k failed (rc={rc}): {err.strip()[:180]}")
        return False


def _probe_devicectl(raw_dir: Path, result: PullResult) -> bool:
    """Probe connected devices via `xcrun devicectl` (requires full Xcode)."""
    xcrun = _find_tool("xcrun")
    if not xcrun:
        return False
    with tempfile.TemporaryDirectory(prefix="ios-crash-devicectl-") as tmp:
        json_out = Path(tmp) / "devices.json"
        rc, _, err = _run(
            [xcrun, "devicectl", "list", "devices", "--json-output", str(json_out)],
            timeout=20,
        )
        if rc != 0 or not json_out.exists():
            if err.strip() and "unable to find utility" not in err.lower():
                result.warnings.append(f"xcrun devicectl: {err.strip()[:160]}")
            return False
        result.backends_available.append("devicectl")
        try:
            data = json.loads(json_out.read_text(encoding="utf-8"))
            devs = data.get("result", {}).get("devices", [])
            found_any = False
            for d in devs:
                if not isinstance(d, dict):
                    continue
                conn = d.get("connectionProperties", {}) or {}
                if conn.get("tunnelState") in {"connected", "available"} or conn.get("transportType") == "wired":
                    hw = d.get("hardwareProperties", {}) or {}
                    dp = d.get("deviceProperties", {}) or {}
                    result.connected_devices.append(
                        {
                            "backend": "devicectl",
                            "udid": str(hw.get("udid") or d.get("identifier") or ""),
                            "name": str(dp.get("name") or "iOS Device"),
                            "product_type": str(hw.get("productType") or ""),
                            "os_version": str(dp.get("osVersionNumber") or ""),
                        }
                    )
                    found_any = True
            if found_any:
                result.backends_used.append("devicectl")
            return found_any
        except Exception:
            return False


def _pull_local_mobiledevice(raw_dir: Path, result: PullResult, extra_local_dirs: Optional[List[Path]] = None) -> None:
    """Aggregate already-synced crash logs from ~/Library/Logs/CrashReporter/MobileDevice/."""
    dirs = [Path.home() / "Library" / "Logs" / "CrashReporter" / "MobileDevice"]
    if extra_local_dirs:
        dirs.extend(extra_local_dirs)
    copied_any = False
    for d in dirs:
        if d.is_dir():
            if "local_mobiledevice" not in result.backends_available:
                result.backends_available.append("local_mobiledevice")
            copied = _sync_ips_tree(d, raw_dir)
            if copied:
                result.copied_files.extend(copied)
                copied_any = True
    if copied_any:
        result.backends_used.append("local_mobiledevice")


def pull_crash_logs(
    raw_dir: Path,
    extra_local_dirs: Optional[List[Path]] = None,
    skip_usb_backends: bool = False,
) -> PullResult:
    """Run multi-backend incremental pull into raw_dir and emit clear diagnostics."""
    result = PullResult()
    raw_dir.mkdir(parents=True, exist_ok=True)

    usb_pulled = False
    if not skip_usb_backends:
        pmd3 = _find_tool("pymobiledevice3")
        if pmd3:
            result.backends_available.append("pymobiledevice3")
            usb_pulled = _pull_pymobiledevice3(pmd3, raw_dir, result)

        idevice = _find_tool("idevicecrashreport")
        if idevice:
            result.backends_available.append("idevicecrashreport")
            if not usb_pulled:
                usb_pulled = _pull_idevicecrashreport(idevice, raw_dir, result)

        if not usb_pulled:
            _probe_devicectl(raw_dir, result)

    # Always also aggregate local synced logs
    _pull_local_mobiledevice(raw_dir, result, extra_local_dirs=extra_local_dirs)

    # Count total raw .ips files available
    result.total_raw_files = sum(
        1 for p in raw_dir.glob("*.ips") if p.is_file()
    )

    # Clear diagnostics when no USB iPhone was detected or no USB backend is installed
    usb_tools = [b for b in result.backends_available if b in {"pymobiledevice3", "idevicecrashreport", "devicectl"}]
    if not skip_usb_backends and not usb_tools:
        result.diagnostics.append(
            "未检测到 USB 真机拉取后端（pymobiledevice3 / idevicecrashreport / Xcode devicectl）。"
            "建议在宿主机安装其一：`pipx install pymobiledevice3` 或 `brew install libimobiledevice`。"
        )
    elif not skip_usb_backends and not result.connected_devices:
        result.diagnostics.append(
            "未检测到已连接并解锁信任本机的 iPhone 真机（已检查后端："
            + ", ".join(usb_tools)
            + "）。请确认 USB 数据线已连接、iPhone 已解锁并点击「信任此电脑」。"
        )

    return result
