#!/usr/bin/env bash
set -euo pipefail

# build.sh: 编译 Swift 源码并使用固定证书与 identifier 签名

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SRC="$ROOT_DIR/sources/gemini-allow.swift"
OUT_DIR="${1:-$HOME/.local/bin}"
OUT="$OUT_DIR/gemini-allow"
SIGN_ID="gemini-allow-local-code-sign"
IDENT="local.gemini-allow"

# 确保证书存在
"$ROOT_DIR/scripts/setup-cert.sh"

mkdir -p "$OUT_DIR"

echo "==> 正在编译 gemini-allow..."
xcrun swiftc -O -swift-version 5 -o "$OUT" "$SRC"

echo "==> 正在进行稳定代码签名 (Identity: $SIGN_ID, Identifier: $IDENT)..."
codesign --force --sign "$SIGN_ID" --identifier "$IDENT" "$OUT"

echo "==> 签名校验 (Designated Requirement):"
codesign -d -r- "$OUT" 2>&1 | grep 'designated =>' || true
echo "==> 编译与签名成功: $OUT"
