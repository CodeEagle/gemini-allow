#!/usr/bin/env bash
set -euo pipefail

# build.sh: 编译 Swift 源码并使用固定证书与 identifier 签名

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SRC="$ROOT_DIR/sources/gemini-allow.swift"
OUT_DIR="${1:-$HOME/.local/bin}"
OUT="$OUT_DIR/gemini-allow"
TMP_OUT="$OUT.tmp.$$"
SIGN_ID="gemini-allow-local-code-sign"
IDENT="local.gemini-allow"

# 确保证书存在；若在受限沙盒（如 Gemini Desktop Seatbelt）内无法访问登录钥匙串证书，严禁覆盖已持证二进制！
if ! security find-identity -v -p codesigning 2>/dev/null | grep -q "$SIGN_ID"; then
    "$ROOT_DIR/scripts/setup-cert.sh" || true
fi
if ! security find-identity -v -p codesigning 2>/dev/null | grep -q "$SIGN_ID"; then
    echo "错误：当前环境无法访问登录钥匙串中的代码签名证书 ($SIGN_ID)。" >&2
    echo "为保护 macOS 辅助功能 (TCC) 持久授权不被失效签名覆盖，已中止写入 $OUT。" >&2
    echo "请在宿主机终端直接运行：bash $ROOT_DIR/scripts/build.sh" >&2
    exit 1
fi

mkdir -p "$OUT_DIR"
trap 'rm -f "$TMP_OUT"' EXIT

echo "==> 正在编译 gemini-allow..."
xcrun swiftc -O -swift-version 5 -lsqlite3 -o "$TMP_OUT" "$SRC"

echo "==> 正在进行稳定代码签名 (Identity: $SIGN_ID, Identifier: $IDENT)..."
codesign --force --sign "$SIGN_ID" --identifier "$IDENT" "$TMP_OUT"

# 再次校验 Designated Requirement 包含证书锚点或本地持久证书指纹（拒绝 ad-hoc cdhash 覆盖）
if ! codesign -d -r- "$TMP_OUT" 2>&1 | grep -Eq "identifier \"$IDENT\" and (anchor|certificate)"; then
    echo "错误：签名校验未发现持久证书锚点，拒绝覆盖 $OUT 以保护 TCC 授权！" >&2
    exit 1
fi

# 原子替换，避免直接覆盖正在运行的可执行文件引发 macOS Code Signature Invalid SIGKILL
mv -f "$TMP_OUT" "$OUT"

echo "==> 签名校验 (Designated Requirement):"
codesign -d -r- "$OUT" 2>&1 | grep 'designated =>' || true
echo "==> 编译与签名成功: $OUT"

PLIST="$HOME/Library/LaunchAgents/$IDENT.plist"
if [ "${GEMINI_ALLOW_NO_RELOAD:-0}" != "1" ] \
    && [ "$OUT" = "$HOME/.local/bin/gemini-allow" ] \
    && [ -f "$PLIST" ] \
    && launchctl print "gui/$(id -u)/$IDENT" >/dev/null 2>&1; then
    UID_NUM="$(id -u)"
    echo "==> 正在刷新 LaunchAgent ($IDENT) 以更新 macOS LWCR 签名缓存..."
    launchctl bootout "gui/$UID_NUM/$IDENT" 2>/dev/null || true
    launchctl bootstrap "gui/$UID_NUM" "$PLIST"
    launchctl kickstart -k "gui/$UID_NUM/$IDENT"
fi
