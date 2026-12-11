#!/usr/bin/env python3
"""Multi-backend iPhone crash log puller (incremental, non-destructive)."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

XCODE_DEVELOPER_DIR = "/Applications/Xcode.app/Contents/Developer"
DEFAULT_DEVICECTL_LOOKBACK_HOURS = 168.0
DEFAULT_DEVICECTL_MAX_COPY_FILES = 100
DEFAULT_DEVICECTL_COPY_BUDGET_SECONDS = 25.0

RunCmdFn = Callable[..., Tuple[int, str, str]]

_FILENAME_TS_RE = re.compile(r"(\d{4}-\d{2}-\d{2})-(\d{2})(\d{2})(\d{2})")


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


def _devicectl_env(base_env: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """Build subprocess env for xcrun devicectl, injecting DEVELOPER_DIR when Xcode.app exists."""
    env = dict(os.environ if base_env is None else base_env)
    if not env.get("DEVELOPER_DIR"):
        try:
            if Path(XCODE_DEVELOPER_DIR).is_dir():
                env["DEVELOPER_DIR"] = XCODE_DEVELOPER_DIR
        except OSError:
            pass
    return env


def _run(
    cmd: Sequence[str],
    timeout: int = 45,
    env: Optional[Dict[str, str]] = None,
) -> Tuple[int, str, str]:
    try:
        res = subprocess.run(
            list(cmd),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env=env,
        )
        return res.returncode, res.stdout, res.stderr
    except (OSError, subprocess.SubprocessError) as exc:
        return 127, "", str(exc)


def _find_tool(name: str) -> Optional[str]:
    found = shutil.which(name)
    if found:
        return found
    extra_prefixes = (
        os.path.expanduser("~/.local/pipx/venvs/pymobiledevice3/bin"),
        "/opt/homebrew/bin",
        "/usr/local/bin",
        os.path.expanduser("~/.local/bin"),
    )
    for prefix in extra_prefixes:
        try:
            cand = Path(prefix) / name
            if cand.is_file() and os.access(cand, os.X_OK):
                return str(cand)
        except OSError:
            continue
    return None


_IPS_COMPOUND_EXT_RE = re.compile(r"\.ips(?:\.(?:beta|ca|synced|[0-9]+))+$", re.IGNORECASE)
_TELEMETRY_PREFIXES = (
    "wifilqm",
    "wifilqmmetrics",
    "wificonnectionquality",
    "analytics",
    "xp_amp_",
    "sfa-",
    "proactive_event_tracker",
    "stacks-",
    "diagnosticrequest_",
    "logd.",
    "duetexpertd.",
    "mobileassetd.",
)


def is_crash_log_filename(filename: str) -> bool:
    """Return True if filename is an iOS .ips / .ips.beta / .ips.ca / .ips.synced / JetsamEvent crash file."""
    low = filename.lower()
    if low.endswith(".ips") or _IPS_COMPOUND_EXT_RE.search(low) is not None:
        return True
    if low.startswith("jetsamevent") and (".ips" in low or low.endswith(".log")):
        return True
    return False


def normalize_raw_filename(filename: str) -> str:
    """Normalize .ips.beta / .ips.synced / .ips.ca / .ips.ca.synced into a canonical .ips filename."""
    name = Path(filename).name
    return _IPS_COMPOUND_EXT_RE.sub(".ips", name)


def _sync_ips_tree(src_dir: Path, raw_dir: Path) -> List[str]:
    """Incrementally copy .ips / .ips.ca / .ips.synced / JetsamEvent files from src_dir into raw_dir."""
    copied: List[str] = []
    if not src_dir.is_dir():
        return copied
    raw_dir.mkdir(parents=True, exist_ok=True)
    try:
        for dirpath, _, filenames in os.walk(src_dir):
            for fn in filenames:
                if not is_crash_log_filename(fn):
                    continue
                src = Path(dirpath) / fn
                dst_name = normalize_raw_filename(fn)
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


def _parse_devicectl_mtime(raw_value: object, filename: str = "") -> Optional[datetime]:
    """Parse lastModDate from devicectl resources or fall back to YYYY-MM-DD-HHMMSS in filename."""
    if isinstance(raw_value, (int, float)) and raw_value > 0:
        try:
            return datetime.fromtimestamp(float(raw_value), tz=timezone.utc)
        except (OSError, OverflowError, ValueError):
            pass
    if isinstance(raw_value, str) and raw_value.strip():
        text = raw_value.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except ValueError:
            pass
    if filename:
        m = _FILENAME_TS_RE.search(filename)
        if m:
            date_s, hh, mm, ss = m.groups()
            try:
                return datetime.fromisoformat(f"{date_s}T{hh}:{mm}:{ss}+00:00")
            except ValueError:
                pass
    return None


def _parse_devicectl_file_entries(
    payload: Dict[str, object],
    subdir_prefix: str = "",
) -> Tuple[List[Dict[str, object]], List[str]]:
    """Extract (file_entries, child_subdirs) from `devicectl device info files --json-output`."""
    res_obj = payload.get("result")
    raw_files = res_obj.get("files") if isinstance(res_obj, dict) else []
    if not isinstance(raw_files, list):
        return [], []

    files: List[Dict[str, object]] = []
    subdirs: List[str] = []
    prefix_clean = subdir_prefix.strip("/")

    for item in raw_files:
        if not isinstance(item, dict):
            continue
        rel = str(item.get("relativePath") or item.get("name") or item.get("path") or "").strip()
        if not rel or rel in {".", "./"}:
            continue
        rel_clean = rel.lstrip("/")
        if prefix_clean and not (rel_clean == prefix_clean or rel_clean.startswith(prefix_clean + "/")):
            remote_path = f"{prefix_clean}/{rel_clean}"
        else:
            remote_path = rel_clean

        resources = item.get("resources") if isinstance(item.get("resources"), dict) else {}
        is_dir = bool(
            resources.get("isDirectory")
            if "isDirectory" in resources
            else item.get("isDirectory", False)
        )
        if is_dir:
            subdirs.append(remote_path.rstrip("/"))
            continue

        file_size_raw = resources.get("fileSize", resources.get("size", item.get("fileSize", 0)))
        try:
            file_size = int(file_size_raw or 0)
        except (TypeError, ValueError):
            file_size = 0

        mtime_raw = (
            resources.get("lastModDate")
            or resources.get("modificationDate")
            or item.get("lastModDate")
        )
        name = Path(remote_path).name
        mtime = _parse_devicectl_mtime(mtime_raw, filename=name)
        files.append(
            {
                "remote_path": remote_path,
                "name": name,
                "file_size": file_size,
                "mtime": mtime,
            }
        )

    return files, subdirs


def _summarize_devicectl_error(rc: int, stdout: str, stderr: str, json_path: Optional[Path] = None) -> str:
    parts: List[str] = [f"rc={rc}"]
    if json_path and json_path.is_file():
        try:
            data = json.loads(json_path.read_text(encoding="utf-8", errors="replace"))
            err_obj = data.get("error") if isinstance(data, dict) else None
            if isinstance(err_obj, dict):
                code = err_obj.get("code")
                domain = err_obj.get("domain")
                desc = err_obj.get("localizedDescription") or err_obj.get("userInfo", {}).get("NSLocalizedDescription")
                parts.append(f"error={domain}:{code} {desc or ''}".strip())
        except Exception:
            pass
    if stderr.strip():
        parts.append(f"stderr={stderr.strip()[:220]}")
    elif stdout.strip():
        parts.append(f"stdout={stdout.strip()[:220]}")
    return " | ".join(parts)


def _is_devicectl_simulator(device: Dict[str, object]) -> bool:
    """Return True if a `devicectl list devices` entry represents an Xcode Simulator."""
    props = device.get("properties") if isinstance(device.get("properties"), dict) else {}
    hw = device.get("hardwareProperties") if isinstance(device.get("hardwareProperties"), dict) else {}
    props_hw = props.get("hardware") if isinstance(props.get("hardware"), dict) else {}
    dp = device.get("deviceProperties") if isinstance(device.get("deviceProperties"), dict) else {}
    props_state = props.get("state") if isinstance(props.get("state"), dict) else {}

    realities = (
        str(hw.get("reality") or "").strip().lower(),
        str(props_hw.get("reality") or "").strip().lower(),
    )
    if "simulated" in realities:
        return True

    visibilities = (
        str(device.get("visibilityClass") or "").strip().lower(),
        str(props_state.get("visibilityClass") or "").strip().lower(),
    )
    if "simulators" in visibilities:
        return True

    providers = (
        str(dp.get("provider") or ""),
        str(props_state.get("provider") or ""),
        str(props.get("provider") or ""),
        str(device.get("provider") or ""),
    )
    if any("coresimulator" in p.lower() for p in providers if p):
        return True

    return False


def _extract_devicectl_os_version(dp: Dict[str, object], props_sw: Dict[str, object]) -> str:
    ver = dp.get("osVersionNumber")
    if isinstance(ver, str) and ver.strip():
        return ver.strip()
    sw_ver = props_sw.get("osVersionNumber")
    if isinstance(sw_ver, dict):
        sv = sw_ver.get("stringValue")
        if isinstance(sv, str) and sv.strip():
            return sv.strip()
    elif isinstance(sw_ver, str) and sw_ver.strip():
        return sw_ver.strip()
    return ""


def _select_devicectl_physical_devices(
    devices: Sequence[object],
) -> List[Dict[str, str]]:
    """Filter out Xcode Simulators and return prioritized physical iOS device targets."""
    ranked: List[Tuple[Tuple[int, str, str], Dict[str, str]]] = []
    seen_ids: set[str] = set()

    for d in devices:
        if not isinstance(d, dict):
            continue
        if _is_devicectl_simulator(d):
            continue

        props = d.get("properties") if isinstance(d.get("properties"), dict) else {}
        conn = d.get("connectionProperties") if isinstance(d.get("connectionProperties"), dict) else {}
        props_conn = props.get("connection") if isinstance(props.get("connection"), dict) else {}
        hw = d.get("hardwareProperties") if isinstance(d.get("hardwareProperties"), dict) else {}
        props_hw = props.get("hardware") if isinstance(props.get("hardware"), dict) else {}
        dp = d.get("deviceProperties") if isinstance(d.get("deviceProperties"), dict) else {}
        props_state = props.get("state") if isinstance(props.get("state"), dict) else {}
        props_sw = props.get("software") if isinstance(props.get("software"), dict) else {}

        reality = str(hw.get("reality") or props_hw.get("reality") or "").strip().lower()
        if reality and reality != "physical":
            continue

        pairing_state = str(
            conn.get("pairingState") or props_conn.get("pairingState") or ""
        ).strip().lower()
        tunnel_state = str(
            conn.get("tunnelState") or props_conn.get("state") or ""
        ).strip().lower()
        transport_type = str(
            conn.get("transportType") or props_conn.get("transportType") or ""
        ).strip().lower()

        if pairing_state:
            if pairing_state != "paired":
                continue
        else:
            # Backwards compatibility for minimal device dicts without pairingState
            if not (
                tunnel_state in {"connected", "available"}
                or transport_type == "wired"
                or reality == "physical"
            ):
                continue

        udid = str(hw.get("udid") or props_hw.get("udid") or "").strip()
        core_id = str(d.get("identifier") or "").strip()
        target_id = udid or core_id
        if not target_id or target_id in seen_ids:
            continue
        seen_ids.add(target_id)

        dev_name = str(
            dp.get("name")
            or props_state.get("name")
            or hw.get("marketingName")
            or props_hw.get("marketingName")
            or "iOS Device"
        ).strip()
        product_type = str(hw.get("productType") or props_hw.get("productType") or "").strip()
        os_version = _extract_devicectl_os_version(dp, props_sw)

        is_wired = transport_type == "wired"
        is_active = tunnel_state in {"connected", "available"}
        if is_wired and is_active:
            tier = 0
        elif is_wired:
            tier = 1
        elif is_active:
            tier = 2
        else:
            tier = 3

        info = {
            "backend": "devicectl",
            "udid": target_id,
            "core_identifier": core_id,
            "name": dev_name,
            "product_type": product_type,
            "os_version": os_version,
            "transport_type": transport_type,
            "tunnel_state": tunnel_state,
        }
        ranked.append(((tier, dev_name.lower(), target_id), info))

    ranked.sort(key=lambda item: item[0])
    return [info for _, info in ranked]


def _extract_process_filter_tokens(process_filter: Optional[str]) -> List[str]:
    """Split a process_filter string (e.g. 'Typewriter|KeyboardSmith|Keysmith') into lowercase tokens."""
    if not process_filter:
        return []
    raw = str(process_filter).strip()
    if not raw or raw == "*":
        return []
    tokens: List[str] = []
    for part in re.split(r"[|,\s]+", raw):
        tok = part.strip().lower()
        if tok and tok != "*" and tok not in tokens:
            tokens.append(tok)
    # Expand known Typewriter/KeyboardSmith/Keysmith aliases if any one is requested
    alias_group = ("typewriter", "keyboardsmith", "keysmith")
    if any(t in alias_group for t in tokens):
        for alias in alias_group:
            if alias not in tokens:
                tokens.append(alias)
    return tokens


def _devicectl_entry_priority(entry: Dict[str, object], process_tokens: Sequence[str]) -> int:
    """Priority tier: 0=matches process_filter, 1=JetsamEvent (or non-telemetry app crash when unfiltered), 2=app crash, 3=telemetry."""
    low_name = str(entry.get("name") or "").lower()
    if process_tokens and any(tok in low_name for tok in process_tokens):
        return 0
    is_telemetry = low_name.startswith(_TELEMETRY_PREFIXES) or ".diskwrites_resource" in low_name or ".cpu_resource" in low_name
    if process_tokens:
        if low_name.startswith("jetsamevent"):
            return 1
        return 3 if is_telemetry else 2
    if not low_name.startswith("jetsamevent") and not is_telemetry:
        return 1
    if low_name.startswith("jetsamevent"):
        return 2
    return 3


def _pull_devicectl(
    raw_dir: Path,
    result: PullResult,
    since_hours: Optional[float] = None,
    run_cmd: Optional[RunCmdFn] = None,
    xcrun_path: Optional[str] = None,
    now_utc: Optional[datetime] = None,
    copy_budget_seconds: float = DEFAULT_DEVICECTL_COPY_BUDGET_SECONDS,
    max_copy_files: int = DEFAULT_DEVICECTL_MAX_COPY_FILES,
    process_filter: Optional[str] = None,
) -> bool:
    """List connected physical iOS devices and incrementally pull systemCrashLogs via `xcrun devicectl`."""
    xcrun = xcrun_path or _find_tool("xcrun")
    if not xcrun:
        return False

    runner = run_cmd or _run
    env = _devicectl_env()

    def _exec(cmd: Sequence[str], timeout: int = 30) -> Tuple[int, str, str]:
        try:
            return runner(cmd, timeout=timeout, env=env)
        except TypeError:
            # Support simplified test mocks with signature (cmd) -> (rc, out, err)
            return runner(cmd)

    with tempfile.TemporaryDirectory(prefix="ios-crash-devicectl-") as tmp:
        tmp_root = Path(tmp)
        devices_json = tmp_root / "devices.json"
        rc, out, err = _exec(
            [xcrun, "devicectl", "list", "devices", "--json-output", str(devices_json)],
            timeout=20,
        )
        if rc != 0 or not devices_json.exists():
            if err.strip() and "unable to find utility" not in err.lower():
                summary = _summarize_devicectl_error(rc, out, err, devices_json)
                result.warnings.append(f"xcrun devicectl list devices: {summary}")
            return False

        if "devicectl" not in result.backends_available:
            result.backends_available.append("devicectl")

        device_targets: List[Dict[str, str]] = []
        try:
            data = json.loads(devices_json.read_text(encoding="utf-8"))
            devs = data.get("result", {}).get("devices", [])
            if isinstance(devs, list):
                device_targets = _select_devicectl_physical_devices(devs)
            for info in device_targets:
                result.connected_devices.append(
                    {
                        "backend": info["backend"],
                        "udid": info["udid"],
                        "name": info["name"],
                        "product_type": info["product_type"],
                        "os_version": info["os_version"],
                    }
                )
        except Exception as exc:
            result.warnings.append(f"xcrun devicectl list devices JSON 解析失败: {exc}")
            return False

        if not device_targets:
            return False

        if "devicectl" not in result.backends_used:
            result.backends_used.append("devicectl")

        ref_now = now_utc or datetime.now(timezone.utc)
        lookback_hours = max(float(since_hours or 0.0), DEFAULT_DEVICECTL_LOOKBACK_HOURS)
        cutoff_utc = ref_now - timedelta(hours=lookback_hours)

        copy_stage = tmp_root / "copied"
        copy_stage.mkdir(parents=True, exist_ok=True)
        process_tokens = _extract_process_filter_tokens(process_filter)

        for dev_idx, dev_info in enumerate(device_targets):
            udid = dev_info["udid"]
            dev_name = dev_info["name"]
            tunnel_state = dev_info.get("tunnel_state", "")

            # For paired physical devices currently idle/disconnected (e.g. localNetwork),
            # warm up CoreDevice on-demand TCP tunnel before listing crash logs.
            if tunnel_state == "disconnected":
                details_json = tmp_root / f"details_{dev_idx}.json"
                _exec(
                    [
                        xcrun,
                        "devicectl",
                        "device",
                        "info",
                        "details",
                        "--device",
                        udid,
                        "--json-output",
                        str(details_json),
                    ],
                    timeout=15,
                )

            files_json = tmp_root / f"files_{dev_idx}.json"
            rc_ls, out_ls, err_ls = _exec(
                [
                    xcrun,
                    "devicectl",
                    "device",
                    "info",
                    "files",
                    "--device",
                    udid,
                    "--domain-type",
                    "systemCrashLogs",
                    "--json-output",
                    str(files_json),
                ],
                timeout=25,
            )
            if rc_ls != 0 or not files_json.exists():
                summary = _summarize_devicectl_error(rc_ls, out_ls, err_ls, files_json)
                msg = f"devicectl 枚举 {dev_name} ({udid[:12]}) systemCrashLogs 失败: {summary}"
                result.warnings.append(msg)

                low_summary = summary.lower()
                is_listfiles_unsupported = (
                    "coredeviceerror:1001" in low_summary
                    or "error 1001" in low_summary
                    or "listfiles" in low_summary
                    or "list files" in low_summary
                )

                # Fallback: attempt whole-directory copy when `info files` fails or is restricted
                bulk_stage = tmp_root / f"bulk_{dev_idx}"
                bulk_stage.mkdir(parents=True, exist_ok=True)
                rc_bk, out_bk, err_bk = _exec(
                    [
                        xcrun,
                        "devicectl",
                        "device",
                        "copy",
                        "from",
                        "--device",
                        udid,
                        "--domain-type",
                        "systemCrashLogs",
                        "--source",
                        ".",
                        "--destination",
                        str(bulk_stage),
                    ],
                    timeout=35,
                )
                synced_bk = _sync_ips_tree(bulk_stage, raw_dir) if rc_bk == 0 else []
                if synced_bk:
                    result.copied_files.extend(synced_bk)
                    result.warnings.append(
                        f"devicectl 枚举 systemCrashLogs 失败，已自动通过整目录兜底拷贝拉取 {len(synced_bk)} 个崩溃日志。"
                    )
                    continue

                if is_listfiles_unsupported:
                    bk_summary = _summarize_devicectl_error(rc_bk, out_bk, err_bk)
                    result.diagnostics.append(
                        f"{msg}；整目录兜底拷贝（--source .）同样未拉到文件（{bk_summary}）。"
                        "建议在宿主机安装 `brew install libimobiledevice`（提供 `idevicecrashreport -k`）或 `pipx install pymobiledevice3` "
                        "以绕过 CoreDevice `listFiles` 限制直拉崩溃日志；或检查 iPhone「开发者模式」、解锁信任状态及 Xcode Devices & Simulators 的 DDI 配对。"
                    )
                    continue

                result.diagnostics.append(msg)
                continue

            try:
                root_payload = json.loads(files_json.read_text(encoding="utf-8", errors="replace"))
            except Exception as exc:
                msg = f"devicectl systemCrashLogs JSON 解析失败 ({dev_name}): {exc}"
                result.warnings.append(msg)
                result.diagnostics.append(msg)
                continue

            all_entries, top_subdirs = _parse_devicectl_file_entries(root_payload, subdir_prefix="")

            # Inspect up to 2 levels of subdirectories (e.g. Retired, DiagnosticLogs/*)
            visited_subdirs: set[str] = set()
            subdir_queue: List[Tuple[str, int]] = [(s, 1) for s in top_subdirs]
            sub_idx = 0
            while subdir_queue:
                subdir, depth = subdir_queue.pop(0)
                if subdir in visited_subdirs or depth > 2:
                    continue
                visited_subdirs.add(subdir)
                sub_json = tmp_root / f"files_{dev_idx}_sub_{sub_idx}.json"
                sub_idx += 1
                rc_sub, _, err_sub = _exec(
                    [
                        xcrun,
                        "devicectl",
                        "device",
                        "info",
                        "files",
                        "--device",
                        udid,
                        "--domain-type",
                        "systemCrashLogs",
                        "--subdirectory",
                        subdir,
                        "--json-output",
                        str(sub_json),
                    ],
                    timeout=20,
                )
                if rc_sub == 0 and sub_json.exists():
                    try:
                        sub_payload = json.loads(sub_json.read_text(encoding="utf-8", errors="replace"))
                        sub_entries, child_dirs = _parse_devicectl_file_entries(sub_payload, subdir_prefix=subdir)
                        all_entries.extend(sub_entries)
                        if depth < 2:
                            for cd in child_dirs:
                                if cd not in visited_subdirs:
                                    subdir_queue.append((cd, depth + 1))
                    except Exception:
                        pass
                elif err_sub.strip():
                    result.warnings.append(
                        f"devicectl 子目录 {subdir} 枚举失败 (rc={rc_sub}): {err_sub.strip()[:140]}"
                    )

            try:
                inv_path = raw_dir.parent / "device_files_inventory.json"
                inv_data = [
                    {
                        "remote_path": str(e.get("remote_path")),
                        "name": str(e.get("name")),
                        "size": int(e.get("file_size") or 0),
                        "mtime": e["mtime"].isoformat() if isinstance(e.get("mtime"), datetime) else None,
                    }
                    for e in all_entries
                ]
                inv_path.write_text(json.dumps({"subdirs": sorted(visited_subdirs), "count": len(inv_data), "files": inv_data}, ensure_ascii=False, indent=2), encoding="utf-8")
            except Exception:
                pass

            crash_entries = [e for e in all_entries if is_crash_log_filename(str(e["name"]))]
            if not crash_entries:
                sample_names = [str(e["name"]) for e in all_entries[:5]]
                result.diagnostics.append(
                    f"devicectl 连接 {dev_name} ({udid[:12]}) 成功，但 systemCrashLogs 返回 0 个崩溃文件"
                    f"（共列出 {len(all_entries)} 个普通文件，子目录 {top_subdirs or []}，样本: {sample_names}）。"
                )
                continue

            # Filter by recency (keep files within lookback_hours or with unknown mtime);
            # if none match recency window, still pull the newest few so diagnostics aren't empty.
            recent_entries = [
                e for e in crash_entries if e["mtime"] is None or e["mtime"] >= cutoff_utc
            ]
            selected = recent_entries if recent_entries else crash_entries
            selected.sort(
                key=lambda e: (
                    _devicectl_entry_priority(e, process_tokens),
                    -(e["mtime"].timestamp() if isinstance(e["mtime"], datetime) else 0.0),
                    str(e["name"]),
                )
            )

            # Start copy budget timer AFTER directory enumeration completes so slow listing
            # over localNetwork does not starve per-file crash log copying.
            deadline = time.monotonic() + max(5.0, float(copy_budget_seconds))
            copied_ok = 0
            skipped_cached = 0
            copy_errors: List[str] = []
            truncated_by_budget = False

            for entry in selected:
                remote_path = str(entry["remote_path"])
                dst_name = normalize_raw_filename(str(entry["name"]))
                existing_raw = raw_dir / dst_name
                expected_size = int(entry.get("file_size") or 0)

                # Incremental skip: already cached in raw_dir with matching size
                if existing_raw.is_file():
                    try:
                        if expected_size > 0 and existing_raw.stat().st_size == expected_size:
                            skipped_cached += 1
                            continue
                        if expected_size == 0 and existing_raw.stat().st_size > 0:
                            skipped_cached += 1
                            continue
                    except OSError:
                        pass

                if copied_ok >= max_copy_files or (copied_ok > 0 and time.monotonic() >= deadline):
                    truncated_by_budget = True
                    break

                local_dst = copy_stage / dst_name
                rc_cp, out_cp, err_cp = _exec(
                    [
                        xcrun,
                        "devicectl",
                        "device",
                        "copy",
                        "from",
                        "--device",
                        udid,
                        "--domain-type",
                        "systemCrashLogs",
                        "--source",
                        remote_path,
                        "--destination",
                        str(local_dst),
                    ],
                    timeout=15,
                )
                if rc_cp == 0 and local_dst.exists():
                    copied_ok += 1
                else:
                    summary = _summarize_devicectl_error(rc_cp, out_cp, err_cp)
                    if len(copy_errors) < 5:
                        copy_errors.append(f"{remote_path}: {summary}")

            if copy_errors:
                result.warnings.append(
                    f"devicectl 拷贝 {dev_name} 崩溃日志出现 {len(copy_errors)} 处失败: "
                    + "; ".join(copy_errors)
                )

            if truncated_by_budget:
                result.warnings.append(
                    f"devicectl 本次增量拷贝已达单次预算上限（已新拉 {copied_ok} 个，跳过缓存 {skipped_cached} 个，候选 {len(selected)} 个）；"
                    "再次触发将继续增量拉取剩余文件。"
                )

            synced = _sync_ips_tree(copy_stage, raw_dir)
            result.copied_files.extend(synced)

            if copied_ok == 0 and skipped_cached == 0 and copy_errors:
                result.diagnostics.append(
                    f"devicectl 在 {dev_name} ({udid[:12]}) 发现 {len(crash_entries)} 个崩溃日志但全部拷贝失败："
                    + "; ".join(copy_errors[:2])
                )

        return True


# Backwards-compatible alias
_probe_devicectl = _pull_devicectl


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
    since_hours: Optional[float] = None,
    process_filter: Optional[str] = None,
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
            _pull_devicectl(
                raw_dir,
                result,
                since_hours=since_hours,
                process_filter=process_filter,
            )

    # Always also aggregate local synced logs
    _pull_local_mobiledevice(raw_dir, result, extra_local_dirs=extra_local_dirs)

    # Count total raw .ips files available
    result.total_raw_files = sum(
        1 for p in raw_dir.iterdir() if p.is_file() and is_crash_log_filename(p.name)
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
    elif (
        not skip_usb_backends
        and result.connected_devices
        and result.total_raw_files == 0
        and not result.diagnostics
    ):
        result.diagnostics.append(
            "已检测到在线 iPhone 真机，但拉取后原始崩溃日志总数为 0。"
            "请检查设备「隐私与安全性 -> 分析与改进 -> 分析数据」是否存在崩溃日志，或查看上方 warnings。"
        )

    return result
