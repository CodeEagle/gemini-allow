#!/usr/bin/env bash
set -euo pipefail

# install-ambient-loop.sh: 同步 ambient-asset-loop 跨端动态资产管线与命令行快捷入口
# 目标目录:
#   ~/.local/share/ambient-asset-loop/
#   ~/.local/bin/make-seamless-loop
#   ~/.local/bin/make-live-photo

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SRC_DIR="$ROOT_DIR/skills/ambient-asset-loop"

REAL_HOME="$(dscl . -read "/Users/$(id -un)" NFSHomeDirectory 2>/dev/null | awk '{print $2}' || true)"
if [ -z "$REAL_HOME" ] || [ ! -d "$REAL_HOME" ]; then
  if [ -d "/Users/$(id -un)" ]; then
    REAL_HOME="/Users/$(id -un)"
  else
    REAL_HOME="$HOME"
  fi
fi

INSTALL_DIR="$REAL_HOME/.local/share/ambient-asset-loop"
LOCAL_BIN="$REAL_HOME/.local/bin"

echo "==> [1/4] 同步 ambient-asset-loop 资源至 $INSTALL_DIR"
mkdir -p "$INSTALL_DIR/scripts" "$INSTALL_DIR/references" "$INSTALL_DIR/assets" "$LOCAL_BIN"

cp "$SRC_DIR/SKILL.md" "$INSTALL_DIR/SKILL.md"
cp "$SRC_DIR/scripts/make_seamless_loop.py" "$INSTALL_DIR/scripts/make_seamless_loop.py"
cp "$SRC_DIR/scripts/flow_upload_bridge.py" "$INSTALL_DIR/scripts/flow_upload_bridge.py"
cp "$SRC_DIR/scripts/flow_dom_injector.js" "$INSTALL_DIR/scripts/flow_dom_injector.js"
cp "$SRC_DIR/scripts/make_live_photo.swift" "$INSTALL_DIR/scripts/make_live_photo.swift"
cp "$SRC_DIR/references/project_ambient_cookbook.md" "$INSTALL_DIR/references/project_ambient_cookbook.md"
cp "$SRC_DIR/assets/batch_manifest.json" "$INSTALL_DIR/assets/batch_manifest.json"

chmod +x \
  "$INSTALL_DIR/scripts/make_seamless_loop.py" \
  "$INSTALL_DIR/scripts/flow_upload_bridge.py" \
  "$INSTALL_DIR/scripts/make_live_photo.swift"

echo "==> [2/4] 建立命令行快捷入口 -> $LOCAL_BIN/{make-seamless-loop,make-live-photo}"
ln -sfn "$INSTALL_DIR/scripts/make_seamless_loop.py" "$LOCAL_BIN/make-seamless-loop"
rm -f "$LOCAL_BIN/make-live-photo"
cat > "$LOCAL_BIN/make-live-photo" <<EOF
#!/usr/bin/env bash
exec /usr/bin/swift -suppress-warnings "$INSTALL_DIR/scripts/make_live_photo.swift" "\$@"
EOF
chmod +x "$LOCAL_BIN/make-live-photo"

echo "==> [3/4] 校验 Python 脚本语法与 22 景 batch_manifest.json 结构"
/usr/bin/python3 -m py_compile \
  "$INSTALL_DIR/scripts/make_seamless_loop.py" \
  "$INSTALL_DIR/scripts/flow_upload_bridge.py"

/usr/bin/python3 - "$INSTALL_DIR/assets/batch_manifest.json" <<'PY'
import json
import pathlib
import sys

manifest_path = pathlib.Path(sys.argv[1])
data = json.loads(manifest_path.read_text(encoding="utf-8"))
projects = data.get("projects", [])
total = sum(len(p.get("templates", [])) for p in projects)
if total != 22:
    raise SystemExit(f"Expected 22 templates in batch_manifest.json, found {total}")

ei = next((p for p in projects if p.get("project_id") == "endless_invok"), None)
if not ei or len(ei.get("templates", [])) != 6:
    raise SystemExit("Missing endless_invok 6-scene block in batch_manifest.json")

for t in ei["templates"]:
    if t.get("aspect_ratio") != "9:16" or t.get("target_resolution") != "720x1280" or float(t.get("max_size_mb", 99)) > 2.0:
        raise SystemExit(f"EndlessInvok template {t.get('template_id')} violated 9:16 720x1280 <= 2.0MB contract")
print("    ✅ batch_manifest.json 校验通过: 共 22 景，其中《山海异兽传》6 景全系 9:16 (720x1280 <= 2.0 MB)")
PY

echo "==> [4/4] 检查本地媒体工具链 (ffmpeg / ffprobe / swift)"
export PATH="/opt/homebrew/bin:/usr/local/bin:$LOCAL_BIN:$PATH"
for bin in ffmpeg ffprobe swift; do
  if command -v "$bin" >/dev/null 2>&1; then
    echo "    ✅ $bin: $(command -v "$bin")"
  else
    echo "    ⚠️  未在 PATH 中检测到 $bin"
  fi
done

echo ""
echo "✅ ambient-asset-loop 已安装同步完成！"
echo "   • 资源目录: $INSTALL_DIR"
echo "   • 循环编码: $LOCAL_BIN/make-seamless-loop"
echo "   • 实况打包: $LOCAL_BIN/make-live-photo"
