#!/usr/bin/env python3
"""UUID-strict dwarfdump + xcrun atos symbolicator for iOS crash logs."""

from __future__ import annotations

import glob
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from ips_parser import ParsedIPS, StackFrame, UsedImage, normalize_uuid

UUID_LINE_RE = re.compile(r"UUID:\s*([0-9A-Fa-f-]{32,36})\s*\(([^)]+)\)")

RunCmdFn = Callable[[Sequence[str]], Tuple[int, str, str]]


XCODE_DEVELOPER_DIR = "/Applications/Xcode.app/Contents/Developer"
DEFAULT_UUID_CACHE_PATH = Path("/tmp/ios-crash-bridge/.uuid-cache.json")


def _default_run_cmd(cmd: Sequence[str], timeout: int = 15) -> Tuple[int, str, str]:
    try:
        env = None
        if cmd and str(cmd[0]) == "xcrun" and not os.environ.get("DEVELOPER_DIR"):
            try:
                if Path(XCODE_DEVELOPER_DIR).is_dir():
                    env = dict(os.environ)
                    env["DEVELOPER_DIR"] = XCODE_DEVELOPER_DIR
            except OSError:
                pass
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


def read_binary_uuids(
    binary_path: Path, run_cmd: Optional[RunCmdFn] = None
) -> Dict[str, str]:
    """Return mapping of normalized UUID -> arch using `dwarfdump --uuid`."""
    runner = run_cmd or _default_run_cmd
    rc, out, _ = runner(["dwarfdump", "--uuid", str(binary_path)])
    if rc != 0 or not out:
        return {}
    found: Dict[str, str] = {}
    for line in out.splitlines():
        m = UUID_LINE_RE.search(line)
        if m:
            found[normalize_uuid(m.group(1))] = m.group(2).strip()
    return found


def discover_symbol_candidates(
    binary_hint: Optional[str] = None,
    extra_roots: Optional[Iterable[str]] = None,
) -> List[Path]:
    """Scan binary_hint, /tmp/twk-remote-ci-build-*, and DerivedData for dSYM/app Mach-O files."""
    search_roots: List[Path] = []
    seen_roots: set[str] = set()

    def _add_root(raw: str) -> None:
        if not raw:
            return
        expanded = os.path.expanduser(raw)
        matches = glob.glob(expanded)
        if not matches and not any(ch in expanded for ch in "*?["):
            # Support prefix hints like "/tmp/twk-remote-ci-build-"
            matches = glob.glob(expanded + "*")
        if not matches and os.path.exists(expanded):
            matches = [expanded]
        for m in sorted(matches):
            if m not in seen_roots:
                seen_roots.add(m)
                search_roots.append(Path(m))

    if binary_hint:
        for part in str(binary_hint).split(","):
            _add_root(part.strip())

    _add_root("/tmp/twk-remote-ci-build-*")
    _add_root("~/Library/Developer/Xcode/DerivedData")
    if extra_roots:
        for r in extra_roots:
            _add_root(r)

    candidates: List[Path] = []
    seen_files: set[str] = set()

    def _add_file(p: Path) -> None:
        try:
            if not p.is_file():
                return
            rp = str(p.resolve())
        except OSError:
            return
        if rp not in seen_files:
            seen_files.add(rp)
            candidates.append(Path(rp))

    for root in search_roots:
        if root.is_file():
            _add_file(root)
            continue
        if not root.is_dir():
            continue
        try:
            for dirpath, dirnames, filenames in os.walk(root):
                # Prune heavy/irrelevant directories inside DerivedData
                dirnames[:] = [
                    d
                    for d in dirnames
                    if d
                    not in {
                        "Index.noindex",
                        "Logs",
                        "ModuleCache.noindex",
                        "SourcePackages",
                        "Intermediates.noindex",
                        ".git",
                    }
                ]
                dp = Path(dirpath)
                # 1) dSYM DWARF binaries
                if dp.name == "DWARF" and dp.parent.name == "Resources":
                    for fn in filenames:
                        _add_file(dp / fn)
                # 2) .app / .appex / .framework main Mach-O executable
                elif dp.suffix in {".app", ".appex", ".framework"}:
                    exec_name = dp.stem
                    if exec_name in filenames:
                        _add_file(dp / exec_name)
        except OSError:
            continue

    return candidates


