#!/usr/bin/env bash
set -euo pipefail

# build.sh: 编译 Swift 源码并使用固定证书与 identifier 签名

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SRC="$ROOT_DIR/sources/gemini-allow.swift"
OUT_DIR="${1:-$HOME/.local/bin}"
OUT="$OUT_DIR/gemini-allow"
TMP_OUT="$OUT.tmp.$$"
SIGN_ID="${SIGN_ID:-gemini-allow-local-code-sign}"
IDENT="local.gemini-allow"

if ! xcrun --find swiftc >/dev/null 2>&1; then
    echo "❌ 未检测到 Swift 编译器 (xcrun swiftc)，请先执行 xcode-select --install" >&2
    exit 1
fi

# 确保证书存在
if [ "$SIGN_ID" = "gemini-allow-local-code-sign" ]; then
    "$ROOT_DIR/scripts/setup-cert.sh"
fi

mkdir -p "$OUT_DIR"
trap 'rm -f "$TMP_OUT"' EXIT

echo "==> 正在编译 gemini-allow..."
xcrun swiftc -O -swift-version 5 -o "$TMP_OUT" "$SRC"

echo "==> 正在进行稳定代码签名 (Identity: $SIGN_ID, Identifier: $IDENT)..."
if codesign --force --sign "$SIGN_ID" --identifier "$IDENT" "$TMP_OUT" 2>/dev/null; then
    echo "==> 已使用持久签名证书: $SIGN_ID"
else
    echo "⚠️  证书 '$SIGN_ID' 尚不可用于签名（可能尚未在「钥匙串访问」中设为信任）。"
    echo "   已自动回退为 ad-hoc 签名以保证本次编译可用；如需重编译不掉辅助功能权限："
    echo "   1) 打开「钥匙串访问」将 'gemini-allow-local-code-sign' 的「代码签名」设为「始终信任」后重跑；"
    echo "   2) 或通过 SIGN_ID=\"<证书名或SHA1>\" $0 指定已信任证书。"
    codesign --force --sign - --identifier "$IDENT" "$TMP_OUT"
fi

chmod 755 "$TMP_OUT"
# 原子替换，避免直接覆盖正在运行的可执行文件引发 macOS Code Signature Invalid SIGKILL
mv -f "$TMP_OUT" "$OUT"

echo "==> 签名校验 (Designated Requirement):"
codesign -d -r- "$OUT" 2>&1 | grep 'designated =>' || true
echo "==> 编译与签名成功: $OUT"
