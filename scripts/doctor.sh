#!/usr/bin/env bash
set -euo pipefail

# doctor.sh: gemini-allow + gemini-task-dispatch + ios-crash-bridge 全链路体检脚本

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ALLOW_BIN="${GEMINI_ALLOW_BIN:-$HOME/.local/bin/gemini-allow}"
DISPATCH_BIN="$HOME/.local/bin/gemini-dispatch-queue"
MCP_SCRIPT="$HOME/.local/share/gemini-task-dispatch/scripts/gemini_dispatch_mcp.py"
if [[ ! -f "$MCP_SCRIPT" ]]; then
  MCP_SCRIPT="$ROOT_DIR/skills/gemini-task-dispatch/scripts/gemini_dispatch_mcp.py"
fi

PASS=0
WARN=0
FAIL=0

ok()   { PASS=$((PASS+1)); printf "  [OK]   %s\n" "$1"; }
warn() { WARN=$((WARN+1)); printf "  [WARN] %s\n" "$1"; }
fail() { FAIL=$((FAIL+1)); printf "  [FAIL] %s\n" "$1"; }

echo "================================================================"
echo "  gemini-allow 全链路环境体检 (doctor)"
echo "================================================================"

echo ""
echo "1. 系统与编译环境"
OS_NAME="$(uname -s)"
ARCH_NAME="$(uname -m)"
if [[ "$OS_NAME" == "Darwin" ]]; then
  ok "macOS $(sw_vers -productVersion 2>/dev/null || echo 'unknown') (${ARCH_NAME})"
else
  fail "非 macOS 系统 (${OS_NAME})"
fi

PY_BIN=""
for cand in "$(command -v python3 2>/dev/null || true)" /opt/homebrew/bin/python3 /usr/local/bin/python3 /usr/bin/python3; do
  if [[ -n "$cand" && -x "$cand" ]]; then
    if "$cand" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 9) else 1)' >/dev/null 2>&1; then
      PY_BIN="$cand"
      break
    fi
  fi
done
if [[ -n "$PY_BIN" ]]; then
  PY_VER="$("$PY_BIN" -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}")')"
  ok "Python ${PY_VER} (${PY_BIN})"
else
  fail "未找到 Python 3.9+"
fi

if command -v swiftc >/dev/null 2>&1; then
  ok "swiftc 可用 ($(swiftc --version 2>&1 | head -n 1))"
else
  warn "未检测到 swiftc（重新编译 gemini-allow.swift 需要 Xcode Command Line Tools）"
fi

echo ""
echo "2. gemini-allow 二进制、架构、隔离标记与持久签名"
if [[ -x "$ALLOW_BIN" ]]; then
  ok "二进制就绪: ${ALLOW_BIN}"
  ARCHS="$(lipo -archs "$ALLOW_BIN" 2>/dev/null || echo 'unknown')"
  if [[ "$ARCHS" == *"$ARCH_NAME"* ]]; then
    ok "架构匹配 (${ARCHS})"
  else
    fail "二进制架构 (${ARCHS}) 与当前主机 (${ARCH_NAME}) 不匹配，请运行 bash scripts/build.sh"
  fi
  if xattr -p com.apple.quarantine "$ALLOW_BIN" >/dev/null 2>&1; then
    warn "带有 com.apple.quarantine 隔离标记，建议重跑 bash scripts/build.sh"
  else
    ok "无 Gatekeeper 隔离标记"
  fi
  DR_OUT="$(codesign -d -r- "$ALLOW_BIN" 2>&1 || true)"
  if echo "$DR_OUT" | grep -Eq 'identifier "local\.gemini-allow" and (anchor|certificate)'; then
    ok "持久代码签名 Designated Requirement 校验通过"
  else
    warn "未检测到持久证书 Designated Requirement（可能使用了 ad-hoc 签名，重编易掉 TCC）"
  fi
else
  fail "未找到可执行文件: ${ALLOW_BIN}（请运行 ./scripts/install.sh）"
fi

echo ""
echo "3. Gemini.app 与元数据存储"
if [[ -d "/Applications/Gemini.app" ]]; then
  GVER="$(defaults read /Applications/Gemini.app/Contents/Info.plist CFBundleShortVersionString 2>/dev/null || echo 'unknown')"
  ok "/Applications/Gemini.app 已安装 (v${GVER})"
  if pgrep -x "Gemini" >/dev/null 2>&1; then
    ok "Gemini.app 正在运行"
  else
    warn "Gemini.app 当前未运行"
  fi