class UUIDSymbolicator:
    """Caches binary UUID lookups and runs strict UUID-verified `xcrun atos`."""

    def __init__(
        self,
        binary_hint: Optional[str] = None,
        extra_roots: Optional[Iterable[str]] = None,
        run_cmd: Optional[RunCmdFn] = None,
        cache_path: Optional[Path] = DEFAULT_UUID_CACHE_PATH,
    ) -> None:
        self.binary_hint = binary_hint
        self.extra_roots = list(extra_roots or [])
        self.run_cmd: RunCmdFn = run_cmd or _default_run_cmd
        self.cache_path: Optional[Path] = Path(cache_path) if cache_path is not None else None
        self._uuid_index: Optional[Dict[str, Tuple[Path, str]]] = None

    def _load_uuid_cache(self) -> Dict[str, Dict[str, Any]]:
        if self.cache_path is None:
            return {}
        try:
            if not self.cache_path.is_file():
                return {}
            data = json.loads(self.cache_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("entries"), dict):
                return dict(data["entries"])
        except (OSError, ValueError, TypeError):
            return {}
        return {}

    def _save_uuid_cache(self, entries: Dict[str, Dict[str, Any]]) -> None:
        if self.cache_path is None:
            return
        try:
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            payload = json.dumps({"version": 1, "entries": entries}, ensure_ascii=False, indent=2) + "\n"
            fd, tmp_name = tempfile.mkstemp(prefix=f".{self.cache_path.name}.", dir=str(self.cache_path.parent))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(payload)
                os.chmod(tmp_name, 0o644)
                os.replace(tmp_name, self.cache_path)
            except Exception:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise
        except OSError:
            pass

    def _ensure_index(self) -> Dict[str, Tuple[Path, str]]:
        if self._uuid_index is not None:
            return self._uuid_index
        index: Dict[str, Tuple[Path, str]] = {}
        candidates = discover_symbol_candidates(self.binary_hint, self.extra_roots)
        # Prefer .dSYM DWARF files over .app executables when both match the same UUID
        candidates.sort(key=lambda p: (0 if ".dSYM" in str(p) else 1, str(p)))

        cache_entries = self._load_uuid_cache()
        cache_dirty = False

        for cand in candidates:
            try:
                st = cand.stat()
            except OSError:
                continue
            key = str(cand)
            cached = cache_entries.get(key)
            if (
                isinstance(cached, dict)
                and cached.get("mtime_ns") == st.st_mtime_ns
                and cached.get("size") == st.st_size
                and isinstance(cached.get("uuids"), dict)
            ):
                uuids = {
                    normalize_uuid(str(u)): str(arch)
                    for u, arch in cached["uuids"].items()
                    if u
                }
            else:
                uuids = read_binary_uuids(cand, run_cmd=self.run_cmd)
                cache_entries[key] = {
                    "mtime_ns": st.st_mtime_ns,
                    "size": st.st_size,
                    "uuids": uuids,
                }
                cache_dirty = True

            for u, arch in uuids.items():
                if u and u not in index:
                    index[u] = (cand, arch or "arm64")

        def _safe_exists(raw_path: str) -> bool:
            try:
                return Path(raw_path).exists()
            except OSError:
                return True

        stale_keys = [k for k in list(cache_entries.keys()) if not _safe_exists(k)]
        for k in stale_keys:
            cache_entries.pop(k, None)
            cache_dirty = True

        if cache_dirty:
            self._save_uuid_cache(cache_entries)

        self._uuid_index = index
        return index

    def match_image(self, image: UsedImage) -> Optional[Tuple[Path, str]]:
        if not image.uuid:
            return None
        index = self._ensure_index()
        return index.get(normalize_uuid(image.uuid))

    def symbolicate_parsed(self, parsed: ParsedIPS) -> Dict[str, str]:
        """Symbolicate faulting thread frames in-place. Returns {image_name: binary_path} matched."""
        if parsed.bug_type == "298" or not parsed.frames or not parsed.used_images:
            return {}

        img_by_idx = {img.index: img for img in parsed.used_images}
        frames_by_image: Dict[int, List[StackFrame]] = {}
        for fr in parsed.frames:
            if fr.image_index in img_by_idx and fr.load_address > 0:
                frames_by_image.setdefault(fr.image_index, []).append(fr)

        matched_binaries: Dict[str, str] = {}
        for img_idx, frames in frames_by_image.items():
            img = img_by_idx[img_idx]
            match = self.match_image(img)
            if not match:
                continue
            bin_path, arch = match
            # Normalize arch for atos (arm64e / arm64)
            atos_arch = arch if arch in {"arm64", "arm64e", "x86_64"} else (img.arch or "arm64")
            load_hex = hex(img.base)
            addr_args = [hex(fr.address) for fr in frames]
            cmd = [
                "xcrun",
                "atos",
                "-arch",
                atos_arch,
                "-o",
                str(bin_path),
                "-l",
                load_hex,
                *addr_args,
            ]
            rc, out, _ = self.run_cmd(cmd)
            if rc != 0 or not out.strip():
                continue
            lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
            if len(lines) != len(frames):
                # Fallback: assign available lines safely
                for fr, sym_line in zip(frames, lines):
                    fr.symbolicated = sym_line
            else:
                for fr, sym_line in zip(frames, lines):
                    fr.symbolicated = sym_line
            matched_binaries[img.name or f"image#{img_idx}"] = str(bin_path)

        return matched_binaries