else
  fail "未找到 /Applications/Gemini.app"
fi

STORE_COUNT=0
CACHE_BASE="$HOME/Library/Caches/com.google.GeminiMacOS/Gemini"
if [[ -d "$CACHE_BASE" ]]; then
  for st in "$CACHE_BASE"/user*/ChatInfo2.store; do
    if [[ -r "$st" ]]; then
      STORE_COUNT=$((STORE_COUNT+1))
    fi
  done
fi
if [[ "$STORE_COUNT" -gt 0 ]]; then
  ok "检测到 ${STORE_COUNT} 个可读 ChatInfo2.store 数据库"
else
  warn "未检测到可读 ChatInfo2.store（若在沙盒内属正常，宿主机应可见）"
fi

echo ""
echo "4. 宿主进程链与 macOS 辅助功能权限 (TCC)"
HOST_CHAIN=""
p=$$
while [[ "$p" -gt 1 ]] 2>/dev/null; do
  comm="$(ps -o comm= -p "$p" 2>/dev/null | sed 's/^[[:space:]]*//' || true)"
  if [[ "$comm" == *".app/"* ]]; then
    app_name="$(echo "$comm" | sed -E 's#.*/([^/]+\.app)/.*#\1#')"
    HOST_CHAIN="$app_name"
  fi
  p="$(ps -o ppid= -p "$p" 2>/dev/null | tr -d ' ' || echo 1)"
done
if [[ -n "$HOST_CHAIN" ]]; then
  ok "当前宿主应用: ${HOST_CHAIN}"
fi

IS_TRUSTED="$(swift -e 'import Cocoa; print(AXIsProcessTrusted())' 2>/dev/null || echo 'false')"
if [[ "$IS_TRUSTED" == "true" ]]; then
  ok "当前进程链 AXIsProcessTrusted() = true"
else
  warn "当前终端/宿主 AXIsProcessTrusted() = false（若已单独授权 ~/.local/bin/gemini-allow 且 LaunchAgent 正常运行可忽略）"
fi

if [[ -x "$ALLOW_BIN" ]] && pgrep -x "Gemini" >/dev/null 2>&1; then
  if "$ALLOW_BIN" --help 2>&1 | grep -q -- "--sidebar-scroll"; then
    set +e
    SCROLL_OUT="$("$ALLOW_BIN" --sidebar-scroll read 2>&1)"
    SCROLL_RC=$?
    set -e
    if [[ "$SCROLL_RC" -eq 0 ]]; then
      ok "gemini-allow AX 访问正常 (${SCROLL_OUT})"
    elif echo "$SCROLL_OUT" | grep -q "accessibility_not_trusted"; then
      fail "gemini-allow 缺少辅助功能权限，请在「系统设置 → 隐私与安全性 → 辅助功能」勾选 ${ALLOW_BIN}"
    else
      warn "侧边栏滚动条探测返回: ${SCROLL_OUT}"
    fi
  else
    warn "当前安装的 ${ALLOW_BIN} 版本较旧，不支持 --sidebar-scroll（请运行 bash scripts/build.sh 更新）"
  fi
fi

echo ""
echo "5. 活跃账号与已授权连接目录"
if [[ -x "$ALLOW_BIN" ]]; then
  if "$ALLOW_BIN" --help 2>&1 | grep -q -- "--authorized-folders"; then
    set +e
    AUTH_JSON="$("$ALLOW_BIN" --authorized-folders 2>/dev/null)"
    AUTH_RC=$?
    set -e
    if [[ "$AUTH_RC" -eq 0 && -n "$AUTH_JSON" && -n "$PY_BIN" ]]; then
      "$PY_BIN" - "$AUTH_JSON" <<'PY' || true
import json, sys
d = json.loads(sys.argv[1])
alias = d.get("active_user_alias") or "(未识别/全局)"
folders = d.get("authorized_folders") or []
print(f"  [OK]   活跃账号别名: {alias}, 已授权目录数: {len(folders)}")
for f in folders[:8]:
    print(f"         - {f}")
if len(folders) > 8:
    print(f"         ... 共 {len(folders)} 个")
PY
      PASS=$((PASS+1))
    else
      warn "未能读取 --authorized-folders (rc=${AUTH_RC})"
    fi
  else
    warn "当前安装的 ${ALLOW_BIN} 版本较旧，不支持 --authorized-folders（请运行 bash scripts/build.sh 更新）"
  fi
fi

echo ""
echo "6. LaunchAgent 后台服务与控制开关"
UID_NUM="$(id -u)"
for lbl in local.gemini-allow local.gemini-dispatch-queue local.ios-crash-bridge; do
  LC_OUT="$(launchctl print "gui/${UID_NUM}/${lbl}" 2>&1)" && LC_RC=0 || LC_RC=$?
  if [[ "$LC_RC" -ne 0 ]]; then
    warn "LaunchAgent 未加载: ${lbl}"
  elif echo "$LC_OUT" | grep -Eq 'last exit code = 78|EX_CONFIG'; then
    fail "LaunchAgent 启动异常 (EX_CONFIG/78，常见于重编后 macOS LWCR 缓存过期): ${lbl}（请运行 bash scripts/build.sh 或 bootout+bootstrap）"
  elif [[ "$lbl" == "local.gemini-allow" ]]; then
    if pgrep -x gemini-allow >/dev/null 2>&1; then
      ok "LaunchAgent 运行中: ${lbl} (pid=$(pgrep -x gemini-allow | head -n 1))"
    else
      fail "LaunchAgent 已加载但守护进程未运行: ${lbl}（请运行 bash scripts/build.sh 或点击 SwiftBar 重启服务）"
    fi
  else
    ok "LaunchAgent 已加载: ${lbl}"
  fi
done

if [[ -f "$HOME/.gemini-allow.STOP" ]]; then
  warn "全局暂停开关存在: ~/.gemini-allow.STOP"
else
  ok "全局监控开关: 运行中（无 STOP 文件）"
fi
if [[ -f "$HOME/.gemini-allow.NOAUTO" ]]; then
  warn "[Auto] 自动续命已暂停: ~/.gemini-allow.NOAUTO"
else
  ok "[Auto] 自动续命开关: 开启"
fi

echo ""
echo "7. SwiftBar、MCP 实时握手与可选 cua 兼容层"
CUA_BIN="$HOME/.local/bin/cua-driver"
if [[ -x "$CUA_BIN" ]]; then
  CUA_VER="$("$CUA_BIN" --version 2>/dev/null | grep -Eo '[0-9]+\.[0-9]+\.[0-9]+' | head -n 1 || true)"
  if [[ -n "$CUA_VER" ]]; then
    ok "可选 cua-driver 已安装: v${CUA_VER}（仅显式 --backend cua 使用）"
  else
    ok "可选 cua-driver 可执行: ${CUA_BIN}（仅显式 --backend cua 使用）"
  fi
else
  ok "默认纯 native-ax 闭环模式（未安装可选 cua-driver，常规链路零 cua 依赖）"
fi

SB_FOUND=0
for sdir in "$HOME/.config/swiftbar" "$HOME/Library/Application Support/SwiftBar/Plugins"; do
  if [[ -L "$sdir/gemini-allow.5s.sh" || -x "$sdir/gemini-allow.5s.sh" ]]; then
    ok "SwiftBar 插件已挂载: $sdir/gemini-allow.5s.sh"
    SB_FOUND=1
    break
  fi
done
if [[ "$SB_FOUND" -eq 0 ]]; then
  warn "未检测到挂载的 SwiftBar 插件"
fi

if [[ -f "$MCP_SCRIPT" && -n "$PY_BIN" ]]; then
  set +e
  MCP_OUT="$("$PY_BIN" "$MCP_SCRIPT" <<'JSON'
{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}
{"jsonrpc":"2.0","method":"notifications/initialized"}
{"jsonrpc":"2.0","id":2,"method":"tools/list"}
JSON
  )"
  MCP_RC=$?
  set -e
  if [[ "$MCP_RC" -eq 0 ]] && echo "$MCP_OUT" | grep -q '"gemini-dispatch"' && echo "$MCP_OUT" | grep -q '"resolve_mount"'; then
    ok "gemini_dispatch_mcp.py stdio 握手通过 (6 tools)"
  else
    fail "gemini_dispatch_mcp.py stdio 握手失败 (rc=${MCP_RC})"
  fi
else
  warn "未找到 ${MCP_SCRIPT}"
fi

if [[ -x "$DISPATCH_BIN" ]]; then
  ok "派发队列 CLI 就绪: ${DISPATCH_BIN}"
fi

echo ""
echo "================================================================"
echo "  体检汇总: PASS=${PASS}  WARN=${WARN}  FAIL=${FAIL}"
echo "================================================================"
if [[ "$FAIL" -gt 0 ]]; then
  exit 1
fi
exit 0
